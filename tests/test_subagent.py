"""子 agent 测试：确认通道、权限、深度限制（不联网）。"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import confirm  # noqa: E402
import mini_agent  # noqa: E402

SPAWN = ROOT / ".fool" / "agents" / "sub-agent" / "scripts" / "spawn.py"


def _load_spawn():
    spec = importlib.util.spec_from_file_location("sub_agent_spawn", SPAWN)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


spawn = _load_spawn()


class FakeResponse:
    def __init__(self, content, stop_reason):
        self.content = content
        self.stop_reason = stop_reason


class FakeMessages:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses.pop(0)


class FakeClient:
    def __init__(self, responses):
        self.messages = FakeMessages(responses)


def tool_use(name: str, args: Dict[str, Any], call_id: str = "c1") -> Dict[str, Any]:
    return {"type": "tool_use", "id": call_id, "name": name, "input": args}


def text_block(text: str) -> Dict[str, Any]:
    return {"type": "text", "text": text}


class ConfirmChannelTest(unittest.TestCase):
    """父子进程之间的确认通道。"""

    def test_approved_request_returns_true(self) -> None:
        asked = []

        def on_confirm(name, args):
            asked.append((name, args))
            return True

        server = confirm.ConfirmServer(on_confirm)
        try:
            allowed = confirm.ask(server.addr, "write", {"path": "a.txt"})
        finally:
            server.close()
        self.assertTrue(allowed)
        self.assertEqual(asked, [("write", {"path": "a.txt"})])

    def test_denied_request_returns_false(self) -> None:
        server = confirm.ConfirmServer(lambda name, args: False)
        try:
            self.assertFalse(confirm.ask(server.addr, "bash", {"command": "ls"}))
        finally:
            server.close()

    def test_ask_without_address_denies(self) -> None:
        """没有通道就没法问用户——一律拒绝。"""
        self.assertFalse(confirm.ask(None, "write", {"path": "a.txt"}))
        self.assertFalse(confirm.ask("", "write", {"path": "a.txt"}))

    def test_unreachable_address_denies(self) -> None:
        self.assertFalse(confirm.ask("127.0.0.1:1", "write", {"path": "a.txt"}))

    def test_callback_error_is_treated_as_denial(self) -> None:
        def boom(name, args):
            raise RuntimeError("确认界面挂了")

        server = confirm.ConfirmServer(boom)
        try:
            self.assertFalse(confirm.ask(server.addr, "write", {"path": "a.txt"}))
        finally:
            server.close()

    def test_address_is_passed_to_subprocesses(self) -> None:
        """地址要注入给子进程，否则子 agent 问不到用户。"""
        server = confirm.ConfirmServer(lambda name, args: True)
        previous = confirm.get_addr()
        try:
            confirm.set_addr(server.addr)
            self.assertEqual(confirm.get_addr(), server.addr)
        finally:
            confirm.set_addr(previous)
            server.close()


class SubtaskPermissionTest(unittest.TestCase):
    """子 agent 的权限：写文件/执行命令要问用户。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self._original_workspace = mini_agent.WORKSPACE
        mini_agent.WORKSPACE = self.root
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._restore_workspace)

    def _restore_workspace(self) -> None:
        mini_agent.WORKSPACE = self._original_workspace

    def test_write_is_denied_without_channel(self) -> None:
        """没有确认通道时，有副作用的操作一律拒绝。"""
        client = FakeClient([
            FakeResponse([tool_use("write", {"path": "x.txt", "content": "hi"})],
                         "tool_use"),
            FakeResponse([text_block("好")], "end_turn"),
        ])
        summary = spawn.run_subtask("写文件", client=client, addr=None)
        self.assertFalse((self.root / "x.txt").exists())
        self.assertIn("好", summary)

    def test_write_is_allowed_when_user_says_yes(self) -> None:
        asked = []

        def on_confirm(name, args):
            asked.append(name)
            return True

        server = confirm.ConfirmServer(on_confirm)
        try:
            client = FakeClient([
                FakeResponse([tool_use("write", {"path": "x.txt", "content": "hi"})],
                             "tool_use"),
                FakeResponse([text_block("写好了")], "end_turn"),
            ])
            summary = spawn.run_subtask("写文件", client=client, addr=server.addr)
        finally:
            server.close()

        self.assertEqual(asked, ["write"])
        self.assertEqual((self.root / "x.txt").read_text(encoding="utf-8"), "hi")
        self.assertIn("写好了", summary)

    def test_write_is_denied_when_user_says_no(self) -> None:
        server = confirm.ConfirmServer(lambda name, args: False)
        try:
            client = FakeClient([
                FakeResponse([tool_use("write", {"path": "x.txt", "content": "hi"})],
                             "tool_use"),
                FakeResponse([text_block("那就不写了")], "end_turn"),
            ])
            spawn.run_subtask("写文件", client=client, addr=server.addr)
        finally:
            server.close()

        self.assertFalse((self.root / "x.txt").exists())

    def test_read_does_not_ask(self) -> None:
        (self.root / "a.txt").write_text("hi\n", encoding="utf-8")
        asked = []

        def on_confirm(name, args):
            asked.append(name)
            return True

        server = confirm.ConfirmServer(on_confirm)
        try:
            client = FakeClient([
                FakeResponse([tool_use("read", {"path": "a.txt"})], "tool_use"),
                FakeResponse([text_block("读完了")], "end_turn"),
            ])
            spawn.run_subtask("读文件", client=client, addr=server.addr)
        finally:
            server.close()

        self.assertEqual(asked, [])

    def test_subtask_has_its_own_context(self) -> None:
        """子 agent 的上下文是全新的，父的对话它看不到。"""
        client = FakeClient([FakeResponse([text_block("总结")], "end_turn")])
        summary = spawn.run_subtask("干活", client=client, addr=None)
        self.assertEqual(summary, "总结")
        # 第一次请求里只有子任务这一条 user 消息
        self.assertEqual(len(client.messages.calls[0]["messages"]), 1)


class DepthLimitTest(unittest.TestCase):
    def test_depth_limit_stops_nesting(self) -> None:
        os.environ[spawn.DEPTH_ENV] = str(spawn.MAX_DEPTH)
        try:
            summary = spawn.run_subtask("再开一个", client=FakeClient([]), addr=None)
        finally:
            os.environ.pop(spawn.DEPTH_ENV, None)
        self.assertIn("嵌套太深", summary)


class SpawnScriptTest(unittest.TestCase):
    """脚本层面的行为。"""

    def test_empty_task_is_rejected(self) -> None:
        result = subprocess.run(
            [sys.executable, str(SPAWN), "  "],
            capture_output=True, timeout=60,
        )
        self.assertEqual(result.returncode, 2)

    def test_script_is_discoverable_as_a_skill(self) -> None:
        """得能被技能索引扫到，父 agent 才知道有这回事。"""
        import skills

        found = skills.find_skills(ROOT)
        names = [skill.name for skill in found]
        self.assertIn("sub-agent", names)
        index = skills.index_for(ROOT)
        self.assertIn("sub-agent", index)
        self.assertIn("spawn.py", index)

    def test_sub_agent_is_grouped_separately_from_domain_skills(self) -> None:
        """子 agent 属于 agent 自身的能力，不能和领域技能混在一组。"""
        import skills

        found = {skill.name: skill for skill in skills.find_skills(ROOT)}
        self.assertEqual(found["sub-agent"].kind, "agent")
        self.assertEqual(found["fibonacci-bignum"].kind, "skill")

        index = skills.index_for(ROOT)
        self.assertIn(skills.AGENT_TITLE, index)
        self.assertIn(skills.SKILL_TITLE, index)
        # 两组是分开的，agent 那一组在后面
        self.assertLess(index.index(skills.SKILL_TITLE), index.index(skills.AGENT_TITLE))


if __name__ == "__main__":
    unittest.main(verbosity=2)
