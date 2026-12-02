# -*- coding: utf-8 -*-
"""WebHook 推送（对应江湖录播的 UserC_PushMsgSet / dy/pusher.py）。

支持：企业微信机器人 / 钉钉机器人 / 飞书机器人 / 自定义 Webhook。
事件：开播 / 关播 / 开始录制 / 停止录制 / 在线人数。
纯标准库 urllib，不引第三方包。
"""

from __future__ import annotations

import json
import http.client
import ipaddress
import math
import ssl
import socket
import threading
import time
import urllib.parse
import urllib.request

PLATFORMS = ["企业微信机器人", "钉钉机器人", "飞书机器人", "自定义 Webhook"]

DEFAULT_EVENTS = {"开播": True, "关播": True, "开始录制": True,
                  "停止录制": True, "在线人数": False}

DEFAULT_PUSH = {"enabled": False, "platform": "企业微信机器人", "url": "",
                "prefix": "", "events": dict(DEFAULT_EVENTS)}
MAX_RESPONSE_BYTES = 64 * 1024
_BLOCKED_HOSTS = {
    "localhost", "localhost.localdomain", "metadata.google.internal",
    "metadata.google.internal.", "instance-data", "instance-data.ec2.internal",
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _blocked_ip(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return not address.is_global


def _resolve_public_host(host: str, port: int) -> tuple[str, tuple[str, ...]]:
    normalized = host.rstrip(".").lower()
    if normalized in _BLOCKED_HOSTS or normalized.endswith((".local", ".internal")):
        return "禁止访问本机或内网地址", ()
    if _blocked_ip(normalized):
        return "禁止访问本机或内网地址", ()
    try:
        addresses = socket.getaddrinfo(normalized, port, type=socket.SOCK_STREAM)
    except (OSError, socket.gaierror):
        return "Webhook 域名无法解析", ()
    if not addresses:
        return "Webhook 域名无法解析", ()
    resolved = []
    for entry in addresses:
        sockaddr = entry[4]
        if not sockaddr or _blocked_ip(sockaddr[0]):
            return "禁止访问本机或内网地址", ()
        if sockaddr[0] not in resolved:
            resolved.append(sockaddr[0])
    return "", tuple(resolved)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, addresses, **kwargs):
        self._addresses = addresses
        super().__init__(host, **kwargs)

    def connect(self):
        last_error = None
        for address in self._addresses:
            try:
                self.sock = socket.create_connection(
                    (address, self.port), self.timeout, self.source_address)
                return
            except OSError as exc:
                last_error = exc
        raise last_error or OSError("no approved address")


class _PinnedHTTPSConnection(_PinnedHTTPConnection):
    default_port = 443

    def __init__(self, host, addresses, context, **kwargs):
        self._context = context
        super().__init__(host, addresses, **kwargs)

    def connect(self):
        last_error = None
        for address in self._addresses:
            raw = None
            try:
                raw = socket.create_connection(
                    (address, self.port), self.timeout, self.source_address)
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
            except OSError as exc:
                last_error = exc
                if raw is not None:
                    raw.close()
        raise last_error or OSError("no approved address")


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, addresses):
        super().__init__()
        self._addresses = addresses

    def http_open(self, req):
        return self.do_open(
            lambda host, **kwargs: _PinnedHTTPConnection(host, self._addresses, **kwargs), req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, addresses):
        self._addresses = addresses
        self._context = ssl.create_default_context()
        super().__init__(context=self._context)

    def https_open(self, req):
        def connection(host, **kwargs):
            # HTTPSHandler normally supplies TLS-only kwargs to HTTPSConnection.
            kwargs.pop("context", None)
            kwargs.pop("check_hostname", None)
            return _PinnedHTTPSConnection(
                host, self._addresses, self._context, **kwargs)

        return self.do_open(
            connection, req, context=self._context,
            check_hostname=self._context.check_hostname)


def _validated_target(url):
    if not url:
        return "未填写", None, ()
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return "地址格式错误", None, ()
    if parsed.scheme not in ("http", "https"):
        return "必须以 http:// 或 https:// 开头", None, ()
    if not parsed.netloc:
        return "缺少域名", None, ()
    if parsed.username is not None or parsed.password is not None:
        return "地址不能包含用户名或密码", None, ()
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return "地址端口无效", None, ()
    if not 1 <= port <= 65535:
        return "地址端口无效", None, ()
    host = parsed.hostname
    if not host:
        return "缺少域名", None, ()
    error, addresses = _resolve_public_host(host, port)
    return error, parsed, addresses


def build_body(platform, text):
    """按平台组装 JSON 消息体。"""
    if platform == "企业微信机器人":
        return {"msgtype": "text", "text": {"content": text}}
    if platform == "钉钉机器人":
        return {"msgtype": "text", "text": {"content": text}}
    if platform == "飞书机器人":
        return {"msg_type": "text", "content": {"text": text}}
    return {"text": text, "content": text, "message": text,
            "timestamp": int(time.time())}


def validate_url(url):
    return _validated_target(url)[0]


def send(url, platform, text, timeout=10):
    """同步发送，返回 (成功, 返回内容/错误)。"""
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        return False, "Webhook 超时参数无效"
    timeout = min(float(timeout), 30.0)
    err, parsed, addresses = _validated_target(url)
    if err:
        return False, err
    payload = build_body(platform, text)
    try:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST")
        handlers = [urllib.request.ProxyHandler({}), _NoRedirect()]
        handlers.append(_PinnedHTTPSHandler(addresses) if parsed.scheme == "https"
                        else _PinnedHTTPHandler(addresses))
        opener = urllib.request.build_opener(*handlers)
        with opener.open(req, timeout=timeout) as r:
            body = r.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                return False, "Webhook 响应过大"
            return True, body.decode("utf-8", "replace")[:300]
    except Exception:  # noqa: BLE001 - 不向调用方暴露 URL、代理或响应细节
        return False, "Webhook 请求失败"


class Pusher:
    """按配置异步推送（不阻塞录制/监控线程）。"""

    def __init__(self, conf=None):
        self.conf = {**DEFAULT_PUSH, **(conf or {})}
        self.conf["events"] = {**DEFAULT_EVENTS, **(self.conf.get("events") or {})}

    def enabled(self):
        return bool(self.conf.get("enabled") and self.conf.get("url"))

    def want(self, event):
        return bool((self.conf.get("events") or {}).get(event, False))

    def push(self, event, text, force=False):
        if not self.enabled():
            return False
        if not force and not self.want(event):
            return False
        threading.Thread(target=self._send, args=(event, text), daemon=True).start()
        return True

    def _send(self, event, text):
        prefix = self.conf.get("prefix") or ""
        body = "%s【%s】%s" % (prefix, event, text) if prefix else "【%s】%s" % (event, text)
        send(self.conf.get("url"), self.conf.get("platform"), body)

    def test(self, text="【测试】直播录制 · WebHook 连通性测试"):
        return send(self.conf.get("url"), self.conf.get("platform"), text)
