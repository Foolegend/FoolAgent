#!/usr/bin/env python3
"""sessions.py — 会话持久化：把对话历史存到磁盘，重启后还能接着聊。

一个会话一个文件：

    .fool/sessions/<session_id>.json
    {"version": 1, "updated": "...", "title": "会话标题",
     "history": [...], "subagent_events": [{"tool_id": "...", "event": {...}}]}

title 为空表示"还没起名"：写历史时用第一条用户消息自动生成；
用户改过名字就按用户写的存。subagent_events 是子 agent 的过程事件
（按父工具调用 id 归类），只为刷新后回放，存之前会截短。
只做存取，不管业务。
session_id 来自浏览器，是**不可信输入**，所以这里只允许
`[A-Za-z0-9_-]`，杜绝 ../ 之类的路径穿越。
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

# 标题只用于展示：压掉换行/控制字符，限制长度
TITLE_LIMIT = 60
# 自动标题取第一条用户消息的前多少个字符
AUTO_TITLE_LIMIT = 30

# 子 agent 的过程事件只为回放用：留最近这些条，输出截短，别把文件撑爆
MAX_SUBAGENT_EVENTS = 800
EVENT_TEXT_LIMIT = 1500


def is_valid_id(session_id) -> bool:
    """会话 id 能不能安全地当文件名用。"""
    return bool(session_id) and bool(_ID_RE.match(str(session_id)))


def clean_title(text) -> str:
    """规整标题：空白压成一个空格、去掉控制字符、限制长度。

    返回空串表示"没有自定义标题"，展示时用自动标题。
    """
    chars = []
    for ch in str(text or ""):
        if ch.isspace():
            chars.append(" ")
        elif ch.isprintable():
            chars.append(ch)
    return " ".join("".join(chars).split())[:TITLE_LIMIT]


def _message_text(content) -> str:
    """从一条消息的 content 里取出纯文本（字符串或 text 块）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block.get("text") or ""
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        return " ".join(parts)
    return ""


def make_title(history, limit: int = AUTO_TITLE_LIMIT) -> str:
    """用第一条用户消息生成标题；一句都取不到就叫「新会话」。"""
    for message in history or []:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        text = " ".join(_message_text(message.get("content")).split())
        if text:
            return text[:limit] + ("…" if len(text) > limit else "")
    return "新会话"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def trim_event(event: dict) -> dict:
    """把一条子 agent 事件裁到适合存盘的大小（输出可能几百 KB）。"""
    if not isinstance(event, dict):
        return {}

    trimmed = dict(event)
    if isinstance(trimmed.get("output"), str):
        trimmed["output"] = trimmed["output"][:EVENT_TEXT_LIMIT]
    if isinstance(trimmed.get("text"), str):
        trimmed["text"] = trimmed["text"][:EVENT_TEXT_LIMIT]
    if isinstance(trimmed.get("message"), str):
        trimmed["message"] = trimmed["message"][:EVENT_TEXT_LIMIT]

    inputs = trimmed.get("input")
    if isinstance(inputs, dict):
        trimmed["input"] = {
            key: (value[:EVENT_TEXT_LIMIT] if isinstance(value, str) else value)
            for key, value in inputs.items()
        }
    return trimmed


def load_subagent_events(base, session_id) -> list:
    """取出某个会话里记录的子 agent 过程事件（回放用）。"""
    payload = _load_payload(base, session_id)
    if payload is None:
        return []
    events = payload.get("subagent_events")
    if not isinstance(events, list):
        return []
    return [
        item for item in events
        if isinstance(item, dict)
        and isinstance(item.get("tool_id"), str)
        and isinstance(item.get("event"), dict)
    ]


def _session_path(base, session_id) -> Path:
    return Path(base) / SESSION_DIR / f"{session_id}{SESSION_SUFFIX}"


def _load_payload(base, session_id):
    """读整个会话文件；不存在、损坏、超限都返回 None。"""
    if not is_valid_id(session_id):
        return None
    path = _session_path(base, session_id)
    try:
        if not path.is_file() or path.stat().st_size > MAX_SESSION_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_payload(base, session_id, payload) -> bool:
    """原子写入整个会话文件。成功返回 True。

    先写临时文件再 os.replace，避免写到一半断电留下半个 JSON。
    """
    if not is_valid_id(session_id) or not isinstance(payload, dict):
        return False
    try:
        data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    except (TypeError, ValueError):
        return False
    if len(data) > MAX_SESSION_BYTES:
        return False

    path = _session_path(base, session_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(
            prefix=f".{session_id}.", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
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


def load_history(base, session_id) -> list:
    """读出某个会话的历史；没有、坏了、或者 id 不合法都返回空列表。

    读失败不能影响对话，所以这里永远不抛异常——最坏情况就是丢掉旧上下文。
    """
    payload = _load_payload(base, session_id)
    if payload is None:
        return []
    history = payload.get("history")
    if not isinstance(history, list):
        return []
    # 只保留结构正确的消息，坏数据直接丢掉，别把整轮对话带崩
    return [
        message for message in history
        if isinstance(message, dict) and message.get("role") in ("user", "assistant")
    ]


def load_meta(base, session_id) -> dict:
    """会话元信息：id、存下来的标题（可能为空）、更新时间、消息条数。"""
    payload = _load_payload(base, session_id) or {}
    history = payload.get("history")
    if not isinstance(history, list):
        history = []
    return {
        "id": session_id,
        "title": clean_title(payload.get("title")),
        "updated": str(payload.get("updated") or ""),
        "message_count": len(history),
    }


def save_history(base, session_id, history, title=None,
                 subagent_events=None) -> bool:
    """把会话历史写到磁盘。成功返回 True。

    title=None / subagent_events=None 表示保留磁盘上已有的对应字段；
    给了就按给定值覆盖。
    """
    if not is_valid_id(session_id):
        return False
    if not isinstance(history, list):
        return False

    existing = None
    if title is None or subagent_events is None:
        existing = _load_payload(base, session_id) or {}
    if title is None:
        title = existing.get("title")

    if subagent_events is None:
        subagent_events = existing.get("subagent_events") or []
    if not isinstance(subagent_events, list):
        subagent_events = []
    subagent_events = [
        {"tool_id": str(item.get("tool_id")), "event": trim_event(item.get("event"))}
        for item in subagent_events
        if isinstance(item, dict) and isinstance(item.get("tool_id"), str)
        and isinstance(item.get("event"), dict)
    ][-MAX_SUBAGENT_EVENTS:]

    return _write_payload(base, session_id, {
        "version": FORMAT_VERSION,
        "updated": _now(),
        "title": clean_title(title),
        "history": history,
        "subagent_events": subagent_events,
    })


def set_title(base, session_id, title) -> str:
    """设置会话标题，返回最终存下来的标题。

    空标题表示恢复自动命名（下次写历史时用第一条用户消息生成）。
    会话还没有文件时会顺手建一个空会话文件。
    """
    if not is_valid_id(session_id):
        return ""

    payload = _load_payload(base, session_id)
    if payload is None:
        payload = {"version": FORMAT_VERSION, "history": []}
    history = payload.get("history")
    if not isinstance(history, list):
        history = []

    cleaned = clean_title(title)
    payload.update({
        "version": FORMAT_VERSION,
        "updated": _now(),
        "title": cleaned,
        "history": history,
    })
    _write_payload(base, session_id, payload)
    return cleaned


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


def list_session_meta(base) -> list:
    """所有会话的元信息，按修改时间从新到旧。

    标题没存过（老文件 / 还没起名）时用第一条用户消息兜底。
    """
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
            mtime = item.stat().st_mtime
        except OSError:
            continue
        meta = load_meta(base, session_id)
        if not meta["title"]:
            meta["title"] = make_title(load_history(base, session_id))
        found.append((mtime, meta))

    found.sort(key=lambda pair: pair[0], reverse=True)
    return [meta for _, meta in found]
