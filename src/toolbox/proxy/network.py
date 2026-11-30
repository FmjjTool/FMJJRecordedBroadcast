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


class NetworkError(RuntimeError):
    pass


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
        self.thread = threading.Thread(target=self._watch, name="proxy-budget", daemon=True)
        self.thread.start()

    def _expired(self):
        try:
            cancelled = self.cancel is not None and (self.cancel.is_set() if hasattr(self.cancel, "is_set") else self.cancel())
            return bool(cancelled) or time.monotonic() >= self.end
        except Exception:
            return True

    def _watch(self):
        while not self.stopped.wait(.05):
            if self._expired():
                self.failed = True
                with self.lock:
                    if self.socket is not None:
                        try:
                            self.socket.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                return

    def check(self):
        if self.failed or self._expired():
            raise NetworkError("代理请求已取消或超过总时限，已停止操作")

    def attach(self, raw):
        self.check()
        duplicate = raw.dup()
        with self.lock:
            old, self.socket = self.socket, duplicate
            if old is not None:
                old.close()
        self.check()

    def close(self):
        self.stopped.set()
        self.thread.join(.2)
        with self.lock:
            if self.socket is not None:
                self.socket.close()
                self.socket = None


def _resolve(host, budget):
    if not _DNS_SLOTS.acquire(blocking=False):
        raise NetworkError("代理地址解析繁忙，请稍后重试")
    result = queue.Queue(maxsize=1)
    def worker():
        try:
            result.put(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
        except Exception:
            result.put(None)
        finally:
            _DNS_SLOTS.release()
    try:
        threading.Thread(target=worker, name="proxy-dns", daemon=True).start()
    except Exception:
        _DNS_SLOTS.release()
        raise NetworkError("代理地址无法解析，已停止操作") from None
    while True:
        budget.check()
        try:
            entries = result.get(timeout=.05)
            break
        except queue.Empty:
            pass
    if not entries or len(entries) > 32:
        raise NetworkError("代理地址无法解析，已停止操作")
    for family, _kind, _proto, _canon, address in entries:
        ip = ipaddress.ip_address(address[0])
        if (family not in (socket.AF_INET, socket.AF_INET6) or not ip.is_global
                or isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None):
            raise NetworkError("代理地址解析包含非公网地址，已停止操作")
    return entries


def public_ip(host, *, timeout=5.0):
    host = host_name(host)
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        with _budget(timeout) as budget:
            return _resolve(host, budget)[0][4][0]


@contextmanager
def _budget(timeout, cancel=None):
    budget = None
    try:
        budget = _Budget(timeout, cancel)
        budget.check()
        yield budget
    except NetworkError:
        raise
    except Exception:
        raise NetworkError("代理请求保护未能安全完成，已停止操作") from None
    finally:
        if budget is not None:
            budget.close()


class _Connection(http.client.HTTPConnection):
    def __init__(self, host, port, budget, *, tls=False, proxy_port=None):
        super().__init__(host, port, timeout=min(5.0, max(.05, budget.end-time.monotonic())))
        self.budget, self.tls, self.proxy_port = budget, tls, proxy_port

    def connect(self):
        entries = (_resolve(self.host, self.budget) if self.tls and self.proxy_port is None else
                   [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", self.proxy_port or self.port))])
        for family, kind, proto, _canon, address in entries:
            raw = socket.socket(family, kind, proto)
            try:
                self.budget.attach(raw)
                raw.settimeout(min(5.0, max(.05, self.budget.end-time.monotonic())))
                raw.connect(address)
                if self.proxy_port is not None:
                    self.sock = raw
                    self.set_tunnel(self.host, 443)
                    self._tunnel()
                if self.tls:
                    wrapped = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
                    self.sock = wrapped
                else:
                    self.sock = raw
                self.budget.check()
                return
            except Exception:
                raw.close()
                self.budget.check()
        raise NetworkError("无法安全连接代理服务，请检查网络后重试")


def _read(response, budget, limit):
    encoding = response.getheader("Content-Encoding", "identity").lower()
    length = response.getheader("Content-Length")
    if (encoding not in ("", "identity") or length is not None and
            (not re.fullmatch(r"[0-9]{1,10}", length) or int(length) > limit)):
        raise NetworkError("代理响应大小或编码不受支持，已停止操作")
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
        connection = _Connection(host, port, budget, tls=tls, proxy_port=proxy_port)
        response = None
        try:
            connection.request(method, path, body=payload, headers={
                "Accept-Encoding": "identity", "User-Agent": "FengMingToolbox/proxy", **(headers or {})})
            response = connection.getresponse()
            budget.check()
            if response.status not in (200, 204):
                # In particular, never follow a controller or subscription redirect.
                raise NetworkError("代理服务拒绝请求或返回重定向，已停止操作")
            if response.status == 204:
                return b""
            media = (response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
            if media not in media_types:
                raise NetworkError("代理响应类型不受支持，已停止操作")
            return _read(response, budget, limit)
        except NetworkError:
            raise
        except Exception:
            raise NetworkError("代理请求未能安全完成，请检查网络或配置后重试") from None
        finally:
            budget.close()
            if response is not None:
                response.close()
            connection.close()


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
