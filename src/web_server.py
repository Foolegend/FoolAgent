#!/usr/bin/env python3
"""web_server.py — 给 拙愚智能 套一个浏览器对话框。

只用标准库，不引入任何 Web 框架：

    python src/web_server.py                    # http://127.0.0.1:8765
    python src/web_server.py --port 9000        # 换端口
    python src/web_server.py --no-browser       # 不自动打开浏览器

接口：
    GET  /               前端页面（web/index.html）
    GET  /api/info       模型、工作目录等配置信息
    GET  /api/sessions   会话列表（id / 标题 / 更新时间 / 消息条数）
    GET  /api/history?session_id=...  读某个会话的历史
    POST /api/chat       提问；用 SSE 逐步推送 agent 的每个处理步骤
    POST /api/confirm    回答"要不要执行这次操作"的询问
    POST /api/reset      清空某个会话的上下文
    POST /api/session/title   给会话改名（空标题 = 恢复自动命名）
    POST /api/session/delete  删除会话（支持批量）
    POST /api/voice/transcribe  上传 WAV，SSE 推送识别进度与结果
    POST /api/tts        用服务端系统语音引擎朗读文本（浏览器 TTS 不可用时兜底）
    POST /api/tts/stop   停止服务端朗读

安全提示：这个服务把拥有文件读写 / 命令执行能力的 agent 暴露成了 HTTP 接口，
默认只绑定 127.0.0.1。不要在没有额外鉴权和隔离的情况下改成 0.0.0.0。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

# 直接运行（python src/web_server.py）和从 run.py 导入（src 已加入 sys.path）都能工作
try:
    import mini_agent
    import sessions
    import confirm
    import voice
    import speech
except ImportError:  # pragma: no cover - 直接运行时走这里
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import mini_agent
    import sessions
    import confirm
    import voice
    import speech


ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = ROOT / "web"

MAX_BODY = 1_000_000        # 单次请求体上限，防止被塞爆内存
MAX_VOICE_BODY = 12_000_000 # 语音 WAV 上限：约 6 分钟 16 kHz 单声道
MAX_SESSIONS = 200          # 内存里最多保留多少个会话
CONFIRM_TIMEOUT = 180       # 等用户点确认的最长秒数
CONFIRM_PING = 15           # 等待期间每多少秒探一次连接还在不在
PROBE_TTL = 15.0            # 模型探测结果缓存多少秒，过期后 /api/info 会后台重探

# 操作权限模式
MODE_ASK = "ask"            # 每次写文件/执行命令都要用户点允许
MODE_AUTO = "auto"          # 自动放行，不问
MODES = (MODE_ASK, MODE_AUTO)
SSE_HEADERS = {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "close",
}

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/markdown.js": ("markdown.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/yugong.svg": ("yugong.svg", "image/svg+xml"),
    "/yugong-light.svg": ("yugong-light.svg", "image/svg+xml"),
    "/favicon.png": ("favicon.png", "image/png"),
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
}


# ─────────────────────────────────────────────
# 会话存储
# ─────────────────────────────────────────────

class Session:
    """一个浏览器会话：对话历史 + 串行锁 + 操作权限模式。

    同一会话的并发请求会排队执行，避免两轮对话同时改同一个 history
    导致 user/assistant 顺序错乱；不同会话之间互不影响。
    """

    def __init__(self) -> None:
        self.history: list = []
        self.lock = threading.Lock()
        # 会话标题：空串表示还没起名，落盘时用第一条用户消息自动生成
        self.title: str = ""
        # 子 agent 的过程事件（按父工具调用 id 归类），只用于刷新后回放
        self.subagent_events: list = []
        # 操作权限模式：
        #   ask  每次写文件/执行命令都要用户点允许
        #   auto 自动放行，不问
        self.mode: str = MODE_ASK


_sessions: "OrderedDict[str, Session]" = OrderedDict()
_sessions_lock = threading.Lock()


def get_session(session_id: str) -> Session:
    """取出会话；内存里没有就从磁盘读回来，都没有才建新的。

    这样重启服务后，浏览器 localStorage 里的 session_id 还能接上旧对话。
    """
    with _sessions_lock:
        session = _sessions.pop(session_id, None)
        if session is None:
            session = Session()
            session.history = sessions.load_history(mini_agent.WORKSPACE, session_id)
            session.title = sessions.load_meta(mini_agent.WORKSPACE, session_id)["title"]
            session.subagent_events = sessions.load_subagent_events(
                mini_agent.WORKSPACE, session_id
            )
        _sessions[session_id] = session
        while len(_sessions) > MAX_SESSIONS:
            _sessions.popitem(last=False)
        return session


def save_session(session_id: str, session: Session) -> None:
    """把会话历史写到磁盘。写失败不影响本轮对话，只是下次接不上。

    还没起名（新会话第一次提问）就用第一条用户消息生成标题，
    这样侧边栏里看到的不是一串随机 id。
    """
    if not session.title:
        session.title = sessions.make_title(session.history)
    sessions.save_history(
        mini_agent.WORKSPACE, session_id, session.history,
        title=session.title,
        subagent_events=session.subagent_events,
    )


def reset_session(session_id: str) -> None:
    with _sessions_lock:
        _sessions.pop(session_id, None)
    sessions.delete_history(mini_agent.WORKSPACE, session_id)


class ClientDisconnected(Exception):
    """浏览器中途断开（关页面 / 点停止 / 网络断）。"""


# ── 操作确认 ────────────────────────────────────────────────
# agent 要写文件 / 改文件 / 执行命令时，先在这里挂一个请求，
# 把询问推给浏览器，等用户点"允许"或"拒绝"再继续。

_pending_confirms: "OrderedDict[str, dict]" = OrderedDict()
_confirm_lock = threading.Lock()


def _register_confirm(request_id: str) -> dict:
    entry = {"event": threading.Event(), "approved": False}
    with _confirm_lock:
        _pending_confirms[request_id] = entry
    return entry


def resolve_confirm(request_id: str, approved: bool) -> bool:
    """回答一次询问。找不到对应请求（已超时 / 已取消）返回 False。"""
    with _confirm_lock:
        entry = _pending_confirms.get(request_id)
    if entry is None:
        return False
    entry["approved"] = bool(approved)
    entry["event"].set()
    return True


def _drop_confirm(request_id: str) -> None:
    with _confirm_lock:
        _pending_confirms.pop(request_id, None)


def make_confirm_callback(emit, timeout: int = CONFIRM_TIMEOUT, session=None):
    """做一个确认回调：把询问推给前端，等用户点允许 / 拒绝。

    返回 False 表示拒绝（或超时），agent 不会执行这次操作。

    session 的 mode 是 auto 时直接放行——不打扰用户，但操作照旧记在
    处理步骤里（前端能看到 agent 干了什么）。
    """

    def confirm(name, args) -> bool:
        if session is not None and getattr(session, "mode", MODE_ASK) == MODE_AUTO:
            return True
        request_id = uuid.uuid4().hex
        entry = _register_confirm(request_id)
        try:
            emit({
                "type": "confirm",
                "id": request_id,
                "name": name,
                "input": args,
            })
            deadline = time.monotonic() + timeout
            while True:
                # 分段等：期间探一下连接还在不在，浏览器关了要能立刻发现
                if entry["event"].wait(CONFIRM_PING):
                    break
                if time.monotonic() >= deadline:
                    emit({
                        "type": "confirm_result",
                        "id": request_id,
                        "approved": False,
                        "reason": "等待确认超时",
                    })
                    return False
                emit({"type": "confirm_ping", "id": request_id})

            approved = bool(entry["approved"])
            emit({
                "type": "confirm_result",
                "id": request_id,
                "approved": approved,
            })
            return approved
        finally:
            _drop_confirm(request_id)

    return confirm


# ─────────────────────────────────────────────
# HTTP 处理
# ─────────────────────────────────────────────

class AgentRequestHandler(BaseHTTPRequestHandler):
    server_version = "DayuAgent/1.0"
    protocol_version = "HTTP/1.1"

    # ── 基础工具 ──────────────────────────────

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(f"[{self.log_date_time_string()}] {fmt % args}\n")

    def _drain_body(self, limit: int = MAX_BODY) -> None:
        """把请求体读掉，避免 HTTP/1.1 keep-alive 连接上残留字节污染下一个请求。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            return
        if length <= 0:
            return
        if length > limit:
            self.close_connection = True
            return
        try:
            self.rfile.read(length)
        except OSError:
            self.close_connection = True

    def _json_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            self.close_connection = True
            raise ValueError("Content-Length 不合法") from exc
        if length <= 0:
            return {}
        if length > MAX_BODY:
            self.close_connection = True
            raise ValueError(f"请求体过大（>{MAX_BODY} 字节）")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("请求体不是合法 JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return payload

    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def send_static(self, filename: str, content_type: str) -> None:
        path = WEB_ROOT / filename
        try:
            body = path.read_bytes()
        except OSError:
            self.send_json(404, {"error": f"前端文件缺失：{path}"})
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    # ── 路由 ──────────────────────────────────

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        path = urlsplit(self.path).path
        if path in STATIC_FILES:
            filename, content_type = STATIC_FILES[path]
            self.send_static(filename, content_type)
        elif path == "/api/info":
            has_client = getattr(self.server, "agent_client", None) is not None
            config_error = "" if has_client else (mini_agent.model_config_error() or "")
            probe_error = ""
            if not config_error and getattr(self.server, "probe_enabled", False):
                probe_error = self.server.refresh_probe()
            self.send_json(200, {
                "model": mini_agent.MODEL,
                "base_url": mini_agent.BASE_URL or "",
                "workspace": str(mini_agent.WORKSPACE),
                "client": "anthropic SDK" if mini_agent.Anthropic is not None
                else "标准库兼容客户端",
                "has_credentials": bool(mini_agent.AUTH_TOKEN),
                "config_error": config_error,
                "probe_error": probe_error,
                "max_loop": mini_agent.MAX_LOOP,
            })
        elif path == "/api/sessions":
            # 侧边栏的会话列表：id + 标题 + 更新时间 + 消息条数
            self.send_json(200, {
                "sessions": sessions.list_session_meta(mini_agent.WORKSPACE),
            })
        elif path == "/api/history":
            query = parse_qs(urlsplit(self.path).query)
            session_id = (query.get("session_id") or [""])[0].strip()
            if not sessions.is_valid_id(session_id):
                self.send_json(400, {"error": "session_id 不合法"})
                return
            history = sessions.load_history(mini_agent.WORKSPACE, session_id)
            meta = sessions.load_meta(mini_agent.WORKSPACE, session_id)
            self.send_json(200, {
                "session_id": session_id,
                "title": meta["title"] or sessions.make_title(history),
                "messages": history,
                "subagent_events": sessions.load_subagent_events(
                    mini_agent.WORKSPACE, session_id
                ),
            })
        else:
            self.send_json(404, {"error": "未找到"})

    def do_OPTIONS(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """浏览器预检请求：同源才放行，避免默认的 501 Unsupported method。"""
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
            self.send_json(403, {"error": "跨源请求被拒绝"})
            return
        self.send_response(204)
        self.send_header("Allow", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        # 只接受同源、JSON 的请求：防止随便一个网页通过表单/简单请求
        # 偷偷驱动本机的 agent（localhost 服务常见的 CSRF 风险）。
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
            self._drain_body()
            self.send_json(403, {"error": "跨源请求被拒绝"})
            return
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        path = urlsplit(self.path).path
        if path == "/api/voice/transcribe":
            if content_type not in ("audio/wav", "audio/x-wav", "audio/wave"):
                self._drain_body()
                self.send_json(415, {"error": "Content-Type 必须是 audio/wav"})
                return
            self.handle_voice_transcribe()
            return
        if content_type != "application/json":
            self._drain_body()
            self.send_json(415, {"error": "Content-Type 必须是 application/json"})
            return

        if path == "/api/chat":
            self.handle_chat()
        elif path == "/api/confirm":
            self.handle_confirm()
        elif path == "/api/reset":
            self.handle_reset()
        elif path == "/api/session/title":
            self.handle_session_title()
        elif path == "/api/session/delete":
            self.handle_session_delete()
        elif path == "/api/tts":
            self.handle_tts()
        elif path == "/api/tts/stop":
            self._drain_body()
            speech.stop_speaking()
            self.send_json(200, {"ok": True})
        else:
            self._drain_body()
            self.send_json(404, {"error": "未找到"})

    # ── 接口实现 ──────────────────────────────

    def handle_confirm(self) -> None:
        """回答一次"要不要执行"的询问。"""
        try:
            payload = self._json_body()
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return
        request_id = str(payload.get("request_id") or "").strip()[:128]
        approved = bool(payload.get("approved"))
        found = resolve_confirm(request_id, approved)
        self.send_json(200, {"ok": found})

    def handle_reset(self) -> None:
        try:
            payload = self._json_body()
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return
        session_id = str(payload.get("session_id") or "").strip()
        if sessions.is_valid_id(session_id):
            reset_session(session_id)
        self.send_json(200, {"ok": True})

    def handle_session_title(self) -> None:
        """给会话改名；标题为空表示恢复自动命名。"""
        try:
            payload = self._json_body()
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return

        session_id = str(payload.get("session_id") or "").strip()
        if not sessions.is_valid_id(session_id):
            self.send_json(400, {"error": "session_id 不合法"})
            return

        title = sessions.clean_title(payload.get("title"))
        if not title:
            history = sessions.load_history(mini_agent.WORKSPACE, session_id)
            title = sessions.make_title(history)
        title = sessions.set_title(mini_agent.WORKSPACE, session_id, title)

        # 内存里的会话跟着改，别等下次加载又变回旧名字
        with _sessions_lock:
            session = _sessions.get(session_id)
            if session is not None:
                session.title = title
        self.send_json(200, {"ok": True, "title": title})

    def handle_tts(self) -> None:
        """用服务端系统 TTS 朗读文本，给浏览器语音合成不可用时兜底。"""
        try:
            payload = self._json_body()
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return
        text = str(payload.get("text") or "").strip()
        if not text:
            self.send_json(400, {"error": "text 不能为空"})
            return

        config = speech.load_speech_config()
        engine = speech.resolve_engine(config)
        if engine is None:
            self.send_json(200, {
                "ok": False,
                "error": "没有可用的系统语音引擎",
            })
            return
        def on_status(detail: str) -> None:
            print(f"[tts] {detail}", file=sys.stderr, flush=True)

        if not speech.speak_text(text, config=config, on_status=on_status):
            self.send_json(200, {
                "ok": False,
                "error": "语音播报被关闭或文本为空",
            })
            return
        self.send_json(200, {"ok": True, "engine": engine})

    def handle_voice_transcribe(self) -> None:
        """接收浏览器录好的 WAV，用当前语音方案识别后通过 SSE 返回。

        事件：voice_state（loading / transcribing + detail）、voice_text、
        voice_error、voice_done。下载离线模型时也会推 voice_state 进度。
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            self.send_json(400, {"error": "Content-Length 不合法"})
            return
        if length <= 44:
            if length > 0:
                self.rfile.read(length)
            self.send_json(400, {"error": "没有收到音频数据"})
            return
        if length > MAX_VOICE_BODY:
            self.close_connection = True
            self.send_json(413, {"error": "音频过大"})
            return
        body = self.rfile.read(length)
        if body[:4] != b"RIFF" or body[8:12] != b"WAVE":
            self.send_json(400, {"error": "音频必须是 WAV 格式"})
            return

        self.send_response(200)
        for name, value in SSE_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()

        def emit(payload: dict) -> None:
            data = json.dumps(payload, ensure_ascii=False, default=str)
            try:
                self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True

        tmp_path = ""
        try:
            fd, tmp_path = tempfile.mkstemp(prefix="fool-voice-", suffix=".wav")
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
            config = voice.load_voice_config()
            if config.get("error"):
                sys.stderr.write(f"[voice] {config['error']}\n")

            def on_status(detail: str) -> None:
                state = "loading" if "下载" in detail else "transcribing"
                emit({"type": "voice_state", "state": state, "detail": detail})

            def on_progress(info: dict) -> None:
                message = info.get("message") if isinstance(info, dict) else ""
                if message:
                    emit({
                        "type": "voice_state",
                        "state": "loading",
                        "detail": str(message),
                    })

            text = voice.transcribe_file(
                tmp_path,
                config,
                {"on_status": on_status, "on_progress": on_progress},
            )
            if text and text.strip():
                emit({"type": "voice_text", "text": text.strip()})
            else:
                emit({"type": "voice_error", "message": "没有识别到语音内容。"})
        except Exception as exc:  # noqa: BLE001 - 任何识别失败都要回给前端
            emit({"type": "voice_error", "message": str(exc)})
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            emit({"type": "voice_done"})
            self.close_connection = True

    def handle_session_delete(self) -> None:
        """删除一个或多个会话：内存和磁盘一起清掉。"""
        try:
            payload = self._json_body()
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return

        raw_ids = payload.get("session_ids")
        if not isinstance(raw_ids, list):
            self.send_json(400, {"error": "session_ids 必须是数组"})
            return

        deleted = []
        for raw in raw_ids[:200]:
            session_id = str(raw or "").strip()
            if not sessions.is_valid_id(session_id):
                continue
            reset_session(session_id)
            deleted.append(session_id)
        self.send_json(200, {"ok": True, "deleted": deleted})

    def handle_chat(self) -> None:
        try:
            payload = self._json_body()
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return

        message = str(payload.get("message") or "").strip()
        if not message:
            self.send_json(400, {"error": "消息不能为空"})
            return

        # 会话 id 要当文件名用，只收窄字符集；前端给了怪值就换一个新的
        session_id = str(payload.get("session_id") or "").strip()
        if not sessions.is_valid_id(session_id):
            session_id = uuid.uuid4().hex
        session = get_session(session_id)

        # 操作权限模式：ask（每次都问）/ auto（自动放行）
        mode = str(payload.get("mode") or "").strip()
        if mode in MODES:
            session.mode = mode

        # 先发响应头，之后逐步往这条连接里写 SSE 事件
        self.send_response(200)
        for name, value in SSE_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()

        # 写 SSE 的不止请求线程：子 agent 的进度由读管道的线程回调过来，
        # 确认卡片由 ConfirmServer 的线程回调过来。两条 SSE 帧不能交错，加锁。
        emit_lock = threading.Lock()

        def record(event: dict) -> None:
            """把子 agent 的过程事件记下来，刷新页面后还能回放。

            主 agent 的工具调用本来就在 history 里；子 agent 的每一步
            只走 SSE，不记的话重启/刷新后就丢了。
            """
            if event.get("type") != "subagent_event":
                return
            tool_id = str(event.get("id") or "")
            payload_event = event.get("event")
            if not tool_id or not isinstance(payload_event, dict):
                return
            session.subagent_events.append({
                "tool_id": tool_id,
                "event": sessions.trim_event(payload_event),
            })
            overflow = len(session.subagent_events) - sessions.MAX_SUBAGENT_EVENTS
            if overflow > 0:
                del session.subagent_events[:overflow]

        def emit(event: dict) -> None:
            """把 run_agent 的进度事件写成一条 SSE。

            浏览器断开时 write/flush 会抛 BrokenPipe，转成 ClientDisconnected
            一路抛回 run_agent，让本轮尽快停止。
            """
            record(event)
            data = json.dumps(event, ensure_ascii=False, default=str)
            with emit_lock:
                try:
                    self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                    raise ClientDisconnected() from exc

        # 需要确认时：把询问推给前端，等用户点允许 / 拒绝
        confirm_callback = None
        if getattr(self.server, "require_confirm", True):
            confirm_callback = make_confirm_callback(emit, session=session)

        # 子 agent 在别的进程里，它要写文件/执行命令时通过这个服务问用户。
        # 只监听本机，端口随机，请求结束就关。
        server = None
        if confirm_callback is not None:
            server = confirm.ConfirmServer(confirm_callback)
            confirm.set_addr(server.addr)

        # 同一会话串行执行；快照用于浏览器断开时回滚半截对话
        with session.lock:
            snapshot = len(session.history)
            try:
                emit({
                    "type": "session",
                    "session_id": session_id,
                    "title": session.title,
                })
                reply = mini_agent.run_agent(
                    message,
                    client=getattr(self.server, "agent_client", None),
                    verbose=False,
                    history=session.history,
                    on_event=emit,
                    on_confirm=confirm_callback,
                )
            except ClientDisconnected:
                # 跑到一半断开：本轮历史不完整，回滚，别污染下一轮
                del session.history[snapshot:]
            except Exception as exc:  # noqa: BLE001 - 兜底：任何异常都要告诉前端
                del session.history[snapshot:]
                try:
                    emit({"type": "error", "message": f"服务端异常：{exc}"})
                    emit({"type": "done", "text": ""})
                except ClientDisconnected:
                    pass
            else:
                # 本轮已经跑完；先落盘再回 done，前端此刻断开也不该丢历史
                save_session(session_id, session)
                try:
                    emit({"type": "done", "text": reply})
                except ClientDisconnected:
                    pass
            finally:
                self.close_connection = True
                if server is not None:
                    server.close()
                    confirm.set_addr(None)


class AgentHTTPServer(ThreadingHTTPServer):
    """带 agent 客户端的 HTTP 服务；daemon 线程让 Ctrl-C 能立刻退出。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address,
        client=None,
        require_confirm: bool = True,
        probe_enabled: bool = False,
    ):
        self.agent_client = client
        self.require_confirm = require_confirm
        self.probe_enabled = probe_enabled
        self._probe_lock = threading.Lock()
        self._probe_error = ""
        self._probe_checked = False
        self._probe_at = 0.0
        self._probe_running = False
        super().__init__(address, AgentRequestHandler)

    def run_probe(self) -> str:
        """同步探测一次模型并缓存结果；返回错误提示（空串 = 可用）。"""
        with self._probe_lock:
            self._probe_running = True
        try:
            error = mini_agent.probe_model() or ""
        except Exception as exc:  # noqa: BLE001 - 探测本身失败也要提示
            error = str(exc)
        with self._probe_lock:
            self._probe_error = error
            self._probe_checked = True
            self._probe_at = time.monotonic()
            self._probe_running = False
        return error

    def refresh_probe(self) -> str:
        """返回缓存的探测结果；没探过或过期了就在后台补探一次。"""
        with self._probe_lock:
            error = self._probe_error
            checked = self._probe_checked
            at = self._probe_at
            running = self._probe_running
        if (not checked or time.monotonic() - at >= PROBE_TTL) and not running:
            threading.Thread(target=self.run_probe, daemon=True).start()
        return error


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    client=None,
    require_confirm: bool = True,
    probe_enabled: bool = False,
) -> AgentHTTPServer:
    return AgentHTTPServer(
        (host, port),
        client=client,
        require_confirm=require_confirm,
        probe_enabled=probe_enabled,
    )


# ─────────────────────────────────────────────
# 入口
# ─────────────────────────────────────────────

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="web_server.py",
        description="拙愚智能 浏览器对话框（标准库 HTTP + SSE，无第三方依赖）。",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument(
        "--no-confirm",
        action="store_true",
        help="不询问就执行写文件 / 命令（默认每次都问）",
    )
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    # 提前构造客户端，启动时就把配置问题暴露出来；失败也不阻止页面启动，
    # 每次提问会由 run_agent 把错误作为事件返回给前端。
    client = None
    try:
        client = mini_agent._build_client()
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] 模型不可用：{exc}")
        print(f"       {mini_agent.CONFIG_HINT}")
        print("       页面仍会启动，但提问会直接提示去配置模型。")

    try:
        server = create_server(
            args.host, args.port, client=client,
            require_confirm=not args.no_confirm,
            probe_enabled=True,
        )
    except OSError as exc:
        print(f"[ERROR] 无法监听 {args.host}:{args.port}：{exc}")
        return 1

    # 启动时先做一次短超时探测，页面打开时就能直接看到不可用提示
    if client is not None:
        probe_error = server.run_probe()
        if probe_error:
            print(f"[WARN] 模型不可用：{probe_error}")
    actual_port = server.server_address[1]
    display_host = "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    url = f"http://{display_host}:{actual_port}/"

    print()
    print("┌─ 拙愚智能 Web ─────────────────────────────────────")
    print(f"│ 地址   {url}")
    print(f"│ 模型   {mini_agent.MODEL}" + (f" @ {mini_agent.BASE_URL}" if mini_agent.BASE_URL else ""))
    print(f"│ 工作目录 {mini_agent.WORKSPACE}")
    print(f"│ 确认   {'每次写文件/执行命令都要你点允许' if not args.no_confirm else '已关闭（--no-confirm）'}")
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("│ [WARN] 当前监听地址不是本机回环，局域网内任何人都能操作这个 agent！")
    print("│ Ctrl-C 停止")
    print("└─────────────────────────────────────────────────────")

    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001 - 无图形环境时忽略
            pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
