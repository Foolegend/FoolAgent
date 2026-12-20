#!/usr/bin/env python3
"""
mini_agent.py — 基于 Pi 哲学的最小 Agent Loop
四个原子工具，一个 while 循环，无框架依赖。

两种用法：
    python src/mini_agent.py              # 交互模式：一直问，一直答，上下文自动保留
    python src/mini_agent.py "你的任务"    # 单次任务：跑完就退出
"""

import inspect
import json
import locale
import os
import re
import signal
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

try:
    from anthropic import Anthropic
except ImportError:  # 没装 SDK 也能 import 本模块（跑测试用），真正调模型时才报错
    Anthropic = None

try:
    import skills
except ImportError:  # 直接运行本文件时，src 不一定在 sys.path 里
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import skills

try:
    import memory
except ImportError:  # 同上
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import memory

try:
    import compress
except ImportError:  # 同上
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import compress

try:
    import confirm
except ImportError:  # 同上
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import confirm

try:
    import agents
except ImportError:  # 同上
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import agents

try:
    import delegate
except ImportError:  # 同上
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import delegate

try:
    import speech
except ImportError:  # 同上
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import speech


# ─────────────────────────────────────────────
# 配置
# ─────────────────────────────────────────────
def _load_dotenv(path):
    """读 .env 文件，返回 dict。

    只支持 KEY=VALUE（可带引号、行尾注释），够用且不引第三方依赖。
    """
    values = {}
    if not path:
        return values
    file_path = Path(path)
    if not file_path.is_file():
        return values
    for raw_line in file_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] in ("'", '"'):
            quote = value[0]
            end = value.find(quote, 1)
            if end != -1:
                value = value[1:end]
        else:
            value = value.split(" #", 1)[0].strip()
        values[key] = value
    return values


def _find_dotenv():
    """按 优先级 找 .env：显式指定 > 当前目录 > 仓库根目录。"""
    candidates = [
        os.environ.get("ANTHROPIC_ENV_FILE"),
        str(Path.cwd() / ".env"),
        str(Path(__file__).resolve().parents[1] / ".env"),
    ]
    for candidate in candidates:
        loaded = _load_dotenv(candidate)
        if loaded:
            return loaded
    return {}


DOTENV = _find_dotenv()


def _setting(name, default=None):
    """配置读取顺序：.env > 环境变量 > 默认值。

    .env 优先，改完文件重启即可生效；.env 里没有的键再回退到环境变量。
    """
    return DOTENV.get(name) or os.environ.get(name) or default


def _first_setting(*names):
    """返回 (值, 来源变量名)。都没设置则为 (None, None)。

    记录来源是为了选鉴权方式：AUTH_TOKEN 类变量对应 Bearer 鉴权，
    ANTHROPIC_API_KEY 对应 x-api-key（新版 SDK 不接受两个一起传）。
    """
    for name in names:
        value = _setting(name)
        if value:
            return value, name
    return None, None


def _positive_int_setting(name, default):
    """读正整数配置；没设置、非法或 <= 0 时回退默认值。"""
    raw = _setting(name, "")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


MODEL = (
    _setting("FOOL_ANTHROPIC_MODEL")
    or _setting("FOOL_ANTHROPIC_DEFAULT_SONNET_MODEL")
    or "claude-sonnet-4-5"
)
BASE_URL = _setting("FOOL_ANTHROPIC_BASE_URL") or _setting("ANTHROPIC_BASE_URL")
AUTH_TOKEN, AUTH_TOKEN_SOURCE = _first_setting(
    "FOOL_ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
)
MAX_TOKENS = _positive_int_setting("FOOL_MAX_TOKENS", 8192)
MAX_LOOP = 30                    # 防止死循环
# 模型请求超时（秒）：端点不可达时尽快失败并提示，别让界面一直转圈
try:
    MODEL_TIMEOUT = float(_setting("FOOL_MODEL_TIMEOUT", "") or 60)
except (TypeError, ValueError):
    MODEL_TIMEOUT = 60.0
if MODEL_TIMEOUT <= 0:
    MODEL_TIMEOUT = 60.0
# 启动/打开页面时的连通性探测超时（秒）：尽快发现端点不可达并提示
try:
    PROBE_TIMEOUT = float(_setting("FOOL_MODEL_PROBE_TIMEOUT", "") or 5)
except (TypeError, ValueError):
    PROBE_TIMEOUT = 5.0
if PROBE_TIMEOUT <= 0:
    PROBE_TIMEOUT = 5.0

# .env.example 里的示例值；原样保留说明用户还没改配置
PLACEHOLDER_TOKENS = {"your-token-here", "sk-xxx", "replace-me", "changeme"}
CONFIG_HINT = (
    "请检查 .env 中的模型配置（FOOL_ANTHROPIC_BASE_URL、"
    "FOOL_ANTHROPIC_AUTH_TOKEN、FOOL_ANTHROPIC_MODEL，模板见 .env.example），"
    "改完重启服务。"
)
MAX_CONTEXT_CHARS = _positive_int_setting("FOOL_MAX_CONTEXT_CHARS", 600_000)
# 设置了就用 token 上限（优先于字符上限）；0 表示未启用，沿用字符上限
MAX_CONTEXT_TOKENS = _positive_int_setting("FOOL_MAX_CONTEXT_TOKENS", 0)
MAX_BASH_OUTPUT = 20000         # 单次输出上限，防止撑爆上下文
MAX_DENIALS = 3                 # 用户连续拒绝几次后，提醒模型别再死磕这个方向
ASSUME_YES_ENV = "DAYU_ASSUME_YES"   # 无头运行时显式放行有副作用的操作
WORKSPACE = Path.cwd().resolve() # 沙箱根目录

# bash 白名单：只允许这些命令前缀
# 注：文档原版没有 pwd，实测模型会反复调用它来确认位置，白白多耗两轮，
#     pwd 只读且输出的就是沙箱根目录，所以加进来。
BASH_WHITELIST = {
    "python", "python3", "pip", "pytest",
    "ls", "cat", "head", "tail", "wc", "grep", "find",
    "git", "make", "npm", "pnpm", "node",
    "df", "du", "ps", "echo", "date", "pwd", "cd", "rm",
}

# 白名单命令自己带"能执行白名单外的程序"的参数。只看命令名是不够的：
#   find . -exec sh -c "rm -rf /" ";"   命令名 find 在白名单内，实际会跑 rm
#   git -c 'alias.qa=!rm -rf /' qa      同理
# 这类参数一律禁掉，否则沙箱路径检查形同虚设。
FORBIDDEN_ARGS = {
    "find": {
        "-exec", "-execdir", "-ok", "-okdir",
        "-delete", "-fls", "-fprint", "-fprintf",
    },
}


_ENV_VAR_RE = re.compile(r"%[^%\s]+%")
_PY_VERSION_RE = re.compile(r"^python(\d)(\.\d+)?$")
_EXECUTABLE_SUFFIXES = (".exe", ".cmd", ".bat", ".com", ".ps1")
# 选项值里藏着的绝对路径：C:\... 、/...
_ABS_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|/)[^\s\"']*")


# ─────────────────────────────────────────────
# 模型客户端
# ─────────────────────────────────────────────

class _StreamingUnsupported(Exception):
    """服务端不接受流式请求，退回一次性调用。"""


class AnthropicCompatClient:
    """标准库实现的最小 Anthropic 兼容客户端（一次性 + 流式两种调用）。

    官方 anthropic SDK 没装/装不上时用它，对外接口完全一致，
    走的是同一个 Anthropic Messages API。

    流式：create(stream=True) 返回一个可迭代对象，产出原始 SSE 事件字典
    （content_block_start / content_block_delta / ...），和官方 SDK 的
    create(stream=True) 行为一致。
    """

    supports_streaming = True

    def __init__(self, token, base_url, timeout=MODEL_TIMEOUT):
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.messages = self

    def create(self, **kwargs):
        if kwargs.pop("stream", False):
            return self._stream(**kwargs)
        payload = dict(kwargs)
        payload.setdefault("max_tokens", 8192)
        with self._open(payload) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
        return _ApiResponse(
            content=data.get("content") or [],
            stop_reason=data.get("stop_reason"),
            usage=data.get("usage"),
        )

    def _open(self, payload, stream=False):
        """发起请求，返回打开的响应。失败时抛 RuntimeError。"""
        request = urllib.request.Request(
            f"{self.base_url}/v1/messages",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "content-type": "application/json",
                "x-api-key": self.token,
                "authorization": f"Bearer {self.token}",
                "anthropic-version": "2023-06-01",
                # 流式响应不能被压缩：压缩会把一条 SSE 消息切成几段
                "accept-encoding": "identity",
            },
        )
        try:
            return urllib.request.urlopen(request, timeout=self.timeout)
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", "replace")[:500]
            # 400/404/422 通常是"这个端点不收 stream 参数"，退回一次性调用
            if stream and error.code in (400, 404, 422):
                raise _StreamingUnsupported(f"HTTP {error.code}: {body}") from error
            raise RuntimeError(f"HTTP {error.code}: {body}") from error
        except urllib.error.URLError as error:
            raise RuntimeError(f"连接 {self.base_url} 失败：{error.reason}") from error

    def _stream(self, **kwargs):
        """流式调用：产出原始 SSE 事件字典。"""
        payload = dict(kwargs)
        payload["stream"] = True
        payload.setdefault("max_tokens", 8192)
        response = self._open(payload, stream=True)
        try:
            count = 0
            for event in _iter_sse(response):
                count += 1
                yield event
            if count == 0:
                raise _StreamingUnsupported("服务端没有返回任何流式事件")
        finally:
            response.close()


class _ApiResponse:
    """和 anthropic SDK 的响应对象保持同样的字段。"""

    def __init__(self, content, stop_reason, usage=None):
        self.content = content
        self.stop_reason = stop_reason
        self.usage = usage


def model_config_error():
    """检查模型配置：可用返回 None，否则返回给用户看的配置提示。"""
    if AUTH_TOKEN and AUTH_TOKEN.strip().lower() in PLACEHOLDER_TOKENS:
        return (
            "模型凭据还是 .env.example 里的占位值，"
            "请在 .env 中把 FOOL_ANTHROPIC_AUTH_TOKEN 换成真实 token"
        )
    if Anthropic is not None:
        if not AUTH_TOKEN:
            return (
                "未配置模型凭据：请在 .env 中设置 FOOL_ANTHROPIC_AUTH_TOKEN，"
                "或导出 ANTHROPIC_API_KEY"
            )
        return None
    if not AUTH_TOKEN or not BASE_URL:
        return (
            "未配置模型凭据：请在 .env 中设置 FOOL_ANTHROPIC_BASE_URL 和 "
            "FOOL_ANTHROPIC_AUTH_TOKEN（或安装 anthropic SDK 并导出 ANTHROPIC_API_KEY）"
        )
    return None


def _build_client(timeout=None, max_retries=None):
    """构造真实客户端。

    装了官方 SDK 就用 SDK（同时带 base_url 和 token），
    没装就用标准库兼容实现，两者对外接口一致。
    timeout / max_retries 可覆盖默认值（探测时用更短的超时、不重试）。
    """
    problem = model_config_error()
    if problem:
        raise RuntimeError(problem)

    timeout = MODEL_TIMEOUT if timeout is None else timeout
    if Anthropic is not None:
        kwargs = {}
        if BASE_URL:
            kwargs["base_url"] = BASE_URL
        # SDK 只允许一种凭据。变量叫 API_KEY 的走 x-api-key，
        # AUTH_TOKEN 类变量走网关常见的 Authorization: Bearer。
        if AUTH_TOKEN_SOURCE == "ANTHROPIC_API_KEY":
            kwargs["api_key"] = AUTH_TOKEN
        else:
            kwargs["auth_token"] = AUTH_TOKEN
        # 明确超时和重试次数：端点不可达时尽快失败，而不是挂十几分钟
        kwargs["timeout"] = timeout
        kwargs["max_retries"] = 1 if max_retries is None else max_retries
        return Anthropic(**kwargs)

    return AnthropicCompatClient(AUTH_TOKEN, BASE_URL, timeout=timeout)


def probe_model(timeout=None):
    """发一个最小请求探测模型是否可用。

    可用返回 None，否则返回给用户看的提示。超时用 PROBE_TIMEOUT，
    比正式请求短得多，并且不重试，让问题在几秒内暴露出来。
    """
    problem = model_config_error()
    if problem:
        return problem
    timeout = PROBE_TIMEOUT if timeout is None else timeout
    try:
        client = _build_client(timeout=timeout, max_retries=0)
        client.messages.create(
            model=MODEL,
            max_tokens=1,
            messages=[{"role": "user", "content": "ping"}],
        )
    except Exception as exc:  # noqa: BLE001 - 探测失败也要转成提示
        return _model_failure_message(exc, timeout=timeout)
    return None


def _model_failure_message(error, timeout=None) -> str:
    """把模型调用异常翻译成给用户看的提示：哪里错了 + 该去改哪。"""
    raw = str(error) or error.__class__.__name__
    status = getattr(error, "status_code", None) or getattr(error, "code", None)
    lower = raw.lower()
    timeout = MODEL_TIMEOUT if timeout is None else timeout

    if (
        isinstance(error, (TimeoutError, socket.timeout))
        or "timed out" in lower
        or "timeout" in lower
    ):
        hint = (
            f"模型服务响应超时（{timeout:g} 秒内没有返回），"
            "可能是网络不通或地址有误。" + CONFIG_HINT
        )
    elif (
        status in (401, 403)
        or "401" in raw
        or "unauthorized" in lower
        or "invalid api key" in lower
    ):
        hint = "模型鉴权失败，请检查 .env 中的 FOOL_ANTHROPIC_AUTH_TOKEN。" + CONFIG_HINT
    elif (
        status == 404
        or "model_not_found" in lower
        or ("not found" in lower and "model" in lower)
    ):
        hint = (
            "模型或接口地址不存在，请检查 .env 中的 "
            "FOOL_ANTHROPIC_BASE_URL 和 FOOL_ANTHROPIC_MODEL。"
        )
    elif (
        "connection" in lower
        or "urlopen error" in lower
        or "连接" in raw
        or "name or service not known" in lower
    ):
        hint = "连不上模型服务，请检查 .env 中的 FOOL_ANTHROPIC_BASE_URL 和网络。" + CONFIG_HINT
    else:
        hint = "模型不可用（服务异常或配置有误）。" + CONFIG_HINT
    return f"调用模型失败：{raw}\n{hint}"


# ─────────────────────────────────────────────
# 流式输出
# ─────────────────────────────────────────────

def _iter_sse(response):
    """把 SSE 响应解析成事件字典。

    Anthropic 的流式协议，每条消息形如：

        event: content_block_delta
        data: {"type": "content_block_delta", "index": 0, ...}

    空行分隔两条消息，事件类型在 data 的 JSON 里，event: 行只是提示。
    """
    data_lines = []
    for raw_line in response:
        line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
        if not line.strip():
            if data_lines:
                payload = "\n".join(data_lines)
                data_lines = []
                if payload.strip() == "[DONE]":
                    return
                try:
                    yield json.loads(payload)
                except json.JSONDecodeError:
                    continue
            continue
        if line.startswith(":"):
            continue  # 心跳 / 注释
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())

    # 收尾：最后一条消息后面没有空行
    if data_lines:
        payload = "\n".join(data_lines).strip()
        if payload and payload != "[DONE]":
            try:
                yield json.loads(payload)
            except json.JSONDecodeError:
                pass


class _StreamAssembler:
    """把流式增量还原成一条完整响应。

    协议：content_block_start 给出块的类型和元信息，content_block_delta
    逐块追加内容（tool_use 的参数是分片的 JSON 字符串），content_block_stop
    收尾，message_delta 给出 stop_reason。
    """

    def __init__(self):
        self._blocks = {}   # index → 块字典
        self._order = []    # 块的先后顺序
        self._json = {}     # index → 累积的 tool_use 参数 JSON
        self.stop_reason = None
        self.usage = None

    def feed(self, event):
        """吃进一个原始流事件，返回 (kind, text) 增量，没有增量则返回 None。"""
        etype = _block_field(event, "type")

        if etype == "message_start":
            message = _block_field(event, "message") or {}
            self.stop_reason = _block_field(message, "stop_reason")
            usage = _block_field(message, "usage")
            self.usage = _to_dict(usage) if usage is not None else None

        elif etype == "content_block_start":
            index = _block_field(event, "index") or 0
            block = _block_field(event, "content_block") or {}
            self._blocks[index] = _to_dict(block)
            self._remember(index)

        elif etype == "content_block_delta":
            index = _block_field(event, "index") or 0
            block = self._blocks.get(index)
            if block is None:
                block = {"type": "text", "text": ""}
                self._blocks[index] = block
                self._remember(index)
            delta = _block_field(event, "delta") or {}
            dtype = _block_field(delta, "type")

            if dtype == "text_delta":
                text = _block_field(delta, "text", "") or ""
                block["text"] = (block.get("text") or "") + text
                return ("text", text)
            if dtype == "thinking_delta":
                thinking = _block_field(delta, "thinking", "") or ""
                block["thinking"] = (block.get("thinking") or "") + thinking
                return ("thinking", thinking)
            if dtype == "signature_delta":
                signature = _block_field(delta, "signature", "") or ""
                block["signature"] = (block.get("signature") or "") + signature
            elif dtype == "input_json_delta":
                partial = _block_field(delta, "partial_json", "") or ""
                self._json[index] = self._json.get(index, "") + partial

        elif etype == "content_block_stop":
            self._finalize_json(_block_field(event, "index") or 0)

        elif etype == "message_delta":
            delta = _block_field(event, "delta") or {}
            stop_reason = _block_field(delta, "stop_reason")
            if stop_reason:
                self.stop_reason = stop_reason
            usage = _block_field(event, "usage")
            if usage:
                update = _to_dict(usage)
                base = dict(self.usage) if isinstance(self.usage, dict) else {}
                base.update(
                    {key: value for key, value in update.items() if value is not None}
                )
                self.usage = base

        return None

    def _remember(self, index):
        if index not in self._order:
            self._order.append(index)

    def _finalize_json(self, index):
        """把分片累积的 tool_use 参数拼成完整的 dict。"""
        raw = self._json.pop(index, None)
        if raw is None:
            return
        block = self._blocks.get(index)
        if block is None:
            return
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            parsed = {}
        if isinstance(parsed, dict):
            block["input"] = parsed

    def response(self):
        """拼好的完整响应。"""
        for index in list(self._order):
            self._finalize_json(index)  # 有些网关不发 content_block_stop
        content = [self._blocks[index] for index in self._order if index in self._blocks]
        return _ApiResponse(
            content=content, stop_reason=self.stop_reason, usage=self.usage
        )


def _to_dict(value):
    """把 SDK 的 pydantic 对象转成 dict；本来就是 dict 就复制一份。"""
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "model_dump"):
        return value.model_dump(exclude_none=True)
    return {}


def _supports_streaming(client) -> bool:
    """客户端是否支持流式调用。

    官方 SDK 的 messages.create 带 stream 参数；内置兼容客户端自己打了标记；
    只有 create() 的假 client（测试用）会被判定为不支持，自动退回一次性调用。
    """
    messages = getattr(client, "messages", None)
    if messages is None:
        return False
    if getattr(messages, "supports_streaming", False):
        return True
    create = getattr(messages, "create", None)
    if create is None:
        return False
    try:
        return "stream" in inspect.signature(create).parameters
    except (TypeError, ValueError):
        return False


def _request_model(client, on_delta, **kwargs):
    """调用模型，返回完整响应。

    支持流式时逐段回调 on_delta(kind, text)；服务端拒绝流式时退回一次性调用，
    此时整块文本当作一次增量吐出去，终端表现和流式一致。
    """
    if _supports_streaming(client):
        try:
            return _request_model_streaming(client, on_delta, **kwargs)
        except _StreamingUnsupported:
            pass  # 服务端不收 stream 参数，退回一次性

    response = client.messages.create(**kwargs)
    content = [
        block.model_dump(exclude_none=True) if hasattr(block, "model_dump") else block
        for block in (getattr(response, "content", None) or [])
    ]
    for block in content:
        btype = _block_field(block, "type")
        if btype == "text":
            on_delta("text", _block_field(block, "text", "") or "")
        elif btype == "thinking":
            on_delta("thinking", _block_field(block, "thinking", "") or "")
    return response


def _request_model_streaming(client, on_delta, **kwargs):
    """流式调用模型：边收边吐增量，最后返回拼好的响应。"""
    assembler = _StreamAssembler()
    stream = client.messages.create(stream=True, **kwargs)
    count = 0
    try:
        for raw in stream:
            count += 1
            delta = assembler.feed(raw)
            if delta:
                kind, text = delta
                on_delta(kind, text)
        if count == 0:
            raise _StreamingUnsupported("服务端没有返回任何流式事件")
    except Exception as e:
        status = getattr(e, "status_code", None)
        if status in (400, 404, 422):
            raise _StreamingUnsupported(str(e)) from e
        raise
    finally:
        close = getattr(stream, "close", None)
        if callable(close):
            close()
    return assembler.response()


# ─────────────────────────────────────────────
# 沙箱辅助
# ─────────────────────────────────────────────

def _resolve_path(path):
    """把 path 解析到 WORKSPACE 内部，越界返回 None。

    文档原版用 str.startswith 判断越界，会把 C:\\workspace2 误判成
    C:\\workspace 的子目录；这里改用 normcase + 分隔符前缀比较。
    """
    root = WORKSPACE.resolve()
    candidate = Path(path)
    target = candidate if candidate.is_absolute() else root / candidate
    try:
        resolved = target.resolve()
    except OSError:
        return None

    root_key = os.path.normcase(str(root))
    resolved_key = os.path.normcase(str(resolved))
    if resolved_key == root_key:
        return resolved
    if not resolved_key.startswith(root_key + os.sep):
        return None
    return resolved


def _tokenize(segment):
    """按空白切分一段命令：引号内不切，反斜杠保留（Windows 路径需要）。"""
    tokens, current, quote = [], [], None
    for ch in segment:
        if quote:
            if ch == quote:
                quote = None
            else:
                current.append(ch)
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch.isspace():
            if current:
                tokens.append("".join(current))
                current = []
            continue
        current.append(ch)
    if current:
        tokens.append("".join(current))
    return tokens


def _split_segments(command):
    """按 shell 分隔符切分命令：&& || & ; | 换行，引号内不切。

    白名单必须逐段校验，否则 `echo ok && rm -rf /` 会靠首段蒙混过关。
    """
    segments, current, quote = [], [], None
    index, length = 0, len(command)
    while index < length:
        ch = command[index]
        if quote:
            current.append(ch)
            if ch == quote:
                quote = None
            index += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            current.append(ch)
            index += 1
            continue
        if command[index:index + 2] in ("&&", "||"):
            segments.append("".join(current))
            current = []
            index += 2
            continue
        if ch in ("&", ";", "|", "\n", "\r"):
            segments.append("".join(current))
            current = []
            index += 1
            continue
        current.append(ch)
        index += 1
    segments.append("".join(current))
    return [segment.strip() for segment in segments if segment.strip()]


def _translate_separators(command):
    r"""把 POSIX 风格的 `;` 分隔符翻译成 Windows cmd.exe 认的 `&`。

    cmd.exe 只把 & && || | 和换行当分隔符，`;` 是普通字符：
        python hello.py; echo done
    在 cmd.exe 里会变成 `python` 带三个参数 hello.py; / echo / done，
    连文件名都被带上了分号。POSIX shell 里 `;` 是顺序执行，cmd.exe 里对应的是 `&`。

    引号内的 `;` 不动（cmd.exe 里引号内的 ; 是普通字符）；
    反斜杠转义的 `\;` 也不动（留给 find -exec 这类用法）。
    """
    out = []
    quote = None
    index, length = 0, len(command)
    while index < length:
        ch = command[index]
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
            index += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            index += 1
            continue
        if ch == ";" and (not out or out[-1] != "\\"):
            out.append(" & ")
            index += 1
            continue
        out.append(ch)
        index += 1
    return "".join(out)


def _head_command(segment):
    """取一段命令真正执行的程序名（跳过 FOO=bar 这类环境变量前缀）。"""
    for token in _tokenize(segment):
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token):
            continue
        return token
    return ""


def _check_git_args(tokens):
    """检查 git 的参数：能不能打开命令执行能力，或写到工作区之外。

    返回错误信息，None 表示通过。
    """
    args = tokens[1:]

    # 子命令之前的全局选项：git -c key=val 里任何 key 都可能打开执行能力
    # （alias. / core.sshCommand / core.pager / core.hooksPath ...），一律禁。
    # 子命令自己的同名选项（git commit -c HEAD~1）是合法用法，不动。
    for token in args:
        if not token.startswith("-"):
            break
        if token in ("-c", "--config-env"):
            return f"错误：不允许 'git {token}'，它能执行白名单外的程序"
        if token == "--exec-path":
            return "错误：不允许 'git --exec-path'，它能执行白名单外的程序"

    # git config：--global/--system/--file 写到工作区之外，
    # alias.* 和以 ! 开头的值会留下以后被 git 执行的内容。
    subcommand = next((token for token in args if not token.startswith("-")), "")
    if subcommand == "config":
        for token in args:
            if token.startswith(("--global", "--system", "--file", "--edit")):
                return f"错误：不允许 'git config {token}'，它会写到工作区之外"
        for token in args:
            if "alias." in token.lower() or token.startswith("!"):
                return "错误：不允许 'git config' 定义 alias，它能执行白名单外的程序"
    return None


def _check_cd_args(tokens):
    """cd 只能切到沙箱内已存在的目录；空参/选项/变量展开都不允许。"""
    args = [
        token for token in tokens[1:]
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token)
    ]
    if not args:
        return "错误：cd 需要指定沙箱内的目录（每次都从工作目录开始执行）"
    if len(args) != 1:
        return "错误：cd 只接受一个目录参数"
    target = args[0]
    if target.startswith("-"):
        return f"错误：不允许 'cd {target}'，请直接写目标目录"
    if "$" in target or _ENV_VAR_RE.search(target):
        return f"错误：路径 {target} 含变量展开，无法确认是否越界，请改用沙箱内的相对路径"
    resolved = _resolve_path(target)
    if resolved is None:
        return f"错误：路径越界 {target}"
    if not resolved.is_dir():
        return f"错误：目录不存在 {target}"
    return None


def _check_rm_args(tokens):
    """rm 只能删工作区里的路径，且不允许把工作区根目录整个删掉。"""
    targets = []
    end_options = False
    for token in tokens[1:]:
        if not end_options and token == "--":
            end_options = True
            continue
        if not end_options and token.startswith("-"):
            continue
        targets.append(token)

    root = WORKSPACE.resolve()
    for target in targets:
        if "$" in target or _ENV_VAR_RE.search(target):
            return f"错误：路径 {target} 含变量展开，无法确认是否越界，请改用沙箱内的相对路径"
        resolved = _resolve_path(target)
        if resolved is None:
            return f"错误：路径越界 {target}"
        if resolved == root:
            return f"错误：不允许删除工作区根目录 {target}"
    return None


def _check_command_arguments(base, tokens):
    """检查白名单命令的参数是否越权。返回错误信息，None 表示通过。"""
    for arg in tokens[1:]:
        if arg in FORBIDDEN_ARGS.get(base, ()):
            return f"错误：不允许 '{base} {arg}'，它能执行白名单外的程序"
    if base == "cd":
        return _check_cd_args(tokens)
    if base == "rm":
        return _check_rm_args(tokens)
    if base == "git":
        return _check_git_args(tokens)
    return None


def _normalize_command_name(token):
    """取命令规范名：basename、去可执行后缀、归一 python 版本号。"""
    cleaned = token.strip().strip('"').strip("'").replace("\\", "/")
    name = os.path.basename(cleaned).lower()
    for suffix in _EXECUTABLE_SUFFIXES:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    matched = _PY_VERSION_RE.match(name)
    if matched:
        name = "python" + matched.group(1)
    return name


def _check_path_argument(token):
    """参数里的路径不能越出沙箱。返回错误信息，None 表示通过。

    选项里带的路径也要查：`--output=/tmp/x`、`--git-dir=/tmp/y` 这种
    路径藏在等号后面，只看整个 token 是不是以 "-" 开头会漏掉。
    """
    if not token:
        return None
    if token.startswith("-"):
        if "=" in token:
            value = token.split("=", 1)[1]
            # 值里可能藏着绝对路径，甚至带前缀（--pretty=format:C:\x）
            for candidate in _ABS_PATH_RE.findall(value):
                error = _check_path_argument(candidate)
                if error:
                    return error.replace(candidate, f"{token} 里的 {candidate}", 1)
        return None
    if token.startswith("~"):
        return f"错误：路径 {token} 使用了 ~ 展开，超出沙箱范围"
    if _ENV_VAR_RE.search(token):
        return f"错误：参数 {token} 含环境变量展开，无法确认是否越界，请改用沙箱内的相对路径"
    if not os.path.isabs(token) and ".." not in Path(token).parts and token not in (".", ".."):
        return None
    if _resolve_path(token) is None:
        return f"错误：路径越界 {token}"
    return None


def _kill_process_tree(process):
    """连同子孙进程一起杀掉。

    只杀父进程不够：shell=True 时父进程是 cmd.exe/bash，真正的 python 是
    它的子进程，管道仍被持有，超时形同虚设。
    """
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                timeout=10,
            )
        else:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        try:
            process.kill()
        except OSError:
            pass


def _decode_output(data, fallback=None):
    """解码子进程输出（bytes → str）。

    Windows 的管道里同时流着两种编码：
      - cmd 内建命令（echo/dir）按 OEM 代码页输出，中文环境下是 GBK；
      - MSYS 工具（ls/cat/git/python）按 UTF-8 输出。
    固定用 locale 编码解，MSYS 那边的中文就变成乱码（UTF-8 被当 GBK 读）。
    所以先按 UTF-8 严格解，失败再退回本地代码页，最后用替换字符兜底。
    """
    if not data:
        return ""
    for encoding in ("utf-8", fallback or locale.getpreferredencoding(False)):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _run_command(command, timeout):
    """执行命令，返回 (stdout, stderr, returncode)。超时抛 TimeoutExpired。"""
    kwargs = {
        "shell": True,
        "cwd": str(WORKSPACE),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    # 有确认服务的话，把地址传给子进程——它要执行有副作用的操作时，
    # 得通过同一条通道回到用户那边去问。环境变量天然会往下传。
    addr = confirm.get_addr()
    if addr:
        kwargs["env"] = {**os.environ, confirm.ADDR_ENV: addr}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    process = subprocess.Popen(command, **kwargs)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(process)
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            stdout, stderr = b"", b""
        raise subprocess.TimeoutExpired(command, timeout, output=stdout)
    return _decode_output(stdout), _decode_output(stderr), process.returncode or 0


# ─────────────────────────────────────────────
# 工具实现（每个工具返回字符串，异常也返回字符串）
# ─────────────────────────────────────────────

def tool_read(path: str, offset: int = 0, limit: int = 2000) -> str:
    """读取文件，支持分页。"""
    try:
        p = _resolve_path(path)
        if p is None:
            return f"错误：路径越界 {path}"
        if not p.exists():
            return f"错误：文件不存在 {path}"
        if p.is_dir():
            return f"错误：{path} 是目录，不是文件"
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return f"错误：{path} 不是 UTF-8 编码的文本文件"
        offset = max(0, int(offset))
        limit = max(1, int(limit))
        lines = text.splitlines()
        chunk = lines[offset:offset + limit]
        if not chunk:
            return f"（{path} 在第 {offset + 1} 行之后没有内容）"
        # 带行号输出，方便后续 edit 定位
        return "\n".join(f"{i + offset + 1}\t{line}" for i, line in enumerate(chunk))
    except Exception as e:
        return f"错误：{e}"


def tool_write(path: str, content: str) -> str:
    """写入/覆盖文件。"""
    try:
        p = _resolve_path(path)
        if p is None:
            return f"错误：路径越界 {path}"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"已写入 {path}（{len(content)} 字符）"
    except Exception as e:
        return f"错误：{e}"


def tool_edit(path: str, old_text: str, new_text: str) -> str:
    """精确替换。old_text 必须在文件中唯一出现。"""
    try:
        p = _resolve_path(path)
        if p is None:
            return f"错误：路径越界 {path}"
        if not p.exists():
            return f"错误：文件不存在 {path}"
        text = p.read_text(encoding="utf-8")
        count = text.count(old_text)
        if count == 0:
            return f"错误：未找到待替换文本，请先用 read 确认内容"
        if count > 1:
            return f"错误：待替换文本出现 {count} 次，不唯一，请提供更长的上下文"
        p.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")
        return f"已编辑 {path}"
    except Exception as e:
        return f"错误：{e}"


def tool_bash(command: str, timeout: int = 60) -> str:
    """执行 shell 命令，白名单 + 路径限制 + 超时保护。"""
    try:
        command = (command or "").strip()
        if not command:
            return "错误：命令为空"

        # 命令替换 $(...) / `...` 能藏住任意命令，绕过白名单，直接拒绝
        if "$(" in command or "`" in command:
            return "错误：不允许命令替换（$( ) 或反引号），请直接写命令"

        # 逐段校验：每一段的命令都要在白名单内，路径都要在沙箱内
        for segment in _split_segments(command):
            head = _head_command(segment)
            if not head:
                continue
            # 处理 ./xxx 或 /usr/bin/xxx 形式
            base = _normalize_command_name(head)
            if base not in BASH_WHITELIST:
                return f"错误：命令 '{base}' 不在白名单内，允许：{sorted(BASH_WHITELIST)}"
            # python -c "..." 等于绕过白名单直接执行任意代码
            tokens = _tokenize(segment)
            if base in ("python", "python3", "node") and any(
                arg in ("-c", "-e", "-p", "--eval") for arg in tokens[1:]
            ):
                return (
                    f"错误：不允许 '{base} -c' 内联执行代码，"
                    "请先用 write 工具写出脚本文件，再运行该脚本"
                )
            # 命令名在白名单里，但参数能再拉起一个白名单外的程序
            arg_error = _check_command_arguments(base, tokens)
            if arg_error:
                return arg_error
            for token in tokens[1:]:
                path_error = _check_path_argument(token)
                if path_error:
                    return path_error

        # 校验用 POSIX 语义逐段切；执行前按当前 shell 的语义对齐，
        # 否则 Windows 上 `a; b` 会被 cmd.exe 当成 `a` 的参数（见 _translate_separators）
        if os.name == "nt":
            command = _translate_separators(command)

        stdout, stderr, returncode = _run_command(command, max(1, int(timeout)))
        output = stdout
        if stderr:
            output += f"\n[stderr]\n{stderr}"
        if returncode != 0:
            output += f"\n[exit code] {returncode}"
        # 截断超长输出，防止撑爆上下文
        if len(output) > MAX_BASH_OUTPUT:
            output = output[:MAX_BASH_OUTPUT] + f"\n...（输出截断，共 {len(output)} 字符）"
        return output or "（无输出）"
    except subprocess.TimeoutExpired:
        return f"错误：命令超时（{timeout}s）"
    except Exception as e:
        return f"错误：{e}"


# ─────────────────────────────────────────────
# 工具注册表（给 API 的 schema）
# ─────────────────────────────────────────────

TOOLS = [
    {
        "name": "read",
        "description": "读取文件内容，返回带行号的文本。大文件用 offset/limit 分页。",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对于工作目录的路径"},
                "offset": {"type": "integer", "description": "起始行号（0-based）", "default": 0},
                "limit": {"type": "integer", "description": "读取行数", "default": 2000},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write",
        "description": "创建或覆盖写入文件。",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "edit",
        "description": "精确替换文件中的一段文本。old_text 必须在文件中唯一出现，否则报错。",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_text": {"type": "string", "description": "待替换的原文（需唯一）"},
                "new_text": {"type": "string", "description": "替换后的新文本"},
            },
            "required": ["path", "old_text", "new_text"],
        },
    },
    {
        "name": "bash",
        "description": "执行 shell 命令。仅允许白名单内的命令（python/git/ls/grep 等）。",
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout": {"type": "integer", "description": "超时秒数", "default": 60},
            },
            "required": ["command"],
        },
    },
]

TOOL_IMPL = {
    "read": tool_read,
    "write": tool_write,
    "edit": tool_edit,
    "bash": tool_bash,
}

# ─────────────────────────────────────────────
# 派活通道（delegate）
# ─────────────────────────────────────────────
# delegate 不是原语：它是父 agent 独有的委派通道，不碰工作区，
# 只把子任务交给另一个执行者。所以它不进 TOOLS/TOOL_IMPL——
# 那两个注册表只放 read/write/edit/bash 四个原语。
#
# 谁有它：只有父 agent（没有 AGENT.md 人格的那个）。
# 子 agent 的工具集由 AGENT.md 的 tools: 白名单决定，
# 而白名单只认原语（agents.KNOWN_TOOLS），所以子 agent 拿不到 delegate。
DELEGATE_TOOL = "delegate"


def tool_delegate(task: str, agent: str, timeout: int = 600,
                  on_event=None) -> str:
    """把一个自成一体的子任务派给另一个 agent 去干。

    子 agent 跑在独立进程里（见 delegate.py）：上下文是空的，
    工具按它自己的白名单限制，有副作用的操作照样会转问用户。
    on_event 给了的话，子 agent 每走一步都会回调一个结构化事件。
    """
    return delegate.run(
        task=task, agent=agent, base=WORKSPACE,
        timeout=timeout, on_event=on_event,
    )


def build_api_tools(allowed_tools, specs=()) -> list:
    """给 API 的工具清单。

    delegate 的描述里要列出当前能派的 agent（磁盘上随时会变），
    所以它的 schema 不在静态的 TOOLS 里，每次现取。
    """
    tools = [tool for tool in TOOLS if tool["name"] in allowed_tools]
    if DELEGATE_TOOL in allowed_tools and specs:
        tools.append(delegate.schema(specs))
    return tools


# 可执行的工具：四个原语 + 派活通道。白名单校验只管"能不能调"，
# 这里管"调了之后跑什么"。
CALLABLE_TOOLS = {**TOOL_IMPL, DELEGATE_TOOL: tool_delegate}

# ─────────────────────────────────────────────
# System Prompt（刻意保持极简，学 Pi）
# ─────────────────────────────────────────────

AGENT_NAME = "拙愚智能"

# 默认身份：没有指定 agent 定义时用这个
_DEFAULT_IDENTITY = f"""你叫「{AGENT_NAME}」，是一个运行在终端里的编程助手。"""

# 工作原则 + 回复风格。不管是默认身份还是派出去的 agent，都遵守这套
_PRINCIPLES = """

工作原则：
1. 先读后改。修改任何文件前，必须先用 read 确认当前内容。
2. edit 的 old_text 必须唯一。如果不唯一，提供更长的上下文。
3. 用 bash 执行命令验证你的修改。不要假设代码能跑。
4. 需要外部能力时，写脚本或调用 CLI，不要等待新工具。
5. 每次工具调用后，观察输出再决定下一步。不要连续盲写。

回复风格：简洁。不要复述文件内容，直接说做了什么、下一步做什么。"""

SYSTEM_PROMPT = _DEFAULT_IDENTITY + _PRINCIPLES

# 四个原语：唯一能碰工作区的工具。子 agent 的 AGENT.md 白名单只认这些。
ALL_TOOL_NAMES = ("read", "write", "edit", "bash")


def _tool_block(tool_names) -> str:
    """说清楚这个 agent 有哪些工具可用。"""
    names = list(tool_names) if tool_names is not None else list(ALL_TOOL_NAMES)
    # 按原语的固定顺序列，避免集合迭代顺序让措辞在两种分支间乱跳
    primitives = [n for n in ALL_TOOL_NAMES if n in names]
    if not primitives:
        return "你没有可用的原语工具，只能看和说，不能动手。"
    if primitives == list(ALL_TOOL_NAMES):
        text = "你有四个原语工具：read、write、edit、bash。所有复杂任务都基于这四个原语完成。"
    else:
        text = (
            f"你只能使用这些原语工具：{'、'.join(primitives)}。"
            "所有复杂任务都基于这些原语完成，其它工具不可用。"
        )
    if DELEGATE_TOOL in names:
        text += (
            "另外有 delegate 工具：把一个自成一体的子任务交给专门的 agent 去干"
            "（可派的 agent 见该工具的说明）。"
        )
    return text


# 有副作用的工具：执行前先问过用户（read 是只读的，不用问）
CONFIRM_TOOLS = {"write", "edit", "bash"}


def build_system_prompt(workspace=None, persona=None, tool_names=None) -> str:
    """system prompt = 身份 + 跨会话记忆 + 派活说明 + 技能索引 + 工作原则。

    persona 给了就用它当身份（派出去的 agent 有自己的人格），
    否则用默认身份。上下文每次调用时现取：记了新东西、放了新技能包，
    下次提问就生效。

    tool_names 不给时按"默认的父 agent"算——它有 delegate（如果存在可派的 agent）。
    派活说明只给有 delegate 的调用方；子 agent 看不到这些。
    """
    base = Path(workspace) if workspace is not None else WORKSPACE
    names = (
        list(tool_names) if tool_names is not None
        else list(ALL_TOOL_NAMES) + [DELEGATE_TOOL]
    )

    blocks = []
    # 记忆放前面：它说的是"你是谁、用户要什么"，比索引更贴近对话
    # 脚本不在工作区里（比如跑在临时目录），就别教模型怎么调它
    cli = "src/memory.py" if (base / "src" / "memory.py").is_file() else None
    memory_block = memory.prompt_block(base, cli=cli)
    if memory_block:
        blocks.append(memory_block)

    # 派活说明：名单和职责在 delegate 工具的描述里，这里只点判断标准。
    # 没有 delegate、或者根本没有可派的 agent，就不提这回事。
    if DELEGATE_TOOL in names and agents.find_agents(base):
        blocks.append(agents.delegate_note())

    skills_block = skills.index_for(base)
    if skills_block:
        blocks.append(skills_block)

    if persona:
        head = f"{persona}\n\n{_tool_block(names)}"
    else:
        head = _DEFAULT_IDENTITY

    if not blocks:
        return head + _PRINCIPLES
    return head + "\n\n" + "\n\n".join(blocks) + _PRINCIPLES


# ─────────────────────────────────────────────
# Agent Loop（核心，就这一个 while）
# ─────────────────────────────────────────────

def _estimate_chars(messages):
    total = 0
    for message in messages:
        try:
            total += len(json.dumps(message, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            total += len(str(message))
    return total


def _usage_int(usage, name):
    value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _response_usage_tokens(response):
    """取响应的 (输入 token 总数, 输出 token 数)；没有 usage 返回 (None, None)。"""
    usage = getattr(response, "usage", None)
    if usage is None:
        return None, None
    input_tokens = _usage_int(usage, "input_tokens")
    if input_tokens is not None:
        # 开了 prompt cache 时 input_tokens 不含缓存部分，要一起算进上下文
        for name in ("cache_creation_input_tokens", "cache_read_input_tokens"):
            extra = _usage_int(usage, name)
            if extra:
                input_tokens += extra
    return input_tokens, _usage_int(usage, "output_tokens")


def _estimate_context_tokens(messages, anchor=None):
    """估算当前上下文 token 数。

    anchor 是 (精确 token 数, 对应消息条数)：上一轮响应 usage.input_tokens
    给出了当时请求的精确值，之后新增的消息（工具结果等）用本地估算补上。
    没有锚点时退回纯本地估算。
    """
    if anchor is not None:
        base, prefix_len = anchor
        if 0 <= prefix_len <= len(messages):
            return base + compress.estimate_tokens(messages[prefix_len:])
    return compress.estimate_tokens(messages)


def _block_field(block, name, default=None):
    """兼容 SDK 的对象式 block 和测试里的字典式 block。"""
    if isinstance(block, dict):
        return block.get(name, default)
    return getattr(block, name, default)


def _stop(messages, text):
    """把终止原因也记进历史，保证多轮对话里 user/assistant 始终交替。

    不这样做的话，出错的那一轮会在历史里留下一条没有回复的 user 消息，
    下一轮就变成连续两条 user，部分兼容网关会直接拒绝请求。
    """
    messages.append({"role": "assistant", "content": [{"type": "text", "text": text}]})
    return text


def _clean_input(text):
    """修掉管道输入被按错误代码页解码后留下的代理字符。

    真实终端里 input() 直接给正确的 str，这里原样返回。
    但 `printf '中文' | python ...` 这类管道，stdin 会按本地代码页（中文
    Windows 上是 GBK）解码，UTF-8 字节就变成 \\udcXX 代理字符；
    带着它去 json.dumps().encode("utf-8") 会直接抛异常。
    用 surrogateescape 把字节原样取回来，再按 UTF-8 重解一次即可。
    """
    if not text or not any("\ud800" <= ch <= "\udfff" for ch in text):
        return text
    local = locale.getpreferredencoding(False)
    candidates = []
    for encoding in (getattr(sys.stdin, "encoding", None), local, "utf-8", "gbk"):
        if encoding and encoding not in candidates:
            candidates.append(encoding)
    for source in candidates:
        try:
            raw = text.encode(source, "surrogateescape")
        except (UnicodeEncodeError, LookupError):
            continue
        for target in ("utf-8", local):
            try:
                return raw.decode(target)
            except (UnicodeDecodeError, LookupError):
                continue
    return text.encode("utf-8", "replace").decode("utf-8")


def run_agent(
    user_input: str,
    client=None,
    verbose: bool = True,
    history=None,
    on_event=None,
    on_text=None,
    on_confirm=None,
    agent=None,
) -> str:
    """跑完整个 agent loop，返回模型最后一段文本。

    client 可注入，便于测试时用假 client 跑完整流程。
    history 传入一个列表时，本轮对话会追加进该列表，下一轮继续用它，
    就得到多轮对话；不传则每次都是独立的一轮。
    on_text 传入回调时，模型每吐出一段文字就回调一次（kind 省略，参数是文本），
    终端用它做"边生成边显示"。
    on_confirm 传入回调时，写文件 / 改文件 / 执行命令之前会先问一遍
    （回调签名 on_confirm(name, args) -> bool）。返回 False 就不执行，
    把"用户拒绝"当成工具结果回给模型，让它换个思路而不是重试。
    agent 传入一个 AgentSpec（见 agents.py）时，这个 agent 就有自己的人格
    （系统提示词）、自己的工具白名单、可以有自己的模型。
    on_event 传入回调时，循环会把结构化进度事件交给它（供 Web 前端实时展示）：
        {"type": "step", "step": 1}
        {"type": "text_delta", "text": "..."}     # 流式模式下逐段到达
        {"type": "thinking_delta", "text": "..."}  # 同上
        {"type": "thinking", "text": "..."}        # 非流式模式下的整块思考
        {"type": "assistant_text", "text": "..."}  # 非流式模式下的过渡性文字
        {"type": "tool_call", "id": "...", "name": "read", "input": {...}}
        {"type": "tool_result", "id": "...", "name": "read", "output": "..."}
        {"type": "tool_denied", "id": "...", "name": "bash"}   # 用户拒绝了
        {"type": "final", "text": "..."} / {"type": "error", "message": "..."}
    """
    messages = history if history is not None else []
    messages.append({"role": "user", "content": _clean_input(user_input)})

    # agent 定义决定人格、工具白名单、模型；没给就是默认的那个 agent
    if agent is not None:
        allowed_tools = set(agent.allowed_tools(ALL_TOOL_NAMES))
        persona = agent.prompt
        model = agent.model or MODEL
        # 子 agent 没有 delegate：它的白名单只认四个原语
        delegate_specs = []
    else:
        allowed_tools = set(ALL_TOOL_NAMES)
        persona = None
        model = MODEL
        # 父 agent 才派活；没有 agent 定义就没这条通道
        delegate_specs = delegate.specs(WORKSPACE)
        if delegate_specs:
            allowed_tools.add(DELEGATE_TOOL)
    api_tools = build_api_tools(allowed_tools, delegate_specs)

    def emit(event):
        """把进度推给调用方。回调异常直接向上抛：Web 端靠它感知浏览器断开。"""
        if on_event is not None:
            on_event(event)

    def fail(text):
        """出错时先把原因推给前端，再把终止消息补进历史。"""
        emit({"type": "error", "message": text})
        if verbose:
            # 交互终端也要看到原因，不能只返回字符串让屏幕一片空白
            print(f"\n{text}")
        return _stop(messages, text)

    if client is None:
        try:
            client = _build_client()  # 真实访问：配置从 .env / 环境变量读
        except Exception as e:  # noqa: BLE001 - 配置缺失也要明确告诉用户去改哪
            return fail(f"模型不可用：{e}\n{CONFIG_HINT}")

    # 客户端支持流式就流式：模型边生成，文字边往外送
    streaming = _supports_streaming(client)
    # 本步是否已经打印过文字（决定工具行要不要另起一行）
    printed = {"text": False}
    # 用户连续拒绝了几次——被拒多了要让模型换个方向，别死磕
    denied = {"count": 0}
    # 上一轮响应的精确 token 锚点：(总 token 数, 对应消息条数)
    token_anchor = None

    def handle_delta(kind, text):
        """处理一段增量文本：终端直接打印，Web 端转成事件。"""
        if not text:
            return
        if kind == "text" and on_text is not None:
            on_text(text)
            printed["text"] = True
        if streaming:
            emit({"type": f"{kind}_delta", "text": text})

    for step in range(MAX_LOOP):
        if verbose:
            print(f"\n{'─' * 50}\n[Step {step + 1}] {AGENT_NAME}")
        emit({"type": "step", "step": step + 1})
        printed["text"] = False

        # 上下文超限就压缩：先瘦身旧工具输出，不够再成对丢弃旧轮次。
        # 不做模型摘要——那会丢信息还多一次 API 调用（见 compress.py 的说明）。
        # 设置了 FOOL_MAX_CONTEXT_TOKENS 时按 token 判断（优先），否则按字符数。
        if MAX_CONTEXT_TOKENS > 0:
            used = _estimate_context_tokens(messages, token_anchor)
            limit = MAX_CONTEXT_TOKENS
            unit = "token"
        else:
            used = _estimate_chars(messages)
            limit = MAX_CONTEXT_CHARS
            unit = "字符"
        if used > limit:
            if unit == "token":
                compressed = compress.compress_messages(messages, max_tokens=limit)
            else:
                compressed = compress.compress_messages(messages, max_chars=limit)
            problems = compress.check_invariants(compressed)
            if problems:
                # 压坏了就别压了，让报错逻辑接管（原来的路：让人手动处理）
                return fail(
                    f"上下文超过 {limit} {unit}上限，压缩后消息结构异常："
                    f"{problems[0]}。请手动拆分任务，或输入 /clear 清空会话。",
                )
            messages[:] = compressed
            token_anchor = None
            after = (
                _estimate_context_tokens(messages)
                if unit == "token" else _estimate_chars(messages)
            )
            if verbose:
                print(f"  （上下文已压缩到 {after} {unit}）")
            if after > limit:
                return fail(
                    f"上下文超过 {limit} {unit}上限，压缩后仍然超限。"
                    "请手动拆分任务，或输入 /clear 清空会话。",
                )

        # 1. 调模型
        request_len = len(messages)
        try:
            response = _request_model(
                client,
                on_delta=handle_delta,
                model=model,
                max_tokens=MAX_TOKENS,
                system=build_system_prompt(
                    persona=persona, tool_names=allowed_tools,
                ),
                tools=api_tools or None,
                messages=list(messages),
            )
        except Exception as e:
            return fail(_model_failure_message(e))

        # 2. 把模型输出追加进历史
        content = [
            block.model_dump(exclude_none=True) if hasattr(block, "model_dump") else block
            for block in (getattr(response, "content", None) or [])
        ]
        messages.append({"role": "assistant", "content": content})

        # 用响应 usage 校准上下文 token：输入 + 输出是精确值，
        # 之后新追加的工具结果在下一轮判断时按本地估算补齐
        input_tokens, output_tokens = _response_usage_tokens(response)
        if input_tokens is not None:
            if output_tokens is not None:
                token_anchor = (input_tokens + output_tokens, len(messages))
            else:
                token_anchor = (input_tokens, request_len)

        # 中间过程也给前端看一眼：思考块、以及调用工具前说的过渡性文字。
        # 流式模式下这些内容已经作为增量实时推过了，这里不重复推。
        if not streaming:
            for block in content:
                block_type = _block_field(block, "type")
                if block_type == "thinking":
                    text = _block_field(block, "thinking", "") or ""
                    if text:
                        emit({"type": "thinking", "text": text[:4000]})
                elif block_type == "text" and response.stop_reason != "end_turn":
                    text = _block_field(block, "text", "") or ""
                    if text:
                        emit({"type": "assistant_text", "text": text})

        # 3. 如果模型不再调工具，任务结束
        if response.stop_reason == "end_turn":
            # 提取纯文本回复
            texts = [
                _block_field(block, "text", "")
                for block in content
                if _block_field(block, "type") == "text"
            ]
            final_text = "\n".join(texts)
            emit({"type": "final", "text": final_text})
            return final_text

        # 4. 执行工具调用
        if response.stop_reason == "tool_use":
            tool_results = []
            for block in content:
                if _block_field(block, "type") != "tool_use":
                    continue

                name = _block_field(block, "name", "")
                block_id = _block_field(block, "id", "")
                args = _block_field(block, "input", {}) or {}
                if not isinstance(args, dict):
                    args = {}
                if verbose:
                    if printed["text"]:
                        print()  # 刚打完一段话，工具行另起一行
                        printed["text"] = False
                    print(f"  → {name}({json.dumps(args, ensure_ascii=False)[:120]})")
                emit({"type": "tool_call", "id": block_id, "name": name, "input": args})

                # 有副作用的操作先问过用户；被拒绝就不执行
                approved = True
                if name in CONFIRM_TOOLS and on_confirm is not None:
                    try:
                        approved = bool(on_confirm(name, args))
                    except Exception as e:
                        emit({"type": "error", "message": f"确认环节出错：{e}"})
                        approved = False
                    if approved:
                        denied["count"] = 0  # 批准了就重新算，这是"连续"被拒的次数

                if not approved:
                    denied["count"] += 1
                    count = denied["count"]
                    result = (
                        f"用户拒绝执行 {name} 操作（未经确认，第 {count} 次被拒）。"
                        "不要重试同一个操作；如果这一步是必需的，"
                        "请先说明需要做什么、征得用户同意后再试。"
                    )
                    if count >= MAX_DENIALS:
                        result += (
                            f"已经连续 {count} 次被拒绝，别再试这个方向了。"
                            "请停下来向用户说明情况，给出别的方案或者直接问用户该怎么办。"
                        )
                    emit({"type": "tool_denied", "id": block_id, "name": name})
                elif name not in CALLABLE_TOOLS:
                    result = f"错误：未知工具 {name}"
                elif name not in allowed_tools:
                    # 白名单外的工具：就算模型硬要调，也不给
                    result = (
                        f"错误：工具 {name} 不在允许范围内。"
                        f"你能用的工具：{'、'.join(sorted(allowed_tools)) or '（没有）'}"
                    )
                elif name == DELEGATE_TOOL:
                    # 子 agent 在别的进程里跑，每走一步会回调到这里：
                    # 转成结构化事件推给前端（渲染成卡片），终端也顺手打出来。
                    def sub_event(event, _id=block_id):
                        emit({
                            "type": "subagent_event",
                            "id": _id,
                            "event": event,
                        })
                        if verbose:
                            _print_subagent_event(event)

                    kwargs = {
                        key: args[key]
                        for key in ("task", "agent", "timeout")
                        if key in args
                    }
                    try:
                        result = tool_delegate(on_event=sub_event, **kwargs)
                    except Exception as e:
                        result = f"错误：{e}"
                else:
                    try:
                        result = CALLABLE_TOOLS[name](**args)
                    except Exception as e:
                        result = f"错误：{e}"

                if verbose:
                    preview = result[:200].replace("\n", " ")
                    print(f"  ← {preview}")
                emit({
                    "type": "tool_result",
                    "id": block_id,
                    "name": name,
                    "output": result,
                })

                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": block_id,
                    "content": result,
                })

            if not tool_results:
                return fail("异常停止：模型请求了工具但没有返回 tool_use 块")
            messages.append({"role": "user", "content": tool_results})
        else:
            # max_tokens 截断等情况；assistant 内容已在上方追加，只返回不再写入
            text = f"异常停止：{response.stop_reason}"
            emit({"type": "error", "message": text})
            return text

    return fail(f"达到最大循环次数 {MAX_LOOP}，强制退出")


# ─────────────────────────────────────────────
# 交互式 REPL（多轮对话）
# ─────────────────────────────────────────────

REPL_HELP = """命令：
  /clear   清空对话历史（上下文超限时用）
  /memory  查看跨会话长期记忆
  /yes     本会话内自动允许写文件 / 执行命令
  /ask     恢复逐次询问（默认）
  /speak   开关语音播报（把最终回答读出来）
  /help    显示本帮助
  /exit    退出（也可以按 Ctrl-D）
其他输入都会发给模型，多轮上下文自动保留。"""


def _speech_status(detail):
    """语音播报的进度（下载模型 / 合成语音）打到 stderr，别干扰终端正文。"""
    print(f"  （{detail}）", file=sys.stderr, flush=True)


def _write_chunk(chunk):
    """把增量文本直接写到终端（流式输出：模型吐一个字就显示一个字）。

    模型可能吐出 emoji 之类 GBK 编不了的字符，编不了就替换掉，
    不能因为一个字符把整轮对话带崩。
    """
    try:
        sys.stdout.write(chunk)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        sys.stdout.write(chunk.encode(encoding, "replace").decode(encoding, "replace"))
    sys.stdout.flush()


def _print_subagent_event(event: dict) -> None:
    """终端里把子 agent 的一步打出来，和主 agent 的工具行风格一致。"""
    kind = event.get("type")
    if kind == "tool_call":
        shown = json.dumps(event.get("input") or {}, ensure_ascii=False)
        print(f"  │ → {event.get('name')}({shown[:120]})")
    elif kind == "tool_result":
        output = str(event.get("output") or "")
        print(f"  │ ← {output[:120]}".replace("\n", " "))
    elif kind == "tool_denied":
        print(f"  │ ✗ {event.get('name')} 被用户拒绝")
    elif kind == "error":
        print(f"  │ 错误：{event.get('message')}")
    else:
        print(f"  │ {event.get('text', '')}")


def _describe_tool(name, args) -> str:
    """把一次工具调用说成人话，用在确认提示里。"""
    args = args if isinstance(args, dict) else {}
    if name == "bash":
        return f"执行命令：{args.get('command', '')}"
    if name == "write":
        return f"写入文件：{args.get('path', '')}"
    if name == "edit":
        return f"修改文件：{args.get('path', '')}"
    if name == DELEGATE_TOOL:
        return f"派活给 agent「{args.get('agent', '')}」"
    return name


def _stdin_is_interactive() -> bool:
    """stdin 是不是真人终端。非交互时不能靠它来问用户。"""
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def _make_confirmer(auto_yes: bool = False):
    """做一个确认回调：写文件 / 改文件 / 执行命令之前先问用户。

    回调里读的是同一个 stdin，所以只能在交互式终端里用。
    非交互（管道、脚本）时**问不到人就拒绝**——有副作用的操作没有人的
    同意就不该做。真要无头运行，显式设 DAYU_ASSUME_YES=1 放行。
    """
    state = {"auto": auto_yes, "warned": False}

    def confirm(name, args) -> bool:
        if state["auto"]:
            return True
        if not _stdin_is_interactive():
            if os.environ.get(ASSUME_YES_ENV):
                if not state["warned"]:
                    print(
                        f"\n（非交互终端，且设了 {ASSUME_YES_ENV}："
                        "自动允许写文件 / 执行命令）"
                    )
                    state["warned"] = True
                return True
            if not state["warned"]:
                print(
                    f"\n（非交互终端，没法逐次确认：拒绝写文件 / 执行命令。"
                    f"确实要无头运行的话，设 {ASSUME_YES_ENV}=1）"
                )
                state["warned"] = True
            return False
        print(f"\n※ 需要确认：{_describe_tool(name, args)}")
        try:
            answer = input("  允许执行吗？[y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        if answer in ("y", "yes"):
            return True
        print("  已拒绝。")
        return False

    confirm.state = state
    return confirm


def interactive(client=None, verbose: bool = True) -> None:
    """多轮对话：一直问，一直答，直到 /exit 或 Ctrl-D。

    history 在循环外创建、每轮传进去，所以模型始终能看到之前的对话。
    回复是流式打印的：模型生成一句，终端就显示一句。
    """
    if client is None:
        client = _build_client()
    confirmer = _make_confirmer()
    # 确认服务：子 agent 在别的进程里，它要写文件/执行命令时通过这里问用户。
    # 只监听本机，端口随机。
    server = confirm.ConfirmServer(confirmer)
    confirm.set_addr(server.addr)
    try:
        _interactive_loop(client, verbose, confirmer)
    finally:
        server.close()
        confirm.set_addr(None)


def _interactive_loop(client, verbose, confirmer) -> None:
    """交互循环本体。单独拆出来是为了让确认服务能用 try/finally 关掉。"""
    history = []
    speech_config = speech.load_speech_config()
    speech_state = {"enabled": bool(speech_config.get("enabled", True))}
    print("\n交互模式已启动，直接输入问题回车发送。输入 /help 查看命令。")
    print("操作权限：每次询问（写文件 / 执行命令前会问你；/yes 可切成自动允许）")
    if speech.resolve_engine(speech_config) is not None:
        state_label = "开" if speech_state["enabled"] else "关"
        print(f"语音播报：{state_label}（/speak 切换）")

    while True:
        try:
            raw = input("\n你 > ")
        except EOFError:
            print()
            break
        except KeyboardInterrupt:
            print("\n（用 /exit 或 Ctrl-D 退出）")
            continue

        text = raw.strip()
        if not text:
            continue
        command = text.lower()
        if command in ("/exit", "/quit", "exit", "quit"):
            break
        if command in ("/clear", "/reset"):
            history.clear()
            print("已清空对话历史，下一句从零开始。")
            continue
        if command == "/help":
            print(REPL_HELP)
            continue
        if command == "/memory":
            entries = memory.load(WORKSPACE)
            if not entries:
                print("（还没有长期记忆）")
            else:
                print(f"长期记忆（{len(entries)} 条）：")
                for entry in entries:
                    print(f"  {entry.id:<5} {entry.text}")
            continue
        if command == "/yes":
            confirmer.state["auto"] = True
            print("已切换到【自动允许】：后续写文件 / 执行命令不再逐次问。"
                  "（/ask 切回逐次询问）")
            continue
        if command == "/ask":
            confirmer.state["auto"] = False
            print("已切换到【每次询问】：写文件 / 执行命令前都会问一遍。")
            continue
        if command == "/speak":
            speech_state["enabled"] = not speech_state["enabled"]
            if speech_state["enabled"]:
                if speech.resolve_engine(speech_config) is None:
                    print("没有找到可用的语音引擎（Windows SAPI / macOS say / "
                          "Linux espeak / spd-say），播报会被跳过。")
                else:
                    print("语音播报已开启：模型给出最终回答后会自动朗读。")
            else:
                speech.stop_speaking()
                print("语音播报已关闭。")
            continue

        # Ctrl-C 打断本轮：把历史回滚到本轮开始前，避免留下半截对话
        snapshot = len(history)
        try:
            reply = run_agent(
                text,
                client=client,
                verbose=verbose,
                history=history,
                on_text=_write_chunk,
                on_confirm=confirmer,
            )
        except KeyboardInterrupt:
            del history[snapshot:]
            print("\n本轮已取消。")
            continue
        print()
        if reply and speech_state["enabled"]:
            # 只在真终端里播报：测试 / 管道里没有真人听，也免得刷一堆子进程
            if speech.cli_enabled({**speech_config, "enabled": True}):
                speech.speak_text(
                    reply,
                    config=speech_config,
                    enabled=True,
                    on_status=_speech_status,
                )


# ─────────────────────────────────────────────
# 入口
# ─────────────────────────────────────────────

if __name__ == "__main__":
    # Windows 控制台默认 GBK/cp936，输出中文在 VS Code / Windows Terminal 下会乱码，
    # 这里统一按 UTF-8 输出；errors="replace" 保证遇到无法编码的字符也不崩。
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    prompt = " ".join(sys.argv[1:]).strip()
    backend = "anthropic SDK" if Anthropic is not None else "标准库兼容客户端"
    print(f"工作目录：{WORKSPACE}")
    print(f"模式：{'单次任务' if prompt else '交互对话'}")
    if prompt:
        print(f"任务：{prompt}")
    print(f"模型：{MODEL}" + (f" @ {BASE_URL}" if BASE_URL else "") + f"（{backend}）")

    try:
        client = _build_client()
        if prompt:
            # 单次任务也起确认服务：派出去的子 agent 要写文件/执行命令时，
            # 同样得有一条通道回来问用户。
            confirmer = _make_confirmer()
            server = confirm.ConfirmServer(confirmer)
            confirm.set_addr(server.addr)
            try:
                reply = run_agent(
                    prompt,
                    client=client,
                    on_text=_write_chunk,
                    on_confirm=confirmer,
                )
                if reply:
                    speech_config = speech.load_speech_config()
                    if speech.cli_enabled(speech_config):
                        speech.speak_text(
                            reply,
                            config=speech_config,
                            on_status=_speech_status,
                        )
            finally:
                server.close()
                confirm.set_addr(None)
            print()
        else:
            interactive(client=client)
    except RuntimeError as e:
        print(f"错误：{e}")
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("\n已退出。")
