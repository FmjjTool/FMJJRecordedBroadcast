"""Ticket-only bounded anonymous HTTPS, using the shared pinned-IP TLS owner.

There is no application authentication access, environment proxy, persistent
cookie jar, redirect or retry. Visitor tickets are short lived and host scoped.

Browser page documents, scripts and non-API resources are fulfilled through the
same transport. First-party xhr/fetch are handed back to the browser's native
network (2026-12-14, user-authorized): damai/showstart request signatures and
risk checks bind to the browser's own TLS/HTTP fingerprint, so a forwarded
request is rejected as «参数不全 / RGV587». Those requests stay anonymous (no
application credentials), first-party scoped and counted against the same
per-session request budget; nothing is continued outside the ticket domains.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from http.cookies import SimpleCookie
from functools import wraps
import json
import re
import ssl
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit, urlunsplit

from .quark import download_http as wire

MAX_RESPONSE = 16 * 1024**2
MAX_TOTAL = 256 * 1024**2
MAX_REQUESTS = 512
MAX_SECONDS = 600
_CURRENT = ContextVar('ticket_http_budget', default=None)
_FIRST_PARTY = ('damai.cn', 'showstart.com', 'bilibili.com')
_IMAGES = ('damai.cn', 'showstart.com', 'alicdn.com', 'hdslb.com')
_BROWSER = ('damai.cn', 'showstart.com', 'alicdn.com')
_VISITOR = frozenset({'_m_h5_tk', '_m_h5_tk_enc', 'buvid3', 'buvid4', 'b_nut'})
_HEADERS = frozenset({'user-agent', 'accept', 'accept-language', 'referer', 'origin',
                      'content-type', 'crpsign', 'cusid', 'cusat', 'crrtraceid'})
# 浏览器路由只转发决定页面逻辑与接口触发的资源，其它一律在本机拒绝：路由是
# 同步转发，请求越多驱动通信越容易积压，样式/字体/图片/埋点不值得占用预算。
_BROWSER_RESOURCES = frozenset({'document', 'script', 'xhr', 'fetch', 'other'})
# 第一方站点的接口请求交回浏览器原生网络：大麦/秀动的前端签名与风控校验
# 绑定浏览器自身的 TLS/HTTP 指纹，经受控转发会被判为「参数不全 / RGV587」。
# 页面文档与脚本仍经受控传输，保证实际执行的代码来自受控通道。
_DIRECT_TYPES = frozenset({'xhr', 'fetch'})
_ROUTE_SECONDS = 8
_ROUTE_REQUESTS = 240
_ROUTE_BODY = 5 * 1024**2
# 单个浏览器通道的硬上限：驱动卡住时必须在可感知时间内退出，不能拖住整次解析。
BROWSER_CHANNEL_SECONDS = 25


class TicketHTTPError(ValueError):
    def __init__(self, message='票务连接或响应未能安全完成', *, kind='NetworkError'):
        super().__init__(message)
        self.kind = kind


class TicketCancelled(RuntimeError):
    pass


class Budget:
    def __init__(self, cancelled=None):
        self.cancelled = cancelled
        self.deadline = time.monotonic() + MAX_SECONDS
        self.lock = threading.Lock()
        self.requests = self.received = self.sent = 0
        self.written = 0

    def check(self):
        try:
            cancelled = self.cancelled and self.cancelled()
        except Exception:
            cancelled = True
        if cancelled:
            raise TicketCancelled('票务任务已停止')
        if time.monotonic() >= self.deadline:
            raise TicketHTTPError('票务任务超过总时长预算', kind='Blocked')
        with self.lock:
            if self.requests > MAX_REQUESTS or self.received > MAX_TOTAL or self.sent > 4 * 1024**2:
                raise TicketHTTPError('票务请求超过总资源预算', kind='Blocked')
            if self.written > MAX_TOTAL:
                raise TicketHTTPError('票务输出超过总资源预算', kind='Blocked')

    def charge(self, *, sent=0, received=0, request=False):
        self.check()
        with self.lock:
            self.requests += int(request)
            self.received += received
            self.sent += sent
            if self.requests > MAX_REQUESTS or self.received > MAX_TOTAL or self.sent > 4 * 1024**2:
                raise TicketHTTPError('票务请求超过总资源预算', kind='Blocked')

    def reserve_output(self, size):
        self.check()
        with self.lock:
            self.written += size
            if self.written > MAX_TOTAL:
                raise TicketHTTPError('票务输出超过总资源预算', kind='Blocked')


@contextmanager
def scope(cancelled=None):
    current = _CURRENT.get()
    if current is not None:
        current.check()
        yield current
        return
    budget = Budget(cancelled)
    token = _CURRENT.set(budget)
    try:
        yield budget
        budget.check()
    finally:
        _CURRENT.reset(token)


def check():
    budget = _CURRENT.get()
    if budget is not None:
        budget.check()


def bounded(function):
    @wraps(function)
    def invoke(*args, **kwargs):
        with scope():
            return function(*args, **kwargs)
    return invoke


def reserve_output(size):
    if type(size) is not int or size < 0:
        raise TicketHTTPError('票务输出预算无效', kind='Blocked')
    budget = _CURRENT.get()
    if budget is not None:
        budget.reserve_output(size)


def pause(seconds):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        check()
        time.sleep(min(.1, max(0, until - time.monotonic())))


def target(url, *, image=False, browser=False):
    try:
        host = urlsplit(url).hostname or ''
        host, path = wire._target(url, wire._Policy(host, frozenset(), ''))
        suffixes = _IMAGES if image else _BROWSER if browser else _FIRST_PARTY
        if not any(host == suffix or host.endswith('.' + suffix) for suffix in suffixes):
            raise ValueError
        return host, path
    except Exception:
        raise TicketHTTPError('票务目标不在受控 HTTPS 域名范围', kind='Blocked') from None


def decode_json(data, *, max_bytes=4 * 1024**2):
    if type(max_bytes) is not int or not 0 < max_bytes <= MAX_RESPONSE:
        raise TicketHTTPError('票务 JSON 预算无效', kind='Blocked')
    if type(data) is not bytes or len(data) > max_bytes:
        raise TicketHTTPError('票务 JSON 超过大小预算', kind='ParseChanged')
    # Bound nesting and node allocation before json.loads.
    depth, string, escaped, separators = 0, False, False, 0
    for char in data:
        if string:
            if escaped: escaped = False
            elif char == 92: escaped = True
            elif char == 34: string = False
        elif char == 34: string = True
        elif char in (123, 91):
            depth += 1
            if depth > 32: raise TicketHTTPError('票务 JSON 嵌套过深', kind='ParseChanged')
        elif char in (125, 93): depth -= 1
        elif char in (44, 58):
            separators += 1
            if separators > 100000: raise TicketHTTPError('票务 JSON 节点过多', kind='ParseChanged')
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result: raise ValueError
            result[key] = value
        return result
    try:
        return json.loads(data.decode('utf-8-sig'), object_pairs_hook=pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except Exception:
        raise TicketHTTPError('票务 JSON 响应结构无效', kind='ParseChanged') from None


class Response:
    def __init__(self, status, headers, body, cookies=()):
        self.status_code, self.content = status, body
        self.headers = {key.lower(): value for key, value in headers.items()}
        self.cookies = tuple(cookies)

    @property
    def text(self):
        if len(self.content) > 8 * 1024**2:
            raise TicketHTTPError('票务页面超过大小预算', kind='ParseChanged')
        try:
            return self.content.decode('utf-8-sig')
        except UnicodeError:
            raise TicketHTTPError('票务页面编码无效', kind='ParseChanged') from None

    def json(self):
        kind = self.headers.get('content-type', '').partition(';')[0].strip().lower()
        if kind != 'application/json' and not (kind.startswith('application/') and kind.endswith('+json')):
            raise TicketHTTPError('票务响应不是 JSON', kind='ParseChanged')
        result = decode_json(self.content)
        if type(result) is not dict:
            raise TicketHTTPError('票务响应对象无效', kind='ParseChanged')
        return result

    def raise_for_status(self):
        if self.status_code != 200:
            raise TicketHTTPError('票务目标拒绝请求', kind='Blocked' if self.status_code in (401, 403, 429) else 'NetworkError')


class Client:
    def __init__(self, *, headers=None, timeout=25, follow_redirects=False, budget=None,
                 image=False, browser=False):
        self.headers = dict(headers or {})
        self.timeout = min(30, max(.01, float(timeout)))
        self.budget = budget or _CURRENT.get() or Budget()
        self.image, self.browser = image, browser
        self.cookies = SimpleNamespace(jar=[])
        self._jar = {}
        self.closed = False
        # Compatibility accepts the old option but never follows any redirect.
        if type(follow_redirects) is not bool:
            raise TicketHTTPError('票务连接选项无效', kind='Blocked')

    def close(self):
        self._jar.clear()
        self.cookies.jar.clear()
        self.headers.clear()
        self.closed = True

    def __enter__(self): return self
    def __exit__(self, *_): self.close()
    def get(self, url, **kwargs): return self.request('GET', url, **kwargs)

    def request(self, method, url, *, params=None, headers=None, body=b''):
        self.budget.check()
        try:
            if self.closed or method not in {'GET', 'POST'} or self.image and method != 'GET': raise ValueError
            if params is not None:
                if type(params) is not dict or len(params) > 64: raise ValueError
                values = []
                for key, value in params.items():
                    if type(key) is not str or type(value) not in (str, int, bool): raise ValueError
                    values.append((key, str(value)))
                parts = urlsplit(url)
                query = '&'.join(filter(None, (parts.query, urlencode(values))))
                url = urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
            host, path = target(url, image=self.image, browser=self.browser)
            if type(body) is not bytes or len(body) > 1024**2: raise ValueError
            supplied = {**self.headers, **(headers or {})}
            safe = {}
            for key, value in supplied.items():
                if (type(key) is not str or type(value) is not str or key.lower() not in _HEADERS
                        or len(value) > 8192 or any(ord(char) < 32 or ord(char) == 127 for char in key + value)):
                    raise ValueError
                if self.image and key.lower() in {'origin', 'crpsign', 'cusid', 'cusat', 'crrtraceid'}: raise ValueError
                safe[key.lower()] = value
            cookie_group = 'damai' if host == 'mtop.damai.cn' else 'bili' if host in {'www.bilibili.com', 'show.bilibili.com'} else host
            visitor = self._jar.get(cookie_group, {}) if not self.image else {}
            if visitor:
                safe['cookie'] = '; '.join(key + '=' + value for key, value in visitor.items())
            safe.update({'accept-encoding': 'identity', 'connection': 'close'})
            if method == 'POST': safe['content-length'] = str(len(body))
            self.budget.charge(sent=len(body), request=True)
        except (TicketHTTPError, TicketCancelled): raise
        except Exception:
            raise TicketHTTPError('票务请求参数或请求头无效', kind='Blocked') from None
        result = self._exchange(method, host, path, safe, body, self.timeout)
        if not isinstance(result, Response) or len(result.content) > MAX_RESPONSE:
            raise TicketHTTPError('票务响应超过大小预算', kind='ParseChanged')
        if not self.image:
            for key, value in result.cookies:
                self._jar.setdefault(cookie_group, {})[key] = value
            self.cookies.jar = [SimpleNamespace(name=key, value=value) for key, value in self._jar.get(cookie_group, {}).items()]
        result.raise_for_status()
        return result

    def _exchange(self, method, host, path, headers, body, seconds):
        connection = raw = None
        deadline = min(self.budget.deadline, time.monotonic() + seconds)
        def stopped():
            try:
                self.budget.check()
                return time.monotonic() >= deadline
            except Exception: return True
        try:
            addresses = wire._addresses(host, stopped, deadline)
            context = ssl.create_default_context()
            context.keylog_filename = None
            connection = wire._PinnedHTTPSConnection(host, addresses,
                min(10, max(.01, deadline - time.monotonic())), context, stopped, deadline)
            connection.connect()
            connection._download_socket = connection.sock
            wire._watch_transfer(connection, stopped, deadline)
            connection.putrequest(method, path, skip_accept_encoding=True)
            for key, value in headers.items(): connection.putheader(key, value)
            connection.endheaders(body)
            raw = connection.getresponse()
            pairs = raw.getheaders()
            for name in ('content-type', 'content-length', 'content-encoding'):
                if sum(key.lower() == name for key, _ in pairs) > 1:
                    raise TicketHTTPError('票务响应头重复', kind='ParseChanged')
            response = wire.DownloadResponse(connection, raw, stopped, deadline)
            if response.status_code != 200:
                raise TicketHTTPError('票务目标拒绝请求或返回跳转', kind='Blocked')
            if response.content_length is not None and response.content_length > MAX_RESPONSE:
                raise TicketHTTPError('票务响应超过大小预算', kind='ParseChanged')
            content = bytearray()
            for chunk in response.iter_content(65536):
                self.budget.charge(received=len(chunk))
                content.extend(chunk)
                if len(content) > MAX_RESPONSE:
                    raise TicketHTTPError('票务响应超过大小预算', kind='ParseChanged')
            self.budget.check()
            visitors = {}
            if not self.image and host in {'mtop.damai.cn', 'www.bilibili.com', 'show.bilibili.com'}:
                for key, value in pairs:
                    if key.lower() != 'set-cookie' or len(value) > 8192: continue
                    jar = SimpleCookie()
                    try: jar.load(value)
                    except Exception: continue
                    for name, morsel in jar.items():
                        if name in _VISITOR and re.fullmatch(r'[A-Za-z0-9._~%-]{1,2048}', morsel.value):
                            visitors[name] = morsel.value
            return Response(response.status_code, {key: value for key, value in response.headers.items()
                            if key in {'content-type', 'cache-control'}}, bytes(content), visitors.items())
        except (TicketHTTPError, TicketCancelled): raise
        except Exception:
            self.budget.check()
            raise TicketHTTPError() from None
        finally:
            wire._close_transport(connection, raw)


def get(url, *, params=None, headers=None, timeout=25, follow_redirects=False, image=False):
    with Client(headers=headers, timeout=timeout, follow_redirects=follow_redirects, image=image) as client:
        return client.get(url, params=params)


def browser_timeout(cap=None):
    """Bound the existing driver owner by the current ticket operation budget.

    cap: 单个浏览器通道的额外上限（秒）；驱动卡死时靠它把整次操作拉回。
    """
    budget = _CURRENT.get()
    limit = (float(MAX_SECONDS) if budget is None
             else max(.001, budget.deadline - time.monotonic()))
    if cap is not None:
        limit = min(limit, max(.001, float(cap)))
    return limit


def browser_launch(playwright, **kwargs):
    """Wrap the existing browser owner; all page traffic uses our HTTP owner."""
    from .browser import launch
    budget = _CURRENT.get() or Budget()
    budget.check()
    kwargs['timeout'] = min(30000, max(1, int((budget.deadline - time.monotonic()) * 1000)))
    browser = launch(playwright, **kwargs)
    clients = []

    class Browser:
        def new_context(self, **options):
            if set(options) - {'user_agent', 'viewport', 'locale', 'timezone_id', 'is_mobile', 'has_touch'}:
                raise TicketHTTPError('票务浏览器上下文参数无效', kind='Blocked')
            context = browser.new_context(**options, ignore_https_errors=False,
                                          service_workers='block', accept_downloads=False)
            client = Client(budget=budget, browser=True, timeout=_ROUTE_SECONDS)
            clients.append(client)
            if not hasattr(context, 'route_web_socket'):
                client.close()
                context.close()
                raise TicketHTTPError('票务浏览器缺少受控网络能力', kind='Unsupported')
            context.route_web_socket('**/*', lambda route: route.close())
            route_state = [0]

            def route_request(route):
                def abort():
                    # 路由或驱动本身异常时不能再抛回事件循环：未解决的路由会让
                    # 页面永久等待，整次解析就卡在这里。
                    try:
                        route.abort()
                    except Exception:
                        pass
                try:
                    budget.check()
                    request = route.request
                    host = urlsplit(request.url).hostname or ''
                    if (request.resource_type in _DIRECT_TYPES
                            and any(host == suffix or host.endswith('.' + suffix)
                                    for suffix in _FIRST_PARTY)):
                        if route_state[0] >= _ROUTE_REQUESTS:
                            abort()
                            return
                        route_state[0] += 1
                        try:
                            route.continue_()
                        except Exception:
                            abort()
                        return
                    if request.resource_type not in _BROWSER_RESOURCES:
                        abort()
                        return
                    if route_state[0] >= _ROUTE_REQUESTS:
                        abort()
                        return
                    route_state[0] += 1
                    headers = {key: value for key, value in request.all_headers().items() if key.lower() in _HEADERS}
                    response = client.request(request.method, request.url, headers=headers,
                                              body=request.post_data_buffer or b'')
                    if len(response.content) > _ROUTE_BODY:
                        abort()
                        return
                    route.fulfill(status=200, headers=response.headers, body=response.content)
                except Exception:
                    # The consumer must confirm its document/API response.
                    # A blocked optional request is not evidence about that data.
                    abort()
            context.route('**/*', route_request)
            context.set_default_timeout(min(30000, max(1, int((budget.deadline - time.monotonic()) * 1000))))
            return context

        def close(self):
            try:
                browser.close()
            finally:
                for client in clients:
                    client.close()
            budget.check()

    return Browser()
