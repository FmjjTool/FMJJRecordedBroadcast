"""Bounded read-only Bilibili comment collection transport.

Only fixed public metadata/comment routes and ephemeral WBI/device-ticket
bootstrap routes are reachable. No redirects or persistent response cookies.
"""
from __future__ import annotations

import time
from urllib.parse import urlsplit

import httpx

MAX_RESPONSE_BYTES = 2 * 1024**2
MAX_TOTAL_BYTES = 32 * 1024**2
MAX_REQUESTS = 200
MAX_SECONDS = 180

_ROUTES = {
    ('GET', 'api.bilibili.com', '/x/web-interface/view'),
    ('GET', 'api.bilibili.com', '/x/polymer/web-dynamic/v1/detail'),
    ('GET', 'api.bilibili.com', '/x/v2/reply'),
    ('GET', 'api.bilibili.com', '/x/v2/reply/reply'),
    ('GET', 'api.bilibili.com', '/x/web-interface/nav'),
    ('GET', 'api.bilibili.com', '/x/frontend/finger/spi'),
    ('POST', 'api.bilibili.com', '/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket'),
    ('GET', 'space.bilibili.com', '/1'),
}


class CommentFetchError(RuntimeError):
    def __init__(self, message, *, kind='NetworkError'):
        super().__init__(message)
        self.kind = kind


class CollectionStopped(CommentFetchError):
    def __init__(self):
        super().__init__('已停止抓取，保留已获取的评论', kind='Cancelled')


def validate_cookie(value):
    if (type(value) is not str or len(value) > 16384
            or any(ord(char) < 32 or ord(char) > 126 for char in value)):
        raise CommentFetchError('登录状态格式无效', kind='AuthRequired')
    return value


class CollectionClient:
    """httpx-compatible subset for the existing WBI helpers and this adapter."""
    def __init__(self, *, headers, should_stop=None, identity_check=None):
        self._headers = headers
        self._stop = should_stop
        self._identity = identity_check
        self.deadline = time.monotonic() + MAX_SECONDS
        self.requests = self.received = 0
        self._client = None

    def __enter__(self):
        self.check()
        self._client = httpx.Client(headers=self._headers, timeout=15,
                                    follow_redirects=False, verify=True, trust_env=False)
        return self

    def __exit__(self, *args):
        if self._client is not None:
            self._client.close()

    def check(self):
        if self._stop and self._stop():
            raise CollectionStopped()
        if time.monotonic() >= self.deadline:
            raise CommentFetchError('抓取达到时间上限，结果可能不完整', kind='Limit')
        if self._identity is not None and not self._identity():
            raise CommentFetchError('登录状态已变化，已停止本次抓取', kind='AuthRequired')

    def get(self, url, *, params=None, headers=None, **kwargs):
        return self._request('GET', url, params=params, headers=headers, **kwargs)

    def post(self, url, *, params=None, headers=None, cookies=None, **kwargs):
        return self._request('POST', url, params=params, headers=headers, cookies=cookies, **kwargs)

    def _request(self, method, url, *, params=None, headers=None, cookies=None, **kwargs):
        self.check()
        try:
            target = httpx.URL(url, params=params) if params is not None else httpx.URL(url)
            parsed = urlsplit(str(target))
            if (target.scheme != 'https' or target.port not in (None, 443)
                    or target.userinfo or target.fragment or len(str(target)) > 16384
                    or (method, target.host, parsed.path) not in _ROUTES
                    or kwargs):
                raise ValueError
            actual_headers = dict(headers or {})
            for key, value in actual_headers.items():
                if type(key) is not str or type(value) is not str:
                    raise ValueError
                if key.lower() in {'authorization', 'proxy-authorization'}:
                    raise ValueError
                if key.lower() == 'cookie':
                    validate_cookie(value)
                    if target.host != 'api.bilibili.com':
                        raise ValueError
            if cookies is not None:
                if (target.host != 'api.bilibili.com' or type(cookies) is not dict
                        or set(cookies) - {'buvid3', 'buvid4'}):
                    raise ValueError
                actual_headers['Cookie'] = validate_cookie('; '.join(
                    str(key) + '=' + str(value) for key, value in cookies.items()))
        except Exception:
            raise CommentFetchError('评论请求目标或参数无效', kind='Input') from None
        if self.requests >= MAX_REQUESTS:
            raise CommentFetchError('抓取达到请求上限，结果可能不完整', kind='Limit')
        self.requests += 1
        try:
            # A manually built Request does not merge the client's cookie jar.
            request = httpx.Request(method, target, headers={**self._headers, **actual_headers})
            remaining = max(0.1, min(15.0, self.deadline - time.monotonic()))
            request.extensions['timeout'] = dict.fromkeys(('connect', 'read', 'write', 'pool'), remaining)
            response = self._client.send(request, stream=True, follow_redirects=False)
            try:
                if response.status_code == 429:
                    raise CommentFetchError('请求过于频繁，请稍后再试', kind='RateLimited')
                if 300 <= response.status_code < 400:
                    raise CommentFetchError('平台重定向已拒绝，未转发登录状态', kind='Blocked')
                if response.status_code != 200:
                    raise CommentFetchError('评论请求未成功，请稍后再试')
                content_type = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
                is_html = target.host == 'space.bilibili.com'
                if content_type not in ({'text/html', 'application/xhtml+xml'} if is_html
                                       else {'application/json', 'text/json'}):
                    raise CommentFetchError('评论响应格式已变化', kind='ParseChanged')
                announced = response.headers.get('content-length')
                if announced is not None and (not announced.isdigit() or int(announced) > MAX_RESPONSE_BYTES):
                    raise CommentFetchError('评论响应超出大小上限', kind='Limit')
                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    self.check()
                    self.received += len(chunk)
                    if len(body) + len(chunk) > MAX_RESPONSE_BYTES or self.received > MAX_TOTAL_BYTES:
                        raise CommentFetchError('评论响应超出累计大小上限', kind='Limit')
                    body.extend(chunk)
                self.check()
                decoded_headers = {key: value for key, value in response.headers.items()
                                   if key.lower() not in {'content-encoding', 'content-length', 'transfer-encoding'}}
                result = httpx.Response(200, headers=decoded_headers, content=bytes(body), request=request)
                if not is_html:
                    try:
                        if type(result.json()) is not dict:
                            raise ValueError
                    except Exception:
                        raise CommentFetchError('评论响应结构已变化', kind='ParseChanged') from None
                self.check()
                return result
            finally:
                response.close()
                self._client.cookies.clear()
        except CommentFetchError:
            raise
        except Exception:
            raise CommentFetchError('评论网络请求失败，请稍后重试') from None
