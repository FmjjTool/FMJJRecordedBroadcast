# -*- coding: utf-8 -*-
"""普通网盘下载专用传输：固定公网 IP、原主机 TLS 与逐跳凭据约束。

不复用账户 Session 的 auth、Cookie jar、默认头或代理；未知 CDN 必须补充
可核实的平台策略后才能接入。账户 API 的其它调用不属于本模块。
"""
from __future__ import annotations

import http.client
import ipaddress
import os
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit
from urllib.request import getproxies

MAX_FILE_BYTES = 1024 ** 4       # 独立于可能过期的目录 size：单文件最多 1 TiB
MAX_TRANSFER_BYTES = 2 * MAX_FILE_BYTES  # 一次文件任务跨重试的累计传输预算
MAX_TRANSFER_SECONDS = 7 * 24 * 3600
CONNECT_TIMEOUT = 30
READ_TIMEOUT = 180
DNS_TIMEOUT = 3
MAX_REDIRECTS = 5
_DNS_SLOTS = threading.BoundedSemaphore(4)
_HEADER_NAMES = {
    "user-agent", "accept", "referer", "cookie", "authorization", "range",
    "accept-language", "accept-encoding",
}
_HOST_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
                      r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


class DownloadHTTPError(RuntimeError):
    """只携带固定消息，不包含远端正文、签名 URL 或凭据。"""

    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class _Policy:
    suffix: str
    credential_hosts: frozenset[str]
    referer: str


_POLICIES = {
    "quark": _Policy("quark.cn", frozenset({"pan.quark.cn"}), "https://pan.quark.cn/"),
    "baidu": _Policy("baidu.com", frozenset({"pan.baidu.com"}), "https://pan.baidu.com/"),
    "yun139": _Policy("yun.139.com", frozenset({"yun.139.com"}), "https://yun.139.com/"),
    "drive115": _Policy("115.com", frozenset({"115.com"}), "https://115.com/"),
}


def _check_active(cancelled, deadline: float) -> None:
    if cancelled is not None and cancelled():
        raise DownloadHTTPError("已停止")
    if time.monotonic() >= deadline:
        raise DownloadHTTPError("下载超过总时长上限，已停止")


def _target(url: str, policy: _Policy) -> tuple[str, str]:
    if (not isinstance(url, str) or not url or len(url) > 16384
            or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in url)
            or "\\" in url or "#" in url):
        raise DownloadHTTPError("下载地址不符合安全策略")
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
        valid = (parts.scheme == "https" and port in (None, 443)
                 and parts.username is None and parts.password is None
                 and len(host) <= 253 and _HOST_RE.fullmatch(host)
                 and (host == policy.suffix or host.endswith("." + policy.suffix)))
    except ValueError:
        valid = False
    if not valid:
        raise DownloadHTTPError("下载目标尚未纳入受控 HTTPS 域名范围")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return host, path


def prepare_headers(headers, provider: str, url: str) -> dict[str, str]:
    """先限制原始头，再决定初始确切主机是否可收到显式账户凭据。"""
    policy = _POLICIES.get(provider)
    if policy is None:
        raise DownloadHTTPError("下载平台尚未纳入受控传输")
    host, _ = _target(url, policy)
    if not isinstance(headers, dict) or len(headers) > 32:
        raise DownloadHTTPError("下载请求头不符合安全策略")
    result = {}
    total = 0
    for name, value in headers.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise DownloadHTTPError("下载请求头不符合安全策略")
        lower = name.lower()
        if (lower not in _HEADER_NAMES or lower in result or len(value) > 16384
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in name + value)):
            raise DownloadHTTPError("下载请求头不符合安全策略")
        try:
            total += len(name.encode("ascii")) + len(value.encode("latin-1")) + 4
        except UnicodeError:
            raise DownloadHTTPError("下载请求头不符合安全策略") from None
        if total > 32768:
            raise DownloadHTTPError("下载请求头超过安全上限")
        result[lower] = value
    if "range" in result and not re.fullmatch(r"bytes=[0-9]{1,13}-", result["range"]):
        raise DownloadHTTPError("下载续传范围不符合安全策略")
    if host not in policy.credential_hosts:
        result.pop("cookie", None)
        result.pop("authorization", None)
    result["accept-encoding"] = "identity"
    result["referer"] = policy.referer
    result["accept"] = "*/*"
    return result


def _reject_proxy(session) -> None:
    configured = getattr(session, "proxies", None)
    if configured is not None and (not isinstance(configured, dict) or any(configured.values())):
        raise DownloadHTTPError("下载代理尚未纳入受控传输，请移除下载代理配置后重试")
    if any(value for key, value in os.environ.items()
           if key.lower() in {"http_proxy", "https_proxy", "all_proxy"}):
        raise DownloadHTTPError("下载代理尚未纳入受控传输，请移除下载代理配置后重试")
    try:
        system_proxies = getproxies()
    except Exception:
        raise DownloadHTTPError("无法确认下载代理配置，已拒绝连接") from None
    if any(value for key, value in system_proxies.items()
           if key.lower() in {"http", "https", "all"}):
        raise DownloadHTTPError("下载代理尚未纳入受控传输，请移除下载代理配置后重试")


def _addresses(host: str, cancelled, deadline: float) -> tuple[tuple[int, str], ...]:
    _check_active(cancelled, deadline)
    if not _DNS_SLOTS.acquire(blocking=False):
        raise DownloadHTTPError("下载域名解析繁忙，请稍后重试", retryable=True)
    result = []
    finished = threading.Event()

    def resolve():
        try:
            result.append(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
        except Exception:
            result.append(None)
        finally:
            _DNS_SLOTS.release()
            finished.set()

    try:
        threading.Thread(target=resolve, daemon=True, name="netdisk-download-dns").start()
    except Exception:
        _DNS_SLOTS.release()
        raise DownloadHTTPError("下载域名解析暂不可用", retryable=True) from None
    until = min(deadline, time.monotonic() + DNS_TIMEOUT)
    while not finished.wait(min(0.1, max(0, until - time.monotonic()))):
        _check_active(cancelled, deadline)
        if time.monotonic() >= until:
            raise DownloadHTTPError("下载域名解析超时", retryable=True)
    _check_active(cancelled, deadline)
    rows = result[0]
    if not rows or len(rows) > 32:
        raise DownloadHTTPError("下载域名解析失败")
    addresses = []
    for family, kind, _proto, _canon, sockaddr in rows:
        try:
            raw = sockaddr[0]
            address = ipaddress.ip_address(raw)
            valid = (family in (socket.AF_INET, socket.AF_INET6) and kind == socket.SOCK_STREAM
                     and "%" not in raw and address.is_global
                     and not any((address.is_private, address.is_loopback, address.is_reserved,
                                  address.is_link_local, address.is_multicast, address.is_unspecified))
                     and not getattr(address, "ipv4_mapped", None)
                     and ((family == socket.AF_INET) == (address.version == 4)))
        except (ValueError, TypeError, IndexError):
            valid = False
        if not valid:
            raise DownloadHTTPError("下载域名解析到非公网目标，已拒绝")
        row = (family, str(address))
        if row not in addresses:
            addresses.append(row)
    return tuple(addresses)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, addresses, timeout, context, cancelled=None, deadline=None):
        super().__init__(host, 443, timeout=timeout, context=context)
        self._addresses = addresses
        self._cancelled = cancelled
        self._connect_deadline = min(deadline or float("inf"), time.monotonic() + timeout)

    def connect(self):
        for family, address in self._addresses:
            _check_active(self._cancelled, self._connect_deadline)
            raw = None
            try:
                raw = socket.socket(family, socket.SOCK_STREAM)
                raw.settimeout(max(0.01, self._connect_deadline - time.monotonic()))
                raw.connect((address, 443) if family == socket.AF_INET else (address, 443, 0, 0))
                if ipaddress.ip_address(raw.getpeername()[0]) != ipaddress.ip_address(address):
                    raise OSError("peer mismatch")
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
            except (OSError, ValueError):
                if raw is not None:
                    raw.close()
        raise DownloadHTTPError("下载 TLS 连接失败", retryable=True)


def _watch_transfer(connection, cancelled, deadline):
    """阻塞头/分块读取也受绝对时限控制，防止慢速滴流不断续期。"""
    stopped = threading.Event()
    connection._download_watch_stop = stopped
    sock = connection._download_socket

    def watch():
        while not stopped.wait(min(0.2, max(0, deadline - time.monotonic()))):
            if time.monotonic() >= deadline or (cancelled is not None and cancelled()):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
                return

    threading.Thread(target=watch, daemon=True, name="netdisk-download-limit").start()


def _close_transport(connection, response=None):
    stopped = getattr(connection, "_download_watch_stop", None)
    if stopped is not None:
        stopped.set()
    for resource in (response, connection):
        if resource is not None:
            try:
                resource.close()
            except Exception:
                pass


def _open(host, path, headers, provider, cancelled, deadline):
    addresses = _addresses(host, cancelled, deadline)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    if provider == "quark":
        # 与现有夸克适配一致，仍强制 CA 与原始主机名校验。
        context.set_ciphers("DEFAULT@SECLEVEL=1")
    connection = _PinnedHTTPSConnection(
        host, addresses, min(CONNECT_TIMEOUT, max(0.01, deadline - time.monotonic())), context,
        cancelled, deadline)
    response = None
    try:
        _check_active(cancelled, deadline)
        connection.request("GET", path, headers=headers)
        connection._download_socket = connection.sock
        connection._download_socket.settimeout(min(READ_TIMEOUT, max(0.01, deadline - time.monotonic())))
        _watch_transfer(connection, cancelled, deadline)
        response = connection.getresponse()
        _check_active(cancelled, deadline)
        return connection, response
    except DownloadHTTPError:
        _close_transport(connection, response)
        raise
    except Exception:
        _close_transport(connection, response)
        _check_active(cancelled, deadline)
        raise DownloadHTTPError("下载连接失败", retryable=True) from None


class DownloadResponse:
    def __init__(self, connection, response, cancelled, deadline):
        self._connection = connection
        self._response = response
        self._cancelled = cancelled
        self._deadline = deadline
        self.status_code = response.status
        pairs = response.getheaders()
        if len(pairs) > 100 or sum(len(k) + len(v) + 4 for k, v in pairs) > 65536:
            raise DownloadHTTPError("下载响应头超过安全上限")
        self.headers = {}
        for key, value in pairs:
            lower = key.lower()
            if (any(ord(ch) < 32 or ord(ch) == 127 for ch in key + value)
                    or (lower in self.headers and lower in {"content-length", "content-range",
                                                            "location", "transfer-encoding"})):
                raise DownloadHTTPError("下载响应头不符合安全策略")
            self.headers[lower] = value
        length = self.headers.get("content-length")
        if length is not None and (not re.fullmatch(r"[0-9]{1,13}", length)
                                   or int(length) > MAX_FILE_BYTES):
            raise DownloadHTTPError("下载响应大小超过安全上限或格式异常")
        transfer = self.headers.get("transfer-encoding", "").lower()
        if (transfer not in ("", "chunked") or (transfer and length is not None)
                or self.headers.get("content-encoding", "identity").lower() != "identity"):
            raise DownloadHTTPError("下载响应编码不符合安全策略")
        self.content_length = int(length) if length is not None else None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()

    def close(self):
        _close_transport(self._connection, self._response)

    def iter_content(self, chunk_size):
        count = 0
        while True:
            _check_active(self._cancelled, self._deadline)
            try:
                if self._response.isclosed():
                    chunk = b""
                else:
                    self._connection._download_socket.settimeout(
                        min(READ_TIMEOUT, max(0.01, self._deadline - time.monotonic())))
                    chunk = self._response.read1(min(max(1, chunk_size), 1024 * 1024))
            except Exception:
                _check_active(self._cancelled, self._deadline)
                raise DownloadHTTPError("下载连接中断", retryable=True) from None
            _check_active(self._cancelled, self._deadline)
            if not chunk:
                if self.content_length is not None and count != self.content_length:
                    raise DownloadHTTPError("下载响应未完整接收", retryable=True)
                return
            count += len(chunk)
            if count > MAX_FILE_BYTES or (self.content_length is not None and count > self.content_length):
                raise DownloadHTTPError("下载响应超过声明大小或安全上限")
            yield chunk


def open_download(url: str, headers: dict, *, provider: str, session=None,
                  cancelled=None, deadline=None) -> DownloadResponse:
    """受控 GET；跨 origin 后永久去掉凭据，响应 Cookie 从不入罐。"""
    policy = _POLICIES.get(provider)
    if policy is None:
        raise DownloadHTTPError("下载平台尚未纳入受控传输")
    deadline = deadline if deadline is not None else time.monotonic() + MAX_TRANSFER_SECONDS
    _check_active(cancelled, deadline)
    _reject_proxy(session)
    current_headers = prepare_headers(headers, provider, url)
    host, path = _target(url, policy)
    for hop in range(MAX_REDIRECTS + 1):
        _check_active(cancelled, deadline)
        connection, raw = _open(host, path, current_headers, provider, cancelled, deadline)
        try:
            response = DownloadResponse(connection, raw, cancelled, deadline)
        except Exception:
            _close_transport(connection, raw)
            raise DownloadHTTPError("下载响应不符合安全策略") from None
        if response.status_code not in (301, 302, 303, 307, 308):
            return response
        location = response.headers.get("location", "")
        response.close()
        if not location or hop == MAX_REDIRECTS:
            raise DownloadHTTPError("下载跳转缺失或超过安全上限")
        if len(location) > 16384 or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in location):
            raise DownloadHTTPError("下载跳转地址不符合安全策略")
        try:
            next_url = urljoin(url, location)
        except ValueError:
            raise DownloadHTTPError("下载跳转地址不符合安全策略") from None
        next_host, next_path = _target(next_url, policy)
        if next_host != host:
            current_headers.pop("cookie", None)
            current_headers.pop("authorization", None)
        url, host, path = next_url, next_host, next_path
    raise DownloadHTTPError("下载跳转超过安全上限")
