"""子 agent 测试：agent 定义、工具白名单、确认通道、深度限制（不联网）。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import agents  # noqa: E402
import agent_runner  # noqa: E402
import confirm  # noqa: E402
import mini_agent  # noqa: E402

RUNNER = ROOT / "src" / "agent_runner.py"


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


def worker_spec(tools=None, prompt="你是一个独立干活的 agent。") -> agents.AgentSpec:
    """造一个 agent 定义（不用读文件）。"""
    return agents.AgentSpec(
        name="test-worker",
        description="测试用",
        prompt=prompt,
        tools=tools if tools is not None else ["read", "write", "edit", "bash"],
    )


class AgentSpecTest(unittest.TestCase):
    """AGENT.md 的解析。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)

    def _write(self, name: str, content: str) -> Path:
        directory = self.root / ".fool" / "agents" / name
        directory.mkdir(parents=True)
        path = directory / "AGENT.md"
        path.write_text(content, encoding="utf-8")
        return path

    def test_parses_frontmatter_and_body(self) -> None:
        path = self._write("demo", """---
name: demo-agent
description: 一个演示用的 agent
tools: read, bash
model: some-model
---

你是一个演示 agent。
第一行正文。
""")
        spec = agents.parse_agent_file(path, self.root)
        self.assertEqual(spec.name, "demo-agent")
        self.assertEqual(spec.description, "一个演示用的 agent")
        self.assertEqual(spec.tools, ["read", "bash"])
        self.assertEqual(spec.model, "some-model")
        self.assertIn("你是一个演示 agent。", spec.prompt)
        self.assertNotIn("---", spec.prompt)

    def test_unknown_tool_is_rejected(self) -> None:
        path = self._write("bad", """---
name: bad
tools: read, rm -rf
---

正文
""")
        with self.assertRaises(ValueError) as caught:
            agents.parse_agent_file(path, self.root)
        self.assertIn("rm -rf", str(caught.exception))

    def test_no_frontmatter_uses_folder_name(self) -> None:
        path = self._write("plain", "就是正文\n")
        spec = agents.parse_agent_file(path, self.root)
        self.assertEqual(spec.name, "plain")
        self.assertEqual(spec.prompt, "就是正文")

    def test_empty_tools_means_all_tools(self) -> None:
        spec = agents.AgentSpec(name="x", tools=[])
        self.assertEqual(spec.allowed_tools(), list(agents.KNOWN_TOOLS))

    def test_find_agents_skips_broken_definitions(self) -> None:
        self._write("good", "---\nname: good\ntools: read\n---\n正文\n")
        self._write("broken", "---\nname: broken\ntools: nope\n---\n正文\n")
        found = agents.find_agents(self.root)
        self.assertEqual([agent.name for agent in found], ["good"])

    def test_find_agent_raises_for_unknown(self) -> None:
        with self.assertRaises(ValueError):
            agents.find_agent("没有这个", self.root)

    def test_repository_definitions_are_discoverable(self) -> None:
        found = agents.find_agents(ROOT)
        names = [agent.name for agent in found]
        self.assertIn("sub-agent", names)
        spec = agents.find_agent("sub-agent", ROOT)
        self.assertTrue(spec.prompt)
        self.assertIn("read", spec.tools)


class ToolWhitelistTest(unittest.TestCase):
    """工具白名单要真的管住：API 不给，模型硬调也不给。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self._original_workspace = mini_agent.WORKSPACE
        mini_agent.WORKSPACE = self.root
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._restore_workspace)

    def _restore_workspace(self) -> None:
        mini_agent.WORKSPACE = self._original_workspace

    def test_only_whitelisted_tools_are_sent_to_api(self) -> None:
        client = FakeClient([FakeResponse([text_block("好")], "end_turn")])
        mini_agent.run_agent(
            "干活", client=client, verbose=False,
            agent=worker_spec(tools=["read"]),
        )
        sent = client.messages.calls[0]["tools"]
        self.assertEqual([tool["name"] for tool in sent], ["read"])

    def test_tool_outside_whitelist_is_refused(self) -> None:
        """模型硬要写文件，白名单只有 read —— 不给执行。"""
        client = FakeClient([
            FakeResponse([tool_use("write", {"path": "x.txt", "content": "hi"})],
                         "tool_use"),
            FakeResponse([text_block("那就不写了")], "end_turn"),
        ])
        mini_agent.run_agent(
            "写文件", client=client, verbose=False,
            agent=worker_spec(tools=["read"]),
        )
        self.assertFalse((self.root / "x.txt").exists())
        result = client.messages.calls[1]["messages"][-1]["content"][0]["content"]
        self.assertIn("不在允许范围内", result)

    def test_whitelisted_tool_still_works(self) -> None:
        (self.root / "a.txt").write_text("hi\n", encoding="utf-8")
        client = FakeClient([
            FakeResponse([tool_use("read", {"path": "a.txt"})], "tool_use"),
            FakeResponse([text_block("读完了")], "end_turn"),
        ])
        mini_agent.run_agent(
            "读文件", client=client, verbose=False,
            agent=worker_spec(tools=["read"]),
        )
        self.assertIn("hi", client.messages.calls[1]["messages"][-1]["content"][0]["content"])

    def test_persona_replaces_identity(self) -> None:
        client = FakeClient([FakeResponse([text_block("好")], "end_turn")])
        mini_agent.run_agent(
            "干活", client=client, verbose=False,
            agent=worker_spec(tools=["read"], prompt="你是一个只会读文件的调研员。"),
        )
        system = client.messages.calls[0]["system"]
        self.assertIn("你是一个只会读文件的调研员。", system)
        self.assertNotIn("你叫「拙愚智能」", system)
        # 工作原则还在
        self.assertIn("先读后改", system)

    def test_agent_model_override(self) -> None:
        client = FakeClient([FakeResponse([text_block("好")], "end_turn")])
        spec = worker_spec()
        spec.model = "some-other-model"
        mini_agent.run_agent("干活", client=client, verbose=False, agent=spec)
        self.assertEqual(client.messages.calls[0]["model"], "some-other-model")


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

    def _run(self, client, addr=None):
        return agent_runner.run_agent_task(
            worker_spec(), "干活", client=client, addr=addr
        )

    def test_write_is_denied_without_channel(self) -> None:
        """没有确认通道时，有副作用的操作一律拒绝。"""
        client = FakeClient([
            FakeResponse([tool_use("write", {"path": "x.txt", "content": "hi"})],
                         "tool_use"),
            FakeResponse([text_block("好")], "end_turn"),
        ])
        summary = self._run(client, addr=None)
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
            summary = self._run(client, addr=server.addr)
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
            self._run(client, addr=server.addr)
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
            self._run(client, addr=server.addr)
        finally:
            server.close()

        self.assertEqual(asked, [])

    def test_subtask_has_its_own_context(self) -> None:
        """子 agent 的上下文是全新的，父的对话它看不到。"""
        client = FakeClient([FakeResponse([text_block("总结")], "end_turn")])
        summary = self._run(client)
        self.assertEqual(summary, "总结")
        self.assertEqual(len(client.messages.calls[0]["messages"]), 1)


class DepthLimitTest(unittest.TestCase):
    def test_depth_limit_stops_nesting(self) -> None:
        os.environ[agent_runner.DEPTH_ENV] = str(agent_runner.MAX_DEPTH)
        try:
            summary = agent_runner.run_agent_task(
                worker_spec(), "再开一个", client=FakeClient([]), addr=None
            )
        finally:
            os.environ.pop(agent_runner.DEPTH_ENV, None)
        self.assertIn("嵌套太深", summary)


class RunnerCliTest(unittest.TestCase):
    """启动器的命令行行为。"""

    def test_missing_arguments_show_help(self) -> None:
        result = subprocess.run(
            [sys.executable, str(RUNNER)], capture_output=True, timeout=60,
        )
        self.assertEqual(result.returncode, 2)

    def test_list_shows_definitions(self) -> None:
        result = subprocess.run(
            [sys.executable, str(RUNNER), "--list"],
            capture_output=True, timeout=60, cwd=str(ROOT),
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("sub-agent", result.stdout.decode("utf-8"))

    def test_unknown_agent_is_reported(self) -> None:
        result = subprocess.run(
            [sys.executable, str(RUNNER), "没有这个", "干活"],
            capture_output=True, timeout=60, cwd=str(ROOT),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("没有名为", result.stderr.decode("utf-8"))


class IndexTest(unittest.TestCase):
    def test_skill_agent_is_discoverable_and_skill_aware(self) -> None:
        spec = agents.find_agent("math-operations", ROOT)
        self.assertIn("SKILL.md", spec.prompt)
        self.assertIn("fibonacci-bignum", spec.prompt)
        self.assertIn("斐波那契", spec.description)
        self.assertIn("bash", spec.allowed_tools())

        prompt = mini_agent.build_system_prompt(
            ROOT, persona=spec.prompt, tool_names=spec.allowed_tools()
        )
        self.assertIn("技能", prompt)

    def test_delegate_note_is_in_parent_prompt(self) -> None:
        prompt = mini_agent.build_system_prompt(ROOT)
        self.assertIn(agents.AGENT_TITLE, prompt)
        self.assertIn("delegate", prompt)

    def test_delegate_note_is_absent_for_subagents(self) -> None:
        spec = agents.find_agent("sub-agent", ROOT)
        prompt = mini_agent.build_system_prompt(
            ROOT, persona=spec.prompt, tool_names=spec.allowed_tools()
        )
        self.assertNotIn(agents.AGENT_TITLE, prompt)


class DispatchTest(unittest.TestCase):
    """父 agent 自动派活：delegate 工具，子 agent 拿不到。"""

    def setUp(self) -> None:
        # run_agent 用 mini_agent.WORKSPACE 找 .fool/agents，固定到仓库根，
        # 免得从别的目录跑测试时找不到 agent 定义。
        self._original_workspace = mini_agent.WORKSPACE
        mini_agent.WORKSPACE = ROOT
        self.addCleanup(self._restore_workspace)

    def _restore_workspace(self) -> None:
        mini_agent.WORKSPACE = self._original_workspace

    def _names(self, tools):
        return [tool["name"] for tool in tools]

    def test_parent_tools_include_delegate_with_roster(self) -> None:
        specs = agents.find_agents(ROOT)
        allowed = set(mini_agent.ALL_TOOL_NAMES) | {mini_agent.DELEGATE_TOOL}
        tools = mini_agent.build_api_tools(allowed, specs)
        by_name = {tool["name"]: tool for tool in tools}
        self.assertIn("delegate", by_name)
        description = by_name["delegate"]["description"]
        for spec in specs:
            self.assertIn(spec.name, description)
            self.assertIn(spec.description, description)

    def test_subagent_tools_have_no_delegate(self) -> None:
        spec = agents.find_agent("sub-agent", ROOT)
        tools = mini_agent.build_api_tools(spec.allowed_tools(), [])
        self.assertNotIn("delegate", self._names(tools))
        self.assertEqual(sorted(self._names(tools)),
                         ["bash", "edit", "read", "write"])

    def test_agent_allowlist_rejects_delegate(self) -> None:
        """delegate 是父 agent 独占的，AGENT.md 里写它会报错。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name) / '.fool' / 'agents' / 'bad'
        directory.mkdir(parents=True)
        manifest = directory / "AGENT.md"
        manifest.write_text(
            "---\nname: bad\ntools: read, delegate\n---\n正文\n",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError) as caught:
            agents.parse_agent_file(manifest, Path(tmp.name))
        self.assertIn("delegate", str(caught.exception))

    def test_agent_runner_emits_json_events(self) -> None:
        """子进程在 --json-events 下吐的 JSON 行，delegate 能原样解析。"""
        import io as _file_io
        import json as _json
        from contextlib import redirect_stderr

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        (root / "a.txt").write_text("hi\n", encoding="utf-8")
        mini_agent.WORKSPACE = root

        spec = agents.AgentSpec(
            name="worker", description="测试用", prompt="你是一个 worker。",
            tools=["read"],
        )
        client = FakeClient([
            FakeResponse([tool_use("read", {"path": "a.txt"})], "tool_use"),
            FakeResponse([text_block("done")], "end_turn"),
        ])

        buffer = _file_io.StringIO()
        with redirect_stderr(buffer):
            summary = agent_runner.run_agent_task(
                spec, "读文件", client=client, json_events=True
            )

        prefix = mini_agent.delegate.EVENT_PREFIX
        events = [
            _json.loads(line[len(prefix):])
            for line in buffer.getvalue().splitlines()
            if line.startswith(prefix)
        ]
        self.assertEqual([event["type"] for event in events], ["tool_call", "tool_result"])
        self.assertEqual(events[0]["name"], "read")
        self.assertIn("hi", events[1]["output"])
        self.assertEqual(summary, "done")

    def test_delegate_run_reports_unknown_agent(self) -> None:
        result = mini_agent.delegate.run("干活", "没有这个", ROOT)
        self.assertIn("没有名为", result)
        self.assertIn("sub-agent", result)

    def test_delegate_streams_structured_events(self) -> None:
        """子 agent 的每一步以结构化事件实时回调，而不是等进程结束才看到。"""
        from unittest import mock
        import io as _file_io
        import json as _json

        class FakeStreams:
            def __init__(self, data: bytes) -> None:
                self._buf = _file_io.BytesIO(data)

            def read(self) -> bytes:
                return self._buf.read()

            def readline(self) -> bytes:
                return self._buf.readline()

            def close(self) -> None:
                pass

        events = [
            {"type": "tool_call", "id": "t1", "name": "read", "input": {"path": "x"}},
            {"type": "tool_denied", "id": "t2", "name": "bash"},
        ]
        stderr_text = "".join(
            mini_agent.delegate.EVENT_PREFIX
            + _json.dumps(event, ensure_ascii=False)
            + "\n"
            for event in events
        ) + "[子 agent] 普通提示\n"

        class FakeProc:
            def __init__(self) -> None:
                self.stdout = FakeStreams(b"conclusion\n")
                self.stderr = FakeStreams(stderr_text.encode("utf-8"))
                self.returncode = 0

            def wait(self, timeout=None):
                return self.returncode

            def poll(self):
                return self.returncode

        seen = {}

        def fake_popen(argv, **kwargs):
            seen["argv"] = argv
            return FakeProc()

        received = []
        with mock.patch.object(mini_agent.delegate.subprocess, "Popen", fake_popen):
            result = mini_agent.delegate.run(
                "干活", "sub-agent", ROOT, on_event=received.append
            )

        self.assertIn("--json-events", seen["argv"])
        self.assertEqual(
            [event["type"] for event in received],
            ["tool_call", "tool_denied", "log"],
        )
        self.assertIn("conclusion", result)
        self.assertIn("用户拒绝执行 bash", result)
        self.assertIn("普通提示", result)

    def test_delegate_run_rejects_empty_task(self) -> None:
        result = mini_agent.delegate.run("", "sub-agent", ROOT)
        self.assertIn("任务描述是空的", result)

    def test_parent_loop_routes_delegate_tool(self) -> None:
        """父 loop 里调 delegate → 走到 delegate.run，把结论回给模型。"""
        from unittest import mock

        client = FakeClient([
            FakeResponse(
                [tool_use("delegate", {"agent": "sub-agent", "task": "调研"})],
                "tool_use",
            ),
            FakeResponse([text_block("收到")], "end_turn"),
        ])
        with mock.patch.object(
            mini_agent.delegate, "run", return_value="子 agent 的结论"
        ) as run:
            summary = mini_agent.run_agent("派活", client=client, verbose=False)

        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs['agent'], 'sub-agent')
        tool_result = client.messages.calls[1]["messages"][-1]["content"][0]
        self.assertEqual(tool_result["content"], "子 agent 的结论")
        self.assertIn("收到", summary)

    def test_subagent_loop_never_gets_delegate(self) -> None:
        spec = agents.find_agent("sub-agent", ROOT)
        client = FakeClient([FakeResponse([text_block("好")], "end_turn")])
        mini_agent.run_agent("干活", client=client, verbose=False, agent=spec)
        sent = [tool["name"] for tool in client.messages.calls[0]["tools"]]
        self.assertNotIn("delegate", sent)


if __name__ == "__main__":
    unittest.main(verbosity=2)
