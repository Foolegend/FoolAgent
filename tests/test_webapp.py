"""前端渲染测试：流式增量怎么画到界面上（需要 node，没有则跳过）。

用 tests/webapp_harness.js 给 web/app.js 套一层最小 DOM，
按事件序列跑一遍，检查最后界面长什么样。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "web" / "app.js"
HARNESS = ROOT / "tests" / "webapp_harness.js"
NODE = shutil.which("node")


@unittest.skipUnless(NODE and APP_JS.is_file() and HARNESS.is_file(),
                     "需要 node、web/app.js 和 tests/webapp_harness.js")
class WebAppRenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        probe = subprocess.run(
            [NODE, str(HARNESS), str(APP_JS), "[]"],
            capture_output=True,
            timeout=20,
        )
        if probe.returncode != 0:
            raise unittest.SkipTest(probe.stderr.decode("utf-8", "replace"))

    def render(self, events: List[Dict[str, Any]]) -> Dict[str, Any]:
        result = subprocess.run(
            [NODE, str(HARNESS), str(APP_JS), json.dumps(events, ensure_ascii=False)],
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(
            result.returncode, 0, result.stderr.decode("utf-8", "replace")
        )
        return json.loads(result.stdout.decode("utf-8"))

    # ── 流式文本 ─────────────────────────────────────────────

    def test_text_deltas_render_into_answer(self) -> None:
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "text_delta", "text": "你好"},
            {"type": "text_delta", "text": "世界"},
            {"type": "final", "text": "你好世界"},
        ])
        self.assertIn("你好世界", state["answerHtml"])
        self.assertEqual(state["notes"], [])
        self.assertEqual(state["steps"], 1)

    def test_final_answer_is_rendered_as_markdown(self) -> None:
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "text_delta", "text": "# 标题"},
            {"type": "final", "text": "# 标题"},
        ])
        self.assertIn("<h1>", state["answerHtml"])
        self.assertIn("标题", state["answerHtml"])

    def test_intermediate_text_moves_into_step_notes(self) -> None:
        """工具调用前的过渡性文字不能留在回答区，要挪进步骤明细。"""
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "text_delta", "text": "我先看看文件。"},
            {"type": "tool_call", "id": "call_1", "name": "read",
             "input": {"path": "a.txt"}},
            {"type": "tool_result", "id": "call_1", "name": "read",
             "output": "hello"},
            {"type": "step", "step": 2},
            {"type": "text_delta", "text": "读完了"},
            {"type": "final", "text": "读完了"},
        ])
        # 回答区只剩最终回答
        self.assertIn("读完了", state["answerHtml"])
        self.assertNotIn("我先看看文件", state["answerHtml"])
        # 过渡性文字进了步骤明细
        self.assertIn("我先看看文件。", state["notes"])
        self.assertEqual(state["steps"], 2)

    def test_leftover_text_is_flushed_on_next_step(self) -> None:
        """没有 tool_call 就直接进下一步时，上一步的文字也要挪走。"""
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "text_delta", "text": "中间的话"},
            {"type": "step", "step": 2},
            {"type": "text_delta", "text": "最终答案"},
            {"type": "final", "text": "最终答案"},
        ])
        self.assertNotIn("中间的话", state["answerHtml"])
        self.assertIn("中间的话", state["notes"])
        self.assertIn("最终答案", state["answerHtml"])

    # ── 思考 ─────────────────────────────────────────────────

    def test_thinking_deltas_accumulate_into_one_block(self) -> None:
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "thinking_delta", "text": "先想"},
            {"type": "thinking_delta", "text": "一下"},
            {"type": "text_delta", "text": "答案"},
            {"type": "final", "text": "答案"},
        ])
        self.assertEqual(len(state["thinking"]), 1)
        self.assertIn("先想一下", state["thinking"][0])
        # 思考结束后（已经出正文）折叠起来
        self.assertEqual(state["thinkingOpen"], [False])

    def test_thinking_stays_open_while_still_thinking(self) -> None:
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "thinking_delta", "text": "还在想"},
        ])
        self.assertEqual(state["thinkingOpen"], [True])

    def test_thinking_collapses_when_tool_call_starts(self) -> None:
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "thinking_delta", "text": "要看文件"},
            {"type": "tool_call", "id": "call_1", "name": "read",
             "input": {"path": "a.txt"}},
        ])
        self.assertEqual(state["thinkingOpen"], [False])

    # ── 非流式（老协议）事件仍然要能画出来 ────────────────────

    def test_legacy_thinking_and_assistant_text_still_render(self) -> None:
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "thinking", "text": "整块思考"},
            {"type": "assistant_text", "text": "过渡性文字"},
            {"type": "final", "text": "最终"},
        ])
        self.assertIn("整块思考", state["thinking"][0])
        self.assertIn("过渡性文字", state["notes"])
        self.assertIn("最终", state["answerHtml"])

    def test_tool_cards_show_name_and_result(self) -> None:
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "tool_call", "id": "call_1", "name": "bash",
             "input": {"command": "ls"}},
            {"type": "tool_result", "id": "call_1", "name": "bash",
             "output": "file.txt"},
        ])
        self.assertEqual(len(state["tools"]), 1)
        self.assertEqual(state["tools"][0]["name"], "bash")
        self.assertEqual(state["tools"][0]["status"], "完成")

    def test_error_event_is_shown(self) -> None:
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "error", "message": "调用模型失败：401"},
        ])
        self.assertTrue(any("401" in text for text in state["errors"]))

    # ── 操作确认卡片 ─────────────────────────────────────────

    def test_confirm_card_shows_allow_and_deny(self) -> None:
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "confirm", "id": "c1", "name": "bash",
             "input": {"command": "rm -rf x"}},
        ])
        self.assertEqual(len(state["confirms"]), 1)
        card = state["confirms"][0]
        self.assertEqual(card["buttons"], ["允许", "拒绝"])
        self.assertIn("rm -rf x", card["desc"])

    def test_clicking_allow_updates_the_card(self) -> None:
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "confirm", "id": "c1", "name": "write",
             "input": {"path": "a.txt"}},
            {"type": "__click", "id": "c1", "approved": True},
        ])
        self.assertIn("已允许", state["confirms"][0]["status"])

    def test_clicking_deny_updates_the_card(self) -> None:
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "confirm", "id": "c1", "name": "write",
             "input": {"path": "a.txt"}},
            {"type": "__click", "id": "c1", "approved": False},
            {"type": "confirm_result", "id": "c1", "approved": False},
        ])
        self.assertIn("已拒绝", state["confirms"][0]["status"])

    def test_denied_tool_is_marked(self) -> None:
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "tool_call", "id": "call_1", "name": "bash",
             "input": {"command": "ls"}},
            {"type": "tool_denied", "id": "call_1", "name": "bash"},
        ])
        self.assertEqual(len(state["tools"]), 1)

    # ── 语音播报 ─────────────────────────────────────────────

    def test_final_answer_is_spoken_once(self) -> None:
        state = self.render([
            {"type": "step", "step": 1},
            {"type": "text_delta", "text": "你好"},
            {"type": "final", "text": "你好"},
            {"type": "done", "text": "你好"},
        ])
        self.assertEqual(len(state["spoken"]), 1)
        self.assertEqual(state["spoken"][0]["text"], "你好")
        self.assertTrue(state["speakActive"])
        self.assertEqual(state["speakPressed"], "true")

    def test_spoken_text_strips_markdown_and_code(self) -> None:
        state = self.render([
            {"type": "final",
             "text": "## 标题\n\n**重点** 看 `foo()`\n\n"
                     "```py\nprint(1)\n```\n[文档](https://example.test)"},
        ])
        self.assertEqual(len(state["spoken"]), 1)
        text = state["spoken"][0]["text"]
        self.assertIn("标题", text)
        self.assertIn("重点", text)
        self.assertIn("文档", text)
        self.assertNotIn("##", text)
        self.assertNotIn("**", text)
        self.assertNotIn("print(1)", text)
        self.assertNotIn("https://", text)

    def test_done_event_fallback_is_spoken(self) -> None:
        state = self.render([
            {"type": "done", "text": "兜底回答"},
        ])
        self.assertEqual(len(state["spoken"]), 1)
        self.assertEqual(state["spoken"][0]["text"], "兜底回答")

    def test_long_answer_is_not_truncated(self) -> None:
        long_text = "字" * 1000
        state = self.render([
            {"type": "final", "text": long_text},
        ])
        self.assertEqual(len(state["spoken"]), 1)
        self.assertEqual(state["spoken"][0]["text"], long_text)

    def test_speak_can_be_toggled_off(self) -> None:
        state = self.render([
            {"type": "__click_speak"},
            {"type": "final", "text": "最终结果"},
        ])
        self.assertEqual(state["spoken"], [])
        self.assertFalse(state["speakActive"])
        self.assertEqual(state["speakPressed"], "false")
        self.assertGreaterEqual(state["speechCancelled"], 1)

    def test_toggling_speak_back_on_restores_reading(self) -> None:
        state = self.render([
            {"type": "__click_speak"},
            {"type": "__click_speak"},
            {"type": "final", "text": "最终结果"},
        ])
        self.assertEqual(len(state["spoken"]), 1)
        self.assertTrue(state["speakActive"])

    def test_server_tts_is_used_when_browser_speech_fails(self) -> None:
        """浏览器语音合成不出声（例如 snap Chromium）时自动走服务端兜底。"""
        state = self.render([
            {"type": "__speech_fail"},
            {"type": "final", "text": "**兜底**朗读"},
            {"type": "done", "text": "**兜底**朗读"},
        ])
        self.assertEqual(state["spoken"], [])
        tts = [r for r in state["ttsRequests"] if r["url"] == "/api/tts"]
        self.assertEqual(len(tts), 1)
        self.assertEqual(tts[0]["body"]["text"], "兜底朗读")

    def test_disabling_speak_stops_server_tts(self) -> None:
        state = self.render([
            {"type": "__speech_fail"},
            {"type": "final", "text": "第一句"},
            {"type": "__click_speak"},
        ])
        urls = [r["url"] for r in state["ttsRequests"]]
        self.assertIn("/api/tts", urls)
        self.assertIn("/api/tts/stop", urls)

    # ── 模式开关 ─────────────────────────────────────────────

    def test_mode_button_shows_current_mode(self) -> None:
        state = self.render([])
        self.assertIn("modeLabel", state)
        # 默认是「每次询问」
        self.assertIn("每次询问", state["modeLabel"])

    def test_clicking_mode_button_toggles_it(self) -> None:
        state = self.render([
            {"type": "__click_mode"},
        ])
        self.assertIn("自动允许", state["modeLabel"])
        self.assertTrue(state["modeAuto"])

    def test_clicking_twice_returns_to_ask(self) -> None:
        state = self.render([
            {"type": "__click_mode"},
            {"type": "__click_mode"},
        ])
        self.assertIn("每次询问", state["modeLabel"])
        self.assertFalse(state["modeAuto"])

    # ── 历史回放 ─────────────────────────────────────────────

    def render_history(self, history, subagent_events=None):
        payload: Dict[str, Any] = {"history": history}
        if subagent_events is not None:
            payload["subagent_events"] = subagent_events
        result = subprocess.run(
            [NODE, str(HARNESS), str(APP_JS), json.dumps(payload, ensure_ascii=False)],
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(
            result.returncode, 0, result.stderr.decode("utf-8", "replace")
        )
        return json.loads(result.stdout.decode("utf-8"))

    @staticmethod
    def _simple_history(tool_name: str = "read", tool_id: str = "t1"):
        return [
            {"role": "user", "content": "读一下 a.txt"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": tool_id, "name": tool_name,
                     "input": {"path": "a.txt", "agent": "sub-agent", "task": "调研"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": tool_id, "content": "hello"},
                ],
            },
            {"role": "assistant", "content": [{"type": "text", "text": "读完了"}]},
        ]

    def test_history_replay_renders_foldable_steps_with_results(self) -> None:
        state = self.render_history(self._simple_history())
        self.assertEqual(state["users"], 1)
        self.assertEqual(state["traces"], 1)
        self.assertEqual(state["traceHidden"], [False])
        self.assertEqual(state["tools"][0]["tag"], "DETAILS")
        self.assertIn("读完了", "".join(state["answers"]))

    def test_history_replay_keeps_step_numbering(self) -> None:
        state = self.render_history(self._simple_history())
        # 工具一步 + 最终回答一步
        self.assertEqual(state["steps"], 2)
        self.assertEqual(state["stepLabels"], ["第 1 步", "第 2 步"])
        self.assertEqual(state["traceCounts"], ["2 步"])

    def test_history_replay_shows_tool_results(self) -> None:
        state = self.render_history(self._simple_history())
        self.assertEqual(len(state["toolResults"]), 1)
        self.assertIn("查看结果", state["toolResults"][0]["summary"])
        self.assertIn("hello", state["toolResults"][0]["text"])

    def test_history_replay_includes_thinking(self) -> None:
        history = [
            {"role": "user", "content": "想一想"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "先看看工作目录再回答"},
                {"type": "text", "text": "好了"},
            ]},
        ]
        state = self.render_history(history)
        self.assertEqual(len(state["thinking"]), 1)
        self.assertIn("模型思考", state["thinking"][0])
        self.assertIn("先看看工作目录", state["thinking"][0])
        self.assertIn("好了", "".join(state["answers"]))

    def test_history_replay_includes_subagent_steps(self) -> None:
        history = self._simple_history(tool_name="delegate", tool_id="d1")
        subagent_events = [
            {"tool_id": "d1", "event": {"type": "tool_call", "id": "s1",
                                        "name": "read", "input": {"path": "x"}}},
            {"tool_id": "d1", "event": {"type": "tool_result", "id": "s1",
                                        "name": "read", "output": "abc"}},
            {"tool_id": "d1", "event": {"type": "tool_denied", "id": "s2",
                                        "name": "bash"}},
        ]
        state = self.render_history(history, subagent_events)
        self.assertEqual(len(state["subTools"]), 1)
        self.assertEqual(state["subTools"][0]["status"], "完成")
        self.assertIn("abc", state["subTools"][0]["out"])
        self.assertTrue(any("bash" in note for note in state["subNotes"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
