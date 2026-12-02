"""L5 controlled collected-media GETs: pinned public TLS and shared budgets.

No account session, cookie jar, environment proxy, response ticket persistence or
arbitrary target is used. API routes and anonymous CDN contracts are separate.
The native transport is shared with the existing controlled netdisk downloader.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import math
import ssl
import threading
import time
from urllib.parse import urljoin, urlsplit

from .quark import download_http as wire

MAX_FILE_BYTES = 2 * 1024**3
MAX_TOTAL_BYTES = 8 * 1024**3
MAX_SECONDS = 1800
MAX_REQUESTS = 4096
MAX_FILES = 2000
MAX_JSON_BYTES = 2 * 1024**2
MAX_REDIRECTS = 3
_TRANSFERS = threading.BoundedSemaphore(64)
_DNS = threading.BoundedSemaphore(4)
_REDIRECTS = {301, 302, 303, 307, 308}
_CDNS = {
    'bilibili': ('hdslb.com', 'bilivideo.com', 'bilivideo.cn'),
    'douyin': ('douyinpic.com', 'byteimg.com', 'douyincdn.com', 'douyinvod.com',
               'bytefcdn.com', 'bytecdn.cn', 'amemv.com'),
    'weibo': ('sinaimg.cn', 'sinaimg.com', 'weibocdn.com'),
    'xiaohongshu': ('xhscdn.com', 'xhscdn.net'),
    'kuaishou': ('kwaicdn.com', 'yximgs.com', 'gifshow.com', 'ksyuncdn.com'),
}
_REFERERS = {
    'bilibili': 'https://www.bilibili.com/', 'douyin': 'https://www.douyin.com/',
    'weibo': 'https://weibo.com/', 'xiaohongshu': 'https://www.xiaohongshu.com/',
    'kuaishou': 'https://www.kuaishou.com/',
}
_ROUTES = {
    ('bilibili', 'api.bilibili.com', '/x/web-interface/view'),
    ('bilibili', 'api.bilibili.com', '/x/player/playurl'),
    ('weibo', 'm.weibo.cn', '/api/statuses/show'),
}


class MediaDownloadError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


class Budget:
    """One call owns cumulative traffic, request/file quotas and cancellation."""
    def __init__(self, *, cancelled=None, checkpoint=None, seconds=MAX_SECONDS,
                 max_bytes=MAX_TOTAL_BYTES, max_requests=MAX_REQUESTS,
                 max_files=MAX_FILES):
        if (type(seconds) not in (int, float) or not math.isfinite(seconds)
                or not 0 < seconds <= MAX_SECONDS
                or type(max_bytes) is not int or not 0 < max_bytes <= MAX_TOTAL_BYTES
                or type(max_requests) is not int or not 0 < max_requests <= MAX_REQUESTS
                or type(max_files) is not int or not 0 < max_files <= MAX_FILES
                or cancelled is not None and not callable(cancelled)
                or checkpoint is not None and not callable(checkpoint)):
            raise MediaDownloadError('input', '下载资源预算无效')
        self.deadline = time.monotonic() + seconds
        self.cancelled, self.checkpoint = cancelled, checkpoint
        self.max_bytes, self.max_requests, self.max_files = max_bytes, max_requests, max_files
        self.received = self.requests = self.files = 0
        self.reason = None
        self.lock = threading.RLock()

    def stop(self, code, message):
        with self.lock:
            if self.reason is None:
                self.reason = (code, message)
            reason = self.reason
        raise MediaDownloadError(*reason)

    def stopped(self):
        if self.reason is not None or time.monotonic() >= self.deadline:
            return True
        try:
            return bool(self.cancelled and self.cancelled())
        except Exception:
            return True

    def check(self, *, effect=False):
        with self.lock:
            reason = self.reason
        if reason is not None:
            raise MediaDownloadError(*reason)
        try:
            cancelled = bool(self.cancelled and self.cancelled())
        except Exception:
            self.stop('checkpoint', '下载状态校验失败，已停止')
        if cancelled:
            self.stop('cancelled', '下载已取消，已完成文件保留')
        if time.monotonic() >= self.deadline:
            self.stop('timeout', '下载达到总时长上限，未完成文件已停止')
        if effect and self.checkpoint is not None:
            try:
                self.checkpoint()
            except Exception:
                if self.cancelled and self.cancelled():
                    self.stop('cancelled', '下载已取消，已完成文件保留')
                self.stop('checkpoint', '下载资源检查失败，已停止')
        if time.monotonic() >= self.deadline:
            self.stop('timeout', '下载达到总时长上限，未完成文件已停止')

    def consume(self, size=0, *, request=False, files=0):
        self.check()
        with self.lock:
            if type(size) is not int or size < 0 or type(files) is not int or files < 0:
                self.stop('budget', '下载资源计数无效')
            # Include the chunk already received even when it crosses the
            # quota; concurrent in-flight chunks are never hidden in receipts.
            self.received += size
            if (self.received > self.max_bytes
                    or self.requests + int(request) > self.max_requests
                    or self.files + files > self.max_files):
                self.stop('budget', '下载达到累计流量、请求或文件数量上限')
            self.requests += int(request)
            self.files += files


@contextmanager
def _slot(semaphore, budget):
    while not semaphore.acquire(timeout=.05):
        budget.check()
    try:
        budget.check()
        yield
    finally:
        semaphore.release()


def target(url, platform, *, api=False):
    try:
        if type(url) is not str or platform not in _CDNS:
            raise ValueError
        host = urlsplit(url).hostname or ''
        host, path = wire._target(url, wire._Policy(host, frozenset(), ''))
        if api:
            allowed = (platform, host, urlsplit(url).path) in _ROUTES
        else:
            allowed = any(host == suffix or host.endswith('.' + suffix)
                          for suffix in _CDNS[platform])
        if not allowed:
            raise ValueError
        return host, path
    except Exception:
        raise MediaDownloadError('target', '下载目标不在该平台受控 HTTPS 范围') from None


def _headers(platform, cookie, *, api):
    headers = {'User-Agent': 'Mozilla/5.0 FMJJ-Controlled-Download/1',
               'Accept': 'application/json' if api else '*/*',
               'Accept-Encoding': 'identity', 'Connection': 'close',
               'Referer': _REFERERS[platform]}
    if cookie:
        if (not api or type(cookie) is not str or len(cookie) > 16384
                or any(ord(c) < 32 or ord(c) == 127 for c in cookie)):
            raise MediaDownloadError('identity', '下载身份不可安全使用')
        try:
            cookie.encode('latin-1')
        except UnicodeError:
            raise MediaDownloadError('identity', '下载身份不可安全使用') from None
        headers['Cookie'] = cookie
    return headers


def _connect(host, path, headers, budget):
    connection = raw = None
    try:
        with _slot(_DNS, budget):
            addresses = wire._addresses(host, budget.stopped, budget.deadline)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        context.keylog_filename = None
        connection = wire._PinnedHTTPSConnection(host, addresses,
            min(10., max(.01, budget.deadline-time.monotonic())), context,
            budget.stopped, budget.deadline)
        connection.connect()
        connection._download_socket = connection.sock
        connection._download_socket.settimeout(min(20., max(.01, budget.deadline-time.monotonic())))
        wire._watch_transfer(connection, budget.stopped, budget.deadline)
        budget.check(effect=True)
        connection.request('GET', path, headers=headers)
        raw = connection.getresponse()
        budget.check()
        return connection, raw
    except Exception:
        wire._close_transport(connection, raw)
        budget.check()
        raise MediaDownloadError('network', '下载网络连接或响应失败') from None


class Response:
    def __init__(self, response, budget):
        self.raw, self.budget = response, budget
        self.status = response.status_code
        self.headers = response.headers
        self.length = response.content_length

    def chunks(self, *, maximum=MAX_FILE_BYTES):
        if type(maximum) is not int or not 0 < maximum <= MAX_FILE_BYTES:
            raise MediaDownloadError('input', '下载单文件预算无效')
        if self.length is not None and not 0 < self.length <= maximum:
            raise MediaDownloadError('size', '下载响应大小无效或超过单文件上限')
        used = 0
        try:
            for chunk in self.raw.iter_content(64*1024):
                self.budget.consume(len(chunk))
                used += len(chunk)
                if used > maximum:
                    raise MediaDownloadError('size', '下载响应超过单文件上限')
                yield chunk
            self.budget.check()
            if used == 0:
                raise MediaDownloadError('empty', '下载响应为空')
        except MediaDownloadError:
            raise
        except Exception:
            self.budget.check()
            raise MediaDownloadError('network', '下载响应未完整接收') from None


@contextmanager
def open_response(url, platform, budget, *, api=False, cookie=''):
    """GET only; API redirects reject, CDN redirects are revalidated each hop."""
    if type(budget) is not Budget:
        raise MediaDownloadError('input', '缺少受控下载预算')
    host, path = target(url, platform, api=api)
    headers = _headers(platform, cookie, api=api)
    with _slot(_TRANSFERS, budget):
        for hop in range(MAX_REDIRECTS+1):
            budget.check(effect=True)
            budget.consume(request=True)
            connection = raw = None
            try:
                connection, raw = _connect(host, path, headers, budget)
                try:
                    response = wire.DownloadResponse(connection, raw, budget.stopped, budget.deadline)
                except Exception:
                    raise MediaDownloadError('headers', '下载响应头或编码不符合安全策略') from None
                if response.status_code in _REDIRECTS:
                    if api or hop == MAX_REDIRECTS:
                        raise MediaDownloadError('redirect', '下载接口跳转不受支持或跳转次数超限')
                    location = response.headers.get('location', '')
                    if not location:
                        raise MediaDownloadError('redirect', '下载跳转目标缺失')
                    following = urljoin(url, location)
                    # Media hops are always anonymous, even if a future caller
                    # adds authentication to a different endpoint.
                    headers.pop('Cookie', None)
                    headers.pop('Authorization', None)
                    host, path = target(following, platform)
                    url = following
                    continue
                if response.status_code != 200:
                    code = 'expired' if response.status_code in {401,403,410} else 'http'
                    raise MediaDownloadError(code, '下载地址已失效或平台拒绝，请重新采集后重试'
                                             if code == 'expired' else '平台未返回可下载内容')
                yield Response(response, budget)
                return
            except MediaDownloadError:
                raise
            except Exception:
                budget.check()
                raise MediaDownloadError('network', '下载未完成，网络响应不可用') from None
            finally:
                wire._close_transport(connection, raw)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def get_json(url, platform, budget, *, cookie=''):
    with open_response(url, platform, budget, api=True, cookie=cookie) as response:
        if response.headers.get('content-type', '').split(';',1)[0].strip().lower() not in {
                'application/json', 'text/json', 'text/javascript'}:
            raise MediaDownloadError('parse', '平台下载接口响应类型已变化')
        body = bytearray()
        for chunk in response.chunks(maximum=MAX_JSON_BYTES):
            body.extend(chunk)
        try:
            result = json.loads(body.decode('utf-8-sig'), object_pairs_hook=_pairs,
                                parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            if type(result) is not dict:
                raise ValueError
        except (ValueError, UnicodeError, RecursionError):
            raise MediaDownloadError('parse', '平台下载接口响应结构已变化') from None
        budget.check()
        return result
