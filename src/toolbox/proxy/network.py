"""Proxy-local transports: pinned public TLS and owned loopback control only.

No ambient proxies, credentials, cookies, redirects, or response bodies in errors.
The watchdog bounds DNS/connect/TLS/headers/body, including slow header trickles.
"""
from __future__ import annotations

import http.client
from contextlib import contextmanager
import ipaddress
import json
import math
import queue
import re
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit, urlunsplit

_DNS_SLOTS = threading.BoundedSemaphore(4)
_REQUEST_SLOTS = threading.BoundedSemaphore(4)
_OWNER_LOCK = threading.Lock()
_UNCERTAIN = []
_DNS_OWNERS = {}


class NetworkError(RuntimeError):
    def __init__(self, message, *, cleanup_incomplete=False):
        super().__init__(message)
        self.cleanup_incomplete = cleanup_incomplete
        self.__suppress_context__ = True


def seconds(value, maximum=30.0):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not 0 < value <= maximum):
        raise NetworkError("代理请求时限不合法，已停止操作")
    return float(value)


def host_name(value):
    if not isinstance(value, str) or len(value) > 253 or not value or value != value.strip():
        raise NetworkError("代理网络目标不合法，已停止操作")
    try:
        address = ipaddress.ip_address(value)
        if (not address.is_global or isinstance(address, ipaddress.IPv6Address)
                and address.ipv4_mapped is not None):
            raise ValueError
        return str(address)
    except ValueError:
        # Reject all address-like and local names; DNS names must be ordinary FQDNs.
        host = value.lower()
        if (not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", host)
                or "." not in host or all(c in "0123456789." for c in host)
                or any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
                       for label in host.split("."))
                or host.endswith((".localhost", ".local", ".internal", ".home", ".test", ".invalid"))
                or ":" in host):
            raise NetworkError("代理网络目标不是公网地址，已停止操作") from None
        return host


def https_url(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 4096
            or any(ord(c) < 33 or ord(c) == 127 for c in value) or "\\" in value):
        raise NetworkError("订阅链接需要合法的公网 HTTPS 地址")
    try:
        parts = urlsplit(value)
        if (parts.scheme != "https" or parts.username is not None or parts.password is not None
                or parts.fragment or parts.port not in (None, 443) or not parts.hostname):
            raise ValueError
        host = host_name(parts.hostname)
        authority = f"[{host}]" if ":" in host else host
        return urlunsplit(("https", authority, parts.path or "/", parts.query, ""))
    except (ValueError, NetworkError):
        raise NetworkError("订阅链接需要无账户信息的公网 HTTPS 地址，且仅允许 443 端口") from None


class _Budget:
    def __init__(self, timeout, cancel=None):
        self.end = time.monotonic() + seconds(timeout)
        self.cancel = cancel
        self.socket = None
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.failed = False
        self.resources = []
        self.consumed = []
        self.identities = set()
        self.close_attempted = False
        self.cleanup_complete = False
        self.start_attempted = False
        self.started = False
        self.watch_cleanup_failed = False
        self.thread = threading.Thread(target=self._watch, name="proxy-budget", daemon=True)

    def start(self):
        # The caller already owns this budget before a thread can be created.
        self.start_attempted = True
        self.thread.start()
        self.started = True

    def own(self, resource):
        if id(resource) not in self.identities:
            self.identities.add(id(resource))
            self.resources.append(resource)
        return resource

    def _expired(self):
        try:
            cancelled = self.cancel is not None and (self.cancel.is_set() if hasattr(self.cancel, "is_set") else self.cancel())
            return bool(cancelled) or time.monotonic() >= self.end
        except Exception:
            return True

    def _watch(self):
        try:
            while not self.stopped.wait(.05):
                if self._expired():
                    self.failed = True
                    break
        except BaseException:
            # A dead monitor is never evidence that the request is healthy.
            self.failed = True
        if self.failed:
            try:
                with self.lock:
                    if self.socket is not None:
                        self.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            except BaseException:
                self.watch_cleanup_failed = True

    def check(self):
        if self.failed or self._expired():
            raise NetworkError("代理请求已取消或超过总时限，已停止操作")

    def attach(self, raw):
        self.own(raw)
        self.check()
        duplicate = self.own(raw.dup())
        with self.lock:
            self.socket = duplicate
        self.check()

    def close(self):
        if self.close_attempted:
            if not self.cleanup_complete:
                raise NetworkError("代理请求收尾无法确认，已停止操作", cleanup_incomplete=True)
            return
        # Consume close authority before native calls. Unknown owners are kept
        # by _budget; a later request never retries their numeric resources.
        self.close_attempted = True
        failures = []
        try:
            self.stopped.set()
            if self.start_attempted:
                if self.started or self.thread.ident is not None:
                    self.thread.join(.2)
                    if self.thread.is_alive():
                        raise NetworkError("代理请求收尾无法确认，已停止操作", cleanup_incomplete=True)
                else:
                    raise NetworkError("代理请求收尾无法确认，已停止操作", cleanup_incomplete=True)
        except BaseException as exc:
            failures.append(exc)
        with self.lock:
            self.socket = None
        while self.resources:
            resource = self.resources.pop()
            self.consumed.append(resource)
            try:
                resource.close()
            except BaseException as exc:
                failures.append(exc)
        if failures:
            for exc in failures:
                if not isinstance(exc, Exception):
                    raise exc
            raise NetworkError("代理请求收尾无法确认，已停止操作", cleanup_incomplete=True) from None
        if self.watch_cleanup_failed:
            raise NetworkError("代理请求收尾无法确认，已停止操作", cleanup_incomplete=True)
        self.cleanup_complete = True


def _resolve(host, budget):
    if not _DNS_SLOTS.acquire(blocking=False):
        raise NetworkError("代理地址解析繁忙，请稍后重试")
    result = queue.Queue(maxsize=1)
    owner = {"thread": None, "released": False}
    with _OWNER_LOCK:
        _DNS_OWNERS[id(owner)] = owner
    def worker():
        try:
            result.put(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
        except BaseException:
            result.put(None)
        finally:
            # Only the worker can release its slot, even if start() raised
            # after the OS had already created the thread. No caller replay.
            _DNS_SLOTS.release()
            owner["released"] = True
            with _OWNER_LOCK:
                _DNS_OWNERS.pop(id(owner), None)
    try:
        owner["thread"] = threading.Thread(target=worker, name="proxy-dns", daemon=True)
        owner["thread"].start()
    except BaseException as failure:
        # Constructor/start failure has an unknown native outcome. If no
        # worker ever runs the bounded owner stays blocked for this session.
        if not isinstance(failure, Exception):
            failure.cleanup_incomplete = not owner["released"]
            raise
        raise NetworkError("代理地址解析启动未确认，已停止操作",
                           cleanup_incomplete=not owner["released"]) from None
    try:
        while True:
            budget.check()
            try:
                entries = result.get(timeout=.05)
                break
            except queue.Empty:
                pass
    except BaseException as failure:
        if not owner["released"]:
            failure.cleanup_incomplete = True
        raise
    if not entries or len(entries) > 32:
        raise NetworkError("代理地址无法解析，已停止操作")
    for family, _kind, _proto, _canon, address in entries:
        ip = ipaddress.ip_address(address[0])
        if (family not in (socket.AF_INET, socket.AF_INET6) or not ip.is_global
                or isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None):
            raise NetworkError("代理地址解析包含非公网地址，已停止操作")
    return entries


def public_ip(host, *, timeout=5.0):
    timeout = seconds(timeout)
    host = host_name(host)
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        with _budget(timeout) as budget:
            return _resolve(host, budget)[0][4][0]


@contextmanager
def _budget(timeout, cancel=None):
    seconds(timeout)
    if not _REQUEST_SLOTS.acquire(blocking=False):
        raise NetworkError("代理请求繁忙或收尾未确认，请稍后重试")
    budget = None
    primary = cleanup = None
    try:
        budget = _Budget(timeout, cancel)
        budget.start()
        budget.check()
        yield budget
        budget.check()
    except BaseException as exc:
        primary = exc
    try:
        if budget is not None:
            budget.close()
    except BaseException as exc:
        cleanup = exc
    finally:
        if budget is not None and not budget.cleanup_complete:
            with _OWNER_LOCK:
                _UNCERTAIN.append(budget)
        else:
            _REQUEST_SLOTS.release()
    if primary is not None and not isinstance(primary, Exception):
        if budget is not None and not budget.cleanup_complete:
            primary.cleanup_incomplete = True
        raise primary
    if cleanup is not None and not isinstance(cleanup, Exception):
        cleanup.cleanup_incomplete = True
        raise cleanup
    if cleanup is not None:
        raise NetworkError("代理请求收尾无法确认，已停止操作", cleanup_incomplete=True) from None
    if isinstance(primary, NetworkError):
        raise primary
    if primary is not None:
        raise NetworkError("代理请求保护未能安全完成，已停止操作") from None


class _Connection(http.client.HTTPConnection):
    def __init__(self, host, port, budget, *, tls=False, proxy_port=None):
        super().__init__(host, port, timeout=min(5.0, max(.05, budget.end-time.monotonic())))
        self.budget, self.tls, self.proxy_port = budget, tls, proxy_port

    def connect(self):
        entries = (_resolve(self.host, self.budget) if self.tls and self.proxy_port is None else
                   [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", self.proxy_port or self.port))])
        for family, kind, proto, _canon, address in entries:
            raw = self.budget.own(socket.socket(family, kind, proto))
            try:
                self.budget.attach(raw)
                raw.settimeout(min(5.0, max(.05, self.budget.end-time.monotonic())))
                raw.connect(address)
                if self.proxy_port is not None:
                    self.sock = raw
                    self.set_tunnel(self.host, 443)
                    self._tunnel()
                if self.tls:
                    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    context.load_default_certs()
                    context.minimum_version = ssl.TLSVersion.TLSv1_2
                    if (not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED
                            or context.minimum_version < ssl.TLSVersion.TLSv1_2
                            or getattr(context, "keylog_filename", None)):
                        raise NetworkError("代理 TLS 保护无法确认，已停止操作")
                    self.budget.check()
                    wrapped = self.budget.own(context.wrap_socket(raw, server_hostname=self.host))
                    self.sock = wrapped
                else:
                    self.sock = raw
                self.budget.check()
                return
            except NetworkError:
                raise
            except Exception:
                self.budget.check()
        raise NetworkError("无法安全连接代理服务，请检查网络后重试")


def _response_headers(response, limit):
    pairs = response.getheaders()
    if len(pairs) > 64 or sum(len(name) + len(value) + 4 for name, value in pairs) > 16384:
        raise NetworkError("代理响应头超过安全上限，已停止操作")
    seen = set()
    headers = {}
    for name, value in pairs:
        key = name.lower()
        if (not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
                or any(ord(c) < 32 or ord(c) > 126 for c in value)
                or key in seen and key in {"content-type", "content-encoding", "content-length", "transfer-encoding"}):
            raise NetworkError("代理响应头不合法，已停止操作")
        seen.add(key)
        headers[key] = value
    length, transfer = headers.get("content-length"), headers.get("transfer-encoding")
    if (headers.get("content-encoding", "identity").lower() not in ("", "identity")
            or "content-range" in headers
            or transfer is not None and (transfer.lower() != "chunked" or length is not None)
            or length is not None and (not re.fullmatch(r"[0-9]{1,10}", length) or int(length) > limit)):
        raise NetworkError("代理响应大小或编码不受支持，已停止操作")
    return headers


def _read(response, budget, limit):
    headers = _response_headers(response, limit)
    length = headers.get("content-length")
    output = bytearray()
    while True:
        budget.check()
        chunk = response.read1(min(65536, limit-len(output)+1))
        budget.check()
        if not chunk:
            break
        output.extend(chunk)
        if len(output) > limit:
            raise NetworkError("代理响应超过大小上限，已停止操作")
    if length is not None and len(output) != int(length):
        raise NetworkError("代理响应不完整，已停止操作")
    return bytes(output)


def _request(host, port, method, path, *, tls, payload=None, headers=None,
             timeout=10.0, limit=1048576, cancel=None, proxy_port=None,
             media_types=("application/json",)):
    with _budget(timeout, cancel) as budget:
        connection = budget.own(_Connection(host, port, budget, tls=tls, proxy_port=proxy_port))
        try:
            connection.request(method, path, body=payload, headers={
                "Accept-Encoding": "identity", "User-Agent": "FengMingToolbox/proxy", **(headers or {})})
            response = budget.own(connection.getresponse())
            budget.check()
            response_headers = _response_headers(response, limit)
            if response.status not in (200, 204):
                raise NetworkError("代理服务拒绝请求或返回重定向，已停止操作")
            if response.status == 204:
                if response_headers.get("content-length", "0") != "0" or "transfer-encoding" in response_headers:
                    raise NetworkError("代理响应不完整，已停止操作")
                return b""
            media = response_headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if media not in media_types:
                raise NetworkError("代理响应类型不受支持，已停止操作")
            return _read(response, budget, limit)
        except NetworkError:
            raise
        except Exception:
            raise NetworkError("代理请求未能安全完成，请检查网络或配置后重试") from None


def fetch_subscription(url, *, cancel=None, timeout=30.0):
    parts = urlsplit(https_url(url))
    return _request(parts.hostname, 443, "GET", urlunsplit(("", "", parts.path, parts.query, "")),
                    tls=True, timeout=timeout, limit=8*1024*1024, cancel=cancel,
                    media_types=("text/plain", "text/yaml", "application/yaml",
                                 "application/x-yaml", "application/octet-stream"))


def controller(port, secret, method, path, *, body=None, timeout=4.0):
    if (type(port) is not int or not 1024 <= port <= 65535
            or not isinstance(secret, str) or not re.fullmatch(r"[a-f0-9]{64}", secret)):
        raise NetworkError("代理控制会话不合法，已停止操作")
    raw = _request("127.0.0.1", port, method, path, tls=False,
                   payload=json.dumps(body).encode("utf-8") if body is not None else None,
                   headers={"Authorization": "Bearer " + secret, "Content-Type": "application/json"},
                   timeout=timeout, limit=1024*1024)
    try:
        value = json.loads(raw) if raw else {}
        if not isinstance(value, dict):
            raise ValueError
        return value
    except Exception:
        raise NetworkError("代理响应格式无法识别，已停止操作") from None


def exit_ip(port, *, timeout=10.0):
    if type(port) is not int or not 1024 <= port <= 65535:
        raise NetworkError("代理端口不合法，已停止操作")
    raw = _request("api.ipify.org", 443, "GET", "/?format=json", tls=True,
                   proxy_port=port, timeout=timeout, limit=4096)
    try:
        data = json.loads(raw)
        ip = ipaddress.ip_address(data["ip"])
        if not ip.is_global:
            raise ValueError
        return str(ip)
    except Exception:
        raise NetworkError("代理出口响应格式无法识别，请重试") from None
