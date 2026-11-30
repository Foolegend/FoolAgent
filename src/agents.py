#!/usr/bin/env python3
"""agents.py — agent 定义：人格 + 工具白名单 + 模型。

一个 agent 定义是一个目录：

    .fool/agents/<名字>/
      AGENT.md        # 头部 frontmatter 写 name/description/tools/model，正文是系统提示词

**和 skill 的区别**（这是两回事，别混）：

    skill  文档 + CLI，借用调用者的工具，不改变执行者的能力边界
    agent  另一个执行者：自己的提示词（人格）、自己的工具白名单、可以有自己的模型

这里的 agent 定义是**数据**——怎么把它跑起来是 `src/agent_runner.py` 的事。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from skills import split_frontmatter

# agent 定义所在目录（相对工作区根目录）
AGENTS_DIR = Path(".fool") / "agents"
# agent 定义文件
AGENT_FILE = "AGENT.md"

# 索引里 agent 那一组的标题
AGENT_TITLE = "可以派出去独立干活的 agent（从 .fool/agents/ 下发现的）"

# 全部工具名——白名单里出现别的名字就是写错了
KNOWN_TOOLS = ("read", "write", "edit", "bash")


@dataclass
class AgentSpec:
    """一个 agent 定义。"""

    name: str
    description: str = ""
    prompt: str = ""                    # 系统提示词正文（人格）
    tools: list = field(default_factory=list)   # 工具白名单，空 = 全部
    model: str = ""                     # 空 = 继承调用方的
    manifest: str = ""                  # AGENT.md 的相对路径

    def allowed_tools(self, known=KNOWN_TOOLS):
        """这个 agent 能用的工具名。空白名单 = 全部都能用。"""
        if not self.tools:
            return list(known)
        return [name for name in known if name in self.tools]


def _relative(path: Path, base: Path) -> str:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return path.as_posix()


def parse_agent_file(path, base=None) -> AgentSpec:
    """读一个 AGENT.md，解析成 AgentSpec。

    工具白名单里写了不存在的工具会直接报错——悄悄少一个工具比报错更糟。
    """
    path = Path(path)
    text = path.read_text(encoding="utf-8", errors="replace")
    values, body = split_frontmatter(text)

    tools = [
        item.strip()
        for item in (values.get("tools") or "").replace("，", ",").split(",")
        if item.strip()
    ]
    unknown = [tool for tool in tools if tool not in KNOWN_TOOLS]
    if unknown:
        raise ValueError(
            f"{path.name} 里的 tools 有不认识的工具：{unknown}；"
            f"可用的只有 {list(KNOWN_TOOLS)}"
        )

    root = Path(base) if base is not None else path.parent.parent.parent
    return AgentSpec(
        name=values.get("name") or path.parent.name,
        description=values.get("description") or "",
        prompt=body.strip(),
        tools=tools,
        model=(values.get("model") or "").strip(),
        manifest=_relative(path, root),
    )


def find_agents(base=None, agents_dir=None) -> list:
    """扫描 agent 定义目录，返回 AgentSpec 列表（按名字排序）。

    解析失败（frontmatter 坏了、工具名写错了）的会被跳过，不能让一个
    写坏的定义把整个 agent 弄瘫。
    """
    root = Path(base) if base is not None else Path.cwd()
    directory = root / (agents_dir if agents_dir is not None else AGENTS_DIR)
    if not directory.is_dir():
        return []

    agents = []
    for entry in sorted(directory.iterdir()):
        manifest = entry / AGENT_FILE
        if not entry.is_dir() or not manifest.is_file():
            continue
        try:
            agents.append(parse_agent_file(manifest, root))
        except (OSError, ValueError):
            continue
    return agents


def find_agent(name, base=None, agents_dir=None) -> AgentSpec:
    """按名字找一个 agent 定义。找不到抛 ValueError。"""
    for agent in find_agents(base, agents_dir):
        if agent.name == name:
            return agent
    known = [agent.name for agent in find_agents(base, agents_dir)]
    raise ValueError(
        f"没有名为「{name}」的 agent 定义。"
        + (f"现有的有：{'、'.join(known)}" if known else "（.fool/agents/ 下是空的）")
    )


def format_index(agents, runner: str = "") -> str:
    """把 agent 定义列表拼成给模型看的索引段落。

    runner 是派活命令的模板（不含 agent 名字），给了才写进去。
    """
    if not agents:
        return ""

    lines = [AGENT_TITLE]
    for agent in agents:
        lines.append(f"- {agent.name}：{agent.description}")
        lines.append(f"  定义文件：{agent.manifest}")
        if agent.tools:
            lines.append(f"  可用工具：{'、'.join(agent.allowed_tools())}")
        if agent.model:
            lines.append(f"  使用模型：{agent.model}")
    if runner:
        lines.append(
            f"派它出去干活：{runner} <名字> \"任务描述\"。"
            "派出去的那个 agent 上下文是干净的，只把结论回报给你。"
        )
    return "\n".join(lines)


def index_for(base=None, agents_dir=None, runner: str = "") -> str:
    """一步到位：扫描 + 拼索引。没有 agent 定义时返回空字符串。"""
    return format_index(find_agents(base, agents_dir), runner)
