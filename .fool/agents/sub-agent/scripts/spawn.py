#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""spawn.py — 子 agent：在独立进程里跑一个全新上下文的 agent。

父 agent 用 bash 调它，把一个自成一体的子任务交出去：

    python .fool/agents/sub-agent/scripts/spawn.py "调研一下 src/ 的结构并总结"

子 agent 有**自己的**上下文（独立的 messages），父 agent 只收到它最后的
总结——中间那堆读文件、跑命令的过程留在子进程里，父的上下文保持干净。

权限：子 agent 的 write / edit / bash 同样要问用户。
它自己问不到终端也问不到浏览器，所以通过一条本地通道把请求转回父进程
（父进程那边才是用户真正在用的界面）。连不上就一律拒绝——往安全的方向倒。

用法：
    python spawn.py "子任务描述"
    python spawn.py --show-steps "子任务描述"   # 把子 agent 的步骤也打出来
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# 脚本在 .fool/agents/sub-agent/scripts/ 下，仓库根目录要往上数三层
# （sub-agent → agent → .fool → 仓库根）
_SKILL_ROOT = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SKILL_ROOT.parent.parent.parent
sys.path.insert(0, str(_REPO_ROOT / "src"))

import mini_agent  # noqa: E402
import confirm  # noqa: E402

# 最多套几层：父 → 子 → 孙 → 曾孙 就够了，再多下去纯属烧钱
MAX_DEPTH = 2

# 深度环境变量：每往下一层 +1
DEPTH_ENV = "DAYU_SUBAGENT_DEPTH"


def current_depth() -> int:
    """当前是第几层（父 agent 是 0）。"""
    try:
        return int(os.environ.get(DEPTH_ENV, "0"))
    except ValueError:
        return 0


def make_confirmer(addr):
    """做一个确认回调：把"能不能执行这次操作"转回父进程问用户。

    addr 为 None（不是通过 agent 启动的）时，一律拒绝——
    没地方问用户，就不能做有副作用的事。
    """

    def confirm_with_parent(name: str, args) -> bool:
        if not addr:
            print(
                f"[子 agent] 无法联系到用户（没有确认通道），"
                f"拒绝执行 {name}。",
                file=sys.stderr,
            )
            return False
        approved = confirm.ask(addr, name, args)
        if not approved:
            print(f"[子 agent] 用户拒绝执行 {name}。", file=sys.stderr)
        return approved

    return confirm_with_parent


def run_subtask(task: str, client=None, addr=None, show_steps: bool = False,
                max_depth: int = MAX_DEPTH) -> str:
    """跑一个子任务，返回给父 agent 的总结文本。

    client 可注入（测试用假 client 就不联网）。
    """
    depth = current_depth()
    if depth >= max_depth:
        return (
            f"子 agent 嵌套太深（已经 {depth} 层），不再继续。"
            f"请让父 agent 把任务拆小一点，或者直接自己做。"
        )

    if client is None:
        client = mini_agent._build_client()

    # 进度打到 stderr：stdout 只留最终总结，父 agent 的上下文才干净
    def on_event(event: dict) -> None:
        if not show_steps:
            return
        kind = event.get("type")
        if kind == "tool_call":
            print(f"[子 agent] → {event.get('name')}", file=sys.stderr)
        elif kind == "tool_result":
            output = str(event.get("output") or "")
            print(f"[子 agent] ← {output[:120]}".replace("\n", " "),
                  file=sys.stderr)
        elif kind == "error":
            print(f"[子 agent] 错误：{event.get('message')}", file=sys.stderr)

    # 让子 agent 自己的子 agent 也能问到用户：地址往下传
    os.environ[DEPTH_ENV] = str(depth + 1)

    try:
        return mini_agent.run_agent(
            task,
            client=client,
            verbose=False,
            history=[],                      # 全新上下文
            on_event=on_event,
            on_confirm=make_confirmer(addr),
        )
    finally:
        os.environ[DEPTH_ENV] = str(depth)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="spawn.py",
        description="子 agent：在独立进程里跑一个新上下文的 agent",
    )
    parser.add_argument("task", help="交给子 agent 的任务描述")
    parser.add_argument(
        "--show-steps", action="store_true",
        help="把子 agent 的每一步也打到 stderr（默认只输出最终总结）",
    )
    options = parser.parse_args(argv)

    task = options.task.strip()
    if not task:
        print("错误：任务描述不能为空", file=sys.stderr)
        return 2

    addr = os.environ.get(confirm.ADDR_ENV)
    try:
        summary = run_subtask(task, addr=addr, show_steps=options.show_steps)
    except Exception as error:  # noqa: BLE001 - 子 agent 挂了不该拖垮父 agent
        print(f"错误：子 agent 执行失败：{error}", file=sys.stderr)
        return 1

    # stdout 只输出总结——父 agent 收到的是干净的一段文本
    sys.stdout.write(summary or "（子 agent 没有产出内容）")
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
