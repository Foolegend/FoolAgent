#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""delegate.py — 派活通道：把一个自成一体的子任务交给另一个 agent 去干。

父 agent 不再手写 `python src/agent_runner.py sub-agent "任务"`：
它调 delegate 工具，agent 名和任务描述都是参数——不用拼命令行、
不用转义引号（任务描述里带引号、换行很常见），超时也归这条通道管
（bash 工具 60 秒的默认超时会连子 agent 带它正在干的活一起杀掉）。

子 agent 仍然跑在**独立进程**里（就是 `agent_runner.py`）：
  - 上下文是空的，看不到父 agent 的对话
  - 工具按它自己的白名单限制
  - 有副作用的操作照样要问用户——通过本地确认通道转回父进程
父 agent 拿到的只有子 agent 的结论那一段文本。

**delegate 不在 agents.KNOWN_TOOLS 里**：它是父 agent 独占的通道，
不是子 agent 的白名单选项。AGENT.md 里写 `tools: delegate` 会报错——
子 agent 的工具永远只有 read/write/edit/bash 那四个原语。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import agents
import confirm

# 派活的工具名
TOOL_NAME = "delegate"

# 启动器：跑 agent 定义的通用脚本，就在本文件旁边。
# 用绝对路径而不是 "python src/agent_runner.py"——后者依赖工作目录正好是仓库根，
# 而沙箱根目录未必是。
RUNNER = Path(__file__).resolve().parent / "agent_runner.py"

# 默认等多久。子 agent 要调模型、跑命令，比一条 bash 慢得多。
DEFAULT_TIMEOUT = 600

# 超时的上下限：太短活干不完，太长就卡死在那儿
MIN_TIMEOUT = 30
MAX_TIMEOUT = 3600


def specs(base) -> list:
    """当前能派出去的 agent 定义（空的就没有派活这回事）。"""
    return agents.find_agents(base)


def schema(specs_list) -> dict:
    """delegate 工具的 schema。

    描述里带上每个 agent 的职责：父模型就是靠这段文字决定派给谁，
    所以它必须说清楚每个 agent 是干什么的，而不是只给一串名字。
    """
    lines = [
        "把一个自成一体的子任务派给一个独立的 agent 去干。",
        "",
        "它在独立进程里跑：上下文是空的（看不到你的对话），"
        "工具按它自己的白名单限制，有副作用的操作照样会转问用户。"
        "你只会收到它的最终结论。",
        "",
        "可派出去的 agent（按职责挑最贴题的那个）：",
    ]
    for spec in specs_list:
        line = f"- {spec.name}：{spec.description}"
        if spec.tools:
            line += f"（可用工具：{'、'.join(spec.allowed_tools())}）"
        lines.append(line)

    lines += [
        "",
        "派之前先想清楚：这个任务能不能拆成一个自成一体的子任务？"
        "能拆、且某个 agent 的职责明显对得上，才派；"
        "简单问答、弱相关、拆不开的任务自己直接做。"
        "用户点名了某个 agent 时按用户说的派。",
        "",
        "task 里要写清楚所有前提——子 agent 看不到你们的对话。",
    ]

    return {
        "name": TOOL_NAME,
        "description": "\n".join(lines),
        "input_schema": {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "description": "派给哪个 agent（填上面列出的名字）",
                },
                "task": {
                    "type": "string",
                    "description": "交给它的任务描述（自成一体的子任务，含全部前提）",
                },
                "timeout": {
                    "type": "integer",
                    "description": "最多等它多少秒",
                    "default": DEFAULT_TIMEOUT,
                },
            },
            "required": ["agent", "task"],
        },
    }


def _kill_tree(process) -> None:
    """连同子孙进程一起杀掉。

    只杀父进程不够：子 agent 可能在里面又起了进程（孙 agent），
    管道仍被持有，超时形同虚设。
    """
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                timeout=10,
            )
        else:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        try:
            process.kill()
        except OSError:
            pass


def _clamp_timeout(value) -> int:
    """把模型给的超时收进合理范围。"""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return max(MIN_TIMEOUT, min(seconds, MAX_TIMEOUT))


def run(task: str, agent: str, base, timeout=DEFAULT_TIMEOUT) -> str:
    """派活：起独立进程跑一个 agent 定义，返回它的结论。

    base 是工作区根目录——子进程在里面找 .fool/agents/。
    """
    task = (task or "").strip()
    agent = (agent or "").strip()
    if not task:
        return "错误：任务描述是空的。"
    if not agent:
        return "错误：没说要派给谁（agent 参数填 agent 清单里的名字）。"

    known = agents.find_agents(base)
    if not known:
        return "错误：没有可派出去的 agent（.fool/agents/ 下是空的）。"
    names = [spec.name for spec in known]
    if agent not in names:
        return f"错误：没有名为「{agent}」的 agent。可用的有：{'、'.join(names)}"

    if not RUNNER.is_file():
        return f"错误：找不到启动器 {RUNNER}"

    # 参数用列表传，不走 shell：任务描述里有引号、换行也安全
    argv = [sys.executable, str(RUNNER), agent, task]

    # 确认通道的地址往下传：子 agent 要写文件、执行命令时，
    # 得通过同一条通道回到父进程去问用户。环境变量天然会往下传。
    env = dict(os.environ)
    addr = confirm.get_addr()
    if addr:
        env[confirm.ADDR_ENV] = addr

    kwargs = {
        "cwd": str(base),
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    process = subprocess.Popen(argv, **kwargs)
    try:
        stdout, stderr = process.communicate(timeout=_clamp_timeout(timeout))
    except subprocess.TimeoutExpired:
        _kill_tree(process)
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return (
            f"错误：派给「{agent}」的任务超时，已终止。"
            "可以把任务拆小一点再派，或者调大 timeout。"
        )

    out = stdout.decode("utf-8", "replace").strip()
    err = stderr.decode("utf-8", "replace").strip()

    if process.returncode != 0:
        # 子 agent 自己失败了：它把原因写在 stderr 上
        detail = err or out or f"退出码 {process.returncode}"
        return f"错误：子 agent「{agent}」没跑成功。{detail}"

    if err:
        # stderr 里是子 agent 的过程提示（用户拒绝了它的某个操作之类），
        # 父 agent 得知道，不然它会以为活干完了。
        out = f"{out}\n\n（子 agent 的过程提示）\n{err}"

    return out or "（子 agent 没有产出内容）"
