"""Qt-free WebUI 服务端：路由、令牌与短期会话、静态页与任务下载。

只绑定指定地址（默认 127.0.0.1）；/api/* 需要 X-WebUI-Token（长期令牌或
短期会话票据）；POST 额外校验 Origin 与 Host 一致。`/api/auth/login` 用
长期令牌换取会话票据（默认 12 小时，内存存储，重启失效），避免长期令牌
长期留在浏览器与链接中。业务接口全部调用 L3 服务，不接触 Qt。
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from toolbox.webui.errors import ApiError
from toolbox.webui.jobs import JobResultError

_log = logging.getLogger(__name__)

SESSION_TTL = 12 * 3600
_MAX_SESSIONS = 64

_MAX_BODY = 2 * 1024 * 1024
_REQUEST_TIMEOUT = 15.0
_MAX_CONNECTIONS = 32
_MAX_QUERY_FIELDS = 256
_MAX_JSON_DEPTH = 64
_MAX_JSON_SEPARATORS = 100000
_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/tracker_live.js": ("tracker_live.js", "text/javascript; charset=utf-8"),
    "/account_config.js": ("account_config.js", "text/javascript; charset=utf-8"),
    "/maintenance_actions.js": ("maintenance_actions.js", "text/javascript; charset=utf-8"),
    "/media_compare.js": ("media_compare.js", "text/javascript; charset=utf-8"),
    "/account_config.css": ("account_config.css", "text/css; charset=utf-8"),
    "/music_pictures.js": ("music_pictures.js", "text/javascript; charset=utf-8"),
    "/music_match.js": ("music_match.js", "text/javascript; charset=utf-8"),
    "/music_rename.js": ("music_rename.js", "text/javascript; charset=utf-8"),
    "/music_export.js": ("music_export.js", "text/javascript; charset=utf-8"),
    "/music_resolve.js": ("music_resolve.js", "text/javascript; charset=utf-8"),
    "/shopping_export.js": ("shopping_export.js", "text/javascript; charset=utf-8"),
    "/video_comments.js": ("video_comments.js", "text/javascript; charset=utf-8"),
    "/wechat_library.js": ("wechat_library.js", "text/javascript; charset=utf-8"),
    "/tcdoc_versions.js": ("tcdoc_versions.js", "text/javascript; charset=utf-8"),
    "/tcdoc_mapping.js": ("tcdoc_mapping.js", "text/javascript; charset=utf-8"),
    "/tcdoc_data_protection.js": ("tcdoc_data_protection.js", "text/javascript; charset=utf-8"),
    "/performance_reports.js": ("performance_reports.js", "text/javascript; charset=utf-8"),
    "/cover_automation.js": ("cover_automation.js", "text/javascript; charset=utf-8"),
    "/local_llm.js": ("local_llm.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
_CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'none'")
_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    json: dict = field(default_factory=dict)

    def q(self, name: str, default: str = "", *, strip: bool = True) -> str:
        value = (self.query.get(name) or [default])[0]
        text = str(value)
        return text.strip() if strip else text

    def q_int(self, name: str, default: int, low: int | None = None,
              high: int | None = None) -> int:
        try:
            value = int(self.q(name, str(default)) or default)
        except (TypeError, ValueError):
            value = default
        if low is not None:
            value = max(low, value)
        if high is not None:
            value = min(high, value)
        return value

    def body(self, name: str, default=None):
        return (self.json or {}).get(name, default)


@dataclass
class FileResponse:
    path: Path
    filename: str
    content_type: str = "application/octet-stream"


@dataclass
class BytesResponse:
    """内联二进制响应（预览图 / 视频首帧等），不作为附件下载。"""
    data: bytes
    content_type: str = "image/jpeg"


@dataclass
class AttachmentResponse:
    """内存中生成的小文件，按附件下载（片段 CSV / EDL / 章节等）。"""
    data: bytes
    filename: str
    content_type: str = "application/octet-stream"


@dataclass
class RangeResponse:
    """本地媒体文件流，支持 HTTP Range（视频预览拖动进度）。"""
    path: Path
    content_type: str = "video/mp4"


class WebUIServer:
    def __init__(self, token: str, host: str = "127.0.0.1", port: int = 0,
                 on_stop=None):
        self._token = str(token or "")
        self._host = host or "127.0.0.1"
        self._port = int(port or 0)
        self._on_stop = on_stop
        self._static_dir = Path(__file__).resolve().parent / "static"
        self._routes: dict[tuple[str, str], object] = {}
        self._post_body_limits: dict[str, int] = {}
        self._dynamic: list[tuple[str, re.Pattern, object]] = []
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._sessions: dict[str, float] = {}
        self._sessions_lock = threading.Lock()

    @property
    def port(self) -> int:
        return self._port

    @property
    def host(self) -> str:
        return self._host

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self._host in ("0.0.0.0", "::") else self._host
        return f"http://{host}:{self._port}/?token={quote(self._token)}"

    def get(self, path: str, fn) -> None:
        self._routes[("GET", path)] = fn

    def post(self, path: str, fn, *, max_body: int | None = None) -> None:
        if max_body is not None:
            if type(max_body) is not int or not 0 < max_body <= 32 * 1024 * 1024:
                raise ValueError("invalid request size limit")
            self._post_body_limits[path] = max_body
        else:
            self._post_body_limits.pop(path, None)
        self._routes[("POST", path)] = fn

    def get_re(self, pattern: str, fn) -> None:
        self._dynamic.append(("GET", re.compile(pattern), fn))

    def post_re(self, pattern: str, fn) -> None:
        self._dynamic.append(("POST", re.compile(pattern), fn))

    def start(self) -> None:
        if self._httpd is not None:
            return
        handler = _make_handler(self)
        httpd = _ThreadingServer((self._host, self._port), handler)
        self._httpd = httpd
        self._port = int(httpd.server_address[1])
        self._thread = threading.Thread(
            target=httpd.serve_forever, name="webui-http", daemon=True)
        self._thread.start()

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
        if self._on_stop is not None:
            try:
                self._on_stop()
            except Exception:
                pass
            self._on_stop = None

    def _auth(self, req: Request) -> bool:
        supplied = req.headers.get("x-webui-token", "")
        if not supplied:
            supplied = req.q("token")
        if not supplied or not self._token:
            return False
        if hmac.compare_digest(supplied, self._token):
            return True
        return self._session_valid(supplied)

    def _master_token_ok(self, supplied: str) -> bool:
        return bool(supplied) and bool(self._token) and hmac.compare_digest(
            supplied, self._token)

    def _session_valid(self, ticket: str) -> bool:
        now = time.time()
        with self._sessions_lock:
            expiry = self._sessions.get(ticket)
            if expiry is None:
                return False
            if expiry <= now:
                self._sessions.pop(ticket, None)
                return False
            return True

    def issue_session(self, ttl: int = SESSION_TTL) -> dict:
        """签发短期会话票据（内存存储，服务重启即失效）。"""
        ticket = secrets.token_urlsafe(24)
        now = time.time()
        with self._sessions_lock:
            for key, expiry in list(self._sessions.items()):
                if expiry <= now:
                    self._sessions.pop(key, None)
            while len(self._sessions) >= _MAX_SESSIONS:
                oldest = min(self._sessions, key=self._sessions.get)
                self._sessions.pop(oldest, None)
            self._sessions[ticket] = now + ttl
        return {"ticket": ticket, "expires_in": int(ttl)}

    def revoke_session(self, ticket: str) -> bool:
        with self._sessions_lock:
            return self._sessions.pop(ticket, None) is not None

    def _origin_ok(self, req: Request) -> bool:
        origin = req.headers.get("origin", "")
        if not origin:
            return True
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return False
        return bool(parsed.netloc) and parsed.netloc == req.headers.get("host", "")

    def _read_static(self, name: str) -> bytes | None:
        base = self._static_dir.resolve()
        target = (base / name).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return None
        try:
            return target.read_bytes()
        except OSError:
            return None

    def _dispatch(self, req: Request) -> object:
        if req.path == "/api/health":
            challenge = req.headers.get("x-webui-ready")
            if challenge is not None:
                if not re.fullmatch(r"[0-9a-fA-F]{32}", challenge):
                    return _error(400, "invalid readiness challenge")
                if not self._token:
                    return _error(503, "service unavailable")
                proof = hmac.new(self._token.encode("utf-8"),
                                 b"fmjj-webui-ready-v1:" + challenge.encode("ascii"),
                                 hashlib.sha256).hexdigest()
                return {"ok": True, "proof": proof}
            return {"ok": True}
        if req.path == "/api/auth/login" and req.method == "POST":
            if not self._origin_ok(req):
                return _error(403, "origin rejected")
            supplied = req.headers.get("x-webui-token", "") or \
                str((req.json or {}).get("token") or "")
            if not self._master_token_ok(supplied):
                return _error(403, "forbidden")
            return self.issue_session()
        if req.path == "/api/auth/logout" and req.method == "POST":
            if not self._origin_ok(req):
                return _error(403, "origin rejected")
            supplied = req.headers.get("x-webui-token", "") or \
                str((req.json or {}).get("ticket") or "")
            if not self._auth(req):
                return _error(403, "forbidden")
            self.revoke_session(supplied)
            return {"ok": True}
        if not self._auth(req):
            return _error(403, "forbidden")
        if req.method == "POST" and not self._origin_ok(req):
            return _error(403, "origin rejected")
        handler = self._routes.get((req.method, req.path))
        if handler is not None:
            return handler(req)
        for method, pattern, fn in self._dynamic:
            if method != req.method:
                continue
            match = pattern.fullmatch(req.path)
            if match:
                return fn(req, **match.groupdict())
        return _error(404, "not found")


class _ThreadingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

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
        # Give early 4xx/503 responses a FIN before unread input can cause a reset.
        # Draining is bounded in both time and bytes, including trickle senders.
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
        # Tracebacks may contain request URLs, local paths or service secrets.
        _log.error("WebUI connection failed; error_type=%s", type(exc).__name__)


def _error(status: int, message: str) -> tuple[int, dict]:
    return status, {"error": message}


def _json_bytes(payload) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _request_json(raw: bytes) -> object:
    # Check structure before the JSON decoder allocates nested containers.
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
            if separators > _MAX_JSON_SEPARATORS:
                raise ValueError("JSON structure limit")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON field")
            result[key] = value
        return result

    def bad_number(_value):
        raise ValueError("nonfinite JSON number")

    def number(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("nonfinite JSON number")
        return result

    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
                      parse_constant=bad_number, parse_float=number)


def _make_handler(app: WebUIServer):
    class Handler(BaseHTTPRequestHandler):
        server_version = "FMJJWebUI/2.0"
        protocol_version = "HTTP/1.1"

        def setup(self):
            self.request.settimeout(_REQUEST_TIMEOUT)
            self._read_lock = threading.Lock()
            self._read_epoch = 0
            super().setup()

        def handle_one_request(self):
            with self._read_lock:
                self._read_epoch += 1
                epoch = self._read_epoch
                self._read_expired = False
                self._read_complete = False
            self._read_timer = threading.Timer(_REQUEST_TIMEOUT, self._expire_read, (epoch,))
            self._read_timer.daemon = True
            self._read_timer.start()
            try:
                super().handle_one_request()
            finally:
                self._finish_read()

        def _expire_read(self, epoch):
            with self._read_lock:
                if epoch == self._read_epoch and not self._read_complete:
                    self._read_expired = True
                    try:
                        self.connection.shutdown(socket.SHUT_RD)
                    except OSError:
                        pass

        def _finish_read(self):
            with self._read_lock:
                self._read_complete = True
                self._read_timer.cancel()
                return not self._read_expired

        def log_message(self, fmt, *args):
            return

        def _headers(self, status: int, content_type: str, length: int,
                     extra: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()

        def _send(self, result) -> None:
            if isinstance(result, FileResponse):
                self._send_file(result)
                return
            if isinstance(result, AttachmentResponse):
                self._send_attachment(result)
                return
            if isinstance(result, RangeResponse):
                self._send_range(result)
                return
            if isinstance(result, BytesResponse):
                self._headers(200, result.content_type, len(result.data))
                self.wfile.write(result.data)
                return
            if isinstance(result, tuple) and len(result) == 2:
                status, payload = result
            else:
                status, payload = 200, result
            body = _json_bytes(payload)
            self._headers(status, "application/json; charset=utf-8", len(body))
            self.wfile.write(body)

        def _send_range(self, response: RangeResponse) -> None:
            try:
                size = response.path.stat().st_size
                handle = response.path.open("rb")
            except OSError:
                self._send(_error(404, "file not found"))
                return
            start, end = 0, max(0, size - 1)
            ranged = False
            match = _RANGE_RE.fullmatch((self.headers.get("Range") or "").strip())
            if match and size > 0:
                first, last = match.group(1), match.group(2)
                if first:
                    start = int(first)
                    if last:
                        end = min(int(last), size - 1)
                elif last:
                    length = min(int(last), size)
                    start, end = size - length, size - 1
                if start >= size or start > end:
                    handle.close()
                    self._headers(416, "text/plain; charset=utf-8", 0,
                                  {"Content-Range": f"bytes */{size}"})
                    return
                ranged = True
            length = end - start + 1 if size else 0
            extra = {"Accept-Ranges": "bytes"}
            if ranged:
                extra["Content-Range"] = f"bytes {start}-{end}/{size}"
            self._headers(206 if ranged else 200, response.content_type,
                          length, extra)
            try:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(1024 * 128, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            finally:
                handle.close()

        def _send_attachment(self, response: AttachmentResponse) -> None:
            data = response.data or b""
            ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_",
                                response.filename) or "download"
            utf8_name = quote(response.filename, safe="")
            self._headers(
                200, response.content_type, len(data),
                {"Content-Disposition":
                 f'attachment; filename="{ascii_name}"; '
                 f"filename*=UTF-8''{utf8_name}"})
            self.wfile.write(data)

        def _send_file(self, response: FileResponse) -> None:
            try:
                size = response.path.stat().st_size
                handle = response.path.open("rb")
            except OSError:
                self._send(_error(404, "file not found"))
                return
            with handle:
                ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_",
                                    response.filename) or "download"
                utf8_name = quote(response.filename, safe="")
                self._headers(
                    200, response.content_type, size,
                    {"Content-Disposition":
                     f'attachment; filename="{ascii_name}"; '
                     f"filename*=UTF-8''{utf8_name}"})
                while True:
                    chunk = handle.read(1024 * 64)
                    if not chunk:
                        break
                    self.wfile.write(chunk)

        def _serve_static(self, path: str) -> None:
            name, mime = _STATIC[path]
            data = app._read_static(name)
            if data is None:
                self._send(_error(404, "not found"))
                return
            etag = '"' + hashlib.sha1(data).hexdigest()[:20] + '"'
            if (self.headers.get("If-None-Match") or "").strip() == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                return
            body = data
            headers = {
                "Content-Security-Policy": _CSP,
                "ETag": etag,
                "Cache-Control": "no-cache",
            }
            accept = (self.headers.get("Accept-Encoding") or "").lower()
            if len(data) > 1024 and "gzip" in accept:
                body = gzip.compress(data, 6)
                headers["Content-Encoding"] = "gzip"
                headers["Vary"] = "Accept-Encoding"
            self._headers(200, mime, len(body), headers)
            self.wfile.write(body)

        def do_GET(self):
            try:
                parsed = urlsplit(self.path)
            except ValueError:
                self.close_connection = True
                self._send(_error(400, "invalid request target"))
                return
            if self._read_expired:
                self.close_connection = True
                self._send(_error(408, "request timeout"))
                return
            if parsed.path in _STATIC:
                self._finish_read()
                self._serve_static(parsed.path)
                return
            if parsed.path == "/favicon.ico":
                self._finish_read()
                self.send_response(204)
                self.end_headers()
                return
            self._handle("GET", parsed)

        def do_POST(self):
            try:
                parsed = urlsplit(self.path)
            except ValueError:
                self.close_connection = True
                self._send(_error(400, "invalid request target"))
                return
            self._handle("POST", parsed)

        def _handle(self, method: str, parsed) -> None:
            if self._read_expired:
                self.close_connection = True
                self._send(_error(408, "request timeout"))
                return
            try:
                query = parse_qs(parsed.query, max_num_fields=_MAX_QUERY_FIELDS)
            except ValueError:
                self.close_connection = True
                self._send(_error(400, "too many query fields"))
                return
            headers = {key.lower(): value for key, value in self.headers.items()}
            body = {}
            if ("transfer-encoding" in headers or any(
                    len(self.headers.get_all(name, [])) > 1
                    for name in ("Content-Length", "Host", "X-WebUI-Token",
                                 "X-WebUI-Ready", "Origin"))):
                self.close_connection = True
                self._send(_error(400, "ambiguous request framing"))
                return
            if method == "POST":
                try:
                    length = int(headers.get("content-length", "0") or 0)
                except ValueError:
                    self.close_connection = True
                    self._send(_error(400, "invalid body length"))
                    return
                if length < 0:
                    self.close_connection = True
                    self._send(_error(400, "invalid body length"))
                    return
                limit = app._post_body_limits.get(parsed.path, _MAX_BODY)
                if limit > _MAX_BODY:
                    # Larger, explicitly registered uploads authenticate before allocation.
                    preflight = Request(method=method, path=parsed.path, query=query,
                                        headers=headers)
                    if not app._auth(preflight) or not app._origin_ok(preflight):
                        self.close_connection = True
                        self._send(_error(403, "forbidden"))
                        return
                if length > limit:
                    self.close_connection = True
                    self._send(_error(413, "body too large"))
                    return
                try:
                    raw = self.rfile.read(length) if length else b""
                except (TimeoutError, OSError):
                    self.close_connection = True
                    self._send(_error(408, "request timeout"))
                    return
                if self._read_expired or len(raw) != length:
                    self.close_connection = True
                    self._send(_error(408 if self._read_expired else 400, "incomplete request body"))
                    return
                if raw:
                    try:
                        body = _request_json(raw)
                    except (ValueError, UnicodeDecodeError, RecursionError):
                        self._send(_error(400, "invalid json"))
                        return
                    if not isinstance(body, dict):
                        self._send(_error(400, "invalid body"))
                        return
            if not self._finish_read():
                self.close_connection = True
                self._send(_error(408, "request timeout"))
                return
            req = Request(method=method, path=parsed.path, query=query,
                          headers=headers, json=body)
            try:
                result = app._dispatch(req)
            except ApiError as exc:
                result = _error(exc.status, "请求未完成，请检查输入或稍后重试")
            except JobResultError:
                _log.error("WebUI task result rejected; error_type=JobResultError")
                result = _error(500, "任务结果校验失败；操作可能已执行，请先核对状态")
            except ValueError:
                result = _error(400, "请求参数无效")
            except Exception as exc:
                _log.error("WebUI request failed; method=%s error_type=%s",
                           method, type(exc).__name__)
                result = _error(500, "服务内部错误，请查看服务端日志")
            try:
                self._send(result)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                self.close_connection = True

    return Handler
