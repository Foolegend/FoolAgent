#!/usr/bin/env python3
"""voice.py — 语音输入后端：读配置、下载离线模型、把 WAV 转成文字。

和 FoolCode VS Code 扩展里的语音方案保持一致：

- 配置文件：`~/.fool/voice.json`（或 `$FOOL_CONFIG_DIR/voice.json`）；
- 默认引擎：离线 sherpa-onnx + SenseVoice int8，首次使用时把运行时和模型
  下载到 `~/.fool/voice/`（或 `$FOOL_CONFIG_DIR/voice/`）；
- 也可在 `voice.json` 配置任意 OpenAI 兼容的 `/audio/transcriptions` 接口；
- Windows 上可回退到系统自带的 `System.Speech` 识别。

网页版和 VS Code 扩展的区别只在录音：浏览器页面在 localhost 上是安全上下文，
可以直接用 getUserMedia 录音，录好后把 16 kHz 单声道 WAV 交给这个模块识别。
"""

from __future__ import annotations

import array
import base64
import importlib
import importlib.util
import json
import os
import platform
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import wave
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# 与 FoolCode 扩展里锁定的 sherpa-onnx 版本保持一致
SHERPA_VERSION = "2.0.4"
SHERPA_PACKAGES = ("sherpa-onnx", "sherpa-onnx-core")
PYPI_JSON = "https://pypi.org/pypi/{package}/{version}/json"

SENSE_VOICE_REPO = (
    "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09"
)
SENSE_VOICE_MIRRORS = [
    f"https://hf-mirror.com/{SENSE_VOICE_REPO}/resolve/main",
    f"https://huggingface.co/{SENSE_VOICE_REPO}/resolve/main",
]

TRANSCRIBE_TIMEOUT_MS = 60 * 1000
DOWNLOAD_TIMEOUT_S = 60
POWERSHELL = "powershell.exe"


# ─────────────────────────────────────────────
# 配置
# ─────────────────────────────────────────────

def config_home_path() -> str:
    """语音配置目录：`$FOOL_CONFIG_DIR` 优先，否则 `~/.fool`。"""
    return os.environ.get("FOOL_CONFIG_DIR") or str(Path.home() / ".fool")


def expand_home(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw == "~":
        return str(Path.home())
    if raw.startswith("~/") or raw.startswith("~\\"):
        return str(Path.home() / raw[2:])
    return raw


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def default_sherpa_runtime_dir(config_home: str) -> str:
    return str(Path(config_home) / "voice" / "runtime") if config_home else ""


def default_sherpa_model_dir(config_home: str) -> str:
    return (
        str(Path(config_home) / "voice" / "models" / "sense-voice")
        if config_home
        else ""
    )


def normalize_voice_config(raw: Any, config_home: str) -> Dict[str, Any]:
    source = _as_dict(raw)
    language = str(source.get("language") or "").strip()
    engine_raw = str(source.get("engine") or "auto").strip().lower()
    engine = (
        engine_raw
        if engine_raw in ("auto", "sherpa", "sapi", "whisper")
        else "auto"
    )

    asr_raw = _as_dict(source.get("asr")) if source.get("asr") else None
    asr = None
    if asr_raw is not None:
        base_url = str(asr_raw.get("baseUrl") or asr_raw.get("base_url") or "").strip()
        api_key = str(asr_raw.get("apiKey") or asr_raw.get("api_key") or "").strip()
        if base_url and api_key:
            asr = {
                "baseUrl": base_url,
                "apiKey": api_key,
                "model": str(asr_raw.get("model") or "").strip() or "whisper-1",
                "language": str(asr_raw.get("language") or "").strip()
                or language[:2],
            }

    sherpa_raw = _as_dict(source.get("sherpa"))
    try:
        threads = int(sherpa_raw.get("numThreads") or sherpa_raw.get("num_threads") or 0)
    except (TypeError, ValueError):
        threads = 0
    sherpa = {
        "modelDir": expand_home(
            sherpa_raw.get("modelDir") or sherpa_raw.get("model_dir")
        )
        or default_sherpa_model_dir(config_home),
        "runtimeDir": expand_home(
            sherpa_raw.get("runtimeDir") or sherpa_raw.get("runtime_dir")
        )
        or default_sherpa_runtime_dir(config_home),
        "language": str(sherpa_raw.get("language") or "").strip() or language,
        "numThreads": threads if threads > 0 else 2,
        "modelUrl": str(
            sherpa_raw.get("modelUrl") or sherpa_raw.get("model_url") or ""
        ).strip(),
        "tokensUrl": str(
            sherpa_raw.get("tokensUrl") or sherpa_raw.get("tokens_url") or ""
        ).strip(),
        "registry": str(sherpa_raw.get("registry") or "").strip(),
        "download": sherpa_raw.get("download") is not False,
    }
    return {"asr": asr, "language": language, "engine": engine, "sherpa": sherpa}


def load_voice_config(config_home: Optional[str] = None) -> Dict[str, Any]:
    home = config_home or config_home_path()
    file_path = Path(home) / "voice.json"
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {
            **normalize_voice_config({}, home),
            "error": None,
            "file": str(file_path),
        }
    except Exception as error:  # noqa: BLE001 - 坏配置不能把服务弄挂
        return {
            **normalize_voice_config({}, home),
            "error": f"读取 {file_path} 失败：{error}",
            "file": str(file_path),
        }
    if not isinstance(raw, dict):
        return {
            **normalize_voice_config({}, home),
            "error": f"{file_path} 不是 JSON 对象。",
            "file": str(file_path),
        }
    return {
        **normalize_voice_config(raw, home),
        "error": None,
        "file": str(file_path),
    }


# ─────────────────────────────────────────────
# 在线 ASR 接口（OpenAI 兼容 /audio/transcriptions）
# ─────────────────────────────────────────────

def whisper_endpoint(base_url: str) -> str:
    trimmed = str(base_url or "").strip().rstrip("/")
    if not trimmed:
        raise ValueError("voice.json 的 asr.baseUrl 为空。")
    if re.search(r"/audio/transcriptions$", trimmed, re.I):
        return trimmed
    return f"{trimmed}/audio/transcriptions"


def _multipart_body(fields: List[Tuple[str, str]], file_field: Tuple[str, str, bytes]) -> Tuple[bytes, str]:
    boundary = f"----FoolVoice{uuid.uuid4().hex}"
    chunks: List[bytes] = []
    for name, value in fields:
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
        )
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")
    field_name, filename, data = file_field
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        (
            f'Content-Disposition: form-data; name="{field_name}"; '
            f'filename="{filename}"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(data)
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), boundary


def transcribe_via_api(
    wav_path: str,
    asr: Dict[str, Any],
    options: Optional[Dict[str, Any]] = None,
) -> str:
    options = options or {}
    data = Path(wav_path).read_bytes()
    fields = [("model", asr.get("model") or "whisper-1")]
    if asr.get("language"):
        fields.append(("language", str(asr["language"])[:2]))
    fields.append(("response_format", "json"))
    body, boundary = _multipart_body(fields, ("file", "audio.wav", data))
    request = urllib.request.Request(
        whisper_endpoint(asr.get("baseUrl") or ""),
        data=body,
        headers={
            "Authorization": f"Bearer {asr.get('apiKey')}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "FoolAgent-Voice/1.0",
        },
        method="POST",
    )
    timeout = options.get("timeout") or TRANSCRIBE_TIMEOUT_MS / 1000
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            detail = re.sub(
                r"\s+", " ", error.read().decode("utf-8", "replace")
            ).strip()[:200]
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(
            f"ASR 请求失败（{error.code}）" + (f"：{detail}" if detail else "")
        ) from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"ASR 请求失败：{error.reason}") from error
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError("ASR 返回的不是 JSON。") from error
    text = parsed.get("text") if isinstance(parsed, dict) else ""
    return str(text or "").strip()


# ─────────────────────────────────────────────
# Windows 自带识别（System.Speech）
# ─────────────────────────────────────────────

def normalize_speech_culture(language: str) -> str:
    raw = str(language or "").strip()
    if not raw:
        return ""
    lower = raw.lower()
    if lower == "zh":
        return "zh-CN"
    if lower == "en":
        return "en-US"
    return raw


def build_transcribe_script(wav_path: str, culture: str) -> str:
    wav = str(wav_path).replace("'", "''")
    culture_literal = str(culture or "").replace("'", "''")
    return f"""
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Speech
try {{
  $engine = $null
  $cultureName = '{culture_literal}'
  if ($cultureName -ne '') {{
    try {{
      $culture = [System.Globalization.CultureInfo]::GetCultureInfo($cultureName)
      $engine = [System.Speech.Recognition.SpeechRecognitionEngine]::new($culture)
    }} catch {{ $engine = $null }}
  }}
  if ($null -eq $engine) {{
    $engine = [System.Speech.Recognition.SpeechRecognitionEngine]::new()
  }}
  $engine.LoadGrammar([System.Speech.Recognition.DictationGrammar]::new())
  $engine.SetInputToWaveFile('{wav}')
  $texts = @()
  while ($true) {{
    try {{ $result = $engine.Recognize() }} catch {{ break }}
    if ($null -eq $result) {{ break }}
    $texts += $result.Text
  }}
  $engine.Dispose()
  Write-Output ('TEXT:' + ($texts -join '|'))
}} catch {{
  Write-Output ('ERROR:' + $_.Exception.Message)
}}
"""


def _run_powershell(script: str, options: Optional[Dict[str, Any]] = None) -> Tuple[int, str, str]:
    options = options or {}
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    exe = options.get("powershellPath") or POWERSHELL
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "timeout": TRANSCRIBE_TIMEOUT_MS / 1000,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [
                exe,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded,
            ],
            **kwargs,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("语音识别超时。") from error
    except OSError as error:
        raise RuntimeError(f"无法启动 PowerShell：{error}") from error
    return (
        result.returncode,
        result.stdout.decode("utf-8", "replace"),
        result.stderr.decode("utf-8", "replace"),
    )


def transcribe_local(
    wav_path: str,
    language: str,
    options: Optional[Dict[str, Any]] = None,
) -> str:
    options = options or {}
    plat = options.get("platform") or sys.platform
    if plat != "win32":
        raise RuntimeError(
            "Windows 本地语音识别只支持 Windows；其他平台请在 voice.json 配置 asr 接口。"
        )
    culture = normalize_speech_culture(language)
    _, stdout, stderr = _run_powershell(
        build_transcribe_script(wav_path, culture), options
    )
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    for line in lines:
        if line.startswith("ERROR:"):
            raise RuntimeError(line[6:].strip())
    text_line = next((line for line in lines if line.startswith("TEXT:")), "")
    if not text_line:
        detail = re.sub(r"\s+", " ", stderr).strip()[:200]
        raise RuntimeError("本地语音识别失败" + (f"：{detail}" if detail else ""))
    parts = [part.strip() for part in text_line[5:].split("|") if part.strip()]
    if not parts:
        return ""
    cjk = bool(re.search(r"[\u3400-\u9fff]", parts[0]))
    return ("" if cjk else " ").join(parts).strip()


# ─────────────────────────────────────────────
# sherpa-onnx / SenseVoice（离线，默认）
# ─────────────────────────────────────────────

def _is_nonempty_file(path: str) -> bool:
    try:
        return Path(path).is_file() and Path(path).stat().st_size > 0
    except OSError:
        return False


def _python_runtime_dir(sherpa: Dict[str, Any]) -> Path:
    return Path(sherpa.get("runtimeDir") or "") / "python"


def find_sherpa_model_file(model_dir: str) -> str:
    if not model_dir:
        return ""
    int8 = Path(model_dir) / "model.int8.onnx"
    if _is_nonempty_file(str(int8)):
        return str(int8)
    full = Path(model_dir) / "model.onnx"
    if _is_nonempty_file(str(full)):
        return str(full)
    return ""


def has_sherpa_model(sherpa: Dict[str, Any]) -> bool:
    if not sherpa or not sherpa.get("modelDir"):
        return False
    return bool(find_sherpa_model_file(sherpa["modelDir"])) and _is_nonempty_file(
        str(Path(sherpa["modelDir"]) / "tokens.txt")
    )


def has_sherpa_runtime(
    sherpa: Dict[str, Any],
    options: Optional[Dict[str, Any]] = None,
) -> bool:
    options = options or {}
    if options.get("_system_sherpa"):
        return True
    if not sherpa or not sherpa.get("runtimeDir"):
        return False
    python_dir = _python_runtime_dir(sherpa)
    package = python_dir / "sherpa_onnx"
    if not _is_nonempty_file(str(package / "__init__.py")):
        return False
    lib_dir = package / "lib"
    return any(lib_dir.glob("_sherpa_onnx*")) if lib_dir.is_dir() else False


def _system_has_sherpa() -> bool:
    try:
        return importlib.util.find_spec("sherpa_onnx") is not None
    except (ImportError, ValueError):
        return False


def resolve_voice_engine(
    config: Dict[str, Any],
    options: Optional[Dict[str, Any]] = None,
) -> str:
    options = options or {}
    plat = options.get("platform") or sys.platform
    engine = str(config.get("engine") or "auto").lower()
    if engine in ("whisper", "sapi", "sherpa"):
        return engine
    sherpa = config.get("sherpa") or None
    runtime_ok = bool(sherpa) and (
        has_sherpa_runtime(sherpa, options) or _system_has_sherpa()
    )
    if sherpa and has_sherpa_model(sherpa) and runtime_ok:
        return "sherpa"
    if config.get("asr"):
        return "whisper"
    if sherpa and sherpa.get("download"):
        return "sherpa"
    if plat == "win32":
        return "sapi"
    if sherpa and sherpa.get("runtimeDir"):
        return "sherpa"
    return "sapi"


def voice_needs_download(
    config: Dict[str, Any],
    options: Optional[Dict[str, Any]] = None,
) -> bool:
    options = options or {}
    if resolve_voice_engine(config, options) != "sherpa":
        return False
    sherpa = config.get("sherpa") or {}
    if not sherpa or not sherpa.get("download"):
        return False
    runtime_ok = has_sherpa_runtime(sherpa, options) or _system_has_sherpa()
    return not has_sherpa_model(sherpa) or not runtime_ok


def format_mb(value: Any) -> str:
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    return f"{number / (1024 * 1024):.1f} MB"


def _open_url(url: str, timeout: float = DOWNLOAD_TIMEOUT_S):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "FoolAgent-Voice/1.0"},
    )
    return urllib.request.urlopen(request, timeout=timeout)


def _fetch_bytes(
    urls: List[str],
    options: Optional[Dict[str, Any]] = None,
) -> bytes:
    options = options or {}
    last_error: Optional[Exception] = None
    for url in urls:
        try:
            with _open_url(url) as response:
                return response.read()
        except Exception as error:  # noqa: BLE001
            last_error = error
    raise RuntimeError(
        f"下载失败：{last_error if last_error else '未知错误'}"
    )


def download_file(
    urls: List[str],
    dest_path: str,
    options: Optional[Dict[str, Any]] = None,
) -> None:
    options = options or {}
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = Path(str(dest_path) + ".part")
    last_error: Optional[Exception] = None
    on_progress: Optional[Callable[[Dict[str, Any]], None]] = (
        options.get("on_progress") if callable(options.get("on_progress")) else None
    )
    for url in urls:
        try:
            with _open_url(url) as response:
                total = 0
                try:
                    total = int(response.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    total = 0
                loaded = 0
                last_report = 0.0
                with open(part, "wb") as handle:
                    while True:
                        chunk = response.read(64 * 1024)
                        if not chunk:
                            break
                        handle.write(chunk)
                        loaded += len(chunk)
                        if on_progress:
                            now = time.monotonic()
                            if now - last_report >= 0.15:
                                last_report = now
                                on_progress(
                                    {"loaded": loaded, "total": total, "done": False}
                                )
            os.replace(part, dest)
            if on_progress:
                on_progress({"loaded": loaded, "total": total, "done": True})
            return
        except Exception as error:  # noqa: BLE001
            last_error = error
            try:
                part.unlink()
            except OSError:
                pass
    raise RuntimeError(
        f"下载失败：{last_error if last_error else '未知错误'}"
    )


def _python_tag() -> str:
    return f"cp{sys.version_info.major}{sys.version_info.minor}"


def _platform_ok(tag: str, system: str, machine: str) -> bool:
    machine_norm = (machine or "").lower()
    if system == "linux":
        if machine_norm in ("x86_64", "amd64"):
            return (
                ("manylinux" in tag or tag.startswith("linux"))
                and "x86_64" in tag
                and "aarch64" not in tag
            )
        if machine_norm in ("aarch64", "arm64"):
            return (
                ("manylinux" in tag or tag.startswith("linux"))
                and "aarch64" in tag
            )
        return machine_norm in tag
    if system == "win32" or system.startswith("win"):
        if machine_norm in ("x86_64", "amd64"):
            return tag.startswith("win") and "amd64" in tag
        if machine_norm in ("aarch64", "arm64"):
            return tag.startswith("win") and "arm64" in tag
        return tag.startswith("win") and "amd64" not in tag and "arm64" not in tag
    if system == "darwin":
        if "macosx" not in tag:
            return False
        if machine_norm in ("aarch64", "arm64"):
            return "arm64" in tag or "universal2" in tag
        if machine_norm in ("x86_64", "amd64"):
            return "x86_64" in tag or "universal2" in tag
        return True
    return False


def _python_ok(python_part: str, abi_part: str, tag: str) -> bool:
    py_tags = python_part.split(".")
    abi_tags = abi_part.split(".")
    if tag in py_tags or "py3" in py_tags or "py2.py3" in py_tags:
        return True
    return "abi3" in abi_tags


def select_wheel_url(
    files: List[Dict[str, Any]],
    version: str,
    options: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    options = options or {}
    tag = options.get("python_tag") or _python_tag()
    system = options.get("system") or sys.platform
    machine = options.get("machine") or platform.machine()
    for entry in files:
        filename = str(entry.get("filename") or "")
        if not filename.endswith(".whl"):
            continue
        parts = filename[:-4].split("-")
        if len(parts) < 5:
            continue
        _, file_version, py_part, abi_part, plat_part = (
            parts[0],
            parts[1],
            parts[-3],
            parts[-2],
            parts[-1],
        )
        if file_version != version:
            continue
        if not _python_ok(py_part, abi_part, tag):
            continue
        if any(_platform_ok(plat, system, machine) for plat in plat_part.split(".")):
            return str(entry.get("url") or "")
    return None


def _wheel_url(package: str, version: str, options: Optional[Dict[str, Any]] = None) -> str:
    options = options or {}
    url = PYPI_JSON.format(package=package, version=version)
    try:
        payload = json.loads(_fetch_bytes([url], options).decode("utf-8"))
    except Exception as error:  # noqa: BLE001
        raise RuntimeError(f"获取 {package} 运行时信息失败：{error}") from error
    files = payload.get("urls") if isinstance(payload, dict) else []
    if not isinstance(files, list):
        files = []
    selected = select_wheel_url(files, version, options)
    if not selected:
        raise RuntimeError(
            f"没有找到适用于当前 Python / 平台的 {package} {version} 轮子。"
        )
    return selected


def _safe_extract_zip(archive: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with zipfile.ZipFile(archive) as bundle:
        for info in bundle.infolist():
            name = info.filename.replace("\\", "/")
            norm = posixpath.normpath(name)
            if name.startswith("/") or norm.startswith("../") or "/../" in norm:
                continue
            target = (root / norm).resolve()
            if target != root and root not in target.parents:
                continue
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(info) as src, open(target, "wb") as dst:
                    while True:
                        chunk = src.read(64 * 1024)
                        if not chunk:
                            break
                        dst.write(chunk)


def _emit_status(options: Dict[str, Any], detail: str) -> None:
    callback = options.get("on_status")
    if callable(callback):
        callback(detail)


def ensure_sherpa_runtime(
    sherpa: Dict[str, Any],
    options: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    options = options or {}
    python_dir = _python_runtime_dir(sherpa)
    if has_sherpa_runtime(sherpa, options):
        return {"pythonDir": str(python_dir)}
    if _system_has_sherpa():
        return {"pythonDir": ""}
    if not sherpa.get("download"):
        raise RuntimeError(
            f"缺少 sherpa 运行时（{python_dir}）。请手动放置，或在 voice.json 中开启 sherpa.download。"
        )
    if not sherpa.get("runtimeDir"):
        raise RuntimeError("voice.json 的 sherpa.runtimeDir 为空。")
    _emit_status(options, "正在下载语音识别运行时…")

    runtime_root = Path(sherpa["runtimeDir"])
    runtime_root.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="sherpa-runtime-", dir=str(runtime_root)))
    try:
        for index, package in enumerate(SHERPA_PACKAGES):
            url = _wheel_url(package, SHERPA_VERSION, options)
            wheel_path = temp_dir / f"{package}.whl"
            total = 0
            last_report = 0.0

            def report(info: Dict[str, Any], _index: int = index) -> None:
                nonlocal total, last_report
                if info.get("total"):
                    total = int(info["total"])
                progress_cb = options.get("on_progress")
                if not callable(progress_cb):
                    return
                now = time.monotonic()
                if not info.get("done") and now - last_report < 0.15:
                    return
                last_report = now
                percent = (
                    f" ({round(info.get('loaded', 0) / total * 100)}%)"
                    if total > 0
                    else ""
                )
                progress_cb(
                    {
                        **info,
                        "message": (
                            f"正在下载语音识别运行时{percent} "
                            f"{format_mb(info.get('loaded'))} / {format_mb(total)}"
                        ),
                    }
                )

            download_file([url], str(wheel_path), {**options, "on_progress": report})
            _safe_extract_zip(str(wheel_path), temp_dir)

        target = python_dir
        if target.exists():
            for child in sorted(target.iterdir()):
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    try:
                        child.unlink()
                    except OSError:
                        pass
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            for child in temp_dir.iterdir():
                if child.name.endswith(".whl"):
                    continue
                dest = target / child.name
                if child.is_dir():
                    shutil.copytree(child, dest, dirs_exist_ok=True)
                else:
                    dest.write_bytes(child.read_bytes())
        else:
            # 临时目录里还有 .whl，搬进去前先清掉
            for child in sorted(temp_dir.iterdir()):
                if child.name.endswith(".whl"):
                    child.unlink(missing_ok=True)
            shutil.move(str(temp_dir), str(target))
            temp_dir = None
    finally:
        if temp_dir is not None and temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)

    if not has_sherpa_runtime(sherpa, options):
        raise RuntimeError("语音识别运行时文件不完整。")
    return {"pythonDir": str(python_dir)}


def ensure_sherpa_model(
    sherpa: Dict[str, Any],
    options: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    options = options or {}
    model_dir = Path(sherpa.get("modelDir") or "")
    tokens_path = model_dir / "tokens.txt"
    existing_model = find_sherpa_model_file(str(model_dir))
    if existing_model and _is_nonempty_file(str(tokens_path)):
        return {"modelPath": existing_model, "tokensPath": str(tokens_path)}
    if not sherpa.get("modelDir"):
        raise RuntimeError("voice.json 的 sherpa.modelDir 为空。")
    if not sherpa.get("download"):
        raise RuntimeError(
            f"缺少 SenseVoice 模型文件（{sherpa.get('modelDir')}）。"
            "请放置 model.int8.onnx 和 tokens.txt，或在 voice.json 中开启 sherpa.download。"
        )
    model_dir.mkdir(parents=True, exist_ok=True)
    model_path = model_dir / "model.int8.onnx"
    if not existing_model:
        urls = (
            [sherpa["modelUrl"]]
            if sherpa.get("modelUrl")
            else [f"{base}/model.int8.onnx" for base in SENSE_VOICE_MIRRORS]
        )
        _emit_status(options, "正在下载 SenseVoice 模型…")
        base_progress = options.get("on_progress")

        def model_progress(info: Dict[str, Any]) -> None:
            if not callable(base_progress):
                return
            total = int(info.get("total") or 0)
            loaded = int(info.get("loaded") or 0)
            percent = f" ({round(loaded / total * 100)}%)" if total > 0 else ""
            base_progress(
                {
                    **info,
                    "message": (
                        f"正在下载 SenseVoice 模型{percent} "
                        f"{format_mb(loaded)} / {format_mb(total)}"
                    ),
                }
            )

        download_file(
            urls,
            str(model_path),
            {**options, "on_progress": model_progress},
        )
    if not _is_nonempty_file(str(tokens_path)):
        urls = (
            [sherpa["tokensUrl"]]
            if sherpa.get("tokensUrl")
            else [f"{base}/tokens.txt" for base in SENSE_VOICE_MIRRORS]
        )
        _emit_status(options, "正在下载 SenseVoice 词表…")
        download_file(urls, str(tokens_path), options)
    model = find_sherpa_model_file(str(model_dir))
    if not model or not _is_nonempty_file(str(tokens_path)):
        raise RuntimeError("语音模型文件不完整。")
    return {"modelPath": model, "tokensPath": str(tokens_path)}


def ensure_sherpa(
    sherpa: Dict[str, Any],
    options: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    layout = ensure_sherpa_runtime(sherpa, options)
    files = ensure_sherpa_model(sherpa, options)
    return {**layout, **files}


def normalize_sherpa_language(language: str) -> str:
    raw = str(language or "").strip().lower()
    if not raw:
        return "auto"
    if raw == "zh" or raw.startswith(("zh-", "zh_")):
        return "zh"
    if raw == "yue" or raw.startswith(("yue-", "yue_")):
        return "yue"
    if raw.startswith("en"):
        return "en"
    if raw.startswith("ja"):
        return "ja"
    if raw.startswith("ko"):
        return "ko"
    return "auto"


def read_wav_samples(wav_path: str) -> Tuple[int, List[float]]:
    """读 PCM WAV，转成 [-1, 1] 的单声道 float 列表（必要时线性重采样到 16k）。"""
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sample_rate = wf.getframerate()
        width = wf.getsampwidth()
        frames = wf.readframes(wf.getnframes())
    if width == 1:
        raw = array.array("B")
        raw.frombytes(frames)
        values = [(byte - 128) / 128.0 for byte in raw]
    elif width == 2:
        raw = array.array("h")
        raw.frombytes(frames)
        if sys.byteorder == "big":
            raw.byteswap()
        values = [sample / 32768.0 for sample in raw]
    elif width == 4:
        raw = array.array("i")
        raw.frombytes(frames)
        if sys.byteorder == "big":
            raw.byteswap()
        values = [sample / 2147483648.0 for sample in raw]
    else:
        raise RuntimeError(f"不支持的 WAV 位深：{width * 8} bit")
    if channels > 1:
        values = [
            sum(values[index:index + channels]) / channels
            for index in range(0, len(values), channels)
        ]
    if sample_rate != 16000 and sample_rate > 0:
        ratio = sample_rate / 16000.0
        out_len = max(1, int(round(len(values) / ratio)))
        resampled: List[float] = []
        last = len(values) - 1
        for index in range(out_len):
            pos = index * ratio
            left = int(pos)
            frac = pos - left
            if left >= last:
                resampled.append(values[last])
            else:
                resampled.append(
                    values[left] + (values[left + 1] - values[left]) * frac
                )
        values = resampled
        sample_rate = 16000
    return sample_rate, values


def transcribe_sherpa(
    wav_path: str,
    sherpa: Dict[str, Any],
    prepared: Dict[str, str],
    options: Optional[Dict[str, Any]] = None,
) -> str:
    options = options or {}
    loader = options.get("load_sherpa_module")
    if callable(loader):
        sherpa_lib = loader()
    else:
        python_dir = prepared.get("pythonDir") or ""
        if python_dir and python_dir not in sys.path:
            sys.path.insert(0, python_dir)
        sherpa_lib = importlib.import_module("sherpa_onnx")

    recognizer = sherpa_lib.OfflineRecognizer.from_sense_voice(
        model=prepared["modelPath"],
        tokens=prepared["tokensPath"],
        num_threads=max(1, min(8, int(sherpa.get("numThreads") or 2))),
        language=normalize_sherpa_language(sherpa.get("language") or ""),
        use_itn=True,
        provider="cpu",
        debug=False,
    )
    sample_rate, samples = read_wav_samples(wav_path)
    stream = recognizer.create_stream()
    stream.accept_waveform(sample_rate, samples)
    if hasattr(recognizer, "decode_stream"):
        recognizer.decode_stream(stream)
    else:
        recognizer.decode(stream)
    result = getattr(stream, "result", None)
    text = getattr(result, "text", "") if result is not None else ""
    return str(text or "").strip()


def transcribe_file(
    wav_path: str,
    config: Dict[str, Any],
    options: Optional[Dict[str, Any]] = None,
) -> str:
    options = options or {}
    engine = resolve_voice_engine(config, options)
    if engine == "whisper":
        if not config.get("asr"):
            raise RuntimeError("voice.json 指定了 whisper 引擎，但缺少 asr 配置。")
        return transcribe_via_api(wav_path, config["asr"], options)
    if engine == "sapi":
        return transcribe_local(wav_path, config.get("language") or "", options)
    sherpa = config.get("sherpa") or {}
    prepared = ensure_sherpa(sherpa, options)
    _emit_status(options, "正在识别语音…")
    return transcribe_sherpa(wav_path, sherpa, prepared, options)
