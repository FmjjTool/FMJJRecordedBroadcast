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
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import socket
import ssl
import stat
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from toolbox.webui.media_stream import ControlledMediaResponse, send_controlled_media
from toolbox.webui.errors import ApiError
from toolbox.webui.jobs import DownloadTicket, JobResultError
from toolbox.webui.privacy import (MAX_RESPONSE_BYTES, PrivacyError, json_bytes,
                                  clean_text, register_secret)

_log = logging.getLogger(__name__)

SESSION_TTL = 12 * 3600
_MAX_SESSIONS = 64

_MAX_BODY = 2 * 1024 * 1024
_REQUEST_TIMEOUT = 15.0
# Certificate evidence permits 64 MiB of plaintext plus encrypted ZIP overhead.
# Keep in-memory attachments bounded without truncating that existing export.
_MAX_ATTACHMENT_BYTES = 128 * 1024 * 1024
_ATTACHMENT_SEND_SECONDS = 180.0
_MAX_CONNECTIONS = 32
_MAX_QUERY_FIELDS = 256
_MAX_JSON_DEPTH = 64
_MAX_JSON_SEPARATORS = 100000
_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),

    "/system_backup.js": ("system_backup.js", "text/javascript; charset=utf-8"),
    "/analytics_workflow.js": ("analytics_workflow.js", "text/javascript; charset=utf-8"),
    "/tracker_live.js": ("tracker_live.js", "text/javascript; charset=utf-8"),
    "/tracker_history.js": ("tracker_history.js", "text/javascript; charset=utf-8"),
    "/account_config.js": ("account_config.js", "text/javascript; charset=utf-8"),
    "/maintenance_actions.js": ("maintenance_actions.js", "text/javascript; charset=utf-8"),
    "/media_compare.js": ("media_compare.js", "text/javascript; charset=utf-8"),
    "/chaohua_results.js": ("chaohua_results.js", "text/javascript; charset=utf-8"),
    "/fan_group_actions.js": ("fan_group_actions.js", "text/javascript; charset=utf-8"),
    "/dashboard_details.js": ("dashboard_details.js", "text/javascript; charset=utf-8"),
    "/info_accounts.js": ("info_accounts.js", "text/javascript; charset=utf-8"),
    "/account_config.css": ("account_config.css", "text/css; charset=utf-8"),
    "/tracker_history.css": ("tracker_history.css", "text/css; charset=utf-8"),
    "/music_pictures.js": ("music_pictures.js", "text/javascript; charset=utf-8"),
    "/music_tag_workflow.js": ("music_tag_workflow.js", "text/javascript; charset=utf-8"),
    "/music_match.js": ("music_match.js", "text/javascript; charset=utf-8"),
    "/music_rename.js": ("music_rename.js", "text/javascript; charset=utf-8"),
    "/music_export.js": ("music_export.js", "text/javascript; charset=utf-8"),
    "/music_resolve.js": ("music_resolve.js", "text/javascript; charset=utf-8"),
    "/music_ranking.js": ("music_ranking.js", "text/javascript; charset=utf-8"),
    "/music_playback.js": ("music_playback.js", "text/javascript; charset=utf-8"),
    "/music_complete.js": ("music_complete.js", "text/javascript; charset=utf-8"),
    "/music_entity.js": ("music_entity.js", "text/javascript; charset=utf-8"),
    "/music_complete.css": ("music_complete.css", "text/css; charset=utf-8"),
    "/shopping_export.js": ("shopping_export.js", "text/javascript; charset=utf-8"),
    "/video_comments.js": ("video_comments.js", "text/javascript; charset=utf-8"),
    "/douyin_emoji.js": ("douyin_emoji.js", "text/javascript; charset=utf-8"),
    "/bili_resources.js": ("bili_resources.js", "text/javascript; charset=utf-8"),
    "/wechat_library.js": ("wechat_library.js", "text/javascript; charset=utf-8"),
    "/tcdoc_versions.js": ("tcdoc_versions.js", "text/javascript; charset=utf-8"),
    "/tcdoc_mapping.js": ("tcdoc_mapping.js", "text/javascript; charset=utf-8"),
    "/tcdoc_data_protection.js": ("tcdoc_data_protection.js", "text/javascript; charset=utf-8"),
    "/performance_reports.js": ("performance_reports.js", "text/javascript; charset=utf-8"),
    "/cover_automation.js": ("cover_automation.js", "text/javascript; charset=utf-8"),
    "/local_llm.js": ("local_llm.js", "text/javascript; charset=utf-8"),
    "/image_sorter_workflow.js": ("image_sorter_workflow.js", "text/javascript; charset=utf-8"),
    "/image_sorter_workflow.css": ("image_sorter_workflow.css", "text/css; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
_CSP = ("default-src 'self'; img-src 'self' data:; media-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'none'")
_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")
_MIME_TOKEN = r"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
_CONTENT_TYPE_RE = re.compile(
    rf'{_MIME_TOKEN}/{_MIME_TOKEN}(?: *; *{_MIME_TOKEN} *= *'
    rf'(?:{_MIME_TOKEN}|"(?:[^"\\]|\\[ -~])*"))*')


def _public_content_type(value):
    if (type(value) is not str or not 0 < len(value) <= 256 or
            any(not 32 <= ord(char) <= 126 for char in value) or
            _CONTENT_TYPE_RE.fullmatch(value) is None or clean_text(value) != value):
        raise PrivacyError("输出内容格式或资源限制校验失败")
    return value


def _public_filename(value):
    if (type(value) is not str or len(value) > 4096 or
            any(unicodedata.category(char) == "Cc" for char in value)):
        raise PrivacyError("输出内容格式或资源限制校验失败")
    try:
        if len(value.encode("utf-8")) > 4096:
            raise PrivacyError("输出内容格式或资源限制校验失败")
    except UnicodeError:
        raise PrivacyError("输出内容格式或资源限制校验失败") from None
    return value if value and clean_text(value) == value else "download"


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
class FileHandleResponse:
    """A file already opened and identity-checked by its owner."""
    handle: object
    identity: tuple[int, int, int, int]
    max_bytes: int
    filename: str
    content_type: str = "application/octet-stream"
    timeout_seconds: int = 600


@dataclass(frozen=True)
class ControlledDownloadResponse:
    """Send only through the task's single-use, identity-bound capability."""
    ticket: DownloadTicket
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
                 on_stop=None, *, ssl_context: ssl.SSLContext | None = None,
                 allow_insecure_lan: bool = False):
        self._token = str(token or "")
        self._host = host or "127.0.0.1"
        self._port = int(port or 0)
        self._on_stop = on_stop
        self._ssl_context = ssl_context
        self._allow_insecure_lan = bool(allow_insecure_lan and ssl_context is None)
        if self._token:
            register_secret(self._token)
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
        scheme = "https" if self._ssl_context is not None else "http"
        return f"{scheme}://{host}:{self._port}/?token={quote(self._token)}"

    def get(self, path: str, fn) -> None:
        self._routes[("GET", path)] = fn

    def head(self, path: str, fn) -> None:
        self._routes[("HEAD", path)] = fn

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
        if self._ssl_context is not None:
            if (not isinstance(self._ssl_context, ssl.SSLContext) or
                    self._ssl_context.protocol != ssl.PROTOCOL_TLS_SERVER or
                    self._ssl_context.minimum_version < ssl.TLSVersion.TLSv1_2):
                raise ValueError("远程访问需要 TLS 1.2 或更高版本的服务端配置")
        elif not _loopback_host(self._host) and not self._allow_insecure_lan:
            raise ValueError("非回环监听需要 HTTPS；请先配置可信 TLS 证书")
        handler = _make_handler(self)
        httpd = _ThreadingServer((self._host, self._port), handler)
        httpd.ssl_context = self._ssl_context
        self._httpd = httpd
        self._port = int(httpd.server_address[1])
        self._thread = threading.Thread(
            target=httpd.serve_forever, name="webui-http", daemon=True)
        try:
            self._thread.start()
        except BaseException:
            # shutdown waits for serve_forever; it must not run on an unstarted
            # server. Close the bound socket immediately on startup failure.
            self._thread = None
            self._httpd = None
            httpd.server_close()
            raise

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
        register_secret(ticket)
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
        scheme = "https" if self._ssl_context is not None else "http"
        return (parsed.scheme == scheme and bool(parsed.netloc) and
                parsed.netloc == req.headers.get("host", "") and
                not parsed.path and not parsed.query and not parsed.fragment)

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
        if not self._transport_ok(req.headers):
            return _error(403, "远程访问需要 HTTPS，未信任转发协议声明")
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

    def _transport_ok(self, headers: dict) -> bool:
        if self._ssl_context is not None:
            return True
        # No forwarding header can attest a remote TLS connection. Only native
        # TLS authorizes public remote Host names; the explicit insecure
        # private-LAN exception still rejects public/link-local destinations.
        if any(key in headers for key in ("forwarded", "x-forwarded-proto",
                                           "x-forwarded-host", "x-forwarded-for")):
            return False
        host = headers.get("host", "")
        try:
            authority = urlsplit("//" + host)
            allowed_host = (_loopback_host(authority.hostname) or
                            (self._allow_insecure_lan and _private_lan_host(authority.hostname)))
            return (bool(host) and not authority.username and not authority.password and
                    not authority.path and not authority.query and not authority.fragment and
                    authority.port in (None, self._port) and allowed_host)
        except ValueError:
            return False


def _loopback_host(host) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _private_lan_host(host) -> bool:
    """Only RFC1918/private IPv4 addresses may use the explicit plaintext LAN exception."""
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
        return (address.version == 4 and
                (address.is_private or address.is_loopback))
    except ValueError:
        return False


class _ThreadingServer(ThreadingHTTPServer):
    ssl_context = None

    def get_request(self):
        request, address = super().get_request()
        if self.ssl_context is not None:
            try:
                request = self.ssl_context.wrap_socket(
                    request, server_side=True, do_handshake_on_connect=False)
            except Exception:
                request.close()
                raise
        return request, address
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
            if isinstance(request, ssl.SSLSocket):
                try:
                    request.settimeout(_REQUEST_TIMEOUT)
                    request.do_handshake()
                except (OSError, TimeoutError):
                    request.close()
                    return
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
    return json_bytes(payload)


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
            content_type = _public_content_type(content_type)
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
            if type(result) is ControlledMediaResponse:
                send_controlled_media(self, result)
                return
            if isinstance(result, ControlledDownloadResponse):
                self._send_controlled_download(result)
                return
            if isinstance(result, FileResponse):
                self._send_file(result)
                return
            if isinstance(result, FileHandleResponse):
                self._send_file_handle(result)
                return
            if isinstance(result, AttachmentResponse):
                self._send_attachment(result)
                return
            if isinstance(result, RangeResponse):
                self._send_range(result)
                return
            if isinstance(result, BytesResponse):
                data = self._public_document(result.data, result.content_type)
                self._headers(200, result.content_type, len(data))
                self.wfile.write(data)
                return
            if isinstance(result, tuple) and len(result) == 2:
                status, payload = result
            else:
                status, payload = 200, result
            # The sole credential-bearing response is the server-issued login
            # ticket. A business DTO cannot opt out by returning the same keys.
            if (urlsplit(self.path).path == "/api/auth/login" and status == 200 and
                    type(payload) is dict and set(payload) == {"ticket", "expires_in"} and
                    type(payload["ticket"]) is str and app._session_valid(payload["ticket"]) and
                    type(payload["expires_in"]) is int):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            else:
                body = _json_bytes(payload)
            self._headers(status, "application/json; charset=utf-8", len(body))
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_range(self, response: RangeResponse) -> None:
            content_type = _public_content_type(response.content_type)
            try:
                handle = response.path.open("rb")
            except OSError:
                self._send(_error(404, "file not found"))
                return
            with handle:
                size = os.fstat(handle.fileno()).st_size
                mime = content_type.split(";", 1)[0].strip().lower()
                if mime == "application/json" or mime.endswith("+json"):
                    if size > MAX_RESPONSE_BYTES:
                        raise PrivacyError("输出内容格式或资源限制校验失败")
                    data = self._public_document(handle.read(MAX_RESPONSE_BYTES + 1),
                                                 content_type)
                    # Filtering changes offsets. Serve the complete public
                    # document and do not advertise ranges over private bytes.
                    self._headers(200, content_type, len(data))
                    self.wfile.write(data)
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
                        self._headers(416, "text/plain; charset=utf-8", 0,
                                      {"Content-Range": f"bytes */{size}"})
                        return
                    ranged = True
                length = end - start + 1 if size else 0
                extra = {"Accept-Ranges": "bytes"}
                if ranged:
                    extra["Content-Range"] = f"bytes {start}-{end}/{size}"
                self._headers(206 if ranged else 200, content_type, length, extra)
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(1024 * 128, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        def _send_attachment(self, response: AttachmentResponse) -> None:
            try:
                content_type = _public_content_type(response.content_type)
                filename = _public_filename(response.filename)
                if type(response.data) is not bytes or len(response.data) > _MAX_ATTACHMENT_BYTES:
                    raise PrivacyError("输出内容格式或资源限制校验失败")
                data = self._public_document(response.data, content_type)
                if type(data) is not bytes or len(data) > _MAX_ATTACHMENT_BYTES:
                    raise PrivacyError("输出内容格式或资源限制校验失败")
            except PrivacyError:
                # The outer dispatcher may issue its fixed, private error before
                # any attachment headers, then must close this connection.
                self.close_connection = True
                raise
            ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_",
                                filename) or "download"
            utf8_name = quote(filename, safe="")
            connection, writer = self.connection, self.wfile
            send_lock = threading.Lock()
            active = expired = False
            timer = None
            timer_started = have_timeout = False
            original_timeout = deadline = None

            def expire_send():
                nonlocal expired
                # A cancelled callback must never close a subsequent request.
                with send_lock:
                    if active:
                        expired = True
                        try:
                            connection.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass

            def budget():
                remaining = deadline - time.monotonic()
                with send_lock:
                    is_expired = expired
                if is_expired or remaining <= 0:
                    raise OSError("attachment transfer deadline")
                connection.settimeout(min(_REQUEST_TIMEOUT, remaining))

            class Sender:
                def write(_sender, value):
                    view, offset = memoryview(value), 0
                    while offset < len(view):
                        budget()
                        chunk = view[offset:offset + 64 * 1024]
                        count = writer.write(chunk)
                        if type(count) is not int or not 0 < count <= len(chunk):
                            raise OSError("attachment transfer write")
                        offset += count
                        budget()
                    return len(view)

                def flush(_sender):
                    budget()
                    writer.flush()
                    budget()

            try:
                original_timeout = connection.gettimeout()
                have_timeout = True
                deadline = time.monotonic() + _ATTACHMENT_SEND_SECONDS
                timer = threading.Timer(_ATTACHMENT_SEND_SECONDS, expire_send)
                timer.daemon = True
                with send_lock:
                    active = True
                timer.start()
                timer_started = True
                budget()
                # _headers uses the same complete writer as the body. It may
                # partially send headers before failing, so never retry a reply.
                self.wfile = Sender()
                self._headers(
                    200, content_type, len(data),
                    {"Content-Disposition":
                     f'attachment; filename="{ascii_name}"; '
                     f"filename*=UTF-8''{utf8_name}"})
                budget()
                if self.command != "HEAD":
                    self.wfile.write(data)
                self.wfile.flush()
            except BaseException as exc:
                self.close_connection = True
                _log.error("WebUI attachment transfer failed; error_type=%s",
                           type(exc).__name__)
            finally:
                self.wfile = writer
                with send_lock:
                    active = False
                    if expired:
                        self.close_connection = True
                if timer is not None:
                    try:
                        timer.cancel()
                        if timer_started:
                            timer.join(timeout=1)
                            if timer.is_alive():
                                self.close_connection = True
                    except BaseException:
                        self.close_connection = True
                        _log.error("WebUI attachment timer failed; error_type=AttachmentTimerError")
                if deadline is not None and time.monotonic() >= deadline:
                    self.close_connection = True
                if have_timeout:
                    try:
                        connection.settimeout(original_timeout)
                    except OSError:
                        self.close_connection = True

        def _public_document(self, data, content_type):
            content_type = _public_content_type(content_type)
            mime = content_type.split(";", 1)[0].strip().lower()
            if mime == "application/json" or mime.endswith("+json"):
                # Download disposition is not an exemption for JSON DTOs.
                if type(data) is not bytes or len(data) > MAX_RESPONSE_BYTES:
                    raise PrivacyError("输出内容格式或资源限制校验失败")
                try:
                    return _json_bytes(_request_json(data))
                except (ValueError, TypeError, UnicodeError, RecursionError):
                    raise PrivacyError("输出内容格式或资源限制校验失败") from None
            return data

        def _send_controlled_download(self, response: ControlledDownloadResponse) -> None:
            # Opening is deliberately deferred until this try/finally owns the
            # capability. A route that is never sent does not leak a file pin.
            lease = timer = None
            headers_started = failed = False
            send_active = send_expired = False
            timer_started = have_timeout = False
            original_timeout = deadline = None
            failure_status = 409
            connection = self.connection
            send_lock = threading.Lock()

            def expire_send():
                nonlocal send_expired
                # Cancellation alone cannot stop an already-running callback.
                # Serialize deactivation so it cannot close the next request.
                with send_lock:
                    if send_active:
                        send_expired = True
                        try:
                            connection.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass

            def budget():
                lease.check()
                remaining = deadline - time.monotonic()
                with send_lock:
                    expired = send_expired
                if expired or remaining <= 0:
                    raise OSError("download deadline")
                connection.settimeout(min(_REQUEST_TIMEOUT, remaining))

            def read_chunk(remaining):
                budget()
                chunk = lease.read(min(64 * 1024, remaining))
                budget()
                if type(chunk) is not bytes or not 0 < len(chunk) <= min(64 * 1024, remaining):
                    raise OSError("download length")
                return chunk

            def write_all(data):
                view, offset = memoryview(data), 0
                while offset < len(view):
                    budget()
                    count = self.wfile.write(view[offset:])
                    if type(count) is not int or not 0 < count <= len(view) - offset:
                        raise OSError("download write")
                    offset += count
                    budget()

            try:
                if not isinstance(response.ticket, DownloadTicket):
                    raise ValueError("download capability")
                content_type = _public_content_type(response.content_type)
                filename = _public_filename(response.ticket.filename)
                original_timeout = connection.gettimeout()
                have_timeout = True
                # Admission, native identity and full SHA verification happen
                # here, before any response headers, within the lease deadline.
                lease = response.ticket.open()
                size, deadline = lease.size, lease.deadline
                if (type(size) is not int or size < 0 or size != response.ticket.size
                        or type(deadline) not in (int, float) or not math.isfinite(deadline)):
                    raise ValueError("download metadata")
                budget()
                timer = threading.Timer(max(0.001, deadline - time.monotonic()), expire_send)
                timer.daemon = True
                with send_lock:
                    send_active = True
                timer.start()
                timer_started = True
                data = None
                mime = content_type.split(";", 1)[0].strip().lower()
                if mime == "application/json" or mime.endswith("+json"):
                    if size > MAX_RESPONSE_BYTES:
                        raise PrivacyError("输出内容格式或资源限制校验失败")
                    chunks, remaining = [], size
                    while remaining:
                        chunk = read_chunk(remaining)
                        chunks.append(chunk)
                        remaining -= len(chunk)
                    lease.verify_end()
                    budget()
                    data = self._public_document(b"".join(chunks), content_type)
                    size = len(data)
                ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "download"
                utf8_name = quote(filename, safe="")
                budget()
                # _headers itself can partially write before raising.
                headers_started = True
                self._headers(
                    200, content_type, size,
                    {"Content-Disposition":
                     f'attachment; filename="{ascii_name}"; '
                     f"filename*=UTF-8''{utf8_name}"})
                budget()
                if data is not None:
                    write_all(data)
                else:
                    remaining = size
                    while remaining:
                        chunk = read_chunk(remaining)
                        write_all(chunk)
                        remaining -= len(chunk)
                    lease.verify_end()
                budget()
                self.wfile.flush()
                budget()
            except Exception as exc:
                failed = True
                if isinstance(exc, PrivacyError):
                    failure_status = 500
                elif isinstance(exc, ApiError) and 400 <= exc.status <= 599:
                    failure_status = exc.status
                _log.error("WebUI download rejected; error_type=%s", type(exc).__name__)
            finally:
                with send_lock:
                    send_active = False
                    failed = failed or send_expired
                if timer is not None:
                    try:
                        timer.cancel()
                        if timer_started:
                            timer.join(timeout=1)
                    except BaseException:
                        failed = True
                        self.close_connection = True
                        _log.error("WebUI download timer failed; error_type=DownloadTimerError")
                if lease is not None:
                    try:
                        closed = lease.close() is True
                    except BaseException:
                        closed = False
                    if not closed:
                        # The capability retains its owner/registration on an
                        # uncertain close. Never retry it or claim release.
                        failed = True
                        self.close_connection = True
                        _log.error("WebUI download close failed; error_type=DownloadCloseError")
                if deadline is not None and type(deadline) in (int, float):
                    failed = failed or time.monotonic() >= deadline
                if have_timeout:
                    try:
                        connection.settimeout(original_timeout)
                    except OSError:
                        failed = True
                        self.close_connection = True
            if failed:
                self.close_connection = True
                if not headers_started:
                    self._send(_error(failure_status, "下载校验失败或下载已停止，请先核对任务状态"))

        def _send_file(self, response: FileResponse) -> None:
            content_type = _public_content_type(response.content_type)
            filename = _public_filename(response.filename)
            try:
                handle = response.path.open("rb")
            except OSError:
                self._send(_error(404, "file not found"))
                return
            with handle:
                size = os.fstat(handle.fileno()).st_size
                data = None
                mime = content_type.split(";", 1)[0].strip().lower()
                if mime == "application/json" or mime.endswith("+json"):
                    if size > MAX_RESPONSE_BYTES:
                        raise PrivacyError("输出内容格式或资源限制校验失败")
                    data = self._public_document(handle.read(MAX_RESPONSE_BYTES + 1),
                                                 content_type)
                    size = len(data)
                ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_",
                                    filename) or "download"
                utf8_name = quote(filename, safe="")
                self._headers(
                    200, content_type, size,
                    {"Content-Disposition":
                     f'attachment; filename="{ascii_name}"; '
                     f"filename*=UTF-8''{utf8_name}"})
                if data is not None:
                    self.wfile.write(data)
                    return
                remaining = size
                while remaining > 0:
                    chunk = handle.read(min(1024 * 64, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        def _send_file_handle(self, response: FileHandleResponse) -> None:
            handle = response.handle
            headers_started = False
            timer = None
            timer_started = have_timeout = False
            active = expired = False
            send_lock = threading.Lock()
            connection = self.connection
            original_timeout = deadline = None

            def expire_send():
                nonlocal expired
                with send_lock:
                    if active:
                        expired = True
                        try:
                            connection.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass

            def budget():
                remaining = deadline - time.monotonic()
                with send_lock:
                    is_expired = expired
                if is_expired or remaining <= 0:
                    raise OSError("file transfer deadline")
                connection.settimeout(min(_REQUEST_TIMEOUT, remaining))

            def write_all(data):
                view, offset = memoryview(data), 0
                while offset < len(view):
                    budget()
                    count = self.wfile.write(view[offset:])
                    if type(count) is not int or not 0 < count <= len(view) - offset:
                        raise OSError("file transfer write")
                    offset += count
                    budget()

            try:
                content_type = _public_content_type(response.content_type)
                filename = _public_filename(response.filename)
                if (type(response.max_bytes) is not int or not 0 < response.max_bytes <= 2 * 1024**3
                        or type(response.timeout_seconds) is not int
                        or not 1 <= response.timeout_seconds <= 1800
                        or type(response.identity) is not tuple or len(response.identity) != 4):
                    raise ValueError("invalid bounded file response")
                original_timeout = connection.gettimeout()
                have_timeout = True
                before = os.fstat(handle.fileno())
                identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                if (identity != response.identity or not stat.S_ISREG(before.st_mode)
                        or getattr(before, "st_file_attributes", 0) & 0x400
                        or before.st_nlink != 1 or before.st_size > response.max_bytes):
                    self._send(_error(404, "file not found"))
                    return
                mime = content_type.split(";", 1)[0].strip().lower()
                data = None
                if mime == "application/json" or mime.endswith("+json"):
                    if before.st_size > MAX_RESPONSE_BYTES:
                        raise PrivacyError("输出内容格式或资源限制校验失败")
                    data = self._public_document(handle.read(MAX_RESPONSE_BYTES + 1),
                                                 content_type)
                    if (handle.read(1) or
                            (len(data) > MAX_RESPONSE_BYTES)):
                        raise PrivacyError("输出内容格式或资源限制校验失败")
                deadline = time.monotonic() + response.timeout_seconds
                timer = threading.Timer(response.timeout_seconds, expire_send)
                timer.daemon = True
                with send_lock:
                    active = True
                timer.start()
                timer_started = True
                budget()
                ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "download"
                utf8_name = quote(filename, safe="")
                headers_started = True
                self._headers(
                    200, content_type, len(data) if data is not None else before.st_size,
                    {"Content-Disposition":
                     f'attachment; filename="{ascii_name}"; '
                     f"filename*=UTF-8''{utf8_name}"})
                if data is not None:
                    write_all(data)
                else:
                    remaining = before.st_size
                    while remaining > 0:
                        budget()
                        chunk = handle.read(min(64 * 1024, remaining))
                        if not chunk:
                            raise OSError("short read")
                        write_all(chunk)
                        remaining -= len(chunk)
                    if handle.read(1):
                        raise OSError("file grew during transfer")
                after = os.fstat(handle.fileno())
                if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != response.identity:
                    raise OSError("file changed during transfer")
            except BaseException as exc:
                self.close_connection = True
                _log.error("WebUI bounded file transfer failed; error_type=%s",
                           type(exc).__name__)
                if not headers_started:
                    try:
                        self._send(_error(404, "file not found"))
                    except BaseException:
                        pass
            finally:
                with send_lock:
                    active = False
                if timer is not None:
                    try:
                        timer.cancel()
                        if timer_started:
                            timer.join(timeout=1)
                    except BaseException as exc:
                        self.close_connection = True
                        _log.error("WebUI bounded file timer failed; error_type=%s",
                                   type(exc).__name__)
                if have_timeout:
                    try:
                        connection.settimeout(original_timeout)
                    except OSError:
                        self.close_connection = True
                try:
                    handle.close()
                except BaseException as exc:
                    self.close_connection = True
                    _log.error("WebUI bounded file close failed; error_type=%s",
                               type(exc).__name__)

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

        def _unambiguous_headers(self):
            if (self.headers.get_all("Transfer-Encoding", []) or any(
                    len(self.headers.get_all(name, [])) > 1
                    for name in ("Content-Length", "Host", "X-WebUI-Token",
                                 "X-WebUI-Ready", "Origin"))):
                self.close_connection = True
                self._send(_error(400, "ambiguous request framing"))
                return False
            return True

        def do_GET(self):
            if not self._unambiguous_headers():
                return
            if not app._transport_ok({key.lower(): value for key, value in self.headers.items()}):
                self.close_connection = True
                self._send(_error(403, "远程访问需要 HTTPS，未信任转发协议声明"))
                return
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

        def do_HEAD(self):
            try:
                parsed = urlsplit(self.path)
            except ValueError:
                self.close_connection = True
                self._headers(400, "text/plain; charset=utf-8", 0)
                return
            self._handle("HEAD", parsed)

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
            if not self._unambiguous_headers():
                return
            try:
                query = parse_qs(
                    parsed.query, max_num_fields=_MAX_QUERY_FIELDS,
                    # This endpoint rejects duplicate and unknown fields, including empty ones.
                    keep_blank_values=(parsed.path in {"/api/localwiki/analytics", "/api/info-accounts/collect/state",
                        "/api/trackers/music/history", "/api/trackers/media/history",
                        "/api/image-sorter/playback/file", "/api/douyin-index/history"}))
            except ValueError:
                self.close_connection = True
                self._send(_error(400, "too many query fields"))
                return
            headers = {key.lower(): value for key, value in self.headers.items()}
            if not app._transport_ok(headers):
                self.close_connection = True
                self._send(_error(403, "远程访问需要 HTTPS，未信任转发协议声明"))
                return
            body = {}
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
            except PrivacyError:
                _log.error("WebUI response rejected; error_type=PrivacyError")
                self._send(_error(500, "输出安全校验失败；操作可能已执行，请先核对状态"))
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                self.close_connection = True

    return Handler
