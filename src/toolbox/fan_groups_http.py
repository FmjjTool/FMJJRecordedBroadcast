"""Fan-group read transport; exact API routes, pinned public TLS and no cookies jar.

Only the authentication manager supplies credentials. A scope fixes credentials
for its lifetime and checks them again before network I/O. No redirect, retry,
environment proxy, response-cookie persistence or arbitrary API host is allowed.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import math
import ssl
import threading
import time
from urllib.parse import urlsplit

import requests

from .quark import download_http as wire
from .sidecar_merge import _decode_bounded

MAX_BODY = 2 * 1024**2
MAX_TOTAL = 32 * 1024**2
MAX_REQUESTS = 256
MAX_SECONDS = 180
MAX_OUTPUT = 64 * 1024**2
_CURRENT = ContextVar('fan_groups_http_scope', default=None)
_ROUTES = {
    ('GET', 'qun.qq.com', '/universal-share/share'): None,
    ('GET', 'www.qun.qq.com', '/universal-share/share'): None,
    ('POST', 'qun.qq.com', '/cgi-bin/group_search/pc_group_search'): 'qqgroup',
    ('POST', 'qun.qq.com', '/cgi-bin/qun_mgr/get_group_list'): 'qqgroup',
    ('GET', 'qinfo.clt.qq.com', '/cgi-bin/qun_info/get_group_info_all'): 'qqgroup',
    ('GET', 'www.douyin.com', '/aweme/v1/web/im_group_api/list/other/'): 'douyin',
    ('GET', 'weibo.com', '/ajax/profile/sidedetail'): 'weibo',
    ('GET', 'api.vc.bilibili.com', '/link_group/v1/member/my_groups'): 'bilibili',
    ('GET', 'api.vc.bilibili.com', '/link_group/v1/group/member_list'): 'bilibili',
}
_IMAGES = {
    'qqgroup': ('qlogo.cn', 'gtimg.cn'),
    'douyin': ('douyinpic.com', 'byteimg.com', 'douyinstatic.com'),
    'weibo': ('sinaimg.cn', 'sinaimg.com'),
    'bilibili': ('hdslb.com',),
}


class FanGroupHTTPError(ValueError):
    pass


class FanGroupCancelled(FanGroupHTTPError):
    pass


def _cookie(platform):
    from auth import get_cookie
    value = get_cookie(platform)
    return value if type(value) is str else ''


class Budget:
    def __init__(self, cancelled=None):
        self.cancelled = cancelled
        self.deadline = time.monotonic() + MAX_SECONDS
        self.requests = self.received = 0
        self.output = 0
        self.exhausted = ''
        self.credentials = {}
        self.lock = threading.Lock()

    def check(self):
        if self.cancelled and self.cancelled():
            raise FanGroupCancelled('任务已取消，已完成记录保留')
        if self.exhausted:
            raise FanGroupHTTPError(self.exhausted)
        if time.monotonic() >= self.deadline:
            raise FanGroupHTTPError('粉丝群请求超过总时间预算')
        for platform, digest in self.credentials.items():
            if hashlib.sha256(_cookie(platform).encode()).hexdigest() != digest:
                raise FanGroupHTTPError('账号状态已变化，请重新查询')

    def bind(self, platform, cookie):
        self.check()
        digest = hashlib.sha256(cookie.encode()).hexdigest()
        if not cookie or cookie != _cookie(platform):
            raise FanGroupHTTPError('需要登录或账号状态已变化')
        if platform in self.credentials and self.credentials[platform] != digest:
            raise FanGroupHTTPError('账号状态已变化，请重新查询')
        self.credentials[platform] = digest

    def charge(self, *, received=0, request=False):
        self.check()
        with self.lock:
            self.requests += int(request)
            self.received += received
            if self.requests > MAX_REQUESTS or self.received > MAX_TOTAL:
                self.exhausted = '粉丝群网络请求超过累计预算'
                raise FanGroupHTTPError(self.exhausted)

    def reserve_output(self,size):
        self.check()
        with self.lock:
            if type(size) is not int or size<0 or self.output+size>MAX_OUTPUT:
                self.exhausted = '粉丝群输出超过累计大小预算'
                raise FanGroupHTTPError(self.exhausted)
            self.output+=size


@contextmanager
def scope(cancelled=None):
    previous = _CURRENT.get()
    if previous is not None:
        previous.check()
        yield previous
        return
    value = Budget(cancelled)
    token = _CURRENT.set(value)
    try:
        yield value
    finally:
        value.credentials.clear()
        _CURRENT.reset(token)


def check():
    current = _CURRENT.get()
    if current is not None:
        current.check()


def reserve_output(size):
    current=_CURRENT.get()
    if current is not None:current.reserve_output(size)


def bounded(function):
    from functools import wraps
    @wraps(function)
    def wrapped(*args,**kwargs):
        with scope():return function(*args,**kwargs)
    return wrapped


def target(url, method, image_platform=None):
    try:
        host = urlsplit(url).hostname or ''
        host, path = wire._target(url, wire._Policy(host, frozenset(), ''))
        if image_platform is None:
            route = (method, host, urlsplit(url).path or '/')
            if route not in _ROUTES:
                raise ValueError
            return host, path, _ROUTES[route]
        if (method != 'GET' or image_platform not in _IMAGES or
                not any(host == suffix or host.endswith('.' + suffix)
                        for suffix in _IMAGES[image_platform])):
            raise ValueError
        return host, path, None
    except Exception:
        raise FanGroupHTTPError('粉丝群目标不在受控 HTTPS 范围') from None


class Response:
    def __init__(self, status, headers, body, url):
        self.status_code, self.headers, self.content, self.url = status, headers, body, url

    @property
    def text(self):
        try:
            return self.content.decode('utf-8-sig')
        except UnicodeError:
            raise FanGroupHTTPError('粉丝群响应编码无效') from None

    def json(self):
        if self.headers.get('content-type', '').split(';', 1)[0].strip().lower() not in {
                'application/json', 'text/json', 'text/javascript'}:
            raise FanGroupHTTPError('粉丝群接口响应类型无效')
        try:
            result = _decode_bounded(self.content, check)
            if type(result) is not dict:
                raise ValueError
            return result
        except FanGroupHTTPError:
            raise
        except Exception:
            raise FanGroupHTTPError('粉丝群接口响应结构无效') from None


class Client:
    def __init__(self, budget, image_platform=None):
        self.budget, self.image_platform = budget, image_platform

    def request(self, method, url, *, headers=None, timeout=20, params=None, data=None,
                allow_redirects=False):
        self.budget.check()
        try:
            if (allow_redirects is not False or type(timeout) not in (float, int)
                    or not math.isfinite(timeout) or not 0 < timeout <= 30
                    or type(headers or {}) is not dict):
                raise ValueError
            clean, size = {}, 0
            for key, value in (headers or {}).items():
                if (type(key) is not str or type(value) is not str
                        or key.lower() not in {'user-agent','cookie','referer','origin','content-type'}
                        or key.lower() in clean
                        or any(ord(ch) < 32 or ord(ch) == 127 for ch in key + value)):
                    raise ValueError
                size += len(key) + len(value)
                if size > 32768:
                    raise ValueError
                clean[key.lower()] = value
            prepared = requests.Request(method, url, params=params, data=data, headers=clean).prepare()
            host, path, platform = target(prepared.url, method, self.image_platform)
            if platform is not None:
                self.budget.bind(platform, clean.get('cookie', ''))
            elif 'cookie' in clean:
                raise ValueError
            body = prepared.body or b''
            body = body.encode('utf-8') if type(body) is str else body
            if type(body) is not bytes or len(body) > 65536:
                raise ValueError
        except FanGroupHTTPError:
            raise
        except Exception:
            raise FanGroupHTTPError('粉丝群请求参数或凭据范围无效') from None
        self.budget.charge(request=True)
        return self._exchange(method, host, path, dict(prepared.headers), body,
                              min(float(timeout), self.budget.deadline - time.monotonic()), prepared.url)

    def _exchange(self, method, host, path, headers, body, seconds, url):
        connection = raw = None
        deadline = min(self.budget.deadline, time.monotonic() + seconds)
        def stopped():
            try:
                self.budget.check()
                return time.monotonic() >= deadline
            except Exception:
                return True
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
            for key, value in {**headers,'Accept-Encoding':'identity','Connection':'close'}.items():
                connection.putheader(key, value)
            connection.endheaders(body)
            raw = connection.getresponse()
            pairs = raw.getheaders()
            if (len(pairs) > 100 or sum(len(k)+len(v) for k,v in pairs) > 32768
                    or len([k for k,_ in pairs if k.lower() == 'content-type']) != 1):
                raise FanGroupHTTPError('粉丝群响应头无效')
            response = wire.DownloadResponse(connection, raw, stopped, deadline)
            if response.status_code != 200:
                raise FanGroupHTTPError('平台暂时拒绝访问' if response.status_code in (401,403,429)
                                        else '粉丝群响应状态无效')
            if response.content_length is not None and response.content_length > MAX_BODY:
                raise FanGroupHTTPError('粉丝群响应超过大小预算')
            data = bytearray()
            for chunk in response.iter_content(65536):
                self.budget.charge(received=len(chunk))
                data.extend(chunk)
                if len(data) > MAX_BODY:
                    raise FanGroupHTTPError('粉丝群响应超过大小预算')
            self.budget.check()
            return Response(response.status_code, {'content-type':response.headers.get('content-type','')}, bytes(data), url)
        except FanGroupHTTPError:
            raise
        except Exception:
            self.budget.check()
            raise FanGroupHTTPError('粉丝群连接或响应未能安全完成') from None
        finally:
            wire._close_transport(connection, raw)


def get(url, **kwargs):
    with scope() as budget:
        return Client(budget).request('GET', url, **kwargs)


def post(url, **kwargs):
    with scope() as budget:
        return Client(budget).request('POST', url, **kwargs)


def image(url, platform, **kwargs):
    with scope() as budget:
        result = Client(budget, image_platform=platform).request('GET', url, **kwargs)
        if not result.headers.get('content-type', '').split(';',1)[0].lower().startswith('image/'):
            raise FanGroupHTTPError('头像响应类型无效')
        return result
