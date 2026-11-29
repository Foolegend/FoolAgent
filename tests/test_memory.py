"""跨会话长期记忆测试：存取、注入 system prompt、命令行。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import memory  # noqa: E402
import mini_agent  # noqa: E402


class MemoryStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)

    def test_empty_by_default(self) -> None:
        self.assertEqual(memory.load(self.root), [])

    def test_add_and_reload(self) -> None:
        entry = memory.add(self.root, "用户偏好用中文回复")
        self.assertEqual(entry.id, "m1")
        self.assertEqual(entry.text, "用户偏好用中文回复")

        # 换个进程（重新读文件）也还在——这就是跨会话
        entries = memory.load(self.root)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].text, "用户偏好用中文回复")

    def test_ids_increment(self) -> None:
        self.assertEqual(memory.add(self.root, "第一条").id, "m1")
        self.assertEqual(memory.add(self.root, "第二条").id, "m2")
        self.assertEqual(memory.add(self.root, "第三条").id, "m3")

    def test_forget(self) -> None:
        memory.add(self.root, "要删的")
        memory.add(self.root, "要留的")
        self.assertTrue(memory.forget(self.root, "m1"))
        entries = memory.load(self.root)
        self.assertEqual([e.text for e in entries], ["要留的"])

    def test_forget_unknown_returns_false(self) -> None:
        memory.add(self.root, "某条")
        self.assertFalse(memory.forget(self.root, "m99"))

    def test_clear(self) -> None:
        memory.add(self.root, "某条")
        self.assertTrue(memory.clear(self.root))
        self.assertEqual(memory.load(self.root), [])
        # 清空不存在的也算成功
        self.assertTrue(memory.clear(self.root))

    def test_empty_text_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            memory.add(self.root, "   ")

    def test_long_text_is_truncated(self) -> None:
        entry = memory.add(self.root, "x" * 900)
        self.assertLessEqual(len(entry.text), memory.MAX_ENTRY_CHARS)

    def test_too_many_entries_drops_oldest(self) -> None:
        original = memory.MAX_ENTRIES
        memory.MAX_ENTRIES = 5
        try:
            for index in range(8):
                memory.add(self.root, f"第{index}条")
            entries = memory.load(self.root)
            self.assertEqual(len(entries), 5)
            self.assertEqual(entries[-1].text, "第7条")
        finally:
            memory.MAX_ENTRIES = original

    def test_corrupt_file_is_treated_as_empty(self) -> None:
        path = self.root / ".fool" / "memory.json"
        path.parent.mkdir(parents=True)
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(memory.load(self.root), [])

    def test_wrong_shape_is_ignored(self) -> None:
        path = self.root / ".fool" / "memory.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"entries": "不是列表"}), encoding="utf-8")
        self.assertEqual(memory.load(self.root), [])

    def test_entries_without_text_are_dropped(self) -> None:
        path = self.root / ".fool" / "memory.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({
            "entries": [
                {"id": "m1", "text": "好的"},
                {"id": "m2", "text": "  "},
                {"id": "m3"},
                "不是对象",
            ]
        }), encoding="utf-8")
        entries = memory.load(self.root)
        self.assertEqual([e.text for e in entries], ["好的"])

    def test_file_lives_under_fool(self) -> None:
        memory.add(self.root, "某条")
        path = self.root / ".fool" / "memory.json"
        self.assertTrue(path.is_file())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], memory.FORMAT_VERSION)
        self.assertEqual(len(data["entries"]), 1)

    def test_no_leftover_temp_files(self) -> None:
        memory.add(self.root, "某条")
        directory = self.root / ".fool"
        leftovers = [p.name for p in directory.iterdir() if p.suffix == ".tmp"]
        self.assertEqual(leftovers, [])


class PromptBlockTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)

    def test_empty_memory_still_explains_the_mechanism(self) -> None:
        """没有记忆时也要告诉模型它能记，不然它不知道这功能存在。"""
        block = memory.prompt_block(self.root)
        self.assertIn("长期记忆", block)
        self.assertIn("src/memory.py add", block)

    def test_entries_are_listed(self) -> None:
        memory.add(self.root, "用户偏好用中文回复")
        block = memory.prompt_block(self.root)
        self.assertIn("用户偏好用中文回复", block)
        self.assertIn("[m1]", block)

    def test_cli_none_omits_commands(self) -> None:
        """脚本不在工作区里时，只给内容不给命令。"""
        memory.add(self.root, "某条")
        block = memory.prompt_block(self.root, cli=None)
        self.assertIn("某条", block)
        self.assertNotIn("src/memory.py", block)


class SystemPromptTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)

    def test_prompt_contains_memory(self) -> None:
        memory.add(self.root, "这个项目用 pnpm 不用 npm")
        prompt = mini_agent.build_system_prompt(self.root)
        self.assertIn("这个项目用 pnpm 不用 npm", prompt)
        # 原来的工作原则不能丢
        self.assertIn("先读后改", prompt)

    def test_memory_comes_before_skills(self) -> None:
        memory.add(self.root, "记忆里的东西")
        prompt = mini_agent.build_system_prompt(self.root)
        self.assertLess(prompt.index("记忆里的东西"), prompt.index("工作原则"))

    def test_empty_memory_still_has_a_block(self) -> None:
        """记忆是空的也要留说明，否则模型不知道自己能记东西。"""
        prompt = mini_agent.build_system_prompt(self.root)
        self.assertIn("长期记忆", prompt)
        self.assertIn("目前还是空的", prompt)


class MemoryCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)
        self._original_cwd = Path.cwd()
        import os
        os.chdir(self.root)
        self.addCleanup(lambda: os.chdir(self._original_cwd))

    def test_add_and_list(self) -> None:
        self.assertEqual(memory.main(["add", "记一条"]), 0)
        self.assertEqual(memory.main(["list"]), 0)

    def test_forget(self) -> None:
        memory.main(["add", "记一条"])
        self.assertEqual(memory.main(["forget", "m1"]), 0)
        self.assertEqual(memory.main(["forget", "m1"]), 1)

    def test_clear_needs_confirmation(self) -> None:
        memory.main(["add", "记一条"])
        self.assertEqual(memory.main(["clear"]), 1)
        self.assertEqual(len(memory.load(self.root)), 1)
        self.assertEqual(memory.main(["clear", "--yes"]), 0)
        self.assertEqual(len(memory.load(self.root)), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
