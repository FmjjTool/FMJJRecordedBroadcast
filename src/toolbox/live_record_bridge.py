"""桌面录制控制桥（L3）：本机 HTTP 通道，供 WebUI 子进程远控桌面录制。

只监听 127.0.0.1，随机端口 + 随机令牌；桥信息写入
`config/webui_desktop_bridge.json`（pid / port / token），WebUI 读取后调用。
控制器由桌面侧注入（Qt 侧负责切主线程），本模块不 import PySide6。
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from toolbox.config_manager import get_app_root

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


class DesktopBridge:
    def __init__(self, controller):
        self._controller = controller
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._token = ""
        self._controller_slots = threading.BoundedSemaphore(_MAX_CONTROLLER_CALLS)

    @property
    def file_path(self) -> Path:
        return get_app_root() / "logs" / BRIDGE_FILE

    def start(self) -> dict:
        if self._httpd is not None:
            return self._info()
        self._token = secrets.token_urlsafe(24)
        handler = _make_handler(self)
        httpd = _ThreadingServer(("127.0.0.1", 0), handler)
        self._httpd = httpd
        port = int(httpd.server_address[1])
        self._thread = threading.Thread(
            target=httpd.serve_forever, name="desktop-record-bridge",
            daemon=True)
        self._thread.start()
        self._write_file(port)
        _log.info("录制控制桥已启动：127.0.0.1:%s", port)
        return self._info()

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        try:
            self.file_path.unlink()
        except OSError:
            pass
        self._token = ""

    def status(self) -> dict:
        return self._call_controller("status")

    def action(self, platform: str, room: str, action: str,
               extra: dict | None = None) -> dict:
        if type(action) is not str:
            raise _BridgeError("录制控制参数无效")
        if action not in _ACTIONS:
            return {"ok": False, "message": "不支持的操作"}
        try:
            extra = _action_input(platform, room, action, extra)
        except Exception:
            raise _BridgeError("录制控制参数无效") from None
        result = self._call_controller("action", platform, room, action, extra)
        if result.get("ok") is not True:
            # The Qt controller can embed exception text in a normal result.
            return {"ok": False, "message": "桌面录制操作未完成，请检查桌面状态"}
        return result

    def _call_controller(self, method: str, *args) -> dict:
        if not self._controller_slots.acquire(blocking=False):
            raise _BridgeError("录制控制繁忙，请稍后重试", 503)
        try:
            result = getattr(self._controller, method)(*args)
            # Validate response shape and allocation limits for HTTP and direct
            # callers. Synchronous controller execution is not forcibly killed.
            raw = _json_bytes(result, _MAX_RESPONSE, nodes=50000)
            return json.loads(raw)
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

    def _write_file(self, port: int) -> None:
        payload = {"port": int(port), "token": self._token,
                   "pid": os.getpid()}
        path = self.file_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            _log.warning("写入录制控制桥信息失败")


class _ThreadingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 8

    def __init__(self, *args, **kwargs):
        self._connection_slots = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        super().__init__(*args, **kwargs)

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
            deadline = time.monotonic() + 0.1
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
                return bool(supplied) and bool(bridge._token) and \
                    secrets.compare_digest(supplied, bridge._token)
            except TypeError:
                return False

        def _preflight(self, path: str, method: str) -> int | None:
            if self._read_expired:
                raise _BridgeError("request timeout", 408)
            if (self.headers.get("Transfer-Encoding") is not None or any(
                    len(self.headers.get_all(name, [])) > 1
                    for name in ("Content-Length", "Host", "X-Bridge-Token", "Origin"))):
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
                self._send(200, bridge.status())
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
                                             payload.get("extra")))
            except _BridgeError as exc:
                self._reject(exc)
            except (OSError, TimeoutError):
                self._reject(_BridgeError("request timeout", 408))

    return Handler
