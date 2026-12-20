# 拙愚智能

基于 Pi 哲学的最小 Agent Loop：**四个原子工具 + 一个 while 循环，不做任何框架抽象**。

> 设计原则照搬 Pi：工具永远只有 4 个，能力扩展靠 `bash` 调 CLI，而不是不断加工具。
>
> 唯一的例外是父 agent 的 `delegate` 派活通道：它不碰工作区，
> 只把子任务交给另一个执行者。子 agent 的工具仍然只有 read/write/edit/bash 四个原语。

## 快速开始

模型配置从 `.env` 读取（`.env` 里没写的键再回退到环境变量）：

```bash
# .env（已被 .gitignore 忽略，模板见 .env.example）
FOOL_ANTHROPIC_BASE_URL=https://api.minimax.cn/anthropic
FOOL_ANTHROPIC_AUTH_TOKEN=sk-xxx
FOOL_ANTHROPIC_MODEL=MiniMax-M3.1-Flash
```

```bash
python src/mini_agent.py              # 交互模式：一直问，一直答，上下文自动保留
python src/mini_agent.py "你的任务"    # 单次任务：跑完就退出
```

交互模式下：

```
你 > 这个项目是干什么的
──────────────────────────────────────────────────
[Step 1] 拙愚智能
这是一个基于 Pi 哲学的最小 Agent Loop 项目……   # 边生成边显示

你 > 那 run.py 里的 chat 命令做什么
──────────────────────────────────────────────────
[Step 1] 拙愚智能
`run chat` 启动交互式对话……                    # 模型看得到上一轮对话
你 > /clear         # 清空上下文，从零开始
你 > /yes           # 本会话内自动允许写文件 / 执行命令
你 > /ask           # 恢复逐次询问（默认）
你 > /speak         # 开关语音播报（把最终回答读出来）
你 > /exit          # 退出（Ctrl-D 同）
```

启动时会打印实际生效的配置：

```
工作目录：D:\project\github\FoolAgent
模式：交互对话
模型：MiniMax-M3.1-Flash @ https://api.minimax.cn/anthropic（标准库兼容客户端）
```

## 流式输出

模型每生成一段，终端就立刻显示一段，不用等整轮生成完：

```
[Step 1] 拙愚智能
我先看看当前目录有什么文件。
  → bash({"command": "ls -la"})
  ← total 1092 drwxr-xr-x ...
  → write({"path": "hello.py", "content": "print('hi')\n"})
  ← 已写入 hello.py（25 字符）

[Step 2] 拙愚智能
文件写好了，运行结果是 hi。
```

实现上有两条路径，都走同一套增量事件：

| 客户端                 | 怎么拿流                         | 说明                       |
| ---------------------- | -------------------------------- | -------------------------- |
| 官方 `anthropic` SDK | `messages.create(stream=True)` | 直接拿原始 SSE 事件        |
| 内置标准库客户端       | 自己解析 SSE                     | 同一套协议，不引第三方依赖 |

服务端不收 `stream` 参数时（部分兼容网关会返回 400），自动退回一次性调用，
整轮不会失败。两条路径最后都会把内容拼回**和一次性调用完全一样**的
`content` 块（含 `tool_use` 的完整参数），所以对话历史不受影响。

### 虚拟环境（推荐）

项目只依赖标准库就能跑；只有想用官方 `anthropic` SDK 时才需要装包。装了包就放进虚拟环境：

```bash
python -m venv .venv
# cmd
.venv\Scripts\activate.bat
# PowerShell
.venv\Scripts\Activate.ps1
# Git Bash
source .venv/Scripts/activate

pip install -r requirements.txt
```

`run.cmd` / `run.sh` 会自动优先使用 `.venv` 里的解释器；直接 `python src/mini_agent.py`
时则取决于当前终端激活的是哪个环境。

### 配置读取顺序

`.env` 的查找顺序是 `ANTHROPIC_ENV_FILE` > 当前目录 > 仓库根目录；
**`.env` 优先级高于环境变量**，改完 `.env` 重启即可生效；`.env` 里没有的键再回退到环境变量。

支持的键（`FOOL_` 前缀优先，其次兼容标准 Anthropic 变量名）：

| 变量                                                                               | 作用         | 默认值                   |
| ---------------------------------------------------------------------------------- | ------------ | ------------------------ |
| `FOOL_ANTHROPIC_BASE_URL` / `ANTHROPIC_BASE_URL`                             | 兼容网关地址 | 无（不设置则走官方 API） |
| `FOOL_ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_API_KEY` | 鉴权 token   | 无                       |
| `FOOL_ANTHROPIC_MODEL` / `FOOL_ANTHROPIC_DEFAULT_SONNET_MODEL`             | 模型 ID      | `claude-sonnet-4-5`    |
| `FOOL_MAX_CONTEXT_TOKENS`                                                 | 上下文上限（token 数，设置后优先于字符上限） | 未设置（用字符上限） |
| `FOOL_MAX_CONTEXT_CHARS`                                                  | 上下文上限（字符数，超了自动压缩） | `600000` |
| `FOOL_MAX_TOKENS`                                                         | 单次模型输出上限（`max_tokens`） | `8192` |

### 客户端

- 装了 `anthropic` SDK 就用 SDK（`pip install -r requirements.txt`）。
- **没装也能跑**：内置 `AnthropicCompatClient` 用标准库 `urllib` 走同一个
  Anthropic Messages API，接口完全一致。启动信息里会显示当前用的是哪种。
- 两种客户端都支持流式（见下节），流式行为一致。

工作目录 = 当前目录，所有文件操作和命令都被限制在该目录内。

## Agent 定义：`.fool/agents/`

一个 agent 定义是一个目录，正文是**它的人格**，frontmatter 是它的能力边界：

```
.fool/agents/<名字>/
  AGENT.md            # name / description / tools / model + 正文（系统提示词）
```

```markdown
---
name: sub-agent
description: 被派出去干活的独立 worker——拿到一个自成一体的子任务，在干净的上下文里完成
tools: read, write, edit, bash
model:                 # 留空 = 继承父 agent 的模型
---

你是一个被派出去的独立 agent。
……
```

`tools` 是**白名单**：不在名单里的工具，模型连 API 都看不到，硬要调也会被拒。
`model` 可以给这个 agent 单独指定模型。

### 派活（自动，不用手写命令）

父 agent 有一个 `delegate` 工具：它的说明里列着所有 agent 的名字和职责。
主 agent 拿到用户任务后，先判断这件事能不能拆成一个自成一体的子任务、
以及哪个 agent 的职责明显对得上，然后直接调用：

```json
delegate(agent="sub-agent", task="调研 src/ 的结构，告诉我有哪些模块、分别管什么")
```

不再需要手写 `python src/agent_runner.py <名字> "任务"`，也不用担心
bash 工具 60 秒默认超时把子 agent 连活一起杀掉（`delegate` 默认等 600 秒，
可用 `timeout` 参数调）。

派出去的 agent 在**独立进程**里跑，上下文是空的——父 agent 只收到它的结论，
中间那堆读文件、跑命令的过程不会污染父的上下文。

子 agent 的每一步会**实时**推到 web 的 delegate 卡片里，并且和主 agent 一样
渲染成工具卡片（图标、工具名、参数、结果），不是一行行日志文本；
被拒绝的提示、报错也附在里面。它要写文件 / 执行命令时，确认卡片照常出现在页面上，
不会让你对着「运行中…」干等。终端模式下同样逐行打印。

`math-operations` 会先查看系统提示中的 Skill 索引，读取匹配 Skill 的 `SKILL.md`，
再按说明调用它的脚本；没有相关 Skill 时则直接处理任务。
涉及斐波那契数列或高精度整数计算时，它会使用 `fibonacci-bignum` Skill。

**工具边界没有破**：`read/write/edit/bash` 仍是四个原语，也是唯一能碰工作区的工具，
子 agent 的 `AGENT.md` 白名单只认这四个（写 `delegate` 会直接报错）。
`delegate` 是父 agent 独占的派活通道，不碰工作区，只把子任务转交给另一个执行者。
所以受影响的只有父 agent 的工具清单（四个原语 + 一个 delegate）。

主 agent 根据各 agent 的 `description` 做语义匹配，不是硬编码的关键词路由。
简单问答或关联不明确的任务由主 agent 直接处理；用户点名某个 agent 时按用户说的派。

需要手动跑某个 agent（排查用）：

```bash
python src/agent_runner.py sub-agent "调研一下 src/ 的结构"
python src/agent_runner.py --list              # 列出所有 agent 定义
```

### 子 agent 也要问用户

子 agent 的 `write` / `edit` / `bash` **同样逐次问用户**，不是自动放行。

它自己问不到终端也问不到浏览器，所以父子进程之间有一条只监听本机的通道：

```
父进程                              子进程
  │  delegate 起进程，注入 DAYU_CONFIRM_ADDR │
  ├──────────────────────────────────►│
  │                    要执行 write    │
  │◄───────────────────────────────────┤ {"name":"write","input":{...}}
  │  on_confirm() → 问用户（终端提示 / 网页确认卡片）
  │  {"approved": true/false}          │
  ├──────────────────────────────────►│
```

这样两种界面都自动支持——问用户这件事始终发生在用户真正在用的那个界面上。

- 连不上通道（比如手动运行这个脚本）时，**一律拒绝**有副作用的操作，往安全的方向倒。
- 非交互模式下同样拒绝：没有用户在场，就没有人能同意。
- 只读操作（`read`）不打扰用户。
- 最多嵌套 2 层，再多就拒绝，免得递归烧钱。
- 用户连续拒绝 3 次后，拒绝消息会明确让模型换个方向，别死磕。

实测：子 agent 想写文件被拒后，换成 `bash` 重定向再试一次，又被拒，
最后没建出文件，而是把「我想做什么、为什么需要」汇报回父 agent。

### 和 skill 有什么区别

| 维度   | Skill（`.fool/skills/`） | Agent（`.fool/agents/`）         |
| ------ | -------------------------- | ---------------------------------- |
| 本体   | 文档 + 可执行的 CLI        | 一个执行者                         |
| 工具   | 借用调用者的               | **自己的白名单**             |
| 提示词 | 使用说明（教调用者怎么用） | **系统提示词**（定义它是谁） |
| 模型   | 跟调用者一样               | 可以指定                           |
| 怎么用 | 调用者决定何时用           | 派出去独立跑一个循环               |

skill 是给 agent 的"更顺手的工具"，agent 是"另一个执行者"。
两者都要靠 `bash` 调，工具数量始终是 4 个。

## 长期记忆：跨会话

对话历史只在当前会话有效，但有些东西是长期有效的——「用户偏好中文回复」、
「这个项目用 pnpm 不用 npm」。这些记在 `.fool/memory.json` 里，
**换个会话、隔几天再聊都还在**。

```json
{
  "version": 1,
  "updated": "2026-11-29T13:57:01",
  "entries": [
    {"id": "m1", "text": "本项目约定：所有 Python 代码都必须写 type hints",
     "created": "2026-11-29T13:57:01"}
  ]
}
```

Agent 用 `bash` 调它写记忆，**不新增工具**（工具永远只有 4 个）：

```bash
python src/memory.py add "本项目约定：所有 Python 代码都必须写 type hints"
python src/memory.py list
python src/memory.py forget m1
python src/memory.py clear --yes
```

记忆内容每次调模型时拼进 system prompt，所以模型天然知道这些约定：

```
长期记忆（跨会话保留，记的是用户偏好和项目约定这类长期有效的东西）：
- [m1] 本项目约定：所有 Python 代码都必须写 type hints
要记一条：python src/memory.py add "内容"；看全部：python src/memory.py list；……
```

终端里 `/memory` 也能看。记忆文件在 `.gitignore` 里（本地个人数据，不入库）。

写记忆的几条规矩：

- 只记**长期有效**的东西：用户偏好、项目约定。一次性信息不值得记。
- 不记密码、密钥这类东西。
- 最多 200 条，每条 500 字，超了丢最旧的。
- 写入用「临时文件 + `os.replace`」原子操作；文件坏了就当没有记忆，不会让对话崩掉。

## 技能：`.fool/skills/`

技能包就是一个目录，里面有 `SKILL.md`（说明）和可选的 `scripts/`、`references/`：

```
.fool/skills/<名字>/
  SKILL.md            # 头部 frontmatter 写 name / description
  scripts/...         # 可以直接跑的脚本
  references/...      # 参考资料
```

技能包和 agent 定义（`.fool/agents/`，见上一节）是**两回事**：
技能是"能帮用户干的事"，agent 定义是"另一个执行者"。
两者都会进 system prompt 的索引，但分开显示，模型不会混：

```
可用技能（从工作区的技能包里发现的）：
- fibonacci-bignum：计算大整数斐波那契数列与前 N 项之和……
  说明文件：.fool/skills/fibonacci-bignum/SKILL.md
  可以直接跑的脚本：.fool/skills/fibonacci-bignum/scripts/fibonacci.py
- qiangpiao-12306：查询 12306 火车票余票、站点编码，并在有余票时自动抢票下单……
  说明文件：.fool/skills/qiangpiao-12306/SKILL.md

需要某个技能时，先 read 它的说明文件，再按说明用 bash 调它的脚本；不要自己另写一份。
```

**工具数量没有变**，还是 read / write / edit / bash 四个——模型要跑技能脚本，
照旧用 `bash` 调。这正是文档里说的「能力扩展靠 bash 调 CLI，而不是不断加工具」。

放了新技能包不用重启，下次提问就能用上。

现在有这些：

| 能力                                                            | 住在哪      | 干什么                                         | 依赖                          |
| --------------------------------------------------------------- | ----------- | ---------------------------------------------- | ----------------------------- |
| [`fibonacci-bignum`](./.fool/skills/fibonacci-bignum/SKILL.md) | `skills/` | 大整数斐波那契（原 Java 实现的唯一存活形态）   | 纯标准库                      |
| [`qiangpiao-12306`](./.fool/skills/qiangpiao-12306/SKILL.md)   | `skills/` | 12306 余票查询 / 抢票                          | 查询纯标准库；抢票需 selenium |
| [`weather`](./.fool/skills/weather/SKILL.md)                   | `skills/` | 天气预报（气温 / 降水 / 风力 / 紫外线）        | 纯标准库                      |
| [`sub-agent`](./.fool/agents/sub-agent/AGENT.md)               | `agents/` | 被派出去干活的独立 worker（人格 + 工具白名单） | 纯标准库                      |

## 操作确认

`write` / `edit` / `bash` 有副作用，执行前会先问用户。`read` 是只读的，不问。

终端里：

```
※ 需要确认：执行命令：python .fool/skills/fibonacci-bignum/scripts/fibonacci.py 50
  允许执行吗？[y/N]
```

- 交互式终端：逐次询问，回 `y` 允许，其它一律拒绝；
  拒绝后不会执行，模型会收到「用户拒绝执行」，让它换个做法而不是重试。
- 非交互终端（管道、脚本）**问不到人就拒绝**——有副作用的操作没有人的同意
  就不该做。确实要无头运行时，显式设 `DAYU_ASSUME_YES=1` 放行。

### 两种模式

不想一次点一个确认卡片，可以切到「自动允许」：

| 模式                       | 行为                                   |
| -------------------------- | -------------------------------------- |
| **每次询问**（默认） | 每次写文件 / 执行命令都问一遍          |
| **自动允许**         | 不问，直接执行；操作照旧记在处理步骤里 |

**终端**：`/yes` 切到自动允许，`/ask` 切回来（启动时会显示当前模式）。

**网页**：顶栏有个模式按钮，点一下切换，选「自动允许」时会变成黄色——
免得忘了自己开着自动模式。模式按会话记（存浏览器 `localStorage`）。

```
python src/web_server.py                    # 默认每次都问
python src/web_server.py --no-confirm       # 连询问机制都不启用，直接执行
```

两种模式的差别只在**要不要问**，白名单、沙箱、上下文隔离那些都不变。
自动模式下 agent 干了什么，处理步骤里照样一条条列出来。

## 会话持久化

网页版左侧是**会话列表**：每个会话一个文件，历史写在 `.fool/sessions/<session_id>.json`。
**重启服务、关掉浏览器再打开，会话和名字都还在**。

- **新建会话**：侧栏顶部 `＋`，新开一个干净上下文。
- **切换会话**：点侧栏里的名字，会加载那次对话的历史（用户消息、助手回复、工具调用）。
  **任务正在跑时切走不会打断它**——那一轮在后台继续，侧栏对应会话带绿点；
  切回来还能看到实时进度，跑完自动落盘。
- **重命名**：悬停会话条目点 `✎`，行内改名（Enter 保存、Esc 取消），名字落盘。
- **自动标题**：没改过名字时，用第一次提问的前 30 个字当标题。
- **删除**：悬停条目点 `🗑` 删除单个；点顶部「管理」进入批量模式，勾选后「删除所选」。
  正在跑任务的会话暂时不能删。
- **排序**：顶部 `⇅` 在「最近更新 / 名称」之间切换，选择记在浏览器里。

```json
{"version": 1, "updated": "2026-11-29T22:00:00", "title": "我的会话",
 "history": [...], "subagent_events": [{"tool_id": "...", "event": {...}}]}
```

**刷新 / 重启后的回放**：主 agent 的每一步都从 `history` 里还原，工具结果、子 agent 的过程
（`subagent_events`，按父工具调用 id 归类）一起回放；「处理步骤」标题和每一张步骤卡片都能折叠。
子 agent 的输出入库时会截短（每条 1500 字符、最多 800 条），免得会话文件被撑爆；
这个能力上线之前存的旧会话只有主步骤，没有子 agent 细节。

对应接口：`GET /api/sessions` 列表、`GET /api/history?session_id=...` 读历史、
`POST /api/session/title` 改名。

几点：

- 会话 id 来自浏览器，是**不可信输入**——只允许 `[A-Za-z0-9_-]`，其它一律换成新 id，
  杜绝 `../` 之类的路径穿越。
- 写入用「临时文件 + `os.replace`」，断电也不会留下半个 JSON。
- 读不出来（文件坏了、被删了、超了 8MB 上限）就当新会话，不会让对话崩掉。
- `.fool/sessions/` 已加进 `.gitignore`，对话记录不入库。

## 浏览器对话框

不想待在终端里时，可以启动一个本地网页版对话界面：

```bash
python src/web_server.py                 # 启动后自动打开 http://127.0.0.1:8765
python src/web_server.py --port 9000 --no-browser
./run.sh web                             # 等价入口
```

在输入框输入问题后，回答区会实时展示：

- 用户消息与最终回答（支持 Markdown 标题、列表、任务列表、表格、引用、代码块、链接等）；
- 模型**正在生成的文字**，逐段出现在回答区（不是等整轮生成完才显示）；
- 每一轮模型的思考块和过渡性说明；
- 每次工具调用的名称、参数、执行结果（结果默认折叠，点开可看完整输出）；
- 写文件 / 执行命令前的**确认卡片**，点「允许 / 拒绝」；
- 顶栏的**权限模式开关**（「每次询问 / 自动允许」），自动模式下不弹卡片；
- 输入框右侧的**麦克风按钮**：点击开始录音、再点一次结束，识别结果插入光标处（见下文「语音输入」）；
- 麦克风旁的**扬声器按钮**：开关语音播报，最终回答会自动用浏览器语音朗读（见下文「语音播报」）；
- 出错时的红色提示；运行中可点「停止」中断本轮。

实现只用标准库，没有 Web 框架、没有前端构建步骤，也没有 CDN 依赖：

| 文件                                                      | 作用                                                     |
| --------------------------------------------------------- | -------------------------------------------------------- |
| `src/web_server.py`                                     | HTTP 服务 + SSE 流式推送                                 |
| `src/voice.py`                                          | 语音输入：读 `voice.json`、下载模型、WAV 转文字          |
| `src/speech.py`                                         | 终端语音播报：调用系统 TTS，读 `voice.json` 的 `tts` 段  |
| `web/index.html` · `web/style.css` · `web/app.js` | 原生前端（含浏览器侧录音、麦克风与语音播报按钮）         |
| `web/yugong.svg`                                        | 标识图：愚公移山（手绘 SVG，无二进制资源）               |
| `web/markdown.js`                                       | 轻量 Markdown 渲染器（无第三方依赖，可被 Node 直接测试） |
| `run_agent(..., on_event=...)`                          | 把 agent loop 的每一步转成结构化事件                     |

事件契约：

| 事件                             | 何时发                               | 载荷                                     |
| -------------------------------- | ------------------------------------ | ---------------------------------------- |
| `step`                         | 每轮开始                             | `step`                                 |
| `text_delta`                   | 流式模式下，模型每吐出一段文字       | `text`                                 |
| `thinking_delta`               | 流式模式下，模型每吐出一段思考       | `text`                                 |
| `thinking`                     | 非流式客户端，整块思考               | `text`                                 |
| `assistant_text`               | 非流式客户端，调用工具前的过渡性文字 | `text`                                 |
| `tool_call` / `tool_result`  | 工具调用与结果                       | `id` `name` `input` / `output`   |
| `confirm` / `confirm_result` | 要用户点头才能执行                   | `id` `name` `input` / `approved` |
| `tool_denied`                  | 用户拒绝了这次操作                   | `id` `name`                          |
| `final` / `error` / `done` | 本轮结束                             | `text` / `message`                   |

接口：

| 方法     | 路径             | 作用                                                                  |
| -------- | ---------------- | --------------------------------------------------------------------- |
| `GET`  | `/`            | 前端页面                                                              |
| `GET`  | `/api/info`    | 模型、工作目录等配置                                                  |
| `POST` | `/api/chat`    | 入参 `{"message", "session_id"}`，返回 `text/event-stream` 事件流 |
| `POST` | `/api/confirm` | 入参 `{"request_id", "approved"}`，回答一次确认询问                 |
| `POST` | `/api/reset`   | 清空某个会话的上下文                                                  |
| `POST` | `/api/voice/transcribe` | `Content-Type: audio/wav` 的原始 WAV，返回 SSE 识别进度与结果 |
| `POST` | `/api/tts` | 入参 `{"text"}`，用服务端系统语音引擎朗读（浏览器 TTS 不可用时兜底） |
| `POST` | `/api/tts/stop` | 停止服务端正在朗读的内容 |

`session_id` 由前端生成并保存在 `localStorage`，刷新页面后仍能继续多轮对话；
点「清空对话」会同时清掉服务端历史。不同会话之间互不干扰，同一会话的并发请求会串行执行。

### 语音输入

和 FoolCode VS Code 扩展使用同一套识别方案与配置，只是录音放在浏览器里：
点击输入框右侧麦克风按钮开始录音，再点一次停止，浏览器把 16 kHz 单声道 WAV
POST 到 `/api/voice/transcribe`，识别结果插入输入框光标处。

识别引擎与扩展一致（配置文件 `~/.fool/voice.json`，或 `$FOOL_CONFIG_DIR/voice.json`）：

1. **sherpa-onnx + SenseVoice（默认，离线）**：首次使用时自动把 Python 运行时
   （`sherpa-onnx` / `sherpa-onnx-core` 轮子，约 17 MB）和 SenseVoice int8 模型
   （约 237 MB）下载到 `~/.fool/voice/`，之后完全离线；
2. **`asr` 在线接口**：配置了 `asr` 且离线模型未就绪时，调用任意 OpenAI 兼容的
   `/audio/transcriptions` 接口；
3. **Windows 自带识别**：`engine: "sapi"`，或没有离线模型/在线配置且关闭下载时，
   回退到 `System.Speech`。

`voice.json` 字段与扩展版本兼容：

```json
{
  "language": "zh",
  "engine": "auto",
  "sherpa": {
    "modelDir": "~/.fool/voice/models/sense-voice",
    "runtimeDir": "~/.fool/voice/runtime",
    "numThreads": 2,
    "download": true
  },
  "asr": {
    "baseUrl": "https://api.openai.com/v1",
    "apiKey": "sk-...",
    "model": "whisper-1"
  }
}
```

浏览器需要通过 `localhost` / `127.0.0.1` 或 HTTPS 打开才能获得麦克风权限；
识别服务通过 SSE 推送 `voice_state`（`loading` / `transcribing` + `detail`）、
`voice_text`、`voice_error`、`voice_done` 事件。

### 语音播报

模型给出最终回答（`final` / `done` 事件）后，会自动把文字朗读出来；代码块和
Markdown 标记会先去掉，只读正文（默认不截断；可在配置里用 `maxChars` 设置上限）。

- **网页版**：优先使用浏览器自带的 Web Speech API（`speechSynthesis`）；如果浏览器
  没有任何可用声音（例如 snap 版 Chromium 受沙箱限制，`speechSynthesis` 存在但不出声）
  或合成出错，会自动改为调用 `/api/tts`，由服务端朗读。麦克风旁的扬声器按钮可开关，
  状态记在 `localStorage`，默认开启。服务端兜底会在运行 `web_server.py` 的那台机器上
  出声，默认本机访问时正好对应你的扬声器。
- **终端版**：`src/speech.py` 自动选择语音引擎——Linux 优先用离线神经网络语音
  sherpa-onnx + VITS 中文女声模型（首次使用自动下载到 `~/.fool/voice/`，声音比 espeak
  自然很多）；Windows 用 `System.Speech`（PowerShell）、macOS 用 `say`。自动模式下
  下载失败或合成出错会回退到 `espeak-ng` / `espeak` / `spd-say`。交互模式里可以用
  `/speak` 随时开关；设置环境变量 `FOOL_TTS=0` 可全局关闭。终端只有在 stdout 是真实
  终端时才播报，管道 / 测试场景自动跳过。

引擎、音色与文本长度可在 `voice.json` 的 `tts` 段调整（没有可用引擎时静默跳过）：

```json
{
  "tts": {
    "enabled": true,
    "engine": "auto",
    "language": "zh",
    "voice": "",
    "maxChars": 0,
    "sherpa": {
      "modelDir": "~/.fool/voice/models/vits-zh-theresa",
      "runtimeDir": "~/.fool/voice/runtime",
      "numThreads": 2,
      "speed": 1.0,
      "download": true
    }
  }
}
```

`engine` 支持 `auto` / `sherpa` / `sapi` / `say` / `espeak` / `spd`；`voice` 是系统
引擎对应的声音名称（留空用系统默认）；`maxChars` 限制单次朗读的字数（`0` 表示不截断，
默认不限制，改成正整数可只读开头）；`tts.sherpa.download=false` 可禁用首次自动下载
离线模型（约 130 MB），已下载过的模型会直接离线使用。

> ⚠️ 网页版把拥有文件读写和命令执行能力的 agent 暴露成了 HTTP 接口。
> 默认只绑定 `127.0.0.1`，不要在没有额外鉴权和容器隔离的情况下改成 `0.0.0.0`。

## 启动脚本

一条命令验证整条链路（环境 → 测试 → 真实 API → 端到端）：

```bash
run.cmd                       # Windows：双击即可
./run.sh                      # Linux / macOS
python run.py                 # 跨平台
```

| 命令                     | 作用                                                              |
| ------------------------ | ----------------------------------------------------------------- |
| `run`                  | 全套四步，失败会打印原因并返回非 0 退出码                         |
| `run check`            | 只做环境自检（Python 版本、`.env`、凭据、依赖）                 |
| `run test`             | 只跑单元测试（不需要 API key）                                    |
| `run live`             | 只验证真实 API 连通性（发一个最小请求）                           |
| `run agent`            | 端到端：让真实模型在临时目录里建文件并跑起来                      |
| `run agent "你的任务"` | 端到端，自定义任务（在当前目录执行）                              |
| `run chat`             | 交互式对话，等价于 `python src/mini_agent.py`（`/exit` 退出） |
| `run web`              | 浏览器对话框，实时显示每个处理步骤（Ctrl-C 退出）                 |

```
── 结果汇总 ────────────────────────────────────────────────────
  [OK] 环境自检
  [OK] 单元测试
  [OK] 真实 API
  [OK] 端到端

全部通过（4/4）—— 可以用了。
```

## 四个原子工具

| 工具      | 作用                     | 关键约束                                                    |
| --------- | ------------------------ | ----------------------------------------------------------- |
| `read`  | 读文件，返回带行号的文本 | 大文件用 `offset`/`limit` 分页；路径不得越界            |
| `write` | 创建或覆盖写文件         | 自动建父目录；路径不得越界                                  |
| `edit`  | 精确替换一段文本         | `old_text` 必须**唯一**出现，否则报错要求更长上下文 |
| `bash`  | 执行 shell 命令          | 命令白名单 + 路径不得越界                                   |

**为什么 `edit` 要求唯一**：允许多处匹配时模型极易改错地方。强制唯一 = 强制模型先 `read` 看清再动手。报错信息会直接告诉它「请提供更长的上下文」，下一轮它会自己修正。

## 沙箱

`bash` 拿到 shell 权限很危险，这里做了五层限制：

1. **白名单**：只允许 `python`/`git`/`ls`/`grep`/`npm`/`node` 等固定命令。
2. **逐段校验**：按 `&&`、`||`、`;`、`|`、换行切分后**每一段**都要校验，
   否则 `echo ok && rm -rf /` 会靠首段蒙混过关。
3. **命令替换禁用**：`$(...)` 和反引号能藏住任意命令，一律拒绝。
4. **路径限制**：参数里的绝对路径、`../`、`~`、`%VAR%` 一律拒绝；
   **选项值里的路径也查**，`--output=/tmp/x`、`--git-dir=/tmp/y` 这种
   藏在等号后面的同样拒绝。
5. **危险参数禁用**：`find -exec`、`git -c`、`git config --global` 这类
   能绕开白名单执行别的程序的一律拒绝。

生产环境建议再套一层 Docker：

```bash
docker run --rm -it \
  -v $(pwd):/workspace \
  --network=none \
  --memory=2g \
  --cpus=2 \
  python:3.11-slim \
  python /workspace/src/mini_agent.py "你的任务"
```

`--network=none` 断网，防止它偷偷访问外网。

## 代码结构

```
src/mini_agent.py       Agent 核心：四个原子工具 + 沙箱 + Agent Loop + 流式输出 + 操作确认
src/skills.py           技能发现：扫 .fool/skills/，生成给模型看的索引
src/agents.py           agent 定义：扫 .fool/agents/，解析人格 + 工具白名单
src/delegate.py         派活通道：父 agent 的 delegate 工具，起独立进程跑子 agent
src/agent_runner.py      通用启动器：按 agent 定义跑一个独立进程（手动/被 delegate 调用）
src/sessions.py         会话持久化：对话历史落盘，重启后接得上
src/memory.py           长期记忆：跨会话的偏好与项目约定
src/compress.py         上下文压缩：瘦身旧工具输出 + 成对丢弃旧轮次
src/confirm.py          跨进程确认通道：子 agent 通过它问用户
src/web_server.py       浏览器对话框后端：标准库 HTTP + SSE 进度流 + 确认往返
src/voice.py            语音输入后端：voice.json、离线 sherpa-onnx / 在线 ASR / Windows SAPI
src/speech.py           语音播报后端：读 voice.json 的 tts 段，调用系统 TTS 读最终回答
web/
  index.html            对话框页面
  style.css             样式（深色主题、移动端适配）
  app.js                原生 JS：SSE 解析、步骤时间线、流式渲染、确认卡片、会话管理
  markdown.js           轻量 Markdown 渲染器（标题/列表/表格/引用/任务列表等）
  yugong.svg            标识图：愚公移山（深色版，用于渐变底板）
  yugong-light.svg      标识图：愚公移山（浅色版，用于深色背景）
tests/
  test_tools.py         工具行为与沙箱边界
  test_agent.py         agent loop（注入假 client，不需要 API key）
  test_stream.py        流式输出：SSE 解析、增量拼装、事件契约
  test_skills.py        技能发现：frontmatter 解析、索引、拼进 system prompt
  test_confirm.py       操作确认：核心逻辑、终端提示、网页确认往返
  test_sessions.py      会话持久化：落盘、重启续接、坏数据不炸
  test_memory.py        长期记忆：存取、注入 prompt、命令行
  test_compress.py      上下文压缩：瘦身、成对丢弃、API 不变量校验
  test_subagent.py      子 agent：确认通道、权限、深度限制
  test_qiangpiao_skill.py  12306 技能：站名解析、席位归一化、离线解析
  test_web.py           on_event 事件契约 + HTTP/SSE 接口 + 语音上传接口
  test_voice.py         语音输入：配置、引擎选择、模型下载、WAV 解析与识别分发
  test_speech.py        语音播报：配置、文本整理、引擎选择、命令构造与播报分发
  test_webapp.py        前端渲染（node + 最小 DOM，缺 node 时跳过）
  test_markdown.py      Markdown 渲染器测试（调用 node，缺 node 时跳过）
  test_config.py        .env 解析与客户端构造
  test_live.py          真实 API 集成测试（需要凭据，默认跳过）
  webapp_harness.js     给 web/app.js 套的最小 DOM（配合 test_webapp.py）
.fool/skills/
  fibonacci-bignum/     领域技能：大整数斐波那契（原 Java 实现的唯一存活形态，见文末）
  qiangpiao-12306/      领域技能：12306 余票查询 / 抢票
  weather/              领域技能：天气预报（Open-Meteo，按 IP 或城市名定位）
.fool/agents/
  sub-agent/            agent 定义：人格 + 工具白名单（AGENT.md）
```

实现严格对照 [`agent-design-plan.md`](./docs/agent-design-plan.md) 的代码骨架：
函数名（`tool_read`/`tool_write`/`tool_edit`/`tool_bash`/`run_agent`）、
常量（`TOOLS`/`TOOL_IMPL`/`SYSTEM_PROMPT`/`MAX_LOOP`/`WORKSPACE`）、
schema 和系统提示词全部保持原样。

### 与设计文档的差异

只有几处**必要的**改动，其余逐行对应：

| 改动                                                                                                             | 原因                                                                                                                                                                                                                             |
| ---------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `run_agent(user_input, client=None, verbose=True, history=None, on_event=None, on_text=None, on_confirm=None)` | 注入 `client` 便于离线测试；`history` 支持多轮；`on_event` 把每一步转成结构化事件供网页实时展示；`on_text` 让终端边生成边显示；`on_confirm` 让副作用操作先问过用户                                                     |
| `from anthropic import Anthropic` 改成 try/except                                                              | 没装 SDK 时仍可 import 本模块跑测试，改用内置标准库客户端                                                                                                                                                                        |
| `MODEL`/`BASE_URL`/`AUTH_TOKEN` 从 `.env` 读取                                                           | 原本硬编码 `claude-sonnet-4-5` + 读 `ANTHROPIC_API_KEY`，无法指向兼容网关                                                                                                                                                    |
| 模型调用改成流式（`create(stream=True)`）                                                                      | 文档 P0 提到「流式输出」，原示例代码是一次性返回，用户要干等整轮生成完                                                                                                                                                           |
| 内置标准库客户端自己解析 SSE                                                                                     | 官方 SDK 没装时也要能流式，不能只有装 SDK 才有流式                                                                                                                                                                               |
| 新增 `src/skills.py`：扫描 `.fool/skills/` 生成技能索引                                                      | 文档说「能力扩展靠 bash 调 CLI」，但没说 CLI 从哪来——索引让模型知道有哪些现成技能可用，工具数量不变                                                                                                                            |
| 新增 `src/memory.py`：跨会话长期记忆                                                                           | 文档 P2 的「持久化记忆（跨会话）」；记忆写 `.fool/memory.json`，内容每次调模型时拼进 system prompt，agent 用 `bash` 调 `memory.py add` 写入——依然不加工具                                                                |
| 新增 `.fool/agents/` + `src/agents.py` + `src/agent_runner.py`：agent 定义与通用启动器                     | 文档 P2 的「子 Agent」；agent 定义是数据（人格 + 工具白名单 + 模型），启动器是通用机制，加新 agent 只需加一个 `AGENT.md`；父子进程之间一条只监听本机的确认通道（`src/confirm.py`），子 agent 的写文件/执行命令照样逐次问用户 |
| 新增 `src/delegate.py`：父 agent 的 `delegate` 工具                                                       | 派活不再手写 `python src/agent_runner.py <名字> "任务"`。agent 名单和职责放进工具描述，主 agent 按 `description` 语义匹配后直接调用；子 agent 仍在独立进程里跑。四个原语工具不变，delegate 是父 agent 独占的派活通道 |
| 新增 `on_confirm` 钩子                                                                                         | 文档 P1 的「工具调用确认」；写文件 / 执行命令之前先问，拒绝就不执行                                                                                                                                                              |

另有 4 处是**修 bug**（文档的约束表写了要求，但示例代码没实现或实现错了）：

1. **超时杀不干净**：文档版 `subprocess.run(timeout=)` 只杀 `cmd.exe`，
   子进程 `python` 仍持有管道，函数会一直阻塞到子进程结束——实测超时 1 秒却卡了 30 秒。
   改为按进程组终止整棵进程树（Windows 用 `taskkill /T`）。
2. **白名单只看整条命令的第一段**：`echo ok && rm -rf /` 靠首段蒙混过关。
   改为按 `&&`/`||`/`;`/`|`/换行切分后逐段校验。
3. **路径越界判断有误**：文档用 `str(p).startswith(str(WORKSPACE))`，
   会把 `C:\workspace2` 误判成 `C:\workspace` 的子目录。
4. **约束表承诺的 bash 路径限制没实现**：文档代码里 `cat /etc/passwd` 是放行的。
   已补上：绝对路径、`../`、`~`、`%VAR%` 一律拒绝；命令替换 `$(...)`、反引号、
   `python -c` 内联执行同样拒绝。

## 设计取舍

- **上下文压缩只丢过期的东西，不做自动摘要**：超 600k 字符时，先把**旧**的工具
  输出换成「（已省略，原 N 字符）」+ 开头一小段；还不够就成对丢弃旧轮次。
  模型自己的推理（text/thinking 块）一个字不动——函数签名、思考过程都在那儿。
  调模型做摘要会丢信息、会幻觉、还多一次 API 调用，不划算。
  压缩完会校验 `tool_use`/`tool_result` 配对和 user/assistant 交替，
  不成立就退回「报错让人处理」。详见 [src/compress.py](src/compress.py)。
- **系统提示词保持极简**：Pi 的全部提示词不到 1000 tokens。实测提示词越长，
  模型越容易忽略关键约束，所以只保留 5 条核心工作原则。
- **不做框架抽象**：只依赖 `anthropic` SDK + 标准库，不引 LangChain，不做 MCP。
  连 `.env` 解析都是标准库手写的 15 行，不引 `python-dotenv`。
  需要外部能力就写 CLI，Agent 通过 `bash` 调用：

  ```bash
  quant-tools fetch-financials --code 600519 --year 2025
  quant-tools calc-position --capital 100000 --risk 0.02
  ```

  工具数量永远是 4 个，能力无限扩展。

## 测试

不需要 API key，模型调用被注入成可替换对象：

```bash
python -m unittest discover -s tests -v
```

真实 API 集成测试需要凭据（读 `.env` 里的 `FOOL_ANTHROPIC_AUTH_TOKEN` /
`FOOL_ANTHROPIC_BASE_URL` / `FOOL_ANTHROPIC_MODEL`），没配置就自动跳过：

```bash
python -m unittest tests.test_live -v
```

## 已知限制

- `bash` 白名单是**第一道防线**，不是强隔离。`python script.py` 能执行任意逻辑
  （脚本是 Agent 自己写的），`git`、`npm` 同样如此。
  真正的隔离要靠 Docker 或系统级沙箱。
- 单次 bash 输出上限 20000 字符，超出截断；上下文超限会先尝试压缩（设置
  `FOOL_MAX_CONTEXT_TOKENS` 按 token 判断，否则按 `FOOL_MAX_CONTEXT_CHARS`
  字符判断），压不动（比如一条消息就超限）还是直接报错。token 判断会优先用模型
  响应返回的 `usage.input_tokens` 精确值校准，新增工具输出用本地估算补齐。
- 部分兼容网关不支持 `stream` 参数（返回 400），这时会自动退回一次性调用：
  功能不受影响，但终端上要等整轮生成完才一次性显示。
- 语音输入首次使用需要联网下载离线运行时与模型（约 17 MB + 237 MB）；
  离线模型下载源为 `hf-mirror.com`，失败自动回退 `huggingface.co`。
  浏览器录音依赖 Web Audio API（AudioContext），需要麦克风权限；Linux 上若使用
  `sapi` 引擎会不可用，请使用默认的 sherpa 或配置 `asr`。
- 网页版语音播报优先用浏览器的 `speechSynthesis`，检测到没有可用声音或出错会自动
  回退到服务端 TTS；如果两边都不出声，通常是浏览器沙箱没权限且服务端也缺少语音引擎
  （Linux 需要 `espeak-ng` / `spd-say` 且语音服务可用）。离线神经网络语音首次使用
  需要下载约 130 MB 模型和运行时（缓存到 `~/.fool/voice/`），之后完全离线；CPU 合成
  大约每 100 字需要 10 秒左右，回答很长时会等一会儿才开始播放。终端版找不到引擎时
  不会报错，只是不朗读。

---

## 技能包：`.fool/skills/fibonacci-bignum/`

仓库里原有的 Java fibonacci 实现（`src/main/java/com/zte/lgf`：`Num` 大数加法 +
`Main` 斐波那契递推）已改造为技能包，唯一存活形态是 Python 实现：

```
.fool/skills/fibonacci-bignum/
  SKILL.md                  # 技能说明：何时用、参数、输出格式
  scripts/
    fibonacci.py            # 实现（单文件，只用标准库）
  references/
    bignum-add.md           # 算法原理、原代码到新代码的映射、行为差异、性能实测
```

```bash
python .fool/skills/fibonacci-bignum/scripts/fibonacci.py 20           # 输出 F(1)..F(20)，格式与原 Java 版逐字节一致
python .fool/skills/fibonacci-bignum/scripts/fibonacci.py 1000 --sum   # 前 1000 项之和
python .fool/skills/fibonacci-bignum/scripts/fibonacci.py --selftest   # 自检 + 双引擎交叉验证
```

有两种计算引擎：`native` 用 Python 内置任意精度 `int`（默认），
`manual` 用移植过来的字符串大数加法（原 Java `Num.add` 的算法），两者输出永远一致。
详见 [`.fool/skills/fibonacci-bignum/SKILL.md`](./.fool/skills/fibonacci-bignum/SKILL.md)。
