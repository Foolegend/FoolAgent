"""语音播报测试：配置、文本整理、引擎选择、命令构造与播报分发（不出声）。"""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import tempfile
import time
import unittest
import wave
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import mini_agent  # noqa: E402
import speech  # noqa: E402


def fake_which(names):
    names = set(names)

    def find(name):
        return f"/usr/bin/{name}" if name in names else None

    return find


class FakeStdin:
    def __init__(self):
        self.data = b""
        self.closed = False

    def write(self, data):
        self.data += data

    def close(self):
        self.closed = True


class FakeProcess:
    def __init__(self, command):
        self.command = command
        self.returncode = None
        self.terminated = False
        self.stdin = FakeStdin()

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout=None):
        time.sleep(0.01)
        return self.returncode


class SpeechConfigTest(unittest.TestCase):
    def test_missing_voice_json_uses_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"FOOL_TTS": ""}):
                config = speech.load_speech_config(tmp)
            self.assertIsNone(config["error"])
            self.assertTrue(config["enabled"])
            self.assertEqual(config["engine"], "auto")
            self.assertEqual(config["maxChars"], speech.DEFAULT_MAX_CHARS)
            self.assertEqual(config["voice"], "")
            self.assertEqual(
                config["sherpa"]["modelDir"],
                str(Path(tmp) / "voice" / "models" / "vits-zh-theresa"),
            )
            self.assertEqual(
                config["sherpa"]["runtimeDir"],
                str(Path(tmp) / "voice" / "runtime"),
            )
            self.assertTrue(config["sherpa"]["download"])

    def test_tts_section_is_parsed(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "voice.json").write_text(json.dumps({
                "language": "zh",
                "tts": {
                    "enabled": False,
                    "engine": "SPD",
                    "voice": "female1",
                    "max_chars": 120,
                },
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, {"FOOL_TTS": ""}):
                config = speech.load_speech_config(tmp)
            self.assertFalse(config["enabled"])
            self.assertEqual(config["engine"], "spd")
            self.assertEqual(config["voice"], "female1")
            self.assertEqual(config["language"], "zh")
            self.assertEqual(config["maxChars"], 120)

    def test_sherpa_section_is_parsed(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "voice.json").write_text(json.dumps({
                "tts": {
                    "engine": "sherpa",
                    "sherpa": {
                        "model_dir": "~/tts-model",
                        "runtime_dir": "~/tts-runtime",
                        "num_threads": 4,
                        "speed": 1.4,
                        "sid": 2,
                        "download": False,
                    },
                },
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, {"FOOL_TTS": ""}):
                config = speech.load_speech_config(tmp)
            self.assertEqual(config["engine"], "sherpa")
            self.assertEqual(
                config["sherpa"]["modelDir"], str(Path.home() / "tts-model")
            )
            self.assertEqual(
                config["sherpa"]["runtimeDir"], str(Path.home() / "tts-runtime")
            )
            self.assertEqual(config["sherpa"]["numThreads"], 4)
            self.assertAlmostEqual(config["sherpa"]["speed"], 1.4)
            self.assertEqual(config["sherpa"]["sid"], 2)
            self.assertFalse(config["sherpa"]["download"])

    def test_env_override_turns_speech_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"FOOL_TTS": "0"}):
                config = speech.load_speech_config(tmp)
            self.assertFalse(config["enabled"])

    def test_bad_voice_json_reports_error_with_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "voice.json").write_text("{bad", encoding="utf-8")
            with mock.patch.dict(os.environ, {"FOOL_TTS": ""}):
                config = speech.load_speech_config(tmp)
            self.assertIn("失败", config["error"])
            self.assertTrue(config["enabled"])


class PrepareTextTest(unittest.TestCase):
    def test_markdown_is_flattened_for_speech(self):
        text = speech.prepare_text(
            "## 标题\n\n- **重点** 看 `foo()`\n"
            "> 引用\n\n```python\nprint('x')\n```\n[文档](https://example.test)"
        )
        self.assertIn("标题", text)
        self.assertIn("重点", text)
        self.assertIn("foo()", text)
        self.assertIn("文档", text)
        self.assertNotIn("##", text)
        self.assertNotIn("**", text)
        self.assertNotIn("print('x')", text)
        self.assertNotIn("https://", text)

    def test_long_text_is_truncated(self):
        text = speech.prepare_text("字" * 100, max_chars=20)
        self.assertTrue(text.endswith("……"))
        self.assertEqual(len(text), 22)

    def test_text_is_not_truncated_by_default(self):
        text = speech.prepare_text("字" * 1000)
        self.assertEqual(text, "字" * 1000)


class EngineSelectionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = self._tmp.name

    def config(self, tts):
        return speech.normalize_speech_config({"tts": tts}, self.home)

    def system_config(self):
        """关闭下载时的 auto 配置，用来测试系统引擎回退顺序。"""
        return self.config({
            "engine": "auto", "sherpa": {"download": False}
        })

    def test_linux_auto_prefers_sherpa_when_download_allowed(self):
        config = self.config({"engine": "auto"})
        engine = speech.resolve_engine(
            config,
            platform_name="linux",
            which=fake_which({"espeak-ng", "spd-say"}),
        )
        self.assertEqual(engine, "sherpa")

    def test_explicit_sherpa_is_selected(self):
        config = self.config({"engine": "sherpa"})
        self.assertEqual(
            speech.resolve_engine(config, platform_name="linux", which=fake_which(set())),
            "sherpa",
        )

    def test_linux_prefers_espeak_over_spd(self):
        config = self.system_config()
        engine = speech.resolve_engine(
            config,
            platform_name="linux",
            which=fake_which({"espeak-ng", "spd-say"}),
        )
        self.assertEqual(engine, "espeak")

    def test_linux_falls_back_to_spd_say(self):
        config = self.system_config()
        engine = speech.resolve_engine(
            config,
            platform_name="linux",
            which=fake_which({"spd-say"}),
        )
        self.assertEqual(engine, "spd")

    def test_macos_uses_say(self):
        config = self.config({"engine": "auto"})
        engine = speech.resolve_engine(
            config,
            platform_name="darwin",
            which=fake_which({"say"}),
        )
        self.assertEqual(engine, "say")

    def test_windows_uses_sapi(self):
        config = self.config({"engine": "auto"})
        engine = speech.resolve_engine(
            config,
            platform_name="win32",
            which=fake_which({"powershell.exe"}),
        )
        self.assertEqual(engine, "sapi")

    def test_installed_sherpa_model_is_preferred(self):
        config = self.config({"engine": "auto"})
        root = Path(config["sherpa"]["modelDir"])
        for rel in speech.SHERPA_TTS_FILES:
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"x")
        python_dir = Path(config["sherpa"]["runtimeDir"]) / "python" / "sherpa_onnx"
        (python_dir / "lib").mkdir(parents=True, exist_ok=True)
        (python_dir / "__init__.py").write_text("# mock\n", encoding="utf-8")
        (python_dir / "lib" / "_sherpa_onnx.so").write_bytes(b"x")
        engine = speech.resolve_engine(
            config,
            platform_name="win32",
            which=fake_which({"powershell.exe"}),
        )
        self.assertEqual(engine, "sherpa")

    def test_explicit_engine_must_be_available(self):
        config = self.config({"engine": "say"})
        engine = speech.resolve_engine(
            config,
            platform_name="linux",
            which=fake_which({"say", "spd-say"}),
        )
        self.assertIsNone(engine)

    def test_no_engine_available(self):
        config = self.system_config()
        self.assertIsNone(
            speech.resolve_engine(config, platform_name="linux", which=fake_which(set()))
        )


class CommandBuildTest(unittest.TestCase):
    def test_spd_say_uses_stdin_pipe(self):
        cmd, data = speech.build_command(
            "spd",
            "你好",
            {"language": "zh", "voice": "female1"},
            which=fake_which({"spd-say"}),
        )
        self.assertEqual(
            cmd, ["/usr/bin/spd-say", "-w", "-e", "-y", "female1", "-l", "zh"]
        )
        self.assertEqual(data, "你好".encode("utf-8"))

    def test_espeak_reads_text_from_stdin(self):
        cmd, data = speech.build_command(
            "espeak",
            "你好",
            {"language": "zh"},
            which=fake_which({"espeak-ng", "espeak"}),
        )
        self.assertEqual(cmd, ["/usr/bin/espeak-ng", "-v", "zh", "--stdin"])
        self.assertEqual(data, "你好".encode("utf-8"))

    def test_say_passes_voice_and_text(self):
        cmd, data = speech.build_command(
            "say",
            "你好",
            {"voice": "Tingting"},
            which=fake_which({"say"}),
        )
        self.assertEqual(cmd, ["/usr/bin/say", "-v", "Tingting", "你好"])
        self.assertIsNone(data)

    def test_sapi_encodes_utf8_base64(self):
        cmd, data = speech.build_command(
            "sapi",
            "你好",
            {"voice": "Huihui"},
            which=fake_which({"powershell.exe"}),
        )
        self.assertEqual(cmd[0], "/usr/bin/powershell.exe")
        self.assertIn("System.Speech", cmd[-1])
        self.assertIn("SelectVoice('Huihui')", cmd[-1])
        encoded = base64.b64encode("你好".encode("utf-8")).decode("ascii")
        self.assertIn(encoded, cmd[-1])
        self.assertIsNone(data)


class SpeakTextTest(unittest.TestCase):
    def setUp(self):
        speech.stop_speaking()
        self.config = speech.normalize_speech_config({"tts": {"engine": "spd"}})

    def tearDown(self):
        speech.stop_speaking()

    def test_disabled_does_not_spawn(self):
        spawned = []

        def popen(*args, **kwargs):
            spawned.append(args)
            raise AssertionError("不应该启动子进程")

        result = speech.speak_text(
            "你好",
            {**self.config, "enabled": False},
            platform_name="linux",
            which=fake_which({"spd-say"}),
            popen=popen,
        )
        self.assertFalse(result)
        self.assertEqual(spawned, [])

    def test_unavailable_engine_returns_false(self):
        result = speech.speak_text(
            "你好",
            self.config,
            platform_name="linux",
            which=fake_which(set()),
            popen=lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应启动")),
        )
        self.assertFalse(result)

    def test_speaks_text_and_feeds_stdin(self):
        processes = []

        def popen(command, **kwargs):
            process = FakeProcess(command)
            processes.append(process)
            return process

        result = speech.speak_text(
            "**你好**",
            self.config,
            platform_name="linux",
            which=fake_which({"spd-say"}),
            popen=popen,
        )
        self.assertTrue(result)
        self.assertEqual(len(processes), 1)
        self.assertEqual(processes[0].command[0], "/usr/bin/spd-say")
        self.assertEqual(processes[0].stdin.data, "你好".encode("utf-8"))
        self.assertTrue(processes[0].stdin.closed)

    def test_new_speech_stops_previous(self):
        processes = []

        def popen(command, **kwargs):
            process = FakeProcess(command)
            processes.append(process)
            return process

        kwargs = {
            "config": self.config,
            "platform_name": "linux",
            "which": fake_which({"spd-say"}),
            "popen": popen,
        }
        self.assertTrue(speech.speak_text("第一句", **kwargs))
        self.assertTrue(speech.speak_text("第二句", **kwargs))
        self.assertEqual(len(processes), 2)
        self.assertTrue(processes[0].terminated)

    def test_blocking_waits_for_process(self):
        processes = []

        def popen(command, **kwargs):
            process = FakeProcess(command)
            processes.append(process)
            return process

        result = speech.speak_text(
            "你好",
            self.config,
            blocking=True,
            platform_name="linux",
            which=fake_which({"spd-say"}),
            popen=popen,
        )
        self.assertTrue(result)
        self.assertEqual(len(processes), 1)

    def test_sherpa_synthesizes_then_plays_and_cleans_wav(self):
        config = speech.normalize_speech_config({
            "tts": {"engine": "sherpa", "sherpa": {"download": False}}
        })
        captured = {}

        def fake_synth(text, cfg, options):
            fd, path = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            with open(path, "wb") as handle:
                handle.write(b"RIFF0000WAVE")
            captured["wav"] = path
            captured["text"] = text
            return path

        processes = []

        def popen(command, **kwargs):
            process = FakeProcess(command)
            processes.append(process)
            return process

        with mock.patch.object(speech, "synthesize_sherpa_wav", side_effect=fake_synth):
            ok = speech.speak_text(
                "**你好**",
                config,
                blocking=True,
                platform_name="linux",
                which=fake_which({"aplay"}),
                popen=popen,
            )
        self.assertTrue(ok)
        self.assertEqual(processes[0].command[0], "/usr/bin/aplay")
        self.assertIn(captured["wav"], processes[0].command)
        self.assertEqual(captured["text"], "你好")
        self.assertFalse(os.path.exists(captured["wav"]))

    def test_sherpa_failure_falls_back_to_system_engine(self):
        config = speech.normalize_speech_config({
            "tts": {"engine": "sherpa", "sherpa": {"download": False}}
        })
        processes = []
        statuses = []

        def popen(command, **kwargs):
            process = FakeProcess(command)
            processes.append(process)
            return process

        with mock.patch.object(
            speech, "synthesize_sherpa_wav", side_effect=RuntimeError("下载失败")
        ):
            ok = speech.speak_text(
                "你好",
                config,
                platform_name="linux",
                which=fake_which({"aplay", "spd-say"}),
                popen=popen,
                on_status=statuses.append,
            )
        self.assertTrue(ok)
        self.assertEqual(processes[0].command[0], "/usr/bin/spd-say")
        self.assertTrue(any("改用系统语音" in text for text in statuses))

    def test_playback_command_selects_platform_player(self):
        cmd, data = speech._playback_command(
            "/tmp/a.wav", "linux", fake_which({"aplay"})
        )
        self.assertEqual(cmd, ["/usr/bin/aplay", "-q", "/tmp/a.wav"])
        self.assertIsNone(data)
        cmd, _ = speech._playback_command(
            "/tmp/a.wav", "darwin", fake_which({"afplay"})
        )
        self.assertEqual(cmd, ["/usr/bin/afplay", "/tmp/a.wav"])
        cmd, _ = speech._playback_command(
            "/tmp/a.wav", "win32", fake_which({"powershell.exe"})
        )
        self.assertIn("SoundPlayer", cmd[-1])

    def test_write_wav_from_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out.wav")
            speech._write_wav(path, [0.0, 0.5, -0.5], 22050)
            with wave.open(path, "rb") as wf:
                self.assertEqual(wf.getframerate(), 22050)
                self.assertEqual(wf.getnframes(), 3)

    def test_sherpa_model_files_are_downloaded_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = speech.normalize_speech_config({}, tmp)
            downloads = []

            def fake_download(urls, dest, options=None):
                downloads.append((urls, dest))
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(b"data")

            with mock.patch.object(
                speech.voice_core, "download_file", side_effect=fake_download
            ):
                prepared = speech.ensure_sherpa_tts_model(config["sherpa"])
            self.assertEqual(len(downloads), len(speech.SHERPA_TTS_FILES))
            self.assertTrue(Path(prepared["modelPath"]).exists())
            self.assertTrue(Path(prepared["dictDir"]).is_dir())
            self.assertIn("phone.fst", prepared["ruleFsts"])
            self.assertFalse(speech.has_sherpa_tts_model({
                "modelDir": str(Path(tmp) / "empty")
            }))


class CliEnabledTest(unittest.TestCase):
    def test_requires_tty_and_config_enabled(self):
        config = speech.normalize_speech_config({"tts": {"enabled": True}})
        with mock.patch.object(speech.sys, "stdout", SimpleNamespace(isatty=lambda: False)):
            self.assertFalse(speech.cli_enabled(config))
        with mock.patch.object(speech.sys, "stdout", SimpleNamespace(isatty=lambda: True)):
            self.assertTrue(speech.cli_enabled(config))
        with mock.patch.object(speech.sys, "stdout", SimpleNamespace(isatty=lambda: True)):
            self.assertFalse(
                speech.cli_enabled({**config, "enabled": False})
            )


class FakeResponse:
    def __init__(self, content, stop_reason="end_turn"):
        self.content = content
        self.stop_reason = stop_reason


class FakeClient:
    def __init__(self, reply):
        self._reply = reply
        self.calls = []

        class Messages:
            def __init__(self, owner):
                self.owner = owner

            def create(self, **kwargs):
                self.owner.calls.append(kwargs)
                return FakeResponse([{"type": "text", "text": self.owner._reply}])

        self.messages = Messages(self)


class InteractiveSpeechTest(unittest.TestCase):
    def test_speak_command_toggles_without_engine(self):
        with mock.patch("builtins.input", side_effect=["/speak", "/speak", "/exit"]):
            with mock.patch.object(mini_agent.speech, "resolve_engine", return_value=None):
                with redirect_stdout(io.StringIO()) as out:
                    mini_agent.interactive(client=object(), verbose=False)
        text = out.getvalue()
        self.assertIn("语音播报已关闭", text)
        self.assertIn("没有找到可用的语音引擎", text)

    def test_final_reply_is_sent_to_speech(self):
        client = FakeClient("回答内容")
        with mock.patch("builtins.input", side_effect=["你好", "/exit"]):
            with mock.patch.object(mini_agent.speech, "resolve_engine", return_value="spd"):
                with mock.patch.object(mini_agent.speech, "cli_enabled", return_value=True):
                    with mock.patch.object(mini_agent.speech, "speak_text") as speak:
                        with redirect_stdout(io.StringIO()):
                            mini_agent.interactive(client=client, verbose=False)
        speak.assert_called_once()
        self.assertEqual(speak.call_args.args[0], "回答内容")


if __name__ == "__main__":
    unittest.main(verbosity=2)
