"""语音输入后端测试：配置、引擎选择、下载、WAV 解析和识别分发（不联网）。"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import unittest
import wave
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import voice  # noqa: E402


def make_wav_bytes(seconds: float = 0.1, rate: int = 16000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        frames = int(seconds * rate)
        wf.writeframes(b"".join(
            int(12000 * (i % 2 * 2 - 1)).to_bytes(2, "little", signed=True)
            for i in range(frames)
        ))
    return buffer.getvalue()


class LocalServer:
    """测试用的本地 HTTP 服务：记录请求、按路径返回内容。"""

    def __init__(self, routes=None, post_response=None):
        self.routes = routes or {}
        self.requests = []
        self.post_response = post_response
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                owner.requests.append(("GET", self.path, self.headers, b""))
                body = owner.routes.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                owner.requests.append(("POST", self.path, self.headers, body))
                status, payload = owner.post_response or (200, {"text": ""})
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class VoiceConfigTest(unittest.TestCase):
    def test_missing_voice_json_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = voice.load_voice_config(tmp)
            self.assertIsNone(config["error"])
            self.assertIsNone(config["asr"])
            self.assertEqual(config["engine"], "auto")
            self.assertEqual(config["language"], "")
            self.assertTrue(config["sherpa"]["download"])
            self.assertEqual(
                config["sherpa"]["modelDir"],
                str(Path(tmp) / "voice" / "models" / "sense-voice"),
            )
            self.assertEqual(
                config["sherpa"]["runtimeDir"],
                str(Path(tmp) / "voice" / "runtime"),
            )

    def test_bad_voice_json_reports_error_with_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "voice.json").write_text("{bad", encoding="utf-8")
            config = voice.load_voice_config(tmp)
            self.assertIn("失败", config["error"])
            self.assertEqual(config["engine"], "auto")

    def test_voice_json_aliases_and_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "voice.json").write_text(json.dumps({
                "language": "zh",
                "engine": "WHISPER",
                "asr": {
                    "base_url": "https://example.test/v1/audio/transcriptions",
                    "api_key": "k",
                    "model": "",
                    "language": "en-US",
                },
                "sherpa": {
                    "model_dir": "~/m",
                    "runtime_dir": "~/r",
                    "num_threads": 6,
                    "download": False,
                    "model_url": "https://example.test/model",
                },
            }), encoding="utf-8")
            config = voice.load_voice_config(tmp)
            self.assertIsNone(config["error"])
            self.assertEqual(config["engine"], "whisper")
            self.assertEqual(config["asr"]["baseUrl"],
                             "https://example.test/v1/audio/transcriptions")
            self.assertEqual(config["asr"]["apiKey"], "k")
            self.assertEqual(config["asr"]["model"], "whisper-1")
            self.assertEqual(config["asr"]["language"], "en-US")
            self.assertEqual(config["sherpa"]["modelDir"], str(Path.home() / "m"))
            self.assertEqual(config["sherpa"]["runtimeDir"], str(Path.home() / "r"))
            self.assertEqual(config["sherpa"]["numThreads"], 6)
            self.assertFalse(config["sherpa"]["download"])
            self.assertEqual(config["sherpa"]["modelUrl"],
                             "https://example.test/model")

    def test_config_home_respects_env(self):
        with mock.patch.dict("os.environ", {"FOOL_CONFIG_DIR": "/tmp/fool-cfg"}):
            self.assertEqual(voice.config_home_path(), "/tmp/fool-cfg")


class VoiceEngineTest(unittest.TestCase):
    def _sherpa_ready_config(self, tmp: str):
        config = voice.normalize_voice_config({}, tmp)
        model_dir = Path(config["sherpa"]["modelDir"])
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "model.int8.onnx").write_bytes(b"model")
        (model_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")
        runtime = Path(config["sherpa"]["runtimeDir"])
        pkg = runtime / "python" / "sherpa_onnx"
        (pkg / "lib").mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("#", encoding="utf-8")
        (pkg / "lib" / "_sherpa_onnx.so").write_bytes(b"so")
        return config

    def test_auto_prefers_ready_sherpa(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(voice, "_system_has_sherpa", return_value=False):
            config = self._sherpa_ready_config(tmp)
            self.assertEqual(voice.resolve_voice_engine(config), "sherpa")
            self.assertFalse(voice.voice_needs_download(config))

    def test_auto_prefers_asr_before_download(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(voice, "_system_has_sherpa", return_value=False):
            config = voice.normalize_voice_config({
                "asr": {"baseUrl": "http://x", "apiKey": "k"},
            }, tmp)
            self.assertEqual(voice.resolve_voice_engine(config), "whisper")
            self.assertFalse(voice.voice_needs_download(config))

    def test_auto_plans_sherpa_download_when_no_asr(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(voice, "_system_has_sherpa", return_value=False):
            config = voice.normalize_voice_config({}, tmp)
            self.assertEqual(voice.resolve_voice_engine(config), "sherpa")
            self.assertTrue(voice.voice_needs_download(config))

    def test_explicit_engine_wins(self):
        config = voice.normalize_voice_config({
            "engine": "sapi",
            "asr": {"baseUrl": "http://x", "apiKey": "k"},
        }, "/tmp/x")
        self.assertEqual(voice.resolve_voice_engine(config), "sapi")

    def test_normalize_sherpa_language(self):
        self.assertEqual(voice.normalize_sherpa_language(""), "auto")
        self.assertEqual(voice.normalize_sherpa_language("zh-CN"), "zh")
        self.assertEqual(voice.normalize_sherpa_language("yue_HK"), "yue")
        self.assertEqual(voice.normalize_sherpa_language("en-US"), "en")
        self.assertEqual(voice.normalize_sherpa_language("fr"), "auto")


class VoiceApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wav = Path(self.tmp.name) / "input.wav"
        self.wav.write_bytes(make_wav_bytes())

    def test_whisper_endpoint_normalization(self):
        self.assertEqual(
            voice.whisper_endpoint("https://api.test/v1/"),
            "https://api.test/v1/audio/transcriptions",
        )
        self.assertEqual(
            voice.whisper_endpoint("https://api.test/v1/audio/transcriptions"),
            "https://api.test/v1/audio/transcriptions",
        )
        with self.assertRaises(ValueError):
            voice.whisper_endpoint(" ")

    def test_transcribe_via_api_posts_multipart(self):
        server = LocalServer(post_response=(200, {"text": " 你好世界 "}))
        self.addCleanup(server.close)
        text = voice.transcribe_via_api(str(self.wav), {
            "baseUrl": server.base + "/v1",
            "apiKey": "sk-test",
            "model": "whisper-1",
            "language": "zh",
        })
        self.assertEqual(text, "你好世界")
        method, path, headers, body = server.requests[0]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/v1/audio/transcriptions")
        self.assertEqual(headers.get("Authorization"), "Bearer sk-test")
        self.assertTrue(headers.get("Content-Type").startswith(
            "multipart/form-data; boundary="
        ))
        self.assertIn(b'name="model"', body)
        self.assertIn(b"whisper-1", body)
        self.assertIn(b'name="language"', body)
        self.assertIn(b"zh", body)
        self.assertIn(b'filename="audio.wav"', body)
        self.assertIn(self.wav.read_bytes(), body)

    def test_transcribe_via_api_reports_http_error(self):
        server = LocalServer(post_response=(401, {"error": "bad key"}))
        self.addCleanup(server.close)
        with self.assertRaises(RuntimeError) as caught:
            voice.transcribe_via_api(str(self.wav), {
                "baseUrl": server.base,
                "apiKey": "k",
                "model": "whisper-1",
            })
        self.assertIn("ASR 请求失败（401）", str(caught.exception))
        self.assertIn("bad key", str(caught.exception))


class VoiceDownloadTest(unittest.TestCase):
    def test_select_wheel_url_matches_python_and_platform(self):
        files = [
            {"filename": "sherpa_onnx-2.0.4-cp313-cp313-manylinux2014_x86_64.whl",
             "url": "cp313"},
            {"filename": "sherpa_onnx-2.0.4-cp314-cp314-android_24_x86_64.whl",
             "url": "android"},
            {"filename": "sherpa_onnx-2.0.4-cp314-cp314-manylinux2014_x86_64.whl",
             "url": "linux-x64"},
            {"filename": "sherpa_onnx-2.0.4-cp314-cp314-win_amd64.whl",
             "url": "win-x64"},
        ]
        self.assertEqual(
            voice.select_wheel_url(
                files, "2.0.4",
                {"python_tag": "cp314", "system": "linux", "machine": "x86_64"},
            ),
            "linux-x64",
        )
        self.assertEqual(
            voice.select_wheel_url(
                files, "2.0.4",
                {"python_tag": "cp314", "system": "win32", "machine": "AMD64"},
            ),
            "win-x64",
        )

    def test_select_wheel_url_supports_py3_core_wheel(self):
        files = [
            {"filename": "sherpa_onnx_core-2.0.4-py3-none-manylinux2014_x86_64.whl",
             "url": "core-linux"},
            {"filename": "sherpa_onnx_core-2.0.4-py3-none-macosx_11_0_arm64.whl",
             "url": "core-mac"},
        ]
        self.assertEqual(
            voice.select_wheel_url(
                files, "2.0.4",
                {"python_tag": "cp314", "system": "linux", "machine": "x86_64"},
            ),
            "core-linux",
        )
        self.assertEqual(
            voice.select_wheel_url(
                files, "2.0.4",
                {"python_tag": "cp314", "system": "darwin", "machine": "arm64"},
            ),
            "core-mac",
        )

    def test_download_model_and_tokens_with_progress(self):
        model = b"MODEL" * 100
        tokens = b"token 0\n"
        server = LocalServer(routes={
            "/model.int8.onnx": model,
            "/tokens.txt": tokens,
        })
        self.addCleanup(server.close)
        with tempfile.TemporaryDirectory() as tmp:
            config = voice.normalize_voice_config({
                "sherpa": {
                    "modelUrl": server.base + "/model.int8.onnx",
                    "tokensUrl": server.base + "/tokens.txt",
                },
            }, tmp)
            statuses = []
            progress = []
            result = voice.ensure_sherpa_model(
                config["sherpa"],
                {
                    "on_status": statuses.append,
                    "on_progress": progress.append,
                },
            )
            self.assertEqual(Path(result["modelPath"]).read_bytes(), model)
            self.assertEqual(Path(result["tokensPath"]).read_bytes(), tokens)
            self.assertTrue(any("SenseVoice 模型" in s for s in statuses))
            self.assertTrue(any("词表" in s for s in statuses))
            self.assertTrue(any(p.get("message", "").startswith(
                "正在下载 SenseVoice 模型"
            ) for p in progress))
            self.assertTrue(any(p.get("done") for p in progress))

    def test_ensure_runtime_downloads_extracts_and_rejects_traversal(self):
        def make_wheel(entries):
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as bundle:
                for name, content in entries.items():
                    bundle.writestr(name, content)
            return buffer.getvalue()

        package_wheel = make_wheel({
            "sherpa_onnx/__init__.py": b"# package",
            "sherpa_onnx/lib/_sherpa_onnx.so": b"binary",
            "../evil.txt": b"nope",
        })
        core_wheel = make_wheel({
            "sherpa_onnx.libs/libonnxruntime.so": b"core",
        })
        server = LocalServer(routes={
            "/sherpa-onnx.whl": package_wheel,
            "/sherpa-onnx-core.whl": core_wheel,
        })
        self.addCleanup(server.close)
        with tempfile.TemporaryDirectory() as tmp:
            config = voice.normalize_voice_config({}, tmp)
            urls = {
                "sherpa-onnx": server.base + "/sherpa-onnx.whl",
                "sherpa-onnx-core": server.base + "/sherpa-onnx-core.whl",
            }
            with mock.patch.object(voice, "_wheel_url",
                                   side_effect=lambda pkg, ver, opts: urls[pkg]), \
                    mock.patch.object(voice, "_system_has_sherpa", return_value=False):
                layout = voice.ensure_sherpa_runtime(
                    config["sherpa"], {"on_status": lambda _detail: None}
                )
                self.assertTrue(voice.has_sherpa_runtime(config["sherpa"]))
                pkg_dir = Path(layout["pythonDir"]) / "sherpa_onnx"
                self.assertTrue((pkg_dir / "__init__.py").is_file())
                self.assertTrue(
                    (Path(layout["pythonDir"]) / "sherpa_onnx.libs").is_dir()
                )
                self.assertFalse((Path(tmp) / "evil.txt").exists())
                self.assertFalse((Path(tmp) / "voice" / "evil.txt").exists())


class VoiceTranscribeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wav = Path(self.tmp.name) / "input.wav"
        self.wav.write_bytes(make_wav_bytes(seconds=0.05))

    def test_read_wav_samples_resamples_and_normalizes(self):
        rate, samples = voice.read_wav_samples(str(self.wav))
        self.assertEqual(rate, 16000)
        self.assertEqual(len(samples), 800)
        self.assertTrue(all(-1.0 <= s <= 1.0 for s in samples))

        high = Path(self.tmp.name) / "high.wav"
        high.write_bytes(make_wav_bytes(seconds=0.1, rate=32000))
        rate, samples = voice.read_wav_samples(str(high))
        self.assertEqual(rate, 16000)
        self.assertEqual(len(samples), 1600)

    def test_transcribe_sherpa_uses_fake_module(self):
        calls = {}

        class FakeStream:
            def __init__(self):
                self.result = SimpleNamespace(text="")

            def accept_waveform(self, sample_rate, samples):
                calls["sample_rate"] = sample_rate
                calls["samples"] = list(samples)

        class FakeRecognizer:
            @classmethod
            def from_sense_voice(cls, **kwargs):
                calls["config"] = kwargs
                return cls()

            def create_stream(self):
                return FakeStream()

            def decode_stream(self, stream):
                stream.result = SimpleNamespace(text=" 识别结果 ")

        fake_module = SimpleNamespace(OfflineRecognizer=FakeRecognizer)
        text = voice.transcribe_sherpa(
            str(self.wav),
            {"language": "zh-CN", "numThreads": 99},
            {"modelPath": "/m.onnx", "tokensPath": "/tokens.txt"},
            {"load_sherpa_module": lambda: fake_module},
        )
        self.assertEqual(text, "识别结果")
        self.assertEqual(calls["sample_rate"], 16000)
        self.assertEqual(len(calls["samples"]), 800)
        self.assertEqual(calls["config"]["language"], "zh")
        self.assertTrue(calls["config"]["use_itn"])
        self.assertEqual(calls["config"]["num_threads"], 8)

    def test_transcribe_local_parses_powershell_output(self):
        with mock.patch.object(
            voice,
            "_run_powershell",
            return_value=(0, "TEXT:你好|世界\n", ""),
        ):
            text = voice.transcribe_local(
                str(self.wav), "zh", {"platform": "win32"}
            )
        self.assertEqual(text, "你好世界")

        with mock.patch.object(
            voice,
            "_run_powershell",
            return_value=(0, "TEXT:hello|world\n", ""),
        ):
            text = voice.transcribe_local(
                str(self.wav), "en", {"platform": "win32"}
            )
        self.assertEqual(text, "hello world")

        with mock.patch.object(
            voice,
            "_run_powershell",
            return_value=(0, "ERROR:boom\n", ""),
        ):
            with self.assertRaises(RuntimeError) as caught:
                voice.transcribe_local(str(self.wav), "", {"platform": "win32"})
        self.assertIn("boom", str(caught.exception))

    def test_transcribe_local_rejects_non_windows(self):
        with self.assertRaises(RuntimeError):
            voice.transcribe_local(str(self.wav), "", {"platform": "linux"})

    def test_transcribe_file_dispatches_to_api(self):
        config = voice.normalize_voice_config({
            "engine": "whisper",
            "asr": {"baseUrl": "http://x", "apiKey": "k"},
        }, self.tmp.name)
        with mock.patch.object(voice, "transcribe_via_api",
                               return_value="ok") as called:
            text = voice.transcribe_file(str(self.wav), config)
        self.assertEqual(text, "ok")
        called.assert_called_once()

    def test_transcribe_file_downloads_and_uses_sherpa(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = voice.normalize_voice_config({
                "engine": "sherpa",
                "sherpa": {"download": True},
            }, tmp)
            statuses = []
            with mock.patch.object(
                voice, "ensure_sherpa",
                return_value={"modelPath": "m", "tokensPath": "t",
                              "pythonDir": ""},
            ), mock.patch.object(
                voice, "transcribe_sherpa", return_value="离线结果"
            ) as called:
                text = voice.transcribe_file(
                    str(self.wav), config,
                    {"on_status": statuses.append},
                )
            self.assertEqual(text, "离线结果")
            self.assertIn("正在识别语音…", statuses)
            called.assert_called_once()


if __name__ == "__main__":
    unittest.main()
