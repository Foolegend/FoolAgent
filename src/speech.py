#!/usr/bin/env python3
"""speech.py — 语音播报：把模型的最终回答读出来。

配置复用 `~/.fool/voice.json`（或 `$FOOL_CONFIG_DIR/voice.json`）里的 `tts` 段：

```json
{
  "tts": {
    "enabled": true,
    "engine": "auto",
    "language": "zh",
    "voice": "",
    "maxChars": 0,
    "sherpa": {
      "modelDir": "~/.fool/voice/models/vits-zh-theresa",
      "runtimeDir": "~/.fool/voice/runtime",
      "numThreads": 2,
      "speed": 1.0,
      "download": true
    }
  }
}
```

引擎按平台自动选：
- Linux 默认用离线神经网络语音 sherpa-onnx + VITS 中文模型（首次使用自动下载到
  `~/.fool/voice/`，比系统 espeak 自然得多）；下载失败会回退到系统引擎；
- Windows：PowerShell + `System.Speech`（SAPI）；
- macOS：`say`；
- 系统引擎兜底：`espeak-ng` / `espeak` / `spd-say`。

找不到可用引擎时静默跳过，不影响对话主流程。
环境变量 `FOOL_TTS=0/1` 可临时覆盖开关。
"""

from __future__ import annotations

import array
import base64
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import voice as voice_core
except ImportError:  # 直接运行本文件时 src 可能不在 sys.path 里
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import voice as voice_core

TTS_ENV = "FOOL_TTS"
DEFAULT_MAX_CHARS = 0  # 0 = 不截断，整段朗读
SPEECH_TIMEOUT_S = 180

# 离线中文 TTS 模型（VITS，单说话人女声，声音比 espeak 自然很多）
SHERPA_TTS_REPO = "csukuangfj/vits-zh-hf-theresa"
SHERPA_TTS_MIRRORS = [
    f"https://hf-mirror.com/{SHERPA_TTS_REPO}/resolve/main",
    f"https://huggingface.co/{SHERPA_TTS_REPO}/resolve/main",
]
SHERPA_TTS_FILES = (
    "theresa.onnx",
    "tokens.txt",
    "lexicon.txt",
    "phone.fst",
    "date.fst",
    "number.fst",
    "new_heteronym.fst",
    "dict/hmm_model.utf8",
    "dict/idf.utf8",
    "dict/jieba.dict.utf8",
    "dict/pos_dict/char_state_tab.utf8",
    "dict/pos_dict/prob_emit.utf8",
    "dict/pos_dict/prob_start.utf8",
    "dict/pos_dict/prob_trans.utf8",
    "dict/stop_words.utf8",
    "dict/user.dict.utf8",
)
SHERPA_TTS_RULE_FSTS = ("phone.fst", "date.fst", "number.fst", "new_heteronym.fst")

_LOCK = threading.Lock()
_CURRENT: Any = None
_GENERATION = 0
_TTS_CACHE_LOCK = threading.Lock()
_TTS_CACHE: Dict[Tuple[Any, ...], Any] = {}

_FENCED_CODE_RE = re.compile(r"(?:```|~~~)[\s\S]*?(?:```|~~~)")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HEADING_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
_QUOTE_RE = re.compile(r"(?m)^\s{0,3}>\s?")
_LIST_RE = re.compile(r"(?m)^\s*(?:[-*+]|\d+[.)])\s+")
_HR_RE = re.compile(r"(?m)^\s*(?:[-*_]\s*){3,}$")
_EMPHASIS_RE = re.compile(r"[*_~`]+")


# ─────────────────────────────────────────────
# 配置
# ─────────────────────────────────────────────

def config_home_path() -> str:
    """语音配置目录：`$FOOL_CONFIG_DIR` 优先，否则 `~/.fool`。"""
    return os.environ.get("FOOL_CONFIG_DIR") or str(Path.home() / ".fool")


def _parse_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "enable", "enabled"):
        return True
    if text in ("0", "false", "no", "off", "disable", "disabled"):
        return False
    return default


def normalize_speech_config(
    raw: Any, config_home: Optional[str] = None
) -> Dict[str, Any]:
    source = raw if isinstance(raw, dict) else {}
    tts = source.get("tts") if isinstance(source.get("tts"), dict) else {}
    home = config_home or config_home_path()

    engine_raw = str(tts.get("engine") or "auto").strip().lower()
    engine = (
        engine_raw
        if engine_raw in ("auto", "sherpa", "sapi", "say", "espeak", "spd")
        else "auto"
    )
    try:
        max_chars = int(tts.get("maxChars") or tts.get("max_chars") or 0)
    except (TypeError, ValueError):
        max_chars = 0
    if max_chars < 0:
        max_chars = 0

    sherpa_raw = tts.get("sherpa") if isinstance(tts.get("sherpa"), dict) else {}
    try:
        threads = int(
            sherpa_raw.get("numThreads") or sherpa_raw.get("num_threads") or 0
        )
    except (TypeError, ValueError):
        threads = 0
    try:
        speed = float(sherpa_raw.get("speed") or 1.0)
    except (TypeError, ValueError):
        speed = 1.0
    speed = max(0.5, min(2.0, speed))
    try:
        speaker = int(sherpa_raw.get("sid") or sherpa_raw.get("speaker") or 0)
    except (TypeError, ValueError):
        speaker = 0

    model_dir = voice_core.expand_home(
        sherpa_raw.get("modelDir") or sherpa_raw.get("model_dir")
    ) or str(Path(home) / "voice" / "models" / "vits-zh-theresa")
    runtime_dir = voice_core.expand_home(
        sherpa_raw.get("runtimeDir") or sherpa_raw.get("runtime_dir")
    ) or str(Path(home) / "voice" / "runtime")
    sherpa = {
        "modelDir": model_dir,
        "runtimeDir": runtime_dir,
        "numThreads": threads if threads > 0 else 2,
        "speed": speed,
        "sid": max(0, speaker),
        "download": sherpa_raw.get("download") is not False,
    }

    return {
        "enabled": _parse_bool(tts.get("enabled"), True),
        "engine": engine,
        "language": str(tts.get("language") or source.get("language") or "").strip(),
        "voice": str(tts.get("voice") or "").strip(),
        "maxChars": max_chars,
        "sherpa": sherpa,
    }


def _apply_env_override(config: Dict[str, Any]) -> Dict[str, Any]:
    raw = os.environ.get(TTS_ENV)
    if raw is None or not raw.strip():
        return config
    text = raw.strip().lower()
    if text in ("1", "true", "yes", "on", "enable", "enabled"):
        config["enabled"] = True
    elif text in ("0", "false", "no", "off", "disable", "disabled"):
        config["enabled"] = False
    return config


def load_speech_config(config_home: Optional[str] = None) -> Dict[str, Any]:
    """读取 voice.json 的 tts 配置；文件缺失或损坏时返回默认值。"""
    home = config_home or config_home_path()
    file_path = Path(home) / "voice.json"
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {
            **_apply_env_override(normalize_speech_config({}, home)),
            "error": None,
            "file": str(file_path),
        }
    except Exception as error:  # noqa: BLE001 - 坏配置不能把对话弄挂
        return {
            **_apply_env_override(normalize_speech_config({}, home)),
            "error": f"读取 {file_path} 失败：{error}",
            "file": str(file_path),
        }
    if not isinstance(raw, dict):
        return {
            **_apply_env_override(normalize_speech_config({}, home)),
            "error": f"{file_path} 不是 JSON 对象。",
            "file": str(file_path),
        }
    return {
        **_apply_env_override(normalize_speech_config(raw, home)),
        "error": None,
        "file": str(file_path),
    }


# ─────────────────────────────────────────────
# 文本整理
# ─────────────────────────────────────────────

def prepare_text(text: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """把 Markdown 回答整理成适合朗读的纯文本，并限制长度。"""
    value = str(text or "")
    # 代码块读出来没意义，整块跳过
    value = _FENCED_CODE_RE.sub(" ", value)
    value = _IMAGE_RE.sub(r"\1", value)
    value = _LINK_RE.sub(r"\1", value)
    value = _HTML_TAG_RE.sub(" ", value)
    value = _HR_RE.sub(" ", value)
    value = _HEADING_RE.sub("", value)
    value = _QUOTE_RE.sub("", value)
    value = _LIST_RE.sub("", value)
    value = value.replace("|", " ")
    value = _EMPHASIS_RE.sub("", value)
    value = re.sub(r"\s+", " ", value).strip()

    limit = int(max_chars or 0)
    if limit > 0 and len(value) > limit:
        value = value[:limit].rstrip() + "……"
    return value


# ─────────────────────────────────────────────
# 离线神经语音（sherpa-onnx + VITS 中文模型）
# ─────────────────────────────────────────────

def _nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def has_sherpa_tts_model(sherpa: Dict[str, Any]) -> bool:
    if not isinstance(sherpa, dict) or not sherpa.get("modelDir"):
        return False
    root = Path(sherpa["modelDir"])
    return all(_nonempty_file(root / rel) for rel in SHERPA_TTS_FILES)


def _sherpa_paths(root: Path) -> Dict[str, str]:
    rules = [
        str(root / name)
        for name in SHERPA_TTS_RULE_FSTS
        if _nonempty_file(root / name)
    ]
    return {
        "modelPath": str(root / "theresa.onnx"),
        "tokensPath": str(root / "tokens.txt"),
        "lexiconPath": str(root / "lexicon.txt"),
        "dictDir": str(root / "dict"),
        "ruleFsts": ",".join(rules),
    }


def _emit_status(options: Dict[str, Any], detail: str) -> None:
    callback = options.get("on_status") if isinstance(options, dict) else None
    if callable(callback):
        try:
            callback(detail)
        except Exception:  # noqa: BLE001 - 状态回调失败不影响播报
            pass


def ensure_sherpa_tts_model(
    sherpa: Dict[str, Any],
    options: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    options = options or {}
    model_dir = str(sherpa.get("modelDir") or "")
    if not model_dir:
        raise RuntimeError("voice.json 的 tts.sherpa.modelDir 为空。")
    root = Path(model_dir)
    if not has_sherpa_tts_model({"modelDir": model_dir}):
        if not sherpa.get("download", True):
            raise RuntimeError(
                f"缺少离线语音模型（{model_dir}）。"
                "请删除 tts.sherpa.download=false 让它自动下载，或手动放入模型文件。"
            )
        root.mkdir(parents=True, exist_ok=True)
        for rel in SHERPA_TTS_FILES:
            dest = root / rel
            if _nonempty_file(dest):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            urls = [f"{base}/{rel}" for base in SHERPA_TTS_MIRRORS]
            _emit_status(options, f"正在下载中文语音模型（{rel}）…")
            base_progress = options.get("on_progress")

            def report(info: Dict[str, Any], _progress=base_progress) -> None:
                if not callable(_progress):
                    return
                total = int(info.get("total") or 0)
                loaded = int(info.get("loaded") or 0)
                percent = f" ({round(loaded / total * 100)}%)" if total > 0 else ""
                _progress({
                    **info,
                    "message": (
                        f"正在下载中文语音模型{percent} "
                        f"{voice_core.format_mb(loaded)} / "
                        f"{voice_core.format_mb(total)}"
                    ),
                })

            voice_core.download_file(
                urls, str(dest), {**options, "on_progress": report}
            )
    if not has_sherpa_tts_model({"modelDir": model_dir}):
        raise RuntimeError("中文语音播报模型文件不完整。")
    return _sherpa_paths(root)


def ensure_sherpa_tts(
    sherpa: Dict[str, Any],
    options: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    options = options or {}
    runtime_layout = voice_core.ensure_sherpa_runtime(
        {
            "runtimeDir": sherpa.get("runtimeDir") or "",
            "download": sherpa.get("download", True),
        },
        options,
    )
    files = ensure_sherpa_tts_model(sherpa, options)
    return {**runtime_layout, **files}


def _load_sherpa_module(
    prepared: Dict[str, str],
    options: Optional[Dict[str, Any]] = None,
) -> Any:
    options = options or {}
    loader = options.get("load_sherpa_module")
    if callable(loader):
        return loader()
    python_dir = prepared.get("pythonDir") or ""
    if python_dir and python_dir not in sys.path:
        sys.path.insert(0, python_dir)
    return importlib.import_module("sherpa_onnx")


def load_sherpa_tts(
    sherpa: Dict[str, Any],
    prepared: Dict[str, str],
    options: Optional[Dict[str, Any]] = None,
) -> Any:
    num_threads = max(1, min(8, int(sherpa.get("numThreads") or 2)))
    key = (
        prepared.get("pythonDir") or "",
        prepared.get("modelPath") or "",
        prepared.get("lexiconPath") or "",
        prepared.get("tokensPath") or "",
        prepared.get("dictDir") or "",
        prepared.get("ruleFsts") or "",
        num_threads,
    )
    with _TTS_CACHE_LOCK:
        cached = _TTS_CACHE.get(key)
    if cached is not None:
        return cached

    sherpa_lib = _load_sherpa_module(prepared, options)
    vits_config = sherpa_lib.OfflineTtsVitsModelConfig(
        model=prepared["modelPath"],
        lexicon=prepared["lexiconPath"],
        tokens=prepared["tokensPath"],
        dict_dir=prepared["dictDir"],
    )
    model_config = sherpa_lib.OfflineTtsModelConfig(
        vits=vits_config,
        num_threads=num_threads,
        debug=False,
        provider="cpu",
    )
    tts_config = sherpa_lib.OfflineTtsConfig(
        model=model_config,
        rule_fsts=prepared.get("ruleFsts") or "",
        max_num_sentences=1,
    )
    tts = sherpa_lib.OfflineTts(tts_config)
    with _TTS_CACHE_LOCK:
        _TTS_CACHE[key] = tts
    return tts


def _write_wav(path: str, samples: Any, sample_rate: int) -> None:
    pcm = array.array("h")
    for value in samples:
        number = int(round(float(value) * 32767.0))
        if number > 32767:
            number = 32767
        elif number < -32768:
            number = -32768
        pcm.append(number)
    if sys.byteorder == "big":
        pcm.byteswap()
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm.tobytes())


def synthesize_sherpa_wav(
    text: str,
    config: Dict[str, Any],
    options: Optional[Dict[str, Any]] = None,
) -> str:
    """用离线 sherpa-onnx 模型合成一段 WAV，返回临时文件路径。"""
    options = options or {}
    sherpa = config.get("sherpa") or {}
    prepared = ensure_sherpa_tts(sherpa, options)
    _emit_status(options, "正在合成语音…")
    tts = load_sherpa_tts(sherpa, prepared, options)
    audio = tts.generate(
        text,
        sid=int(sherpa.get("sid") or 0),
        speed=float(sherpa.get("speed") or 1.0),
    )
    samples = getattr(audio, "samples", None)
    sample_rate = int(getattr(audio, "sample_rate", 0) or 0)
    if samples is None or len(samples) == 0 or sample_rate <= 0:
        raise RuntimeError("语音合成没有返回音频。")

    fd, path = tempfile.mkstemp(prefix="fool-tts-", suffix=".wav")
    os.close(fd)
    try:
        _write_wav(path, samples, sample_rate)
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def _playback_command(
    wav_path: str,
    platform_name: Optional[str] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
) -> Tuple[List[str], Optional[bytes]]:
    system = (platform_name or sys.platform or "").lower()
    find = which or _which
    if system.startswith("win"):
        exe = find("powershell.exe") or find("powershell") or "powershell.exe"
        escaped = wav_path.replace("'", "''")
        script = f"(New-Object Media.SoundPlayer '{escaped}').PlaySync()"
        return [exe, "-NoProfile", "-NonInteractive", "-Command", script], None
    if system == "darwin":
        return [find("afplay") or "afplay", wav_path], None
    candidates = (
        ("aplay", ["-q"]),
        ("paplay", []),
        ("ffplay", ["-nodisp", "-autoexit", "-loglevel", "quiet"]),
    )
    for name, args in candidates:
        exe = find(name)
        if exe:
            return [exe, *args, wav_path], None
    return [], None


# ─────────────────────────────────────────────
# 引擎选择与命令构造
# ─────────────────────────────────────────────

def _which(name: str) -> Optional[str]:
    return shutil.which(name)


def _platform_engine_order(system: str) -> List[str]:
    if system.startswith("win"):
        return ["sapi", "espeak", "spd"]
    if system == "darwin":
        return ["say", "espeak", "spd"]
    return ["espeak", "spd"]


def _engine_available(
    engine: str,
    system: str,
    find: Callable[[str], Optional[str]],
) -> bool:
    if engine == "sapi":
        return system.startswith("win") and bool(
            find("powershell.exe") or find("powershell")
        )
    if engine == "say":
        return system == "darwin" and bool(find("say"))
    if engine == "espeak":
        return bool(find("espeak-ng") or find("espeak"))
    if engine == "spd":
        return bool(find("spd-say"))
    return False


def _resolve_system_engine(
    config: Optional[Dict[str, Any]] = None,
    platform_name: Optional[str] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[str]:
    system = (platform_name or sys.platform or "").lower()
    find = which or _which
    for name in _platform_engine_order(system):
        if _engine_available(name, system, find):
            return name
    return None


def resolve_engine(
    config: Optional[Dict[str, Any]] = None,
    platform_name: Optional[str] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[str]:
    """按配置和平台挑一个可用的语音引擎，没有则返回 None。"""
    config = config if config is not None else load_speech_config()
    system = (platform_name or sys.platform or "").lower()
    find = which or _which
    requested = str(config.get("engine") or "auto").lower()

    if requested == "sherpa":
        return "sherpa"
    if requested != "auto":
        return (
            requested
            if _engine_available(requested, system, find)
            else None
        )

    sherpa = config.get("sherpa") or {}
    can_use_sherpa = bool(sherpa.get("modelDir")) and bool(sherpa.get("runtimeDir"))
    if can_use_sherpa and has_sherpa_tts_model(sherpa):
        if voice_core.has_sherpa_runtime(
            {"runtimeDir": sherpa.get("runtimeDir") or ""}
        ) or voice_core._system_has_sherpa():
            return "sherpa"

    # Linux 上系统引擎是 espeak（机械音很重），有条件时优先用神经网络语音
    if can_use_sherpa and not system.startswith("win") and system != "darwin":
        if sherpa.get("download", True):
            return "sherpa"

    system_engine = _resolve_system_engine(config, platform_name, which)
    if system_engine:
        return system_engine

    if can_use_sherpa and sherpa.get("download", True):
        return "sherpa"
    return None


def build_command(
    engine: str,
    text: str,
    config: Optional[Dict[str, Any]] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
) -> Tuple[List[str], Optional[bytes]]:
    """返回 (命令参数, 需要从 stdin 喂入的字节)；不需要 stdin 时字节为 None。"""
    config = config or {}
    find = which or _which
    voice = str(config.get("voice") or "").strip()
    language = str(config.get("language") or "").strip()

    if engine == "sapi":
        exe = find("powershell.exe") or find("powershell") or "powershell.exe"
        encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        )
        if voice:
            escaped = voice.replace("'", "''")
            script += f"$s.SelectVoice('{escaped}'); "
        script += (
            "$t = [Text.Encoding]::UTF8.GetString("
            f"[Convert]::FromBase64String('{encoded}')); "
            "$s.Speak($t)"
        )
        return [exe, "-NoProfile", "-NonInteractive", "-Command", script], None

    if engine == "say":
        exe = find("say") or "say"
        command = [exe]
        if voice:
            command += ["-v", voice]
        command.append(text)
        return command, None

    if engine == "espeak":
        exe = find("espeak-ng") or find("espeak") or "espeak-ng"
        command = [exe]
        if language:
            command += ["-v", language]
        command.append("--stdin")
        return command, text.encode("utf-8")

    if engine == "spd":
        exe = find("spd-say") or "spd-say"
        command = [exe, "-w", "-e"]
        if voice:
            command += ["-y", voice]
        if language:
            command += ["-l", language]
        return command, text.encode("utf-8")

    raise ValueError(f"未知语音播报引擎：{engine}")


# ─────────────────────────────────────────────
# 播报
# ─────────────────────────────────────────────

def stop_speaking() -> None:
    """停掉当前正在播报的进程（也会取消正在合成的旧请求）。"""
    global _CURRENT, _GENERATION
    with _LOCK:
        _GENERATION += 1
        process, _CURRENT = _CURRENT, None
    if process is None:
        return
    try:
        if process.poll() is None:
            process.terminate()
    except Exception:  # noqa: BLE001 - 停止失败不影响主流程
        pass


def speak_text(
    text: str,
    config: Optional[Dict[str, Any]] = None,
    *,
    enabled: Optional[bool] = None,
    blocking: bool = False,
    platform_name: Optional[str] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    popen: Optional[Callable[..., Any]] = None,
    on_status: Optional[Callable[[str], None]] = None,
) -> bool:
    """把文本读出来。开始播放返回 True，被关闭/无文本/无可用引擎返回 False。"""
    global _CURRENT

    config = config if config is not None else load_speech_config()
    if enabled is None:
        enabled = bool(config.get("enabled", True))
    if not enabled:
        return False

    max_chars = int(config.get("maxChars") or DEFAULT_MAX_CHARS)
    spoken = prepare_text(text, max_chars)
    if not spoken:
        return False

    def emit_status(detail: str) -> None:
        if callable(on_status) and detail:
            try:
                on_status(detail)
            except Exception:  # noqa: BLE001
                pass

    engine = resolve_engine(config, platform_name=platform_name, which=which)
    if engine is None:
        return False

    # 新一轮播报先停掉旧的；同时记下代号，避免旧的慢合成结束后又抢着出声
    stop_speaking()
    with _LOCK:
        generation = _GENERATION

    def stale() -> bool:
        with _LOCK:
            return generation != _GENERATION

    wav_path = ""
    try:
        if engine == "sherpa":
            try:
                wav_path = synthesize_sherpa_wav(
                    spoken,
                    config,
                    {
                        "on_status": emit_status,
                        "on_progress": lambda info: emit_status(
                            info.get("message", "")
                            if isinstance(info, dict)
                            else ""
                        ),
                    },
                )
                if stale():
                    try:
                        os.unlink(wav_path)
                    except OSError:
                        pass
                    return False
                command, stdin_data = _playback_command(
                    wav_path, platform_name=platform_name, which=which
                )
                if not command:
                    raise RuntimeError("没有找到可用的音频播放程序")
            except Exception as error:  # noqa: BLE001 - 下载/合成失败回退系统引擎
                if wav_path:
                    try:
                        os.unlink(wav_path)
                    except OSError:
                        pass
                    wav_path = ""
                if stale():
                    return False
                emit_status(f"离线语音播报不可用（{error}），改用系统语音。")
                fallback = _resolve_system_engine(
                    config, platform_name=platform_name, which=which
                )
                if fallback is None:
                    return False
                engine = fallback
                command, stdin_data = build_command(
                    engine, spoken, config, which=which
                )
        else:
            try:
                command, stdin_data = build_command(
                    engine, spoken, config, which=which
                )
            except ValueError:
                return False
    except ValueError:
        return False

    if stale():
        if wav_path:
            try:
                os.unlink(wav_path)
            except OSError:
                pass
        return False

    factory = popen or subprocess.Popen
    try:
        process = factory(
            command,
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, ValueError):
        if wav_path:
            try:
                os.unlink(wav_path)
            except OSError:
                pass
        return False

    if stdin_data is not None:
        try:
            process.stdin.write(stdin_data)
            process.stdin.close()
        except (OSError, ValueError, AttributeError):
            pass

    stale_now = False
    with _LOCK:
        if generation != _GENERATION:
            stale_now = True
        else:
            _CURRENT = process
    if stale_now:
        try:
            process.terminate()
        except Exception:  # noqa: BLE001
            pass
        if wav_path:
            try:
                os.unlink(wav_path)
            except OSError:
                pass
        return False

    def cleanup_wav() -> None:
        if not wav_path:
            return
        try:
            os.unlink(wav_path)
        except OSError:
            pass

    if blocking:
        try:
            process.wait(timeout=SPEECH_TIMEOUT_S)
        except Exception:  # noqa: BLE001 - 超时或等待失败不阻塞对话
            try:
                process.terminate()
            except Exception:  # noqa: BLE001
                pass
        cleanup_wav()
    else:
        # 后台回收子进程，避免变成僵尸进程；放完再删临时 WAV
        def _reap(proc=process) -> None:
            try:
                proc.wait()
            except Exception:  # noqa: BLE001
                pass
            cleanup_wav()

        threading.Thread(target=_reap, daemon=True).start()
    return True


def cli_enabled(config: Optional[Dict[str, Any]] = None) -> bool:
    """终端入口是否应该播报：配置开启且 stdout 是终端。"""
    try:
        if not sys.stdout or not sys.stdout.isatty():
            return False
    except (AttributeError, ValueError, OSError):
        return False
    config = config if config is not None else load_speech_config()
    return bool(config.get("enabled", True))
