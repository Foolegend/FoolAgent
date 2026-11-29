#!/usr/bin/env python3
"""confirm.py — 跨进程的操作确认通道。

子 agent 在**另一个进程**里跑，它要写文件、执行命令时同样得问用户。
但问谁？浏览器在父进程那边，终端也在父进程那边。

所以：父进程起一个只监听本机的确认服务，子进程连上来问，
父进程转给用户（on_confirm 回调），再把答案回过去。

    父进程                              子进程
      │                                    │
      │  tool_bash 注入 DAYU_CONFIRM_ADDR   │
      ├───────────────────────────────────►│
      │                                    │ 要执行 write
      │◄───────────────────────────────────┤ {"name":"write","input":{...}}
      │  on_confirm(name, args) → 问用户    │
      │  {"approved": true/false}           │
      ├───────────────────────────────────►│
      │                                    │ 按答案决定执行还是拒绝

只用标准库（socket + json），不引任何依赖。
"""

from __future__ import annotations

import json
import socket
import threading

# 环境变量名：父进程把它注入给子进程，子进程再往下传
ADDR_ENV = "DAYU_CONFIRM_ADDR"

# 协议：一行 JSON，以换行结尾
DEFAULT_TIMEOUT = 180


class ConfirmServer:
    """父进程侧的确认服务。

    只监听 127.0.0.1，端口随机（0 = 让系统挑），对外面不可见。
    """

    def __init__(self, on_confirm):
        self.on_confirm = on_confirm
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.5)
        self.addr = "127.0.0.1:%d" % self._sock.getsockname()[1]
        self._closed = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._closed:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn) -> None:
        try:
            request = _read_line(conn)
            approved = False
            if request:
                name = request.get("name", "")
                args = request.get("input") or {}
                try:
                    approved = bool(self.on_confirm(name, args))
                except Exception:  # noqa: BLE001 - 确认环节出错一律按拒绝处理
                    approved = False
            _write_line(conn, {"approved": approved})
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass


def _read_line(conn) -> dict:
    """从连接里读一行 JSON。"""
    data = b""
    while not data.endswith(b"\n"):
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
    if not data:
        return {}
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_line(conn, payload: dict) -> None:
    conn.sendall(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")


def ask(addr, name, args, timeout=DEFAULT_TIMEOUT) -> bool:
    """子进程侧：向父进程问「这次操作能不能做」。返回 True 表示允许。

    连不上、读不懂、超时——一律按拒绝处理（失败要往安全的方向倒）。
    """
    if not addr:
        return False
    try:
        host, _, port = str(addr).rpartition(":")
        with socket.create_connection((host or "127.0.0.1", int(port)),
                                     timeout=timeout) as conn:
            conn.settimeout(timeout)
            _write_line(conn, {"name": name, "input": args})
            reply = _read_line(conn)
    except (OSError, ValueError):
        return False
    return bool(reply.get("approved"))


# ── 当前线程的确认地址 ─────────────────────────────────────
# 同一个进程里可能有多个会话（网页版是每个请求一个线程），
# 所以用线程局部变量存，别让会话之间串台。

_state = threading.local()


def set_addr(addr) -> None:
    """记下本线程的确认服务地址（tool_bash 注入给子进程时用）。"""
    _state.addr = addr


def get_addr():
    """取本线程的确认服务地址；没有就是 None。"""
    return getattr(_state, "addr", None)
