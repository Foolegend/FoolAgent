#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent_runner.py — 通用启动器：把一个 agent 定义跑起来。

    python src/agent_runner.py <名字> "任务描述"
    python src/agent_runner.py --list

agent 定义在 .fool/agents/<名字>/AGENT.md（人格 + 工具白名单 + 模型）。
这个脚本读它，然后在**独立进程**里跑一个干净的 agent
（平时由父 agent 的 delegate 工具调用，也可以手动跑）：
  - 上下文是空的，看不到父 agent 的对话
  - 工具按白名单限制
  - 提示词用定义里的人格
  - 有副作用的操作照样要问用户——通过本地确认通道转回父进程
stdout 只有最终结论，父 agent 拿到的就是这一段文本。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# 直接运行本文件或在别处 import 时，src/ 可能不在 sys.path 里
_SRC = str(Path(__file__).resolve().parent)
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import agents  # noqa: E402
import confirm  # noqa: E402
import delegate  # noqa: E402 - 只为了共用结构化事件的前缀
import mini_agent  # noqa: E402

# 最多套几层：父 → 子 → 孙 就够了，再多纯属烧钱
MAX_DEPTH = 2

# 深度环境变量：每往下一层 +1
DEPTH_ENV = "DAYU_SUBAGENT_DEPTH"


def current_depth() -> int:
    """当前是第几层（父 agent 是 0）。"""
    try:
        return int(os.environ.get(DEPTH_ENV, "0"))
    except ValueError:
        return 0


def make_confirmer(addr, quiet: bool = False):
    """做一个确认回调：把"能不能执行这次操作"转回父进程问用户。

    addr 为 None（不是通过 agent 启动的）时，一律拒绝——
    没地方问用户，就不能做有副作用的事。
    quiet=True 时不打人类可读的提示（结构化事件模式里已经有了）。
    """

    def confirm_with_parent(name: str, args) -> bool:
        if not addr:
            if not quiet:
                print(
                    f"[子 agent] 无法联系到用户（没有确认通道），拒绝执行 {name}。",
                    file=sys.stderr,
                )
            return False
        approved = confirm.ask(addr, name, args)
        if not approved and not quiet:
            print(f"[子 agent] 用户拒绝执行 {name}。", file=sys.stderr)
        return approved

    return confirm_with_parent


# 结构化进度事件里要转发的类型。其余事件（模型增量、最终结果等）
# 对父进程没用：结论走 stdout，过程走下面这几种。
EVENT_TYPES = ("tool_call", "tool_result", "tool_denied", "error")


def run_agent_task(agent, task: str, client=None, addr=None,
                   show_steps: bool = False, json_events: bool = False,
                   max_depth: int = MAX_DEPTH) -> str:
    """按 agent 定义跑一个任务，返回给父 agent 的总结文本。

    client 可注入（测试用假 client 就不联网）。
    show_steps 把进度打成人类可读的文本；json_events 打成结构化的
    JSON 行（delegate 用这个，前端才能渲染成和主 agent 一样的卡片）。
    """
    depth = current_depth()
    if depth >= max_depth:
        return (
            f"子 agent 嵌套太深（已经 {depth} 层），不再继续。"
            f"请让父 agent 把任务拆小一点，或者直接自己做。"
        )

    if client is None:
        client = mini_agent._build_client()

    # 进度打到 stderr：stdout 只留最终结论，父 agent 的上下文才干净
    def on_event(event: dict) -> None:
        kind = event.get("type")
        if kind not in EVENT_TYPES:
            return

        if json_events:
            record = {"type": kind}
            if kind == "tool_call":
                record.update({
                    "id": event.get("id"),
                    "name": event.get("name"),
                    "input": event.get("input") or {},
                })
            elif kind == "tool_result":
                output = str(event.get("output") or "")
                record.update({
                    "id": event.get("id"),
                    "name": event.get("name"),
                    "output": output[:4000],
                })
            elif kind == "tool_denied":
                record.update({
                    "id": event.get("id"),
                    "name": event.get("name"),
                })
            else:  # error
                record.update({"message": str(event.get("message") or "")})
            line = delegate.EVENT_PREFIX + json.dumps(record, ensure_ascii=False)
            print(line, file=sys.stderr)
            return

        if not show_steps:
            return
        if kind == "tool_call":
            print(f"[{agent.name}] → {event.get('name')}", file=sys.stderr)
        elif kind == "tool_result":
            output = str(event.get("output") or "")
            print(f"[{agent.name}] ← {output[:120]}".replace("\n", " "),
                  file=sys.stderr)
        elif kind == "tool_denied":
            print(f"[{agent.name}] 用户拒绝执行 {event.get('name')}", file=sys.stderr)
        else:
            print(f"[{agent.name}] 错误：{event.get('message')}", file=sys.stderr)

    # 让下一层也能问到用户：地址往下传
    os.environ[DEPTH_ENV] = str(depth + 1)
    try:
        return mini_agent.run_agent(
            task,
            client=client,
            verbose=False,
            history=[],                      # 全新上下文
            on_event=on_event,
            on_confirm=make_confirmer(addr, quiet=json_events),
            agent=agent,                     # 人格 + 工具白名单 + 模型
        )
    finally:
        os.environ[DEPTH_ENV] = str(depth)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent_runner.py",
        description="把一个 agent 定义（.fool/agents/）跑起来",
    )
    parser.add_argument("agent", nargs="?", help="agent 名字（对应 .fool/agents/<名字>/）")
    parser.add_argument("task", nargs="?", help="交给它的任务描述")
    parser.add_argument("--list", action="store_true", help="列出所有 agent 定义")
    parser.add_argument(
        "--show-steps", action="store_true",
        help="把它的每一步也打到 stderr（默认只输出最终结论）",
    )
    parser.add_argument(
        "--json-events", action="store_true",
        help="进度以结构化 JSON 行打到 stderr（delegate 用，前端可渲染成卡片）",
    )
    options = parser.parse_args(argv)

    base = Path.cwd()

    if options.list:
        found = agents.find_agents(base)
        if not found:
            print("（.fool/agents/ 下还没有 agent 定义）")
            return 0
        for agent in found:
            print(f"{agent.name}\t{agent.description}")
            if agent.tools:
                print(f"    工具：{'、'.join(agent.allowed_tools())}")
        return 0

    if not options.agent or not options.task:
        parser.print_help()
        return 2

    try:
        spec = agents.find_agent(options.agent, base)
    except ValueError as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2

    addr = os.environ.get(confirm.ADDR_ENV)
    try:
        summary = run_agent_task(
            spec, options.task, addr=addr,
            show_steps=options.show_steps,
            json_events=options.json_events,
        )
    except Exception as error:  # noqa: BLE001 - 子 agent 挂了不该拖垮父 agent
        print(f"错误：子 agent 执行失败：{error}", file=sys.stderr)
        return 1

    # stdout 只输出结论——父 agent 收到的是干净的一段文本
    sys.stdout.write(summary or "（子 agent 没有产出内容）")
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    # Windows 控制台默认 GBK，输出中文会乱码；父进程按 UTF-8 读我们的 stdout，
    # 这里统一按 UTF-8 输出
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    sys.exit(main())
