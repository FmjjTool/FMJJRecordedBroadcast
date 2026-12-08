"""Credential-bound upload HTTP using the existing pinned TLS transport.

No environment proxy, cookie jar, redirect, implicit retry or response-cookie
persistence is used. Uncertain writes are explicitly distinguished from reads.
"""
import ssl
import threading
import time
from urllib.parse import urlsplit

import requests

from .quark import download_http as wire
from .sidecar_merge import _decode_bounded

MAX_RESPONSE = 4 * 1024**2
MAX_CHUNK_RESPONSE = 65536
MAX_PROBE_RESPONSE = 16384
MAX_REQUESTS = 100000
MAX_RESPONSE_TOTAL = 128 * 1024**2
MAX_SENT = 2 * 1024**4
MAX_SECONDS = 86400
_MEMBER_ROUTES = {
    ('GET', 'api.bilibili.com', '/x/web-interface/nav'),
    ('GET', 'member.bilibili.com', '/x/vupre/web/archive/pre'),
    ('GET', 'member.bilibili.com', '/x2/creative/web/seasons'),
    ('GET', 'member.bilibili.com', '/x2/creative/web/season/aid'),
    ('GET', 'member.bilibili.com', '/preupload'),
    ('POST', 'member.bilibili.com', '/x2/creative/web/season/switch'),
    ('POST', 'member.bilibili.com', '/x/vu/web/cover/up'),
    ('POST', 'member.bilibili.com', '/x/vu/web/add/v3'),
}
# 稿件封面由 B站图片 CDN 承载：老域 hdslb.com、新域 biliimg.com。
_COVER_HOSTS = ('hdslb.com', 'biliimg.com')
_HEADERS = {'cookie', 'user-agent', 'referer', 'origin', 'content-type', 'x-upos-auth', 'connection'}


class UploadHTTPError(ValueError):
    def __init__(self, message='投稿连接或响应未完整完成', *, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


def target(url, kind, method):
    def covered(host, suffixes):
        return any(host == suffix or host.endswith('.' + suffix) for suffix in suffixes)
    try:
        host = urlsplit(url).hostname or ''
        host, path = wire._target(url, wire._Policy(host, frozenset(), ''))
        route = urlsplit(url).path or '/'
        valid = ((method, host, route) in _MEMBER_ROUTES if kind == 'member' else
                 host.endswith('.bilivideo.com') if kind == 'upos' else
                 covered(host, _COVER_HOSTS) if kind == 'cover' else
                 covered(host, ('bilibili.com', 'bilivideo.com')))
        if kind not in {'member', 'upos', 'probe', 'cover'} or not valid or method not in {'GET', 'POST', 'PUT'} or kind in {'probe', 'cover'} and method != 'GET':
            raise ValueError
        return host, path
    except Exception:
        raise UploadHTTPError('投稿目标不在受控 HTTPS 范围') from None


class Budget:
    def __init__(self, check):
        self.check_callback = check
        self.deadline = time.monotonic() + MAX_SECONDS
        self.lock = threading.Lock()
        self.requests = self.sent = self.received = 0

    def check(self):
        self.check_callback()
        if time.monotonic() >= self.deadline:
            raise UploadHTTPError('投稿超过总时间预算')

    def charge(self, *, sent=0, received=0, request=False):
        self.check()
        with self.lock:
            self.requests += int(request);self.sent += sent;self.received += received
            if self.requests > MAX_REQUESTS or self.sent > MAX_SENT or self.received > MAX_RESPONSE_TOTAL:
                raise UploadHTTPError('投稿网络请求超过总预算')


class Response:
    def __init__(self, status, headers, body):
        self.status_code = status
        self.headers = requests.structures.CaseInsensitiveDict(headers)
        self.content = body

    @property
    def text(self):
        try:
            return self.content.decode('utf-8-sig')
        except UnicodeError:
            raise UploadHTTPError('投稿响应编码无效') from None

    def json(self):
        kind = self.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        if kind != 'application/json' and not (kind.startswith('application/') and kind.endswith('+json')):
            raise UploadHTTPError('投稿响应类型无效')
        try:
            result = _decode_bounded(self.content)
            if type(result) is not dict:
                raise ValueError
            return result
        except Exception:
            raise UploadHTTPError('投稿响应结构无效') from None

    def close(self):
        pass


def response_headers(pairs):
    """只保留需要的响应头。HTTP 头大小写不统一，必须按小写比较，
    否则 B站返回的 `ETag` 会被当成无关头丢掉，分片校验随之失败。"""
    return {key: value for key, value in pairs if key.lower() in {'content-type', 'etag'}}


class Session:
    def __init__(self, kind, budget, headers=None):
        self.kind, self.budget = kind, budget
        self.headers = dict(headers or {})
        self.trust_env = False
        self.closed = False

    def close(self):
        self.headers.clear()
        self.closed = True

    def get(self, url, **kwargs):return self.request('GET', url, **kwargs)
    def put(self, url, **kwargs):return self.request('PUT', url, **kwargs)
    def post(self, url, **kwargs):return self.request('POST', url, **kwargs)

    def request(self, method, url, **kwargs):
        self.budget.check()
        if self.closed:
            raise UploadHTTPError('投稿连接已结束')
        try:
            if set(kwargs) - {'headers', 'timeout', 'allow_redirects', 'data', 'json', 'params'}:
                raise ValueError
            if kwargs.pop('allow_redirects', False) is not False:
                raise ValueError
            timeout = kwargs.pop('timeout', (15, 120))
            seconds = 6 if self.kind == 'probe' else 180
            supplied = kwargs.pop('headers', {})
            if type(supplied) is not dict:
                raise ValueError
            headers, total = {}, 0
            for key, value in {**self.headers, **supplied}.items():
                if (type(key) is not str or type(value) is not str or key.lower() not in _HEADERS
                        or key.lower() in headers or any(ord(c) < 32 or ord(c) == 127 for c in key + value)):
                    raise ValueError
                total += len(key) + len(value)
                if total > 32768:
                    raise ValueError
                headers[key.lower()] = value
            if self.kind != 'member' and any(key in headers for key in ('cookie', 'origin', 'referer')):
                raise ValueError
            if self.kind != 'upos' and 'x-upos-auth' in headers:
                raise ValueError
            prepared = requests.Request(method, url, headers=headers, **kwargs).prepare()
            host, path = target(prepared.url, self.kind, method)
            body = prepared.body or b''
            body = body.encode('utf-8') if type(body) is str else body
            maximum = 64 * 1024**2 if self.kind == 'upos' and method == 'PUT' else 16 * 1024**2
            if type(body) is not bytes or len(body) > maximum:
                raise ValueError
            self.budget.charge(sent=len(body), request=True)
        except UploadHTTPError:
            raise
        except Exception:
            raise UploadHTTPError('投稿请求参数、目标或凭据范围无效') from None
        return self._exchange(method, host, path, dict(prepared.headers), body, seconds)

    def _exchange(self, method, host, path, headers, body, seconds):
        connection = raw = None
        started = False
        deadline = min(self.budget.deadline, time.monotonic() + seconds)
        def stopped():
            try:self.budget.check();return time.monotonic() >= deadline
            except Exception:return True
        try:
            self.budget.check()
            addresses = wire._addresses(host, stopped, deadline)
            context = ssl.create_default_context();context.keylog_filename = None
            connection = wire._PinnedHTTPSConnection(host, addresses,
                min(15, max(.01, deadline-time.monotonic())), context, stopped, deadline)
            connection.connect();connection._download_socket = connection.sock
            wire._watch_transfer(connection, stopped, deadline)
            connection.putrequest(method, path, skip_accept_encoding=True)
            for key, value in {**headers, 'Accept-Encoding':'identity', 'Connection':'close'}.items():
                connection.putheader(key, value)
            started = True
            connection.endheaders()
            for offset in range(0, len(body), 65536):
                self.budget.check();connection.send(body[offset:offset+65536])
            raw = connection.getresponse()
            pairs = raw.getheaders()
            if len([key for key, _ in pairs if key.lower() == 'content-type']) > 1:
                raise UploadHTTPError('投稿响应头重复')
            response = wire.DownloadResponse(connection, raw, stopped, deadline)
            if 300 <= response.status_code < 400:
                raise UploadHTTPError('投稿目标返回跳转，已拒绝跟随')
            maximum = MAX_PROBE_RESPONSE if self.kind == 'probe' else MAX_CHUNK_RESPONSE if method == 'PUT' else MAX_RESPONSE
            if response.content_length is not None and response.content_length > maximum:
                raise UploadHTTPError('投稿响应超过大小预算')
            data = bytearray()
            for chunk in response.iter_content(65536):
                self.budget.charge(received=len(chunk));data.extend(chunk)
                if len(data) > maximum:
                    raise UploadHTTPError('投稿响应超过大小预算')
            self.budget.check()
            return Response(response.status_code, response_headers(response.headers.items()), bytes(data))
        except Exception:
            # Cancellation/account changes still win, but writes retain their
            # uncertain marker once any request bytes may have been sent.
            if not started or method == 'GET':
                self.budget.check()
            raise UploadHTTPError('投稿连接或响应未完整完成；未自动重发',
                                  uncertain=started and method != 'GET') from None
        finally:
            wire._close_transport(connection, raw)
