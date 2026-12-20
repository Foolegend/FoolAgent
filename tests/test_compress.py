"""上下文压缩测试：瘦身、成对丢弃、以及压缩后 API 不变量是否还成立。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import compress  # noqa: E402
import mini_agent  # noqa: E402


def tool_use(call_id: str, name: str = "bash") -> dict:
    return {"type": "tool_use", "id": call_id, "name": name, "input": {"command": "ls"}}


def tool_result(call_id: str, output: str) -> dict:
    return {"type": "tool_result", "tool_use_id": call_id, "content": output}


def assistant(*blocks) -> dict:
    return {"role": "assistant", "content": list(blocks)}


def user_result(*blocks) -> dict:
    return {"role": "user", "content": list(blocks)}


def text_block(text: str) -> dict:
    return {"type": "text", "text": text}


def build_history(rounds: int = 5, output_size: int = 5000) -> list:
    """造一段正常的历史：user 任务 + N 轮（助手带工具调用 + 工具结果）。"""
    messages = [{"role": "user", "content": "原始任务"}]
    for index in range(rounds):
        messages.append(assistant(
            text_block(f"第 {index} 步的说明"),
            tool_use(f"call_{index}"),
        ))
        messages.append(user_result(
            tool_result(f"call_{index}", "输出" * output_size),
        ))
    return messages


class InvariantTest(unittest.TestCase):
    """压缩前后，消息列表都必须满足 API 的硬性要求。"""

    def test_healthy_history_has_no_problems(self) -> None:
        self.assertEqual(compress.check_invariants(build_history()), [])

    def test_detects_missing_tool_result(self) -> None:
        broken = [
            {"role": "user", "content": "任务"},
            assistant(tool_use("call_1")),
        ]
        problems = compress.check_invariants(broken)
        self.assertTrue(problems)

    def test_detects_orphan_tool_result(self) -> None:
        broken = [
            {"role": "user", "content": "任务"},
            user_result(tool_result("call_1", "结果")),
        ]
        self.assertTrue(compress.check_invariants(broken))

    def test_detects_role_alternation_break(self) -> None:
        broken = [
            {"role": "user", "content": "任务"},
            {"role": "user", "content": "又是 user"},
        ]
        self.assertTrue(compress.check_invariants(broken))

    def test_detects_first_message_not_user(self) -> None:
        broken = [assistant(text_block("上来就是助手"))]
        self.assertTrue(compress.check_invariants(broken))


def find_tool_result(messages, call_id: str):
    """按 tool_use_id 找 tool_result 块（下标会变，不能按位置找）。"""
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if (isinstance(block, dict) and block.get("type") == "tool_result"
                    and block.get("tool_use_id") == call_id):
                return block
    return None


def find_tool_use(messages, call_id: str):
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if (isinstance(block, dict) and block.get("type") == "tool_use"
                    and block.get("id") == call_id):
                return block
    return None


class ShrinkTest(unittest.TestCase):
    """L1：瘦身旧工具输出。"""

    def test_shrinks_old_tool_results(self) -> None:
        history = build_history(rounds=4, output_size=5000)
        compressed = compress.compress_messages(history, max_chars=1000)
        self.assertLess(compress.estimate_chars(compressed), len(json.dumps(history)))

    def test_keeps_structure_and_pairing(self) -> None:
        history = build_history(rounds=4, output_size=5000)
        compressed = compress.compress_messages(history, max_chars=1000)
        self.assertEqual(compress.check_invariants(compressed), [])

    def test_keeps_every_round_when_shrinking_suffices(self) -> None:
        """只是瘦身就够的话，不该丢任何一轮——丢掉的是最值钱的信息。"""
        history = build_history(rounds=4, output_size=5000)
        compressed = compress.compress_messages(history, max_chars=5000)
        self.assertEqual(len(compressed), len(history))
        for index in range(4):
            self.assertIsNotNone(find_tool_result(compressed, f"call_{index}"))

    def test_tool_use_blocks_are_untouched(self) -> None:
        history = build_history(rounds=4, output_size=5000)
        compressed = compress.compress_messages(history, max_chars=1000)
        for index in range(4):
            original = find_tool_use(history, f"call_{index}")
            kept = find_tool_use(compressed, f"call_{index}")
            if original is not None and kept is not None:
                self.assertEqual(kept, original)

    def test_recent_rounds_are_not_shrunk(self) -> None:
        """最近一轮的输出保持原样，模型刚看到的东西不能变。"""
        history = build_history(rounds=4, output_size=5000)
        compressed = compress.compress_messages(history, max_chars=200000)
        last = find_tool_result(compressed, "call_3")
        self.assertEqual(len(last["content"]), 5000 * 2)

    def test_short_output_is_left_alone(self) -> None:
        history = build_history(rounds=4, output_size=5)
        compressed = compress.compress_messages(history, max_chars=100000)
        self.assertEqual(find_tool_result(compressed, "call_3")["content"], "输出" * 5)

    def test_placeholder_says_how_much_was_dropped(self) -> None:
        history = build_history(rounds=4, output_size=5000)
        # 限额够大时只瘦身不丢轮次，call_0 还在但内容被替换了
        compressed = compress.compress_messages(history, max_chars=5000)
        old = find_tool_result(compressed, "call_0")
        self.assertIsNotNone(old)
        self.assertIn("已省略", old["content"])
        self.assertIn(str(5000 * 2), old["content"])


class DropTest(unittest.TestCase):
    """L2：成对丢弃旧轮次。"""

    def test_drops_old_rounds_when_needed(self) -> None:
        history = build_history(rounds=8, output_size=5000)
        compressed = compress.compress_messages(history, max_chars=2000)
        self.assertLess(len(compressed), len(history))
        self.assertLessEqual(compress.estimate_chars(compressed), 2000)

    def test_kept_history_still_valid(self) -> None:
        history = build_history(rounds=8, output_size=5000)
        compressed = compress.compress_messages(history, max_chars=2000)
        self.assertEqual(compress.check_invariants(compressed), [])

    def test_keeps_first_user_message(self) -> None:
        history = build_history(rounds=8, output_size=5000)
        compressed = compress.compress_messages(history, max_chars=2000)
        self.assertEqual(compressed[0], {"role": "user", "content": "原始任务"})

    def test_never_drops_the_last_answer(self) -> None:
        history = build_history(rounds=8, output_size=5000)
        history.append(assistant(text_block("最终答案")))
        compressed = compress.compress_messages(history, max_chars=2000)
        self.assertEqual(compressed[-1]["content"][0]["text"], "最终答案")

    def test_cannot_compress_below_limit_still_reports_over(self) -> None:
        """压不动就还是超限，由调用方报错——不能假装压成功了。"""
        history = build_history(rounds=8, output_size=5000)
        compressed = compress.compress_messages(history, max_chars=10)
        # 只剩最近两轮 + 首条，压不到 10 字符是正常的
        self.assertGreater(compress.estimate_chars(compressed), 10)


class TokenEstimateTest(unittest.TestCase):
    def test_estimate_text_tokens_categories(self) -> None:
        self.assertEqual(compress.estimate_text_tokens(""), 0)
        # 中文按 1 字 1 token
        self.assertEqual(compress.estimate_text_tokens("中" * 100), 100)
        # ASCII 按约 4 字符 1 token
        self.assertEqual(compress.estimate_text_tokens("a" * 400), 100)
        self.assertGreater(compress.estimate_text_tokens("hello, world!"), 0)

    def test_estimate_tokens_grows_with_tool_output(self) -> None:
        small = compress.estimate_tokens(build_history(rounds=2, output_size=10))
        large = compress.estimate_tokens(build_history(rounds=2, output_size=500))
        self.assertGreater(large, small)

    def test_compress_with_token_limit(self) -> None:
        history = build_history(rounds=4, output_size=2000)
        before = compress.estimate_tokens(history)
        limit = before // 2
        compressed = compress.compress_messages(history, max_tokens=limit)
        self.assertLessEqual(compress.estimate_tokens(compressed), limit)
        self.assertEqual(compress.check_invariants(compressed), [])
        self.assertIn("已省略", json.dumps(compressed, ensure_ascii=False))


class NoOpTest(unittest.TestCase):
    def test_short_history_untouched(self) -> None:
        history = build_history(rounds=2, output_size=10)
        compressed = compress.compress_messages(history, max_chars=100000)
        self.assertEqual(compressed, history)

    def test_original_list_is_not_modified(self) -> None:
        history = build_history(rounds=4, output_size=5000)
        snapshot = json.dumps(history, ensure_ascii=False)
        compress.compress_messages(history, max_chars=1000)
        self.assertEqual(json.dumps(history, ensure_ascii=False), snapshot)


class AgentIntegrationTest(unittest.TestCase):
    """agent loop 里的压缩行为。"""

    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self._original_workspace = mini_agent.WORKSPACE
        mini_agent.WORKSPACE = self.root
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._restore_workspace)

    def _restore_workspace(self) -> None:
        mini_agent.WORKSPACE = self._original_workspace

    def test_over_limit_history_is_compressed_not_rejected(self) -> None:
        """历史太长时应该压缩继续跑，而不是直接报错。"""

        class FakeResponse:
            def __init__(self, content, stop_reason):
                self.content = content
                self.stop_reason = stop_reason

        class FakeMessages:
            def __init__(self):
                self.calls = []

            def create(self, **kwargs):
                self.calls.append(kwargs)
                # 第一轮就塞一个巨大的工具结果进去
                if len(self.calls) == 1:
                    return FakeResponse(
                        [{"type": "tool_use", "id": "c1", "name": "read",
                          "input": {"path": "a.txt"}}], "tool_use")
                if len(self.calls) == 2:
                    return FakeResponse(
                        [{"type": "text", "text": "好了"}], "end_turn")
                raise AssertionError("调用次数超出预期")

        class FakeClient:
            def __init__(self):
                self.messages = FakeMessages()

        original_limit = mini_agent.MAX_CONTEXT_CHARS
        original_max = mini_agent.MAX_BASH_OUTPUT
        mini_agent.MAX_CONTEXT_CHARS = 3000
        mini_agent.MAX_BASH_OUTPUT = 20000
        try:
            client = FakeClient()
            history = []
            result = mini_agent.run_agent(
                "干活", client=client, verbose=False, history=history
            )
        finally:
            mini_agent.MAX_CONTEXT_CHARS = original_limit
            mini_agent.MAX_BASH_OUTPUT = original_max

        self.assertEqual(result, "好了")
        # 第二次请求的上下文里，工具结果被瘦身了
        second = client.messages.calls[1]["messages"]
        tool_result_content = second[-1]["content"][0]["content"]
        self.assertLess(len(tool_result_content), 20000)

    def test_token_limit_triggers_compression_in_agent(self) -> None:
        """设置 FOOL_MAX_CONTEXT_TOKENS 后按 token 上限触发压缩。"""
        (self.root / "big.txt").write_text("中文内容" * 1500, encoding="utf-8")

        class FakeResponse:
            def __init__(self, content, stop_reason):
                self.content = content
                self.stop_reason = stop_reason

        class FakeMessages:
            def __init__(self):
                self.calls = []

            def create(self, **kwargs):
                self.calls.append(kwargs)
                if len(self.calls) == 1:
                    return FakeResponse(
                        [{"type": "tool_use", "id": "c1", "name": "read",
                          "input": {"path": "big.txt"}}], "tool_use")
                return FakeResponse(
                    [{"type": "text", "text": "好了"}], "end_turn")

        class FakeClient:
            def __init__(self):
                self.messages = FakeMessages()

        original_tokens = mini_agent.MAX_CONTEXT_TOKENS
        original_chars = mini_agent.MAX_CONTEXT_CHARS
        mini_agent.MAX_CONTEXT_TOKENS = 800
        mini_agent.MAX_CONTEXT_CHARS = 10_000_000
        try:
            client = FakeClient()
            result = mini_agent.run_agent("干活", client=client, verbose=False)
        finally:
            mini_agent.MAX_CONTEXT_TOKENS = original_tokens
            mini_agent.MAX_CONTEXT_CHARS = original_chars

        self.assertEqual(result, "好了")
        second = client.messages.calls[1]["messages"]
        tool_result_content = second[-1]["content"][0]["content"]
        self.assertIn("已省略", tool_result_content)

    def test_compression_keeps_invariants_in_agent(self) -> None:
        history = build_history(rounds=6, output_size=3000)
        compressed = compress.compress_messages(history, 4000)
        self.assertEqual(compress.check_invariants(compressed), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
