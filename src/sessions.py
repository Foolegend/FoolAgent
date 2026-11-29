#!/usr/bin/env python3
"""sessions.py — 会话持久化：把对话历史存到磁盘，重启后还能接着聊。

一个会话一个文件：

    .fool/sessions/<session_id>.json
    {"version": 1, "updated": "2026-11-28T22:00:00", "history": [...]}

只做存取，不管业务。session_id 来自浏览器，是**不可信输入**，
所以这里只允许 `[A-Za-z0-9_-]`，杜绝 ../ 之类的路径穿越。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

SESSION_DIR = Path(".fool") / "sessions"
SESSION_SUFFIX = ".json"
FORMAT_VERSION = 1

# 会话 id 直接当文件名用，必须收窄字符集
_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")

# 单个会话文件的大小上限：超过就不存，避免把磁盘写爆
MAX_SESSION_BYTES = 8 * 1024 * 1024


def is_valid_id(session_id) -> bool:
    """会话 id 能不能安全地当文件名用。"""
    return bool(session_id) and bool(_ID_RE.match(str(session_id)))


def _session_path(base, session_id) -> Path:
    return Path(base) / SESSION_DIR / f"{session_id}{SESSION_SUFFIX}"


def load_history(base, session_id) -> list:
    """读出某个会话的历史；没有、坏了、或者 id 不合法都返回空列表。

    读失败不能影响对话，所以这里永远不抛异常——最坏情况就是丢掉旧上下文。
    """
    if not is_valid_id(session_id):
        return []
    path = _session_path(base, session_id)
    try:
        if not path.is_file() or path.stat().st_size > MAX_SESSION_BYTES:
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []

    if not isinstance(data, dict):
        return []
    history = data.get("history")
    if not isinstance(history, list):
        return []
    # 只保留结构正确的消息，坏数据直接丢掉，别把整轮对话带崩
    return [
        message for message in history
        if isinstance(message, dict) and message.get("role") in ("user", "assistant")
    ]


def save_history(base, session_id, history) -> bool:
    """原子写入某个会话的历史。成功返回 True。

    先写临时文件再 os.replace，避免写到一半断电留下半个 JSON。
    """
    if not is_valid_id(session_id):
        return False
    if not isinstance(history, list):
        return False

    try:
        payload = json.dumps(
            {
                "version": FORMAT_VERSION,
                "updated": datetime.now().isoformat(timespec="seconds"),
                "history": history,
            },
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")
    except (TypeError, ValueError):
        return False
    if len(payload) > MAX_SESSION_BYTES:
        return False

    path = _session_path(base, session_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(
            prefix=f".{session_id}.", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(payload)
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


def delete_history(base, session_id) -> bool:
    """删掉某个会话的历史文件。文件本来就不在也返回 True。"""
    if not is_valid_id(session_id):
        return False
    try:
        _session_path(base, session_id).unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def list_sessions(base) -> list:
    """列出所有已保存的会话 id（按修改时间从新到旧）。"""
    directory = Path(base) / SESSION_DIR
    if not directory.is_dir():
        return []
    found = []
    for item in directory.iterdir():
        if not item.is_file() or item.suffix != SESSION_SUFFIX:
            continue
        session_id = item.stem
        if not is_valid_id(session_id):
            continue
        try:
            found.append((item.stat().st_mtime, session_id))
        except OSError:
            continue
    return [session_id for _, session_id in sorted(found, reverse=True)]
