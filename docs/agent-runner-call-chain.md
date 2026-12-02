# `src/agent_runner.py` 调用链说明

> 摸底时间：2026-12-01（仓库 `FoolAgent`）
> 范围：`src/agent_runner.py` 及其上下游（`delegate.py` / `agents.py` / `confirm.py` / `mini_agent.py` / `web_server.py`）
> 更新：2026-12-02 派活改成一等公民 delegate 工具（父 agent 自动选 agent，不再手写 bash 命令）

## 一句话

`agent_runner.py` 本身**不跑模型**，它是一个"派活启动器"：父 agent 通过 `delegate` 工具把它当子进程拉起来，
它去 `.fool/agents/<名字>/AGENT.md` 读定义，把**人格 + 工具白名单 + 模型**交给 `mini_agent.run_agent()`，
并把"有副作用的操作要不要执行"通过一条只监听本机的 socket 通道转回父进程问用户；
stdout 只输出最终结论，父 agent 拿到的就是这一段文本。

---

## 1. 全景图

```
父进程（终端 mini_agent.interactive()  或  网页 web_server）
 │
 │ ① build_system_prompt() 里有一段派活说明（delegate_note）
 │    + API 的 tools 里带 delegate，其描述列出所有 agent 的名字和职责
 │      模型据此判断派给谁
 │
 │ ② 模型调用 delegate(agent="sub-agent", task="调研…")
 │    └─ mini_agent.tool_delegate → delegate.run
 │         env 注入：DAYU_CONFIRM_ADDR=<父进程确认服务地址>
 │         cwd = WORKSPACE（沙箱根），argv 列表传参（不走 shell）
 │         ↓ Popen（独立进程）
 ├──────────────────────────► 子进程 agent_runner.main()
 │                              │
 │                              │ ③ agents.find_agent(name, Path.cwd())
 │                              │    └─ parse_agent_file(AGENT.md) → AgentSpec
 │                              │       （name/description/tools/model + 正文=人格）
 │                              │
 │                              │ ④ addr = os.environ[DAYU_CONFIRM_ADDR]
 │                              │    run_agent_task(spec, task, addr=addr)
 │                              │
 │                              │ ⑤ 深度闸门：DAYU_SUBAGENT_DEPTH >= 2 → 直接返回"嵌套太深"
 │                              │    client = mini_agent._build_client()
 │                              │    os.environ[DEPTH_ENV] = depth+1
 │                              │
 │                              │ ⑥ mini_agent.run_agent(task, history=[], agent=spec,
 │                              │                        on_confirm=make_confirmer(addr),
 │                              │                        on_event=进度回调)
 │                              │
 │                              │ ⑦ 循环（MAX_LOOP=30）：
 │                              │    调模型 → tool_use → 校验白名单 → 询问确认 → 执行
 │                              │
 │                              │ ⑧ 有副作用的工具（write/edit/bash）
 │                              │    └─ confirm.ask(addr, name, args)
 │                              │         TCP → 父进程的 ConfirmServer
 │                              │              └─ on_confirm() → 问用户（终端 y/N 或网页确认卡片）
 │                              │         ← {"approved": true/false}
 │                              │
 │                              └─ stdout: 只有最终结论文本
 │                                 stderr: 进度（仅 --show-steps 时）
 └──────────────────────────► delegate 拿到 stdout(+stderr)
      → 结论（+子 agent 的 stderr 提示）回给模型 → 决定下一步
```

---

## 2. 逐段拆解

### ① 父进程怎么知道"可以派活"

两头信息，缺一不可：

1. **system prompt**：`build_system_prompt()` 在调用方持有 delegate 时追加 `agents.delegate_note()`，
   只讲判断标准（能拆成自成一体的子任务、职责明显匹配才派）。
2. **工具清单**：`build_api_tools()` 把 `delegate.schema(specs)` 加进 API 的 tools，
   schema 的描述里逐个列出 `- 名字：职责（可用工具）`——父模型就是靠这段文字选人。

```python
specs = delegate.specs(WORKSPACE)          # 扫 .fool/agents/
if specs:
    allowed_tools.add(DELEGATE_TOOL)       # 只有父 agent 会走到这里
api_tools = build_api_tools(allowed_tools, specs)
```

> 纯数据驱动：加一个 agent 只需要新建 `.fool/agents/<名字>/AGENT.md`，
> 名单和职责下一次调用就出现在 delegate 的描述里，不用改代码。

### ② 父进程怎么把子进程拉起来（含关键的 env 注入）

`src/mini_agent.py` `tool_delegate()` → `src/delegate.py` `run()`：

```python
argv = [sys.executable, str(RUNNER), agent, task]   # 列表传参，不走 shell
env = dict(os.environ)
addr = confirm.get_addr()                          # 线程局部，父进程在 interactive()/web_server 里设过
if addr:
    env[confirm.ADDR_ENV] = addr
kwargs = {"cwd": str(base), "env": env, ...}
process = subprocess.Popen(argv, **kwargs)
stdout, stderr = process.communicate(timeout=timeout)   # 默认 600 秒
```

- `confirm.ADDR_ENV = "DAYU_CONFIRM_ADDR"`（`src/confirm.py:31`）。
- 父进程用 `confirm.ConfirmServer(on_confirm)` 起了一个只监听 `127.0.0.1`、随机端口的服务，
  地址放在**线程局部变量**里（`confirm.set_addr()`，网页版每个请求一个线程，不会串台）。
- `cwd=str(base)` → 子进程的工作目录就是沙箱根，所以 `Path.cwd()` 找 `.fool/agents/` 才对得上。
- `os.environ` 整体继承 → `DAYU_SUBAGENT_DEPTH` 等变量天然往下传。
- 超时归 delegate 管（默认 600 秒，30–3600 之间夹取），不再受 bash 工具 60 秒默认值牵连；
  超时时 `taskkill /F /T`（Windows）或整组 SIGKILL，子孙进程一起收掉。

### ③ 子进程启动：解析 agent 定义

`src/agent_runner.py:116 main()`：

- `argparse`：`agent`（名字）、`task`（任务描述）、`--list`、`--show-steps`。
- `--list` → `agents.find_agents(base)`，打印 `名字\t描述` + `工具：…`。
- 否则 `agents.find_agent(options.agent, Path.cwd())`，找不到 → stderr 打印 + `return 2`。
  `find_agents()` 遇到坏定义（frontmatter 坏了 / 工具名写错）会**跳过**，不让一个坏文件瘫掉。
- `agents.parse_agent_file()` 校验 `tools` 必须在 `KNOWN_TOOLS = ("read","write","edit","bash")` 里，
  写错直接 `ValueError`——"悄悄少一个工具比报错更糟"。

产出的 `AgentSpec`：`name / description / prompt(人格) / tools(白名单) / model / manifest`。

### ④⑤ `run_agent_task()`：三道闸门

`src/agent_runner.py:70`：

| 闸门 | 代码位置 | 行为 |
|---|---|---|
| 嵌套深度 | `depth >= max_depth`（`MAX_DEPTH = 2`） | 返回"子 agent 嵌套太深（已经 N 层）…"字符串，**不建 client、不调模型** |
| 确认通道 | `make_confirmer(addr)` | `addr` 为 None 时，`write/edit/bash` 一律拒绝并打 stderr |
| 事件隔离 | `verbose=False` | 进度只走 stderr，stdout 留给结论 |

深度靠环境变量 `DAYU_SUBAGENT_DEPTH`（`DEPTH_ENV`）传递：进入时读、跑之前写成 `depth+1`、
`finally` 里恢复（`src/agent_runner.py:101-113`）。

> 实测（探针跑过）：父进程 `depth=0` → 子进程跑起来后自己看到 `DEPTH=1`，
> 子进程再开的孙进程也看到 `DEPTH=1`；孙进程再开就被拒。
> 即 **父 → 子 → 孙** 两层嵌套可用，第三层拒绝。

### ⑥ `mini_agent.run_agent()`：真正干活的地方

`src/mini_agent.py:1131`。传入 `agent=AgentSpec` 后：

```python
allowed_tools = set(agent.allowed_tools(ALL_TOOL_NAMES))
api_tools     = [tool for tool in TOOLS if tool["name"] in allowed_tools]   # 白名单外的工具连 API 都不给
persona       = agent.prompt
model         = agent.model or MODEL
```

- **上下文是空的**：`history=[]`（`src/agent_runner.py:107`），父的对话子 agent 看不到。
- **人格**：system prompt = 人格正文 + 工具说明块 + 长期记忆 + agent 索引 + 技能索引 + 工作原则
  （`build_system_prompt()`，`src/mini_agent.py:1034`）。记忆/索引是**每次调用现取**的。
- **模型**：`agent.model` 为空则用全局 `MODEL`（`.env` 的 `INVEST_ANTHROPIC_MODEL`，默认 `claude-sonnet-4-5`）。
- **client**：子进程自己 `mini_agent._build_client()`（子进程 cwd=沙箱根，
  `.env` 由 `_find_dotenv()` 找到：先 `ANTHROPIC_ENV_FILE`，再 `cwd/.env`，再仓库根 `.env`）。
  官方 `anthropic` SDK 装了用它，没装用标准库兼容客户端 `AnthropicCompatClient`（同一个 Messages API）。
- **循环**：`MAX_LOOP = 30` 步；上下文超 `MAX_CONTEXT_CHARS = 600_000` 时先走 `compress.compress_messages()`。
- **工具执行**：`TOOL_IMPL` 里四个原语（read/write/edit/bash）；白名单外的工具即使模型硬调也只回一句错误。

### ⑦ 确认通道：父子跨进程一问一答

`src/confirm.py`，只用标准库（socket + json），协议是"一行 JSON"：

```
子进程                                          父进程
confirm.ask(addr, "write", {...})  ──►  ConfirmServer._handle()
                                            └─ on_confirm(name, args)
                                               ├─ 终端：input("允许执行吗？[y/N]")   (mini_agent._make_confirmer)
                                               └─ 网页：SSE 推 confirm 事件 → POST /api/confirm
                                            ← {"approved": true/false}
```

安全取向（全部"失败即拒绝"）：

- `addr` 为空 → `ask()` 直接返回 False（`src/confirm.py:119`）。
- 连不上 / 超时 / JSON 读不懂 → False（`src/confirm.py:128`）。
- 父进程 `on_confirm` 抛异常 → 父进程侧 `approved = False`（`src/confirm.py:74`）。
- 超时上限：`confirm.DEFAULT_TIMEOUT = 180` 秒（客户端侧）；网页侧 `CONFIRM_TIMEOUT = 180` 秒，
  等待期间每 `CONFIRM_PING = 15` 秒探一次连接还在不在。
- 只读工具 `read` 不询问（`CONFIRM_TOOLS = {"write","edit","bash"}`）。
- 连续被拒 `MAX_DENIALS = 3` 次后，拒绝文案会明确让模型换方向。

地址同样会**继续往下传**：子进程再开孙进程时，`DAYU_CONFIRM_ADDR` 在环境里，
孙进程照样能问到用户（实测确认：孙进程 env 里 `ADDR=127.0.0.1:<port>`）。

### ⑧ 结果回传

- 子进程 `stdout`：**只有最终结论**（`sys.stdout.write(summary or "（子 agent 没有产出内容）")`）。
- 子进程 `stderr`：进度（`--show-steps` 时打印 `tool_call` / `tool_result` / `error`），以及拒绝提示。
- `__main__` 里把 stdout/stderr `reconfigure(encoding="utf-8")`，避免 Windows GBK 控制台乱码。

---

## 3. 环境变量与关键常量

| 名称 | 定义处 | 作用 |
|---|---|---|
| `DAYU_CONFIRM_ADDR` | `confirm.ADDR_ENV` | 确认服务地址，父 → 子 → 孙逐级继承 |
| `DAYU_SUBAGENT_DEPTH` | `agent_runner.DEPTH_ENV` | 嵌套深度计数，`MAX_DEPTH = 2` |
| `DAYU_ASSUME_YES` | `mini_agent.ASSUME_YES_ENV` | 非交互终端下父进程自动放行（**`agent_runner` 不认这个变量**，见风险 R3） |
| `INVEST_ANTHROPIC_BASE_URL` / `INVEST_ANTHROPIC_AUTH_TOKEN` / `INVEST_ANTHROPIC_MODEL` | `.env` | 模型接入 |

| 常量 | 值 | 位置 |
|---|---|---|
| `MAX_DEPTH` | 2 | `agent_runner.py:34` |
| `MAX_LOOP` | 30 | `mini_agent.py:141` |
| `MAX_TOKENS` | 8192 | `mini_agent.py:140` |
| `MAX_CONTEXT_CHARS` | 600_000 | `mini_agent.py:142` |
| `MAX_BASH_OUTPUT` | 20_000 | `mini_agent.py:143` |
| `MAX_DENIALS` | 3 | `mini_agent.py:144` |
| `BASH_WHITELIST` | python/git/ls/grep/find/… | `mini_agent.py:151` |
| `KNOWN_TOOLS` | read/write/edit/bash | `agents.py:33` |

---

## 4. 边界与失败模式

| 情况 | 结果 |
|---|---|
| agent 名字不存在 | stderr「没有名为「X」的 agent 定义」+ 退出码 **2** |
| 缺参数 | 打印 help，退出码 **2** |
| 子 agent 抛异常 | `main()` 捕获 → stderr「子 agent 执行失败：…」+ 退出码 **1**（不拖垮父 agent） |
| 嵌套太深 | 返回一句话当结论，退出码 **0** |
| 没有确认通道 | 写/改/执行全被拒，stderr 提示「无法联系到用户（没有确认通道），拒绝执行 write」 |
| 用户拒绝 | 工具不执行，把"用户拒绝"当工具结果回给模型，让它换思路 |
| 模型连续 3 次被拒 | 拒绝文案升级，明确要求停下来汇报 |

---

## 5. 实测验证

| 验证项 | 方法 | 结果 |
|---|---|---|
| 索引与启动器 | `python src/agent_runner.py --list` | 打印 `sub-agent … 工具：read、write、edit、bash` |
| 全套子 agent 测试 | `python -m unittest tests.test_subagent -v` | **全部通过**（含 delegate 派活路由） |
| 派活链路（mock 进程） | 探针：mock `subprocess.Popen` 跑 `delegate.run` | argv = `[python, src/agent_runner.py, sub-agent, 任务]`，cwd=沙箱根，`DAYU_CONFIRM_ADDR` 已注入 |
| 父/子工具差异 | 探针：`build_api_tools` | 父 agent 有 `delegate`（描述里带 agent 名册）；子 agent 只有四个原语 |
| 深度闸门 | 探针：设 `DAYU_SUBAGENT_DEPTH=2` 再跑 | 返回「子 agent 嵌套太深（已经 2 层）…」，且**未创建 client、未调模型** |
| 深度逐级传递 | 探针：子进程 bash 里打印 env | 子进程看到 `DEPTH=0`，孙进程看到 `DEPTH=1`（曾孙=2 被拒） |
| 确认地址继承 | 探针：起真 `ConfirmServer` 后跑子任务 | 孙进程 env 里 `ADDR=127.0.0.1:<port>`，确认能反向问通 |
| 无通道即拒绝 | 探针：`addr=None` | 打印「无法联系到用户（没有确认通道），拒绝执行 write」，文件未生成 |

（探针脚本用完已删除，工作区干净。）

---

## 6. 值得注意的风险 / 可改进点

**R1（已解决）父进程的 bash 默认超时 60 秒会连带杀掉子 agent。**
派活改走 delegate 后不再经过 bash：`delegate.run()` 自带超时（默认 600 秒，可传 `timeout`），
超时才 `taskkill /F /T`（Windows）或整组 SIGKILL。手动用 `agent_runner.py` 跑则没有这个问题。

**R2 "stdout 只有结论"在 delegate 里是明确取舍。**
`delegate.run()` 在子 agent 成功（退出码 0）但 stderr 非空时，会把 stderr 附在结论后面，
标注成「子 agent 的过程提示」——拒绝提示、`--show-steps` 的进度都在这里。
另外这些进度在子 agent 运行期间就以**结构化 JSON 行**（前缀 `@@FOOL_EVENT@@`）实时回调给父进程（delegate 的 `on_event`），web 上渲染成和主 agent 一样的小工具卡片。
这么做是怕父 agent 以为活干完了；代价是"父上下文绝对干净"没做到 100%。
不带 `--show-steps` 时 stderr 通常只有拒绝提示，信息量很小。

**R3 `agent_runner` 不认 `DAYU_ASSUME_YES`。**
`mini_agent._make_confirmer()` 在非交互终端 + `DAYU_ASSUME_YES=1` 时会放行，
但 `agent_runner.make_confirmer()`（`src/agent_runner.py:48`）只有"有没有通道"两态：
没有 `DAYU_CONFIRM_ADDR` 就一律拒绝。手动在终端跑 `python src/agent_runner.py …` 时，
子 agent 只能读、不能写——这是 fail-closed 的合理取向，但用起来要知情。

**R4 `agent_runner` 复用了 `mini_agent` 的私有函数。**
`mini_agent._build_client()`（`src/agent_runner.py:84`）是下划线私有名，
模块一重构就会断；改成公开 API 更稳。

**R5 深度是"父算第 0 层"，容易读错。**
`MAX_DEPTH = 2` 实际允许 **父 → 子 → 孙** 三个进程：
子进程读到 `DEPTH=0`（父的 env 里没这个变量）→ 允许，跑起来后把 env 写成 `1`；
孙进程读到 `1 < 2` → 也允许；曾孙读到 `2` → 被拒。也就是说"第 2 层"指曾孙那一层。

**R6 `--show-steps` 名字与行为略有出入。**
它打印的是工具调用/结果，不是"步骤"；`mini_agent` 的 `{"type":"step"}` 事件没被 `on_event` 处理。

---

## 7. 涉及的文件

| 文件 | 在链路里的角色 |
|---|---|
| `src/delegate.py` | 派活通道：父 agent 的 `delegate` 工具（schema + 起进程 + 超时），注入确认地址 |
| `src/agent_runner.py` | 启动器：解析参数 → 找定义 → 起子 agent loop → 输出结论（手动或被 delegate 调用） |
| `src/agents.py` | agent 定义是**数据**：`AGENT.md` → `AgentSpec`（人格/白名单/模型）+ 完整名册渲染 |
| `src/mini_agent.py` | agent loop 本体：模型调用、四工具、沙箱校验、确认调用、system prompt 拼装 |
| `src/confirm.py` | 跨进程确认通道：`ConfirmServer`（父）/ `ask`（子），一行 JSON 协议 |
| `src/web_server.py` | 网页版父进程：SSE 推事件、确认卡片 → `resolve_confirm` |
| `src/skills.py` | `split_frontmatter()` 被 `agents.py` 复用；技能索引进 system prompt |
| `src/memory.py` | 长期记忆进 system prompt |
| `src/compress.py` | 上下文超限时压缩历史 |
| `.fool/agents/sub-agent/AGENT.md` | 目前唯一一个 agent 定义（工具：read/write/edit/bash） |
| `tests/test_subagent.py` | 覆盖解析/白名单/确认/深度/CLI/派活路由（delegate） |
