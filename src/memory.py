#!/usr/bin/env python3
"""memory.py — 跨会话的长期记忆。

记忆存在工作区的 `.fool/memory.json`：

    {
      "version": 1,
      "entries": [
        {"id": "m1", "text": "用户偏好用中文回复", "created": "2026-11-29T22:00:00"}
      ]
    }

Agent 通过 bash 调这个脚本写记忆，**不新增工具**（工具永远只有 4 个）：

    python src/memory.py add "用户偏好用中文回复"
    python src/memory.py list
    python src/memory.py forget m2

记忆内容会在每次调模型时拼进 system prompt，所以换个会话、隔几天再聊，
这些偏好还在。

记什么：用户偏好、项目约定这类长期有效的东西。
不记：一次性的临时信息、密钥、密码。
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# 记忆文件（相对工作区根目录）
MEMORY_FILE = Path(".fool") / "memory.json"

FORMAT_VERSION = 1
MAX_ENTRIES = 200        # 超过就丢最旧的，别让 prompt 无限膨胀
MAX_ENTRY_CHARS = 500    # 一条记忆最多多少字
MAX_FILE_BYTES = 512 * 1024

_ID_RE = re.compile(r"\Am\d+\Z")


@dataclass
class Entry:
    """一条记忆。"""

    id: str
    text: str
    created: str = ""


# ── 读写 ────────────────────────────────────────────────────

def _memory_path(base) -> Path:
    return Path(base) / MEMORY_FILE


def load(base) -> list:
    """读出全部记忆。文件不存在、坏了、格式不对，都当成没有记忆。

    读失败不能影响对话，所以这里永远不抛异常。
    """
    path = _memory_path(base)
    try:
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []

    if not isinstance(data, dict):
        return []
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list):
        return []

    entries = []
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        entries.append(Entry(
            id=str(item.get("id") or ""),
            text=text[:MAX_ENTRY_CHARS],
            created=str(item.get("created") or ""),
        ))
    return entries


def save(base, entries) -> bool:
    """把记忆写回文件。原子写入：先写临时文件再 os.replace。

    写失败返回 False，不抛异常——记不住就记不住，不能因此打断对话。
    """
    payload = {
        "version": FORMAT_VERSION,
        "updated": datetime.now().isoformat(timespec="seconds"),
        "entries": [
            {"id": e.id, "text": e.text, "created": e.created} for e in entries
        ],
    }
    try:
        blob = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    except (TypeError, ValueError):
        return False
    if len(blob) > MAX_FILE_BYTES:
        return False

    path = _memory_path(base)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(
            prefix=".memory.", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(blob)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
    except OSError:
        return False
    return True


def _next_id(entries) -> str:
    """下一个记忆编号：m1、m2……取现有最大值加一。"""
    highest = 0
    for entry in entries:
        match = re.fullmatch(r"m(\d+)", entry.id or "")
        if match:
            highest = max(highest, int(match.group(1)))
    return f"m{highest + 1}"


def add(base, text) -> Entry:
    """记一条。返回新条目。

    每次都重新读一遍文件再写，避免把别的会话刚记的东西覆盖掉。
    """
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("记忆内容不能为空")
    if len(cleaned) > MAX_ENTRY_CHARS:
        cleaned = cleaned[:MAX_ENTRY_CHARS]

    entries = load(base)
    entry = Entry(
        id=_next_id(entries),
        text=cleaned,
        created=datetime.now().isoformat(timespec="seconds"),
    )
    entries.append(entry)
    # 超量了丢最旧的
    if len(entries) > MAX_ENTRIES:
        entries = entries[-MAX_ENTRIES:]
    save(base, entries)
    return entry


def forget(base, entry_id) -> bool:
    """删掉一条记忆。找到并删掉返回 True，本来就没有返回 False。"""
    entries = load(base)
    remaining = [e for e in entries if e.id != entry_id]
    if len(remaining) == len(entries):
        return False
    return save(base, remaining)


def clear(base) -> bool:
    """清空全部记忆。"""
    try:
        _memory_path(base).unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


# ── 拼进 system prompt ──────────────────────────────────────

def prompt_block(base, cli: str = "src/memory.py") -> str:
    """给模型看的记忆段落。

    没有记忆时也留一行提示——不然模型不知道自己能记东西。
    cli 传 None 表示脚本不在工作区里（跑在临时目录时），那就只给内容不给命令。
    """
    entries = load(base)
    lines = ["长期记忆（跨会话保留，记的是用户偏好和项目约定这类长期有效的东西）："]
    if entries:
        for entry in entries:
            lines.append(f"- [{entry.id}] {entry.text}")
    else:
        lines.append("（目前还是空的）")
    if cli:
        lines.append(
            f"要记一条：python {cli} add \"内容\"；"
            f"看全部：python {cli} list；删一条：python {cli} forget <编号>。"
            "只有长期有效的信息才值得记，别记临时信息和密码。"
        )
    return "\n".join(lines)


# ── 命令行 ──────────────────────────────────────────────────

def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="memory.py",
        description="跨会话长期记忆：add / list / forget / clear",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("list", help="列出全部记忆")

    add_parser = sub.add_parser("add", help="记一条")
    add_parser.add_argument("text", help="记忆内容")

    forget_parser = sub.add_parser("forget", help="删一条")
    forget_parser.add_argument("id", help="记忆编号，如 m1")

    clear_parser = sub.add_parser("clear", help="清空全部记忆")
    clear_parser.add_argument(
        "--yes", action="store_true", help="确认清空（不加就只提示）"
    )

    options = parser.parse_args(argv)
    base = Path.cwd()

    if options.command == "add":
        try:
            entry = add(base, options.text)
        except ValueError as error:
            print(f"错误：{error}")
            return 2
        print(f"记住了 [{entry.id}] {entry.text}")
        return 0

    if options.command == "list":
        entries = load(base)
        if not entries:
            print("（还没有记忆）")
            return 0
        print(f"长期记忆（{len(entries)} 条）：")
        for entry in entries:
            print(f"  {entry.id:<5} {entry.text}    {entry.created}")
        return 0

    if options.command == "forget":
        if forget(base, options.id):
            print(f"已删除 {options.id}")
            return 0
        print(f"没有这条记忆：{options.id}")
        return 1

    if options.command == "clear":
        if not options.yes:
            count = len(load(base))
            print(f"将要清空 {count} 条记忆。确认的话加 --yes。")
            return 1
        clear(base)
        print("已清空全部记忆")
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
