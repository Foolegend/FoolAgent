"""会话持久化测试：历史落盘、重启后接上、坏数据不炸。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import sessions  # noqa: E402


class SessionIdTest(unittest.TestCase):
    def test_accepts_normal_ids(self) -> None:
        for value in ("abc123", "a" * 64, "sess-1_x", "0123456789abcdef"):
            self.assertTrue(sessions.is_valid_id(value), value)

    def test_rejects_path_traversal(self) -> None:
        for value in ("../evil", "..\\evil", "a/b", "a\\b", "/etc/passwd", "x" * 65):
            self.assertFalse(sessions.is_valid_id(value), value)

    def test_rejects_empty_and_non_string(self) -> None:
        for value in ("", None, 0):
            self.assertFalse(sessions.is_valid_id(value), value)


class SessionStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)

    def test_missing_session_returns_empty(self) -> None:
        self.assertEqual(sessions.load_history(self.root, "nope"), [])

    def test_roundtrip(self) -> None:
        history = [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": [{"type": "text", "text": "你好呀"}]},
        ]
        self.assertTrue(sessions.save_history(self.root, "s1", history))
        self.assertEqual(sessions.load_history(self.root, "s1"), history)

    def test_file_lives_under_fool_sessions(self) -> None:
        sessions.save_history(self.root, "s2", [{"role": "user", "content": "hi"}])
        path = self.root / ".fool" / "sessions" / "s2.json"
        self.assertTrue(path.is_file())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], sessions.FORMAT_VERSION)
        self.assertIn("updated", data)

    def test_overwrite_replaces_old_history(self) -> None:
        sessions.save_history(self.root, "s3", [{"role": "user", "content": "旧"}])
        sessions.save_history(self.root, "s3", [{"role": "user", "content": "新"}])
        self.assertEqual(
            sessions.load_history(self.root, "s3"),
            [{"role": "user", "content": "新"}],
        )

    def test_invalid_id_is_refused(self) -> None:
        self.assertFalse(sessions.save_history(self.root, "../evil", []))
        self.assertEqual(sessions.load_history(self.root, "../evil"), [])
        self.assertFalse((self.root.parent / "evil.json").exists())

    def test_corrupt_file_does_not_raise(self) -> None:
        path = self.root / ".fool" / "sessions" / "bad.json"
        path.parent.mkdir(parents=True)
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(sessions.load_history(self.root, "bad"), [])

    def test_wrong_shape_is_ignored(self) -> None:
        path = self.root / ".fool" / "sessions" / "shape.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"history": "不是列表"}), encoding="utf-8")
        self.assertEqual(sessions.load_history(self.root, "shape"), [])

    def test_malformed_messages_are_filtered(self) -> None:
        path = self.root / ".fool" / "sessions" / "mixed.json"
        path.parent.mkdir(parents=True)
        payload = {
            "history": [
                {"role": "user", "content": "好的"},
                {"content": "没有 role"},
                {"role": "tool", "content": "未知 role"},
                "不是对象",
                {"role": "assistant", "content": []},
            ]
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
        loaded = sessions.load_history(self.root, "mixed")
        self.assertEqual([m["role"] for m in loaded], ["user", "assistant"])

    def test_delete(self) -> None:
        sessions.save_history(self.root, "s4", [{"role": "user", "content": "hi"}])
        self.assertTrue(sessions.delete_history(self.root, "s4"))
        self.assertEqual(sessions.load_history(self.root, "s4"), [])
        # 删不存在的也不算错
        self.assertTrue(sessions.delete_history(self.root, "s4"))

    def test_oversized_payload_is_refused(self) -> None:
        original = sessions.MAX_SESSION_BYTES
        sessions.MAX_SESSION_BYTES = 200
        try:
            history = [{"role": "user", "content": "x" * 500}]
            self.assertFalse(sessions.save_history(self.root, "big", history))
            self.assertEqual(sessions.load_history(self.root, "big"), [])
        finally:
            sessions.MAX_SESSION_BYTES = original

    def test_list_sessions_newest_first(self) -> None:
        sessions.save_history(self.root, "older", [{"role": "user", "content": "1"}])
        sessions.save_history(self.root, "newer", [{"role": "user", "content": "2"}])
        import os
        import time

        # 明确拉开修改时间，避免同一秒内创建导致顺序不稳
        old = time.time() - 100
        os.utime(self.root / ".fool" / "sessions" / "older.json", (old, old))
        self.assertEqual(sessions.list_sessions(self.root), ["newer", "older"])

    def test_list_ignores_junk_files(self) -> None:
        directory = self.root / ".fool" / "sessions"
        directory.mkdir(parents=True)
        (directory / "..json").write_text("{}", encoding="utf-8")
        (directory / "notes.txt").write_text("x", encoding="utf-8")
        self.assertEqual(sessions.list_sessions(self.root), [])

    def test_no_leftover_temp_files(self) -> None:
        sessions.save_history(self.root, "clean", [{"role": "user", "content": "hi"}])
        directory = self.root / ".fool" / "sessions"
        leftovers = [p.name for p in directory.iterdir() if p.suffix == ".tmp"]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
