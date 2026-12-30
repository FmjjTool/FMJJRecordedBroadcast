"""一次浏览器采集的身份与预请求边界；不保存浏览器或账户状态。"""

from __future__ import annotations

import re
import time
from contextlib import ExitStack
from functools import wraps
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

from . import session
from .http_api import (SessionStopped, IdentityChanged, _JOB_IDENTITY, _JSON_TYPES,
                       _SELF_PATH, _READ_ENDPOINTS, _client, _load_json,
                       _validate_self_target,
                       job_identity_scope)
from .tables import strip_jsonp

MAX_BROWSER_REQUESTS = 4096
MAX_BROWSER_SECONDS = 900
MAX_BROWSER_URL = 128 * 1024
MAX_BROWSER_POST = 1024 * 1024
MAX_BROWSER_RESPONSE = 24 * 1024 * 1024
MAX_BROWSER_TOTAL = 256 * 1024 * 1024
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_ASSET_HOSTS = ("qpic.cn", "gtimg.com")
_READ_POSTS = frozenset({
    "/api/permission/collaboration/get_count", "/api/collaboratorsearch/list",
})
_READ_GETS = frozenset({
    "/dop-api/opendoc", "/cgi-bin/online_docs/browser_list",
    "/dop-api/get/history", "/cgi-bin/online_docs/user_info", "/favicon.ico",
})
_DOCUMENT_PATH = re.compile(r"/(?:aio|doc|sheet|smartsheet|slide|form|pdf|mind)/[A-Za-z0-9_-]{1,256}/?\Z")
_STATIC_PATH = re.compile(r"/[A-Za-z0-9_./@-]+\.(?:js|css|json|map|woff2?|ttf|otf|png|jpe?g|gif|webp|ico|svg|avif)\Z", re.I)
_BOUND_CONTEXTS = WeakKeyDictionary()
_DIAGNOSTICS = frozenset({
    'blocked-target', 'blocked-method', 'blocked-path', 'blocked-websocket',
    'discarded-response-cookies', 'failed-request', 'failed-headers',
    'failed-preflight', 'failed-transport', 'failed-response-status',
    'failed-response-headers', 'failed-response-encoding', 'failed-response-size',
    'failed-response-body', 'failed-response-api', 'failed-publish',
    'failed-response', 'failed-websocket',
})


class _BlockedRequest(Exception):
    """An unapproved page request is never sent; it grants no task authority."""

    def __init__(self, reason):
        self.reason = reason


def current_scope():
    scope = _JOB_IDENTITY.get()
    if scope is None:
        raise SessionStopped("采集任务安全校验失败，已停止") from None
    scope.check()
    return scope


def check_active() -> None:
    """纯本地调用无身份依赖；在采集内则必须遵守已固定的任务身份。"""
    scope = _JOB_IDENTITY.get()
    if scope is not None:
        scope.check()


def browser_step(func):
    @wraps(func)
    def guarded(*args, **kwargs):
        check_active()
        try:
            result = func(*args, **kwargs)
        except SessionStopped as exc:
            scope = _JOB_IDENTITY.get()
            if scope is not None:
                scope.stop(type(exc))
            raise
        except Exception:
            check_active()
            raise
        check_active()
        return result
    return guarded


def browser_task(func=None, *, safe_errors=()):
    def decorate(target):
        @wraps(target)
        def guarded(*args, **kwargs):
            with job_identity_scope():
                try:
                    return target(*args, **kwargs)
                except SessionStopped:
                    raise
                except Exception as exc:
                    # 已声明安全的失败必须先原样抛出：任务范围内的协议/预算
                    # 拒绝已令 scope 失效，先做 check_active 会把真实原因改成
                    # 通用的「安全校验失败」，界面与日志都无法定位。
                    if isinstance(exc, safe_errors):
                        raise
                    check_active()
                    raise RuntimeError("文档读取失败，请稍后重试") from None
        return guarded
    return decorate(func) if func is not None else decorate


def browser_url(value: str, *, document=False):
    if (type(value) is not str or not value or len(value) > MAX_BROWSER_URL
            or "\\" in value or "#" in value
            or any(ord(ch) <= 32 or ord(ch) == 127 for ch in value)):
        raise ValueError
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or parsed.username is not None
            or parsed.password is not None or parsed.port not in (None, 443)
            or len(host) > 253 or not host.isascii()
            or not all(_HOST_LABEL.fullmatch(label) for label in host.split("."))
            or not (host == "docs.qq.com" or (not document and any(
                host == base or host.endswith("." + base) for base in _ASSET_HOSTS)))):
        raise ValueError
    return parsed


def validate_document(doc) -> None:
    scope = current_scope()
    try:
        if type(doc) is not dict:
            raise ValueError
        parsed = browser_url(doc.get("url"), document=True)
        if not _DOCUMENT_PATH.fullmatch(parsed.path):
            raise ValueError
        for name, limit in (("key", 256), ("name", 512), ("kind", 32)):
            value = doc.get(name, "")
            if type(value) is not str or len(value) > limit or any(
                    ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise ValueError
    except Exception:
        scope.stop()


class BrowserIdentityGuard:
    """拦截整个新context的HTTP；SW/WS拒绝，不依赖可被绕过的request事件。"""

    def __init__(self, scope):
        if scope is not current_scope():
            current_scope().stop()
        self.scope = scope
        self._started = time.monotonic()
        self._requests = 0
        self._received = 0
        self._jar = session.parse_cookie_string(scope._identity)
        self._preflight_done = False
        self._diagnosed = set()
        self._failure_stage = 'request'

    def check(self):
        self.scope.check()
        if time.monotonic() - self._started > MAX_BROWSER_SECONDS:
            self.scope.stop()

    def remaining(self):
        self.check()
        seconds = min(self.scope.remaining(),
                      MAX_BROWSER_SECONDS - (time.monotonic() - self._started))
        if seconds <= 0:
            self.scope.stop()
        return seconds

    def _note(self, code):
        # Event greenlets do not inherit task ContextVars. Use only fixed
        # codes here, once per code/context; never pass request/exception text.
        if code not in _DIAGNOSTICS or code in self._diagnosed:
            return
        self._diagnosed.add(code)
        from . import job_runtime
        job_runtime._diagnose({'operation': 'browser_guard'}, 'boundary=' + code)

    def _event(self):
        self.check()
        self._requests += 1
        if self._requests > MAX_BROWSER_REQUESTS:
            self.scope.stop()

    def _latch(self, error=SessionStopped, *, stage=None):
        self._note('failed-' + (stage or self._failure_stage))
        try:
            self.scope.stop(error)
        except SessionStopped:
            pass

    def install(self, context):
        self.check()
        try:
            context.route("**/*", self._route)
            context.route_web_socket("**/*", self._websocket)
            context.on("response", self._response)
            # url形式创建host-only Cookie，不使用.qq.com域，也不依赖route改Cookie。
            cookies = [{"name": name, "value": value, "url": "https://docs.qq.com/",
                        "secure": True} for name, value in self._jar.items()]
            with self.scope.effect():
                self.check()
                if cookies:
                    context.add_cookies(cookies)
                self.check()
                _BOUND_CONTEXTS[context] = self
        except SessionStopped:
            raise
        except Exception:
            self.scope.stop()

    def _route(self, route, request=None):
        """事件泵内只锁存失败并abort；由同步流程检查点统一抛出。"""
        try:
            self._failure_stage = 'request'
            self._event()
            request = request if request is not None else route.request
            try:
                parsed = browser_url(request.url)
            except ValueError:
                raise _BlockedRequest('target') from None
            if request.redirected_from is not None:
                raise _BlockedRequest('target')
            method = request.method
            if parsed.hostname == "docs.qq.com" and parsed.path == _SELF_PATH:
                if method != "GET":
                    raise ValueError
                _validate_self_target(parsed)
            if method not in ("GET", "HEAD") and not (
                    method == "POST" and parsed.hostname == "docs.qq.com"
                    and parsed.path in _READ_POSTS):
                raise _BlockedRequest('method')
            if method in ("GET", "HEAD") and parsed.hostname == "docs.qq.com":
                if (parsed.path not in _READ_GETS and not _DOCUMENT_PATH.fullmatch(parsed.path)
                        and not (_STATIC_PATH.fullmatch(parsed.path)
                                 and all(part not in (".", "..") for part in parsed.path.split("/")))):
                    raise _BlockedRequest('path')
            self._failure_stage = 'headers'
            if method == "POST":
                body = request.post_data_buffer
                if body is not None and (type(body) is not bytes or len(body) > MAX_BROWSER_POST):
                    raise ValueError
            headers = request.all_headers()
            if type(headers) is not dict or any(
                    type(k) is not str or type(v) is not str for k, v in headers.items()):
                raise ValueError
            headers = {key.lower(): value for key, value in headers.items()}
            if sum(len(k) + len(v) for k, v in headers.items()) > 64 * 1024:
                raise ValueError
            if headers.get("authorization") or headers.get("proxy-authorization"):
                raise ValueError
            cookie = headers.get("cookie", "")
            if cookie and (parsed.hostname != "docs.qq.com"
                           or session.parse_cookie_string(cookie) != self._jar):
                raise ValueError
            self.check()
            # Chromium会在用户route之外自动跟随redirect；不把请求交回浏览器发送。
            self._transfer(route, request, parsed, method, headers)
            self.check()
            return
        except _BlockedRequest as exc:
            self._note('blocked-' + exc.reason)
            # Analytics, editing and other unapproved page traffic stay
            # blocked. Their mere presence does not invalidate this identity.
        except IdentityChanged:
            self._latch(IdentityChanged)
        except Exception:
            self._latch()
        try:
            route.abort("blockedbyclient")
        except Exception:
            self._latch()

    def _transfer(self, route, request, parsed, method, browser_headers):
        import httpx

        is_self = parsed.hostname == "docs.qq.com" and parsed.path == _SELF_PATH
        if is_self:
            _validate_self_target(parsed)
            if method != "GET":
                self.scope.stop()
        elif parsed.hostname == "docs.qq.com" and self._jar and not self._preflight_done:
            self._failure_stage = 'preflight'
            # 页面事件不能自行绕开认证预检；复验在真正发送文档请求之前。
            with job_identity_scope(self.scope):
                with _client() as client:
                    client.preflight({"url": "https://docs.qq.com/"})
            self._preflight_done = True
        self.check()
        # 不转发页面自带Cookie、签名头、条件缓存或Range；仅使用必要标准头。
        headers = {key: browser_headers[key] for key in (
            "accept", "accept-language", "user-agent", "content-type",
        ) if key in browser_headers}
        headers["accept-encoding"] = "identity"
        headers["referer"] = "https://docs.qq.com/"
        if parsed.hostname == "docs.qq.com":
            if self._jar:
                headers["cookie"] = "; ".join(f"{k}={v}" for k, v in self._jar.items())
            if "origin" in browser_headers:
                headers["origin"] = "https://docs.qq.com"
            if "x-xsrf-token" in browser_headers:
                headers["x-xsrf-token"] = self._jar.get("TOK", "")
        content = request.post_data_buffer if method == "POST" else None
        self.check()
        # 每请求独立内存jar；不接受环境代理、不读浏览器或磁盘快照。
        remaining = self.remaining()
        self._failure_stage = 'transport'
        with httpx.Client(trust_env=False, verify=True, follow_redirects=False,
                          timeout=httpx.Timeout(min(15.0, remaining),
                                                connect=min(10.0, remaining))) as client:
            self.check()
            with ExitStack() as response_scope:
                with self.scope.effect():
                    self.scope.reserve_request()
                    remaining = self.remaining()
                    response = response_scope.enter_context(client.stream(
                        method, request.url, headers=headers, content=content,
                        timeout=httpx.Timeout(min(15.0, remaining),
                                              connect=min(10.0, remaining))))
                self.check()
                self._failure_stage = 'response-status'
                status = response.status_code
                if parsed.hostname == "docs.qq.com":
                    if status == 401:
                        self.scope.stop(IdentityChanged)
                    if status == 403:
                        self.scope.stop()
                if not 200 <= status < 600 or 300 <= status < 400 or status in (206, 407):
                    self.scope.stop()
                if is_self and not 200 <= status < 300:
                    self.scope.stop()
                raw_headers = list(response.headers.multi_items())
                self._failure_stage = 'response-headers'
                if (len(raw_headers) > 256
                        or sum(len(k) + len(v) for k, v in raw_headers) > 64 * 1024):
                    self.scope.stop()
                # A normal document/CDN response may issue temporary tickets.
                # This per-request client is discarded; never fulfill these
                # headers into Chromium or replace the fixed outbound jar.
                if any(k.lower() == 'set-cookie' for k, v in raw_headers):
                    self._note('discarded-response-cookies')
                self._failure_stage = 'response-encoding'
                encoding = response.headers.get("content-encoding", "identity").strip().lower()
                if encoding not in ("", "identity"):
                    self.scope.stop()
                size = response.headers.get("content-length")
                self._failure_stage = 'response-size'
                if size is not None and (not size.isascii() or not size.isdecimal()
                        or len(size) > 12 or int(size) > MAX_BROWSER_RESPONSE):
                    self.scope.stop()
                data = bytearray()
                self._failure_stage = 'response-body'
                for chunk in response.iter_raw(64 * 1024):
                    self.check()
                    if type(chunk) is not bytes:
                        self.scope.stop()
                    self._received += len(chunk)
                    if len(data) + len(chunk) > MAX_BROWSER_RESPONSE or self._received > MAX_BROWSER_TOTAL:
                        self.scope.stop()
                    self.scope.consume_bytes(len(chunk))
                    data.extend(chunk)
                self.check()
                if method != "HEAD" and size is not None and len(data) != int(size):
                    self.scope.stop()
                is_api = (parsed.hostname == "docs.qq.com"
                          and (method, parsed.path) in _READ_ENDPOINTS)
                if is_api:
                    self._failure_stage = 'response-api'
                    mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    if mime not in _JSON_TYPES:
                        self.scope.stop()
                    try:
                        text = bytes(data).decode("utf-8-sig")
                        decoded = _load_json(strip_jsonp(text)
                            if method == "GET" and not is_self else text, check=self.check)
                    except (ValueError, RecursionError, UnicodeError):
                        self.scope.stop()
                    if is_self:
                        self.scope._accept_self_response(parsed, decoded)
                        self._preflight_done = True
                    else:
                        self.scope._accept_api_response(decoded)
                excluded = {"set-cookie", "content-length", "transfer-encoding", "connection",
                            "keep-alive", "te", "trailer", "upgrade", "proxy-authenticate",
                            "proxy-authorization", "content-encoding"}
                excluded.update(part.strip().lower() for part in response.headers.get("connection", "").split(","))
                safe_headers = {k.lower(): v for k, v in raw_headers if k.lower() not in excluded}
                self._failure_stage = 'publish'
                with self.scope.effect():
                    self.check()
                    route.fulfill(status=status, headers=safe_headers, body=bytes(data))
                    self.check()
        self.check()

    def _websocket(self, route):
        # 不连接远端：长连接的后续消息无法由HTTP逐请求检查覆盖。
        try:
            self._event()
            route.close(code=1008, reason="文档采集安全限制")
            self.check()
            self._note('blocked-websocket')
        except Exception:
            self._latch(stage='websocket')

    def _response(self, response):
        try:
            self.check()
            if browser_url(response.url).hostname == "docs.qq.com":
                if response.status == 401:
                    self.scope.stop(IdentityChanged)
                if response.status == 403:
                    self.scope.stop()
            if 300 <= response.status < 400:
                self.scope.stop()
            # 不采纳新的浏览器身份；即使服务器回票也不能重新绑定当前任务。
            if any(key.lower() == "set-cookie" for key in response.all_headers()):
                self.scope.stop()
            self.check()
        except IdentityChanged:
            self._latch(IdentityChanged, stage='response')
        except Exception:
            self._latch(stage='response')


def require_browser_context(context):
    scope = current_scope()
    guard = _BOUND_CONTEXTS.get(context)
    if guard is None or guard.scope is not scope:
        scope.stop()
    guard.check()
    return guard
