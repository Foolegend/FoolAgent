"""Web 对话框测试：agent 进度事件 + HTTP/SSE 接口（不联网）。"""

from __future__ import annotations

import http.client
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import mini_agent  # noqa: E402
import web_server  # noqa: E402


class FakeResponse:
    def __init__(self, content: List[Dict[str, Any]], stop_reason: str):
        self.content = content
        self.stop_reason = stop_reason


class FakeMessages:
    def __init__(self, responses: List[FakeResponse]):
        self._responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    def create(self, **kwargs: Any) -> FakeResponse:
        self.calls.append(kwargs)
        if not self._responses:
            raise AssertionError("假 client 的响应已用完")
        return self._responses.pop(0)


class FakeClient:
    def __init__(self, responses: List[FakeResponse]):
        self.messages = FakeMessages(responses)


def tool_use_block(name: str, arguments: Dict[str, Any], block_id: str = "call_1") -> Dict[str, Any]:
    return {"type": "tool_use", "id": block_id, "name": name, "input": arguments}


def text_block(text: str) -> Dict[str, Any]:
    return {"type": "text", "text": text}


def event_types(events: List[Dict[str, Any]]) -> List[str]:
    return [event["type"] for event in events]


class AgentEventTest(unittest.TestCase):
    """run_agent(on_event=...) 的事件契约。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self._original_workspace = mini_agent.WORKSPACE
        mini_agent.WORKSPACE = self.root
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._restore_workspace)

    def _restore_workspace(self) -> None:
        mini_agent.WORKSPACE = self._original_workspace

    def test_emits_tool_call_and_final_events(self) -> None:
        (self.root / "a.txt").write_text("hello\n", encoding="utf-8")
        client = FakeClient(
            [
                FakeResponse([tool_use_block("read", {"path": "a.txt"})], "tool_use"),
                FakeResponse([text_block("读完了")], "end_turn"),
            ]
        )
        events: List[Dict[str, Any]] = []
        result = mini_agent.run_agent(
            "读文件", client=client, verbose=False, on_event=events.append
        )

        self.assertEqual(result, "读完了")
        self.assertEqual(
            event_types(events),
            ["step", "tool_call", "tool_result", "step", "final"],
        )

        call = events[1]
        self.assertEqual(call["name"], "read")
        self.assertEqual(call["input"], {"path": "a.txt"})
        self.assertEqual(events[2]["id"], call["id"])
        self.assertIn("hello", events[2]["output"])
        self.assertEqual(events[-1]["text"], "读完了")

    def test_emits_error_event_when_model_fails(self) -> None:
        class Boom:
            class messages:  # noqa: N801 - 模拟 SDK 结构
                @staticmethod
                def create(**_: Any) -> Any:
                    raise RuntimeError("401 Unauthorized")

        events: List[Dict[str, Any]] = []
        mini_agent.run_agent("x", client=Boom(), verbose=False, on_event=events.append)
        self.assertEqual(event_types(events), ["step", "error"])
        self.assertIn("401", events[-1]["message"])

    def test_callback_exception_propagates(self) -> None:
        """Web 端靠回调抛异常感知浏览器断开，不能被吞掉。"""

        class Disconnected(Exception):
            pass

        client = FakeClient([FakeResponse([text_block("ok")], "end_turn")])

        def boom(_event):
            raise Disconnected()

        with self.assertRaises(Disconnected):
            mini_agent.run_agent("x", client=client, verbose=False, on_event=boom)


class WebServerTest(unittest.TestCase):
    """真实起一个本地 HTTP 服务，跑通页面、SSE 和多轮上下文。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self._original_workspace = mini_agent.WORKSPACE
        mini_agent.WORKSPACE = self.root
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._restore_workspace)

        (self.root / "a.txt").write_text("hello-web\n", encoding="utf-8")
        self.client = FakeClient(
            [
                FakeResponse([tool_use_block("read", {"path": "a.txt"})], "tool_use"),
                FakeResponse([text_block("第一轮完成")], "end_turn"),
                FakeResponse([text_block("第二轮完成")], "end_turn"),
                FakeResponse([text_block("重置后完成")], "end_turn"),
            ]
        )
        self.server = web_server.create_server("127.0.0.1", 0, client=self.client)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._wait_ready()
        self.addCleanup(self._stop_server)

    def _restore_workspace(self) -> None:
        mini_agent.WORKSPACE = self._original_workspace

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _wait_ready(self, timeout: float = 5.0) -> None:
        """等服务真的能连上。

        线程起来不等于端口已经在监听，全量跑测试时偶尔会撞上，
        表现为请求报连接错误而不是断言失败。
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(self.base + "/api/info", timeout=1):
                    return
            except (urllib.error.URLError, OSError):
                time.sleep(0.02)
        raise AssertionError("测试服务器没能在 5 秒内就绪")

    # ── HTTP 辅助 ─────────────────────────────────────────

    def get(self, path: str):
        with urllib.request.urlopen(self.base + path, timeout=10) as response:
            return response.status, response.headers.get_content_type(), response.read()

    def post_json(self, path: str, payload: Dict[str, Any]):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            try:
                return error.code, json.loads(error.read().decode("utf-8"))
            finally:
                error.close()

    def stream_chat(self, message: str, session_id: str = "") -> List[Dict[str, Any]]:
        request = urllib.request.Request(
            self.base + "/api/chat",
            data=json.dumps({"message": message, "session_id": session_id}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        events: List[Dict[str, Any]] = []
        with urllib.request.urlopen(request, timeout=15) as response:
            self.assertTrue(
                response.headers.get_content_type().startswith("text/event-stream")
            )
            for raw_line in response:
                line = raw_line.decode("utf-8").strip()
                if line.startswith("data:"):
                    events.append(json.loads(line[5:].strip()))
        return events

    # ── 用例 ─────────────────────────────────────────────

    def test_static_page_and_info(self) -> None:
        status, content_type, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        self.assertIn("拙愚智能".encode("utf-8"), body)
        self.assertIn(b"/yugong.svg", body)
        self.assertIn(b'id="voice"', body)
        self.assertIn(b'id="speak"', body)
        self.assertIn(b'id="hint-text"', body)

        status, content_type, body = self.get("/yugong.svg")
        self.assertEqual(status, 200)
        self.assertIn("image/svg+xml", content_type)
        self.assertIn(b"<svg", body)

        status, content_type, body = self.get("/yugong-light.svg")
        self.assertEqual(status, 200)
        self.assertIn("image/svg+xml", content_type)
        self.assertIn(b"<svg", body)

        status, content_type, body = self.get("/favicon.png")
        self.assertEqual(status, 200)
        self.assertIn("image/png", content_type)
        self.assertTrue(body.startswith(b"\x89PNG"))

        status, content_type, body = self.get("/favicon.ico")
        self.assertEqual(status, 200)
        self.assertIn("image/x-icon", content_type)

        status, content_type, body = self.get("/markdown.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", content_type)
        self.assertIn(b"renderMarkdown", body)

        status, content_type, body = self.get("/api/info")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        info = json.loads(body)
        self.assertIn("model", info)
        self.assertIn("workspace", info)

    def test_unconfigured_model_reports_config_error(self) -> None:
        """模型没配置时：/api/info 带 config_error，对话返回去配置的提示。"""
        original_client = self.server.agent_client
        self.server.agent_client = None
        self.addCleanup(setattr, self.server, "agent_client", original_client)
        problem = "未配置模型凭据：请在 .env 中设置 FOOL_ANTHROPIC_AUTH_TOKEN"

        with mock.patch.object(mini_agent, "model_config_error", return_value=problem):
            status, _, body = self.get("/api/info")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["config_error"], problem)

            with mock.patch.object(
                mini_agent, "_build_client", side_effect=RuntimeError(problem)
            ):
                events = self.stream_chat("你好", session_id="no-config")

        self.assertEqual(event_types(events), ["session", "error", "done"])
        self.assertIn("模型不可用", events[1]["message"])
        self.assertIn("FOOL_ANTHROPIC_AUTH_TOKEN", events[1]["message"])
        self.assertIn("配置", events[1]["message"])

    def test_probe_failure_is_reported_in_info(self) -> None:
        """启动时探测失败：/api/info 带 probe_error，页面打开即可提示。"""
        self.server.probe_enabled = True
        self.addCleanup(setattr, self.server, "probe_enabled", False)
        with mock.patch.object(
            mini_agent, "probe_model", return_value="连不上模型服务"
        ):
            self.assertEqual(self.server.run_probe(), "连不上模型服务")

        with mock.patch.object(mini_agent, "probe_model") as probe:
            status, _, body = self.get("/api/info")

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["probe_error"], "连不上模型服务")
        probe.assert_not_called()

    def test_chat_streams_every_step(self) -> None:
        events = self.stream_chat("读文件", session_id="sse-demo")

        self.assertEqual(
            event_types(events),
            ["session", "step", "tool_call", "tool_result", "step", "final", "done"],
        )
        self.assertEqual(events[0]["session_id"], "sse-demo")
        self.assertEqual(events[2]["name"], "read")
        self.assertIn("hello-web", events[3]["output"])
        self.assertEqual(events[5]["text"], "第一轮完成")
        self.assertEqual(events[6]["text"], "第一轮完成")

    def test_session_history_is_reused(self) -> None:
        self.stream_chat("第一问", session_id="multi")
        events = self.stream_chat("第二问", session_id="multi")
        self.assertEqual(events[-1]["text"], "第二轮完成")

        second_call = self.client.messages.calls[-1]
        roles = [message["role"] for message in second_call["messages"]]
        # 第一轮 = user + assistant(tool_use) + user(tool_result) + assistant(text)
        self.assertEqual(roles, ["user", "assistant", "user", "assistant", "user"])
        self.assertEqual(second_call["messages"][-1]["content"], "第二问")

    def test_reset_clears_history(self) -> None:
        self.stream_chat("先聊一句", session_id="reset-me")
        status, payload = self.post_json("/api/reset", {"session_id": "reset-me"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])

        self.stream_chat("重置后", session_id="reset-me")
        third_call = self.client.messages.calls[-1]
        self.assertEqual([m["role"] for m in third_call["messages"]], ["user"])
        self.assertEqual(third_call["messages"][0]["content"], "重置后")

    def test_sessions_list_and_rename(self) -> None:
        self.stream_chat("你好，帮我看看 a.txt", session_id="list-test")

        status, _, body = self.get("/api/sessions")
        self.assertEqual(status, 200)
        listed = json.loads(body)["sessions"]
        entry = next(item for item in listed if item["id"] == "list-test")
        self.assertIn("你好", entry["title"])
        self.assertGreater(entry["message_count"], 0)

        status, payload = self.post_json(
            "/api/session/title",
            {"session_id": "list-test", "title": "  改过的名字  "},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["title"], "改过的名字")

        _, _, body = self.get("/api/sessions")
        entry = next(
            item
            for item in json.loads(body)["sessions"]
            if item["id"] == "list-test"
        )
        self.assertEqual(entry["title"], "改过的名字")

    def test_history_endpoint_replays_messages(self) -> None:
        self.stream_chat("读一下 a.txt", session_id="hist-test")
        status, content_type, body = self.get("/api/history?session_id=hist-test")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        self.assertEqual(payload["session_id"], "hist-test")
        users = [message for message in payload["messages"] if message["role"] == "user"]
        self.assertEqual(users[0]["content"], "读一下 a.txt")
        self.assertTrue(payload["title"])
        self.assertIsInstance(payload["subagent_events"], list)

    def test_history_rejects_bad_session_id(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get("/api/history?session_id=evil/../x")
        self.assertEqual(caught.exception.code, 400)

    def test_session_title_rejects_bad_id(self) -> None:
        status, _ = self.post_json(
            "/api/session/title", {"session_id": "../evil", "title": "x"}
        )
        self.assertEqual(status, 400)

    def test_delete_sessions_batch(self) -> None:
        self.stream_chat("第一句", session_id="del-a")
        self.stream_chat("第二句", session_id="del-b")

        status, payload = self.post_json(
            "/api/session/delete", {"session_ids": ["del-a", "del-b"]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(sorted(payload["deleted"]), ["del-a", "del-b"])

        _, _, body = self.get("/api/sessions")
        ids = [item["id"] for item in json.loads(body)["sessions"]]
        self.assertNotIn("del-a", ids)
        self.assertNotIn("del-b", ids)
        self.assertFalse(
            (self.root / ".fool" / "sessions" / "del-a.json").exists()
        )

    def test_delete_rejects_non_list(self) -> None:
        status, _ = self.post_json("/api/session/delete", {"session_ids": "x"})
        self.assertEqual(status, 400)

    def test_history_survives_server_restart(self) -> None:
        """重启服务后，拿着同一个 session_id 还能接着之前的对话。"""
        self.stream_chat("重启前的话", session_id="persisted")

        # 模拟重启：清掉内存里的会话，另起一个服务
        web_server._sessions.clear()
        second_client = FakeClient([
            FakeResponse([text_block("重启后完成")], "end_turn"),
        ])
        second_server = web_server.create_server(
            "127.0.0.1", 0, client=second_client, require_confirm=False
        )
        second_thread = threading.Thread(
            target=second_server.serve_forever, daemon=True
        )
        second_thread.start()
        second_base = f"http://127.0.0.1:{second_server.server_address[1]}"
        try:
            request = urllib.request.Request(
                second_base + "/api/chat",
                data=json.dumps(
                    {"message": "重启后的话", "session_id": "persisted"}
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                for _ in response:
                    pass
        finally:
            second_server.shutdown()
            second_server.server_close()
            second_thread.join(timeout=5)

        sent = second_client.messages.calls[-1]["messages"]
        # 第一轮带工具调用，所以历史是 user/assistant(tool_use)/user(tool_result)/assistant
        self.assertEqual(sent[0]["role"], "user")
        self.assertEqual(sent[0]["content"], "重启前的话")
        self.assertEqual(sent[-1]["role"], "user")
        self.assertEqual(sent[-1]["content"], "重启后的话")
        self.assertGreaterEqual(len(sent), 4, "重启前的历史没有接上")

    def test_unsafe_session_id_is_replaced(self) -> None:
        """会话 id 会被当文件名，带 ../ 的一律换掉，不能写到别处。"""
        events = self.stream_chat("试探", session_id="../../evil")
        assigned = events[0]["session_id"]
        self.assertNotIn("..", assigned)
        self.assertNotIn("/", assigned)
        self.assertFalse((self.root.parent / "evil.json").exists())

    def test_empty_message_is_rejected(self) -> None:
        status, payload = self.post_json("/api/chat", {"message": "   "})
        self.assertEqual(status, 400)
        self.assertIn("不能为空", payload["error"])

    def test_auto_mode_skips_the_confirmation(self) -> None:
        """自动允许模式下，写文件不再弹确认卡片，直接执行。"""
        (self.root / "a.txt").write_text("hello\n", encoding="utf-8")
        write_client = FakeClient([
            FakeResponse([tool_use_block("write", {"path": "auto.txt",
                                                 "content": "x"})], "tool_use"),
            FakeResponse([text_block("写完了")], "end_turn"),
        ])
        server = web_server.create_server("127.0.0.1", 0, client=write_client)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            request = urllib.request.Request(
                base + "/api/chat",
                data=json.dumps({
                    "message": "写文件",
                    "session_id": "auto-mode",
                    "mode": "auto",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            events = []
            with urllib.request.urlopen(request, timeout=15) as response:
                for raw in response:
                    line = raw.decode("utf-8").strip()
                    if line.startswith("data:"):
                        events.append(json.loads(line[5:].strip()))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertNotIn("confirm", [event["type"] for event in events])
        self.assertIn("tool_result", [event["type"] for event in events])
        self.assertTrue((self.root / "auto.txt").exists())

    def test_ask_mode_asks_for_confirmation(self) -> None:
        """逐次询问模式下，写文件要弹确认卡片，用户点了才执行。"""
        write_client = FakeClient([
            FakeResponse([tool_use_block("write", {"path": "ask.txt",
                                                 "content": "x"})], "tool_use"),
            FakeResponse([text_block("写完了")], "end_turn"),
        ])
        server = web_server.create_server("127.0.0.1", 0, client=write_client)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        events: List[Dict[str, Any]] = []

        def chat() -> None:
            request = urllib.request.Request(
                base + "/api/chat",
                data=json.dumps({
                    "message": "写文件",
                    "session_id": "ask-mode",
                    "mode": "ask",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                for raw in response:
                    line = raw.decode("utf-8").strip()
                    if line.startswith("data:"):
                        events.append(json.loads(line[5:].strip()))

        worker = threading.Thread(target=chat, daemon=True)
        worker.start()
        try:
            # 等确认卡片出现
            request_id = ""
            for _ in range(100):
                for event in list(events):
                    if event.get("type") == "confirm":
                        request_id = event["id"]
                if request_id:
                    break
                threading.Event().wait(0.05)
            self.assertTrue(request_id, "没有收到 confirm 事件")

            # 用户点了「允许」
            request = urllib.request.Request(
                base + "/api/confirm",
                data=json.dumps({"request_id": request_id,
                                 "approved": True}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                payload = json.loads(response.read().decode("utf-8"))
            self.assertTrue(payload["ok"])

            worker.join(timeout=30)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertIn("confirm", [event["type"] for event in events])
        self.assertTrue((self.root / "ask.txt").exists())

    def test_unknown_mode_is_ignored(self) -> None:
        """非法模式值不能把会话搞坏，按默认的问询模式来。"""
        events = self.stream_chat("试探", session_id="bad-mode")
        self.assertEqual(events[0]["type"], "session")
        session = web_server.get_session("bad-mode")
        self.assertEqual(session.mode, web_server.MODE_ASK)

    def test_unknown_path_returns_404(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get("/no-such-page")
        try:
            self.assertEqual(caught.exception.code, 404)
        finally:
            caught.exception.close()

    def test_cross_origin_post_is_rejected(self) -> None:
        request = urllib.request.Request(
            self.base + "/api/chat",
            data=json.dumps({"message": "hi"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Origin": "http://evil.example",
            },
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        try:
            self.assertEqual(caught.exception.code, 403)
        finally:
            caught.exception.close()

    def test_non_json_post_is_rejected(self) -> None:
        request = urllib.request.Request(
            self.base + "/api/chat",
            data=b"message=hi",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        try:
            self.assertEqual(caught.exception.code, 415)
        finally:
            caught.exception.close()

    def test_options_preflight_is_handled(self) -> None:
        request = urllib.request.Request(
            self.base + "/api/chat",
            method="OPTIONS",
            headers={"Origin": self.base, "Host": self.base.split("//", 1)[1]},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertEqual(response.status, 204)
            self.assertIn("POST", response.headers.get("Allow") or "")

    def test_stop_body_does_not_poison_keepalive_connection(self) -> None:
        """回归：/api/tts/stop 没读完请求体 {} 时，同一连接的下一个 POST 会变成 501。"""
        host, port = self.server.server_address[:2]
        with mock.patch.object(web_server.speech, "stop_speaking"):
            conn = http.client.HTTPConnection(host, port, timeout=10)
            try:
                conn.request(
                    "POST",
                    "/api/tts/stop",
                    body="{}",
                    headers={"Content-Type": "application/json"},
                )
                first = conn.getresponse()
                self.assertEqual(first.status, 200)
                first.read()

                conn.request(
                    "POST",
                    "/api/chat",
                    body=json.dumps({"message": "   ", "session_id": "keepalive"}),
                    headers={"Content-Type": "application/json"},
                )
                second = conn.getresponse()
                self.assertEqual(second.status, 400)
                second.read()
            finally:
                conn.close()


def make_wav_bytes() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 800)
    return buffer.getvalue()


class VoiceEndpointTest(unittest.TestCase):
    """POST /api/voice/transcribe：WAV 上传 + SSE 识别事件。"""

    def setUp(self) -> None:
        self.server = web_server.create_server("127.0.0.1", 0, client=None)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.addCleanup(self._stop_server)

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def post_voice(self, body: bytes, content_type: str = "audio/wav"):
        request = urllib.request.Request(
            self.base + "/api/voice/transcribe",
            data=body,
            headers={"Content-Type": content_type},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            self.assertTrue(
                response.headers.get_content_type().startswith("text/event-stream")
            )
            events = []
            for raw_line in response:
                line = raw_line.decode("utf-8").strip()
                if line.startswith("data:"):
                    events.append(json.loads(line[5:].strip()))
            return events

    def test_transcribe_success_streams_events_and_cleans_temp_file(self):
        wav = make_wav_bytes()
        captured: Dict[str, Any] = {}

        def fake_transcribe(path, config, options):
            captured["path"] = path
            captured["size"] = Path(path).stat().st_size
            options["on_status"]("正在识别语音…")
            return "  你好世界  "

        with mock.patch.object(
            web_server.voice, "load_voice_config",
            return_value={"error": None},
        ), mock.patch.object(
            web_server.voice, "transcribe_file", side_effect=fake_transcribe
        ):
            events = self.post_voice(wav)

        self.assertEqual(
            [event["type"] for event in events],
            ["voice_state", "voice_text", "voice_done"],
        )
        self.assertEqual(events[0]["state"], "transcribing")
        self.assertEqual(events[1]["text"], "你好世界")
        self.assertEqual(captured["size"], len(wav))
        self.assertFalse(Path(captured["path"]).exists(), "临时 WAV 应该被清理")

    def test_download_progress_is_reported_as_loading(self):
        def fake_transcribe(path, config, options):
            options["on_status"]("正在下载 SenseVoice 模型…")
            options["on_progress"]({"message": "正在下载 SenseVoice 模型 (50%)"})
            return "ok"

        with mock.patch.object(
            web_server.voice, "load_voice_config",
            return_value={"error": None},
        ), mock.patch.object(
            web_server.voice, "transcribe_file", side_effect=fake_transcribe
        ):
            events = self.post_voice(make_wav_bytes())

        states = [e for e in events if e["type"] == "voice_state"]
        self.assertTrue(states)
        self.assertTrue(all(e["state"] == "loading" for e in states))
        self.assertIn("50%", states[-1]["detail"])
        self.assertEqual(events[-2]["type"], "voice_text")

    def test_transcribe_error_is_sent_as_voice_error(self):
        with mock.patch.object(
            web_server.voice, "load_voice_config",
            return_value={"error": None},
        ), mock.patch.object(
            web_server.voice, "transcribe_file",
            side_effect=RuntimeError("模型下载失败"),
        ):
            events = self.post_voice(make_wav_bytes())

        self.assertEqual([e["type"] for e in events], ["voice_error", "voice_done"])
        self.assertIn("模型下载失败", events[0]["message"])

    def test_empty_result_is_reported_as_error(self):
        with mock.patch.object(
            web_server.voice, "load_voice_config",
            return_value={"error": None},
        ), mock.patch.object(
            web_server.voice, "transcribe_file", return_value="   "
        ):
            events = self.post_voice(make_wav_bytes())

        self.assertEqual(events[0]["type"], "voice_error")
        self.assertIn("没有识别到", events[0]["message"])

    def test_voice_endpoint_rejects_wrong_content_type(self):
        request = urllib.request.Request(
            self.base + "/api/voice/transcribe",
            data=json.dumps({"audio": "x"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        try:
            self.assertEqual(caught.exception.code, 415)
        finally:
            caught.exception.close()

    def test_voice_endpoint_rejects_non_wav_body(self):
        request = urllib.request.Request(
            self.base + "/api/voice/transcribe",
            data=b"not a wav file" * 10,
            headers={"Content-Type": "audio/wav"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        try:
            self.assertEqual(caught.exception.code, 400)
        finally:
            caught.exception.close()

    def test_voice_endpoint_rejects_cross_origin(self):
        request = urllib.request.Request(
            self.base + "/api/voice/transcribe",
            data=make_wav_bytes(),
            headers={
                "Content-Type": "audio/wav",
                "Origin": "http://evil.example",
            },
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        try:
            self.assertEqual(caught.exception.code, 403)
        finally:
            caught.exception.close()


class TtsEndpointTest(unittest.TestCase):
    """POST /api/tts：浏览器语音合成不可用时的服务端兜底。"""

    def setUp(self) -> None:
        self.server = web_server.create_server("127.0.0.1", 0, client=None)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.addCleanup(self._stop_server)

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def post_json(self, path: str, payload: Dict[str, Any]):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            try:
                return error.code, json.loads(error.read().decode("utf-8"))
            finally:
                error.close()

    def test_tts_speaks_with_system_engine(self) -> None:
        config = {"enabled": True, "engine": "spd", "maxChars": 500}
        with mock.patch.object(
            web_server.speech, "load_speech_config", return_value=config
        ), mock.patch.object(
            web_server.speech, "resolve_engine", return_value="spd"
        ), mock.patch.object(
            web_server.speech, "speak_text", return_value=True
        ) as speak:
            status, payload = self.post_json("/api/tts", {"text": "你好"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["engine"], "spd")
        speak.assert_called_once()
        self.assertEqual(speak.call_args.args[0], "你好")

    def test_tts_reports_missing_engine(self) -> None:
        with mock.patch.object(
            web_server.speech, "load_speech_config", return_value={"enabled": True}
        ), mock.patch.object(
            web_server.speech, "resolve_engine", return_value=None
        ):
            status, payload = self.post_json("/api/tts", {"text": "你好"})
        self.assertEqual(status, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("没有可用的系统语音引擎", payload["error"])

    def test_tts_rejects_empty_text(self) -> None:
        status, payload = self.post_json("/api/tts", {"text": "   "})
        self.assertEqual(status, 400)
        self.assertIn("text", payload["error"])

    def test_tts_stop_cancels_system_speech(self) -> None:
        with mock.patch.object(web_server.speech, "stop_speaking") as stop:
            status, payload = self.post_json("/api/tts/stop", {})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        stop.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
