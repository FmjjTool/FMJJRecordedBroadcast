"""Anonymous, bounded HTTPS transport for livestream cover images.

This module owns the network boundary for recording covers. It intentionally
does not use requests/httpx sessions, environment proxies, cookies, or platform
authentication. The caller must validate the returned bytes before publishing.
"""

from __future__ import annotations

import http.client
import ipaddress
import math
import re
import socket
import ssl
import threading
import time
from urllib.parse import urljoin, urlsplit

MAX_BYTES = 8 * 1024 * 1024
MAX_REDIRECTS = 3
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 5.0
DNS_TIMEOUT = 3.0
MAX_URL_LENGTH = 16 * 1024
MAX_RESPONSE_HEADERS = 100
MAX_HEADER_BYTES = 64 * 1024
_DNS_SLOTS = threading.BoundedSemaphore(2)
_HOST_RE = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z"
)
_LOOK_HOST_RE = re.compile(r"p[1-6]\.music\.126\.net\Z")
_PLATFORM_SUFFIXES = {
    "bili": ("hdslb.com",),
    "douyin": ("douyinpic.com",),
    "kuaishou": ("kwaicdn.com",),
    "weibo": ("sinaimg.cn",),
    "xiaohongshu": ("xhscdn.com",),
}
_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_REDIRECTS = frozenset({301, 302, 303, 307, 308})


class CoverHTTPError(RuntimeError):
    """Fixed-category transport error without URL, headers, or response data."""

    _CODES = frozenset({
        "url", "dns", "busy", "timeout", "cancelled", "transport",
        "headers", "size",
    })

    def __init__(self, code: str, message: str | None = None):
        if code not in self._CODES:
            code = "transport"
        self.code = code
        super().__init__(message or code)


def _cancelled(cancelled) -> bool:
    if cancelled is None:
        return False
    try:
        return bool(cancelled())
    except Exception:
        return True


def _check(cancelled, deadline: float) -> None:
    if _cancelled(cancelled):
        raise CoverHTTPError("cancelled", "封面下载已取消")
    if time.monotonic() >= deadline:
        raise CoverHTTPError("timeout", "封面下载超过时限")


def _host_for_url(url: str, platform: str) -> tuple[str, str]:
    if (
        not isinstance(url, str)
        or not url
        or len(url) > MAX_URL_LENGTH
        or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in url)
        or "\\" in url
        or "#" in url
    ):
        raise CoverHTTPError("url", "封面地址不符合安全策略")
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
        if (
            parsed.scheme != "https"
            or port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or not host
            or host.endswith(".")
            or len(host) > 253
            or not _HOST_RE.fullmatch(host)
        ):
            raise ValueError
        key = str(platform or "").lower()
        if key == "netease":
            allowed = bool(_LOOK_HOST_RE.fullmatch(host))
        else:
            suffixes = _PLATFORM_SUFFIXES.get(key, ())
            allowed = any(host == suffix or host.endswith("." + suffix) for suffix in suffixes)
        if not allowed:
            raise ValueError
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        return host, path
    except (TypeError, ValueError):
        raise CoverHTTPError("url", "封面目标尚未纳入受控 HTTPS 域名范围") from None


def _resolve(host: str, cancelled, deadline: float) -> tuple[tuple[int, str], ...]:
    _check(cancelled, deadline)
    if not _DNS_SLOTS.acquire(blocking=False):
        raise CoverHTTPError("busy", "封面域名解析繁忙")
    result: list[object] = []
    finished = threading.Event()

    def worker() -> None:
        try:
            try:
                result.append(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
            except Exception:
                result.append(None)
        finally:
            _DNS_SLOTS.release()
            finished.set()

    try:
        threading.Thread(target=worker, daemon=True, name="cover-dns").start()
    except Exception:
        _DNS_SLOTS.release()
        raise CoverHTTPError("dns", "封面域名解析不可用") from None
    until = min(deadline, time.monotonic() + DNS_TIMEOUT)
    while not finished.wait(min(0.1, max(0.0, until - time.monotonic()))):
        _check(cancelled, deadline)
        if time.monotonic() >= until:
            raise CoverHTTPError("timeout", "封面域名解析超时")
    _check(cancelled, deadline)
    rows = result[0] if result else None
    if not isinstance(rows, list) or not rows or len(rows) > 32:
        raise CoverHTTPError("dns", "封面域名解析失败")
    addresses: list[tuple[int, str]] = []
    for family, kind, _proto, _canon, sockaddr in rows:
        try:
            raw = str(sockaddr[0])
            address = ipaddress.ip_address(raw)
            valid = (
                family in (socket.AF_INET, socket.AF_INET6)
                and kind == socket.SOCK_STREAM
                and "%" not in raw
                and (family != socket.AF_INET6 or int(sockaddr[3] or 0) == 0)
                and address.is_global
                and not any((
                    address.is_private,
                    address.is_loopback,
                    address.is_reserved,
                    address.is_link_local,
                    address.is_multicast,
                    address.is_unspecified,
                ))
                and getattr(address, "ipv4_mapped", None) is None
                and ((family == socket.AF_INET) == (address.version == 4))
            )
        except (IndexError, TypeError, ValueError):
            valid = False
        if not valid:
            raise CoverHTTPError("dns", "封面域名解析到非公网目标")
        item = (family, str(address))
        if item not in addresses:
            addresses.append(item)
    return tuple(addresses)


def _watch(sock: socket.socket, cancelled, deadline: float):
    stopped = threading.Event()
    started = threading.Event()

    def worker() -> None:
        started.set()
        while not stopped.wait(min(0.1, max(0.0, deadline - time.monotonic()))):
            if time.monotonic() >= deadline or _cancelled(cancelled):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
                return

    try:
        thread = threading.Thread(target=worker, daemon=True, name="cover-watch")
        thread.start()
    except Exception:
        stopped.set()
        raise CoverHTTPError("transport", "封面传输监控不可用") from None
    if not started.wait(0.2):
        stopped.set()
        raise CoverHTTPError("transport", "封面传输监控不可用")
    return stopped, thread


def _close(sock: socket.socket | None, stop: threading.Event | None,
           thread: threading.Thread | None) -> None:
    if stop is not None:
        stop.set()
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass
    if thread is not None:
        thread.join(timeout=0.5)


def _connect(host: str, addresses: tuple[tuple[int, str], ...], cancelled, deadline: float):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    try:
        context.keylog_filename = None
    except (AttributeError, ValueError):
        pass
    last_error = None
    connect_deadline = min(deadline, time.monotonic() + CONNECT_TIMEOUT)
    for family, address in addresses:
        _check(cancelled, deadline)
        if time.monotonic() >= connect_deadline:
            raise CoverHTTPError("timeout", "封面连接超时")
        raw: socket.socket | None = None
        try:
            raw = socket.socket(family, socket.SOCK_STREAM)
            raw.settimeout(max(0.01, connect_deadline - time.monotonic()))
            peer = (address, 443) if family == socket.AF_INET else (address, 443, 0, 0)
            raw.connect(peer)
            _check(cancelled, deadline)
            remaining = connect_deadline - time.monotonic()
            if remaining <= 0:
                raise CoverHTTPError("timeout", "封面 TLS 握手超时")
            raw.settimeout(remaining)
            actual = raw.getpeername()[0]
            if ipaddress.ip_address(actual) != ipaddress.ip_address(address):
                raise OSError("peer address changed")
            return context.wrap_socket(raw, server_hostname=host)
        except CoverHTTPError:
            if raw is not None:
                raw.close()
            raise
        except (OSError, ssl.SSLError, ValueError) as exc:
            last_error = exc
            if raw is not None:
                try:
                    raw.close()
                except Exception:
                    pass
    if time.monotonic() >= deadline or time.monotonic() >= connect_deadline:
        raise CoverHTTPError("timeout", "封面连接超时")
    raise CoverHTTPError("transport", "封面 TLS 连接失败") from None


def _header_values(response: http.client.HTTPResponse) -> tuple[dict[str, str], int | None]:
    pairs = response.getheaders()
    if len(pairs) > MAX_RESPONSE_HEADERS:
        raise CoverHTTPError("headers", "封面响应头过多")
    total = 0
    headers: dict[str, str] = {}
    duplicate_sensitive = {
        "content-length", "content-type", "content-encoding",
        "transfer-encoding", "location",
    }
    for key, value in pairs:
        if not isinstance(key, str) or not isinstance(value, str) or _CONTROL_RE.search(key + value):
            raise CoverHTTPError("headers", "封面响应头不符合安全策略")
        total += len(key) + len(value) + 4
        if total > MAX_HEADER_BYTES:
            raise CoverHTTPError("headers", "封面响应头超过上限")
        lower = key.lower()
        if lower in headers and lower in duplicate_sensitive:
            raise CoverHTTPError("headers", "封面响应头重复")
        headers[lower] = value.strip()
    length = headers.get("content-length")
    if length is not None:
        if not re.fullmatch(r"[0-9]{1,10}", length) or int(length) > MAX_BYTES:
            raise CoverHTTPError("size", "封面声明大小超过上限")
        declared = int(length)
    else:
        declared = None
    if headers.get("content-encoding", "identity").lower() != "identity":
        raise CoverHTTPError("headers", "封面响应编码不受支持")
    transfer = headers.get("transfer-encoding", "").lower()
    if transfer not in ("", "chunked"):
        raise CoverHTTPError("headers", "封面传输编码不受支持")
    if transfer and declared is not None:
        raise CoverHTTPError("headers", "封面响应同时声明长度和分块编码")
    return headers, declared


def _fetch_once(host: str, path: str, cancelled, deadline: float):
    addresses = _resolve(host, cancelled, deadline)
    sock = _connect(host, addresses, cancelled, deadline)
    stop = thread = None
    try:
        sock.settimeout(max(0.01, min(READ_TIMEOUT, deadline - time.monotonic())))
        stop, thread = _watch(sock, cancelled, deadline)
        request = (
            f"GET {path} HTTP/1.1\r\nHost: {host}\r\n"
            "User-Agent: FMJJ-Recording-Cover/1\r\n"
            "Accept: image/jpeg,image/png,image/webp\r\n"
            "Accept-Encoding: identity\r\nConnection: close\r\n\r\n"
        ).encode("ascii")
        _check(cancelled, deadline)
        sock.sendall(request)
        _check(cancelled, deadline)
        response = http.client.HTTPResponse(sock)
        response.begin()
        _check(cancelled, deadline)
        headers, declared = _header_values(response)
        content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if response.status not in _REDIRECTS and content_type not in _MIME_TYPES:
            raise CoverHTTPError("headers", "封面响应不是受支持的图片类型")
        return response, headers, declared, stop, thread, sock
    except CoverHTTPError:
        _close(sock, stop, thread)
        raise
    except socket.timeout as exc:
        _close(sock, stop, thread)
        if _cancelled(cancelled):
            raise CoverHTTPError("cancelled", "封面下载已取消") from None
        raise CoverHTTPError("timeout", "封面响应超时") from None
    except (OSError, http.client.HTTPException, ValueError) as exc:
        _close(sock, stop, thread)
        if time.monotonic() >= deadline:
            raise CoverHTTPError("timeout", "封面响应超时") from None
        raise CoverHTTPError("transport", "封面响应读取失败") from None


def _read_body(response, declared: int | None, sock: socket.socket,
               stop, thread, cancelled, deadline: float) -> bytes:
    chunks: list[bytes] = []
    count = 0
    try:
        while True:
            _check(cancelled, deadline)
            sock.settimeout(max(0.01, min(READ_TIMEOUT, deadline - time.monotonic())))
            chunk = response.read1(min(64 * 1024, MAX_BYTES - count + 1))
            if not chunk:
                break
            count += len(chunk)
            if count > MAX_BYTES or (declared is not None and count > declared):
                raise CoverHTTPError("size", "封面响应超过大小上限")
            chunks.append(chunk)
        _check(cancelled, deadline)
        if declared is not None and count != declared:
            raise CoverHTTPError("size", "封面响应未完整接收")
        if not count:
            raise CoverHTTPError("size", "封面响应为空")
        return b"".join(chunks)
    except CoverHTTPError:
        raise
    except socket.timeout as exc:
        if _cancelled(cancelled):
            raise CoverHTTPError("cancelled", "封面下载已取消") from None
        raise CoverHTTPError("timeout", "封面读取超时") from None
    except (OSError, http.client.HTTPException) as exc:
        if time.monotonic() >= deadline:
            raise CoverHTTPError("timeout", "封面读取超时") from None
        raise CoverHTTPError("transport", "封面读取失败") from None
    finally:
        _close(sock, stop, thread)


def fetch_cover(url: str, *, platform: str, cancelled=None,
                deadline: float | None = None) -> bytes:
    """Fetch one anonymous cover image under a caller-owned absolute deadline."""
    if deadline is None:
        deadline = time.monotonic() + 15.0
    else:
        try:
            deadline = float(deadline)
        except (TypeError, ValueError):
            raise CoverHTTPError("timeout", "封面下载期限无效") from None
        if not math.isfinite(deadline):
            raise CoverHTTPError("timeout", "封面下载期限无效")
    _check(cancelled, deadline)
    current_url = url
    for hop in range(MAX_REDIRECTS + 1):
        host, path = _host_for_url(current_url, platform)
        response = headers = declared = stop = thread = sock = None
        try:
            response, headers, declared, stop, thread, sock = _fetch_once(
                host, path, cancelled, deadline
            )
            if response.status in _REDIRECTS:
                location = headers.get("location", "")
                _close(sock, stop, thread)
                response.close()
                if not location or hop >= MAX_REDIRECTS or _CONTROL_RE.search(location):
                    raise CoverHTTPError("url", "封面跳转不符合安全策略")
                if len(location) > MAX_URL_LENGTH:
                    raise CoverHTTPError("url", "封面跳转地址过长")
                try:
                    current_url = urljoin(current_url, location)
                except ValueError:
                    raise CoverHTTPError("url", "封面跳转地址无效") from None
                _check(cancelled, deadline)
                continue
            if response.status != 200:
                raise CoverHTTPError("transport", "封面响应状态异常")
            return _read_body(response, declared, sock, stop, thread, cancelled, deadline)
        except CoverHTTPError:
            if sock is not None and stop is not None:
                _close(sock, stop, thread)
            try:
                if response is not None:
                    response.close()
            except Exception:
                pass
            raise
        except Exception as exc:
            if sock is not None:
                _close(sock, stop, thread)
            raise CoverHTTPError("transport", "封面传输失败") from None
    raise CoverHTTPError("url", "封面跳转超过上限")


__all__ = ["CoverHTTPError", "fetch_cover"]
