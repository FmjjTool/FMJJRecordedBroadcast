"""桌面录制控制桥（L3）：本机 HTTP 通道，供 WebUI 子进程远控桌面录制。

只监听 127.0.0.1，随机端口 + 随机令牌；桥信息写入
`logs/webui_desktop_bridge.json` v4（pid / port / 绑定上下文的当前用户 DPAPI 密文），
本模块为唯一 writer，WebUI 只读。该派生会话文件不进入配置或备份；
退出仅移除本实例仍拥有的文件，崩溃残留在下次成功启动时原子替换。
控制器由桌面侧注入（Qt 侧负责切主线程），本模块不 import PySide6。
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import secrets
import socket
import stat
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from toolbox.config_manager import get_app_root
from toolbox.live_record_bridge_contract import (DEADLINE_HEADER, DESCRIPTOR_VERSION,
                                                MAX_CALL_TIMEOUT, checked_room,
                                                public_action, public_status, seal_token)

_log = logging.getLogger(__name__)

BRIDGE_FILE = "webui_desktop_bridge.json"
_ACTIONS = {"start_record", "stop_record", "start_monitor", "stop_monitor",
            "add_anchor", "import_anchors"}
_MAX_BODY = 256 * 1024
_MAX_RESPONSE = 2 * 1024 * 1024
_MAX_CONNECTIONS = 8
_MAX_CONTROLLER_CALLS = 4
_REQUEST_TIMEOUT = 10.0
_MAX_JSON_DEPTH = 32
_MAX_JSON_NODES = 10000


class _BridgeError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _json_bytes(payload: dict, limit: int, nodes: int = _MAX_JSON_NODES) -> bytes:
    """Bound containers and strings before encoding, including direct callers."""
    if type(payload) is not dict:
        raise ValueError("invalid object")
    remaining = [nodes, limit]

    def visit(value, depth):
        remaining[0] -= 1
        if depth > _MAX_JSON_DEPTH or remaining[0] < 0:
            raise ValueError("JSON structure limit")
        kind = type(value)
        if kind is str:
            remaining[1] -= len(value)
            if remaining[1] < 0:
                raise ValueError("JSON string limit")
        elif kind is dict:
            if len(value) > remaining[0]:
                raise ValueError("JSON structure limit")
            for key, child in value.items():
                if type(key) is not str:
                    raise ValueError("invalid object key")
                visit(key, depth + 1)
                visit(child, depth + 1)
        elif kind is list:
            if len(value) > remaining[0]:
                raise ValueError("JSON structure limit")
            for child in value:
                visit(child, depth + 1)
        elif kind is float:
            if not math.isfinite(value):
                raise ValueError("invalid number")
        elif kind is int:
            if value.bit_length() > 4096:
                raise ValueError("number limit")
        elif value is not None and kind is not bool:
            raise ValueError("invalid JSON value")

    visit(payload, 0)
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(raw) > limit:
        raise ValueError("JSON size limit")
    return raw


def _request_json(raw: bytes) -> dict:
    depth = separators = 0
    quoted = escaped = False
    for value in raw:
        if quoted:
            if escaped:
                escaped = False
            elif value == 92:
                escaped = True
            elif value == 34:
                quoted = False
        elif value == 34:
            quoted = True
        elif value in (91, 123):
            depth += 1
            if depth > _MAX_JSON_DEPTH:
                raise ValueError("JSON nesting limit")
        elif value in (93, 125):
            depth -= 1
        elif value in (44, 58):
            separators += 1
            if separators > _MAX_JSON_NODES:
                raise ValueError("JSON structure limit")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate field")
            result[key] = value
        return result

    def invalid_number(_value):
        raise ValueError("invalid number")

    def number(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("invalid number")
        return result

    payload = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
                         parse_constant=invalid_number, parse_float=number)
    _json_bytes(payload, _MAX_BODY)
    return payload


def _action_input(platform, room, action, extra):
    from toolbox.live_record import PLATFORMS

    if (type(platform) is not str or platform not in PLATFORMS or
            type(action) is not str or type(room) is not str or
            len(room) > 2048 or any(ord(char) < 32 for char in room) or
            (not room.strip() and action != "import_anchors") or
            (extra is not None and type(extra) is not dict)):
        raise ValueError("invalid action fields")
    checked_room(room, empty=action == "import_anchors")
    payload = {"platform": platform, "room": room, "action": action,
               "extra": {} if extra is None else extra}
    # Copy only validated JSON values, so mutable direct inputs cannot change
    # after this boundary and before the controller consumes them.
    clean = json.loads(_json_bytes(payload, _MAX_BODY))
    values = clean["extra"]
    for key in ("name", "remark", "quality", "quality_label", "text"):
        if key in values and type(values[key]) is not str:
            raise ValueError("invalid action text")
    for key in ("monitoring", "want_record"):
        if key in values and type(values[key]) is not bool:
            raise ValueError("invalid action flag")
    if "stop_minutes" in values and (type(values["stop_minutes"]) is not int or
                                     not 0 <= values["stop_minutes"] <= 525600):
        raise ValueError("invalid action duration")
    if action == "import_anchors":
        text = values.get("text", "")
        if not text.strip() or len(text.splitlines()) > 1000:
            raise ValueError("invalid import size")
    return clean["extra"]


class _CallCancellation:
    def __init__(self, session, deadline):
        self._session = session
        self.deadline = deadline

    def is_set(self):
        return self._session.is_set() or time.monotonic() >= self.deadline


class DesktopBridge:
    def __init__(self, controller):
        self._controller = controller
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._token = ""
        self._controller_slots = threading.BoundedSemaphore(_MAX_CONTROLLER_CALLS)
        self._lifecycle_lock = threading.RLock()
        self._session = threading.Event()
        self._file_lock = None
        self._published = None
        self._published_path = None

    @property
    def file_path(self) -> Path:
        return get_app_root() / "logs" / BRIDGE_FILE

    def start(self) -> dict:
        with self._lifecycle_lock:
            if self._httpd is not None:
                return self._info()
            try:
                path = self.file_path
                self._check_path(path, missing=True)
                path.parent.mkdir(parents=True, exist_ok=True)
                lock_path = path.with_suffix(".lock")
                self._check_path(lock_path, missing=True)
                self._acquire_file_lock(lock_path)
                self._check_path(lock_path)
                self._check_path(path, missing=True)
                self._session.set()
                self._session = threading.Event()
                self._token = secrets.token_urlsafe(24)
                handler = _make_handler(self)
                httpd = _ThreadingServer(("127.0.0.1", 0), handler)
                self._httpd = httpd
                port = int(httpd.server_address[1])
                self._thread = threading.Thread(
                    target=httpd.serve_forever, name="desktop-record-bridge", daemon=True)
                self._thread.start()
                self._write_file(port)
                _log.info("录制控制桥已启动：127.0.0.1:%s", port)
                return self._info()
            except Exception:
                self.stop()
                _log.warning("录制控制桥未启动；无法安全取得或发布通道信息")
                raise RuntimeError("录制控制桥无法安全启动，请检查桌面状态") from None

    def stop(self) -> None:
        with self._lifecycle_lock:
            # Revoke authentication and queued work before waiting for HTTP.
            self._session.set()
            self._token = ""
            cancel = getattr(self._controller, "cancel_pending", None)
            if callable(cancel):
                try:
                    cancel()
                except Exception:
                    _log.warning("录制控制桥排队请求取消失败")
            httpd, self._httpd = self._httpd, None
            thread, self._thread = self._thread, None
            if httpd is not None:
                # BaseServer.shutdown waits forever if serve_forever never ran
                # (for example, Thread.start failed). Still close the listener.
                if thread is not None and thread.is_alive():
                    try:
                        httpd.shutdown()
                    except Exception:
                        pass
                try:
                    httpd.server_close()
                except Exception:
                    pass
            if thread is not None and thread.is_alive():
                thread.join(timeout=2.0)
            self._remove_owned_file()
            stream, self._file_lock = self._file_lock, None
            if stream is not None:
                stream.close()  # The OS releases the lease even after a crash.

    def status(self, *, _session=None, _deadline=None) -> dict:
        try:
            return public_status(self._call_controller("status", _session=_session,
                                                       _deadline=_deadline),
                                 secrets=(self._token,))
        except _BridgeError:
            raise
        except Exception:
            raise _BridgeError("桌面录制状态不可用", 500) from None

    def action(self, platform: str, room: str, action: str,
               extra: dict | None = None, *, _session=None, _deadline=None) -> dict:
        if type(action) is not str:
            raise _BridgeError("录制控制参数无效")
        if action not in _ACTIONS:
            return {"ok": False, "message": "不支持的操作"}
        try:
            extra = _action_input(platform, room, action, extra)
        except Exception:
            raise _BridgeError("录制控制参数无效") from None
        result = self._call_controller("action", platform, room, action, extra,
                                       _session=_session, _deadline=_deadline)
        try:
            return public_action(result, action)
        except Exception:
            raise _BridgeError("桌面录制回执无效；操作可能已执行，请先核对状态", 500) from None

    def _call_controller(self, method: str, *args, _session=None, _deadline=None) -> dict:
        session = self._session if _session is None else _session
        if session is not self._session or session.is_set():
            raise _BridgeError("录制控制通道已关闭", 503)
        now = time.monotonic()
        deadline = now + MAX_CALL_TIMEOUT if _deadline is None else _deadline
        if (type(deadline) not in (int, float) or
                not 0 < deadline <= now + MAX_CALL_TIMEOUT):
            raise _BridgeError("录制请求时限无效")
        cancelled = _CallCancellation(session, deadline)
        if cancelled.is_set():
            raise _BridgeError("录制请求已过期", 408)
        if not self._controller_slots.acquire(blocking=False):
            raise _BridgeError("录制控制繁忙，请稍后重试", 503)
        try:
            dispatch = getattr(self._controller, "dispatch", None)
            if callable(dispatch):
                result = dispatch(method, *args, cancelled=cancelled)
            else:
                result = getattr(self._controller, method)(*args)
            if cancelled.is_set():
                if method == "status":
                    raise _BridgeError("桌面录制状态请求已过期", 408)
                if not (type(result) is dict and result.get("ok") is False and
                        result.get("execution") in ("not_started", "unknown")):
                    result = {"ok": False, "execution": "unknown"}
            # Validate response shape and allocation limits for HTTP and direct
            # callers. Synchronous controller execution is not forcibly killed.
            raw = _json_bytes(result, _MAX_RESPONSE, nodes=50000)
            return json.loads(raw)
        except _BridgeError:
            raise
        except Exception as exc:
            _log.error("录制控制调用失败；操作=%s 错误类型=%s", method,
                       type(exc).__name__)
            raise _BridgeError("桌面录制控制失败，请检查桌面状态", 500) from None
        finally:
            self._controller_slots.release()

    def _info(self) -> dict:
        httpd = self._httpd
        port = int(httpd.server_address[1]) if httpd is not None else 0
        return {"running": bool(httpd), "port": port, "pid": os.getpid()}

    @staticmethod
    def _check_path(path: Path, *, missing=False) -> None:
        # Reject links at every existing ancestor, including the application root.
        for candidate in reversed((path, *path.parents)):
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                if missing:
                    continue
                raise
            if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) &
                    getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                raise OSError("unsafe bridge path")
            if candidate == path and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
                raise OSError("unsafe bridge file")
            if candidate != path and not stat.S_ISDIR(info.st_mode):
                raise OSError("unsafe bridge directory")

    def _acquire_file_lock(self, path: Path) -> None:
        flags = (os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) |
                 getattr(os, "O_NOINHERIT", 0) | getattr(os, "O_NOFOLLOW", 0))
        descriptor = os.open(path, flags, 0o600)
        try:
            stream = os.fdopen(descriptor, "r+b")
        except Exception:
            os.close(descriptor)
            raise
        try:
            self._check_path(path)
            opened, current = os.fstat(stream.fileno()), path.lstat()
            if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or
                    (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
                raise OSError("unsafe bridge lock")
            # Locking past EOF is supported by Windows; never write even a
            # marker into a potentially replaced file. Keep the inode on disk.
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._check_path(path)
            current = path.lstat()
            if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                raise OSError("bridge lock changed")
            self._file_lock = stream
        except Exception:
            stream.close()
            raise

    def _write_file(self, port: int) -> None:
        pid = os.getpid()
        payload = {"version": DESCRIPTOR_VERSION, "port": int(port),
                   "token": seal_token(self._token, port=port, pid=pid), "pid": pid}
        raw = json.dumps(payload).encode("utf-8")
        path = self.file_path
        self._check_path(path, missing=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".record-bridge-", suffix=".tmp", dir=path.parent)
        tmp = Path(temporary)
        try:
            try:
                stream = os.fdopen(descriptor, "wb")
            except Exception:
                os.close(descriptor)
                raise
            with stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                info = os.fstat(stream.fileno())
            self._check_path(path, missing=True)
            os.replace(tmp, path)
            self._published = (info.st_dev, info.st_ino, raw)
            self._published_path = path
        finally:
            if tmp.exists():
                tmp.unlink()

    def _remove_owned_file(self) -> None:
        published, self._published = self._published, None
        path, self._published_path = self._published_path, None
        if published is None or path is None:
            return
        try:
            self._check_path(path)
            before = path.lstat()
            if (before.st_dev, before.st_ino) != published[:2]:
                return
            with path.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                if ((opened.st_dev, opened.st_ino) != published[:2] or
                        opened.st_nlink != 1 or stream.read(4097) != published[2]):
                    return
            self._check_path(path)
            after = path.lstat()
            if (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_size) == (
                    before.st_dev, before.st_ino, before.st_mtime_ns, before.st_size):
                path.unlink()
        except OSError:
            # Unowned/changed/linked files are never removed as cleanup.
            pass


class _ThreadingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"
    request_queue_size = 8

    def __init__(self, *args, **kwargs):
        self._connection_slots = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        super().__init__(*args, **kwargs)

    def server_bind(self):
        if os.name == "nt":
            # SO_REUSEADDR permits another Windows process to listen on our
            # live port and receive the session credential. Require exclusive
            # ownership before binding; missing support must fail closed.
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is None:
                raise OSError("exclusive bridge listener unavailable")
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        super().server_bind()

    def process_request(self, request, client_address):
        if not self._connection_slots.acquire(blocking=False):
            try:
                request.settimeout(0.2)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                                b"Connection: close\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connection_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connection_slots.release()

    def shutdown_request(self, request):
        try:
            request.shutdown(socket.SHUT_WR)
            # Briefly drain late body bytes after the write-half closes, so
            # Windows does not discard the rejection receipt with a reset.
            # This never resumes request handling and remains byte/time bound.
            deadline = time.monotonic() + 0.25
            remaining = 64 * 1024
            while remaining > 0:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    break
                request.settimeout(wait)
                chunk = request.recv(min(4096, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        finally:
            self.close_request(request)

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError, TimeoutError)):
            return
        _log.error("录制控制连接失败；错误类型=%s", type(exc).__name__)


class _DeadlineReader(io.RawIOBase):
    """Give every underlying read the remaining header/body budget."""
    def __init__(self, raw, handler):
        super().__init__()
        self._raw = raw
        self._handler = handler

    def readable(self):
        return True

    def readinto(self, buffer):
        handler = self._handler
        deadline = handler._read_deadline
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                handler._read_expired = True
                raise TimeoutError("request timeout")
            handler.connection.settimeout(remaining)
        try:
            return self._raw.readinto(buffer)
        except TimeoutError:
            handler._read_expired = True
            raise

    def close(self):
        try:
            self._raw.close()
        finally:
            super().close()


def _make_handler(bridge: DesktopBridge):
    session, token = bridge._session, bridge._token
    class Handler(BaseHTTPRequestHandler):
        server_version = "FMJJRecordBridge/1.0"
        protocol_version = "HTTP/1.1"

        def setup(self):
            self.request.settimeout(_REQUEST_TIMEOUT)
            self._read_deadline = None
            super().setup()
            self.rfile.close()
            raw = self.connection.makefile("rb", buffering=0)
            self.rfile = io.BufferedReader(_DeadlineReader(raw, self))

        def handle_one_request(self):
            self._read_deadline = time.monotonic() + _REQUEST_TIMEOUT
            self._call_deadline = None
            self._read_expired = False
            try:
                super().handle_one_request()
            finally:
                self._finish_read()

        def _finish_read(self):
            deadline = self._read_deadline
            if deadline is not None and time.monotonic() > deadline:
                self._read_expired = True
            self._read_deadline = None
            self.connection.settimeout(_REQUEST_TIMEOUT)
            return not self._read_expired

        def log_message(self, fmt, *args):
            return

        def send_error(self, code, message=None, explain=None):
            self.close_connection = True
            self._send(code, {"error": "request rejected"})

        def _send(self, status: int, payload: dict) -> None:
            body = _json_bytes(payload, _MAX_RESPONSE, nodes=50000)
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _auth(self) -> bool:
            supplied = self.headers.get("x-bridge-token", "")
            try:
                return (not session.is_set() and session is bridge._session and
                        bool(bridge._token) and secrets.compare_digest(token, bridge._token) and
                        bool(supplied) and bool(token) and secrets.compare_digest(supplied, token))
            except TypeError:
                return False

        def _preflight(self, path: str, method: str) -> int | None:
            if self._read_expired:
                raise _BridgeError("request timeout", 408)
            if (self.headers.get("Transfer-Encoding") is not None or any(
                    len(self.headers.get_all(name, [])) > 1
                    for name in ("Content-Length", "Host", "X-Bridge-Token", "Origin",
                                 DEADLINE_HEADER))):
                raise _BridgeError("ambiguous request framing")
            value = self.headers.get("Content-Length", "0")
            if not value.isascii() or not value.isdecimal() or len(value) > 10:
                raise _BridgeError("invalid body length")
            length = int(value)
            if method == "GET" and length:
                raise _BridgeError("unexpected request body")
            if length > _MAX_BODY:
                raise _BridgeError("body too large", 413)
            if self.path != path:
                raise _BridgeError("not found", 404)
            if not self._auth():
                raise _BridgeError("forbidden", 403)
            value = self.headers.get(DEADLINE_HEADER, "")
            if re.fullmatch(r"[0-9]{1,20}", value) is None:
                raise _BridgeError("invalid request deadline")
            deadline_ns, now_ns = int(value), time.monotonic_ns()
            if deadline_ns <= now_ns:
                raise _BridgeError("request timeout", 408)
            if deadline_ns - now_ns > int(MAX_CALL_TIMEOUT * 1_000_000_000):
                raise _BridgeError("invalid request deadline")
            self._call_deadline = deadline_ns / 1_000_000_000
            self._read_deadline = min(self._read_deadline, self._call_deadline)
            return length

        def _reject(self, exc):
            self.close_connection = True
            self._finish_read()
            self._send(exc.status, {"error": str(exc)})

        def do_GET(self):
            try:
                self._preflight("/status", "GET")
                if not self._finish_read():
                    raise _BridgeError("request timeout", 408)
                self._send(200, bridge.status(_session=session, _deadline=self._call_deadline))
            except _BridgeError as exc:
                self._reject(exc)

        def do_POST(self):
            try:
                length = self._preflight("/action", "POST")
                raw = self.rfile.read(length) if length else b""
                if len(raw) != length:
                    raise _BridgeError("incomplete request body",
                                       408 if self._read_expired else 400)
                if not self._finish_read():
                    raise _BridgeError("request timeout", 408)
                try:
                    payload = _request_json(raw)
                except (ValueError, UnicodeError, RecursionError):
                    raise _BridgeError("invalid json") from None
                self._send(200, bridge.action(payload.get("platform"),
                                             payload.get("room", ""),
                                             payload.get("action"),
                                             payload.get("extra"), _session=session,
                                             _deadline=self._call_deadline))
            except _BridgeError as exc:
                self._reject(exc)
            except (OSError, TimeoutError):
                self._reject(_BridgeError("request timeout", 408))

    return Handler
