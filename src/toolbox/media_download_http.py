"""L5 controlled collected-media GETs: pinned public TLS and shared budgets.

No account session, cookie jar, environment proxy, response ticket persistence or
arbitrary target is used. API routes and anonymous CDN contracts are separate.
The native transport is shared with the existing controlled netdisk downloader.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import math
import re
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
_EXACT_CDNS = {
    'douyin': frozenset({
        'lf3-webcastcdn-tos.douyinstatic.com',
        'lf5-webcastcdn-tos.douyinstatic.com',
        'lf6-webcastcdn-tos.douyinstatic.com',
    }),
}
_REFERERS = {
    'bilibili': 'https://www.bilibili.com/', 'douyin': 'https://www.douyin.com/',
    'weibo': 'https://weibo.com/', 'xiaohongshu': 'https://www.xiaohongshu.com/',
    'kuaishou': 'https://www.kuaishou.com/',
}
_ROUTES = {
    ('bilibili', 'api.bilibili.com', '/x/web-interface/view'),
    ('bilibili', 'api.bilibili.com', '/x/player/playurl'),
    ('bilibili', 'api.live.bilibili.com', '/room/v1/Room/get_info'),
    ('bilibili', 'api.live.bilibili.com', '/xlive/app-room/v1/index/getInfoByRoom'),
    ('bilibili', 'api.live.bilibili.com', '/live_user/v1/Master/info'),
    ('bilibili', 'api.live.bilibili.com', '/xlive/web-ucenter/v2/emoticon/GetEmoticons'),
    ('weibo', 'm.weibo.cn', '/api/statuses/show'),
    ('douyin', 'webcast.amemv.com', '/webcast/room/reflow/info/'),
    ('douyin', 'live.douyin.com', '/webcast/room/web/enter/'),
    ('douyin', 'live.douyin.com', '/webcast/privilege/subscribe/info/'),
}
_EMOJI_AUTH_ROUTES = {
    ('live.douyin.com', '/webcast/room/web/enter/'),
    ('live.douyin.com', '/webcast/privilege/subscribe/info/'),
}
_BILI_ROOM_AUTH_ROUTE = ('api.live.bilibili.com', '/xlive/web-ucenter/v2/emoticon/GetEmoticons')
_EMOJI_PAGE = re.compile(r'/[1-9][0-9]{7,21}\Z')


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
        raise MediaDownloadError(*reason) from None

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
                try:
                    cancelled = bool(self.cancelled and self.cancelled())
                except Exception:
                    self.stop('checkpoint', '下载状态校验失败，已停止')
                if cancelled:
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


def target(url, platform, *, api=False, page=False):
    try:
        if type(url) is not str or platform not in _CDNS:
            raise ValueError
        parts = urlsplit(url)
        host = parts.hostname or ''
        if parts.netloc not in (host, host + ':443'):
            raise ValueError
        host, path = wire._target(url, wire._Policy(host, frozenset(), ''))
        if page:
            parts = urlsplit(url)
            allowed = (not api and platform == 'douyin' and host == 'live.douyin.com'
                       and parts.netloc == 'live.douyin.com' and not parts.query
                       and _EMOJI_PAGE.fullmatch(parts.path) is not None)
        elif api:
            allowed = (platform, host, urlsplit(url).path) in _ROUTES
        else:
            allowed = (host in _EXACT_CDNS.get(platform, ())
                       or any(host == suffix or host.endswith('.' + suffix)
                              for suffix in _CDNS[platform]))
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


def _connect(host, path, headers, budget, *, method='GET'):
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
        connection.request(method, path, headers=headers)
        raw = connection.getresponse()
        budget.check()
        return connection, raw
    except Exception:
        wire._close_transport(connection, raw)
        budget.check()
        raise MediaDownloadError('network', '下载网络连接或响应失败') from None


class Response:
    def __init__(self, response, budget, *, method='GET', byte_range=None):
        self.raw, self.budget = response, budget
        self.status = response.status_code
        self.headers = response.headers
        self.length = response.content_length
        self.total = self.length
        self.method, self.expected = method, self.length
        content_range = self.headers.get('content-range')
        if byte_range is not None and self.status == 206:
            match = re.fullmatch(r'bytes ([0-9]{1,10})-([0-9]{1,10})/([0-9]{1,10})',
                                 content_range or '')
            if match is None:
                raise MediaDownloadError('range', '下载分段响应范围无效')
            first, last, total = map(int, match.groups())
            expected = last - first + 1
            if ((first, last) != byte_range or not 0 <= first <= last < total <= MAX_FILE_BYTES
                    or self.length is not None and self.length != expected):
                raise MediaDownloadError('range', '下载分段响应与请求不一致')
            self.total, self.expected = total, expected
        elif content_range is not None or self.status == 206:
            raise MediaDownloadError('range', '下载响应出现未请求的分段范围')
        elif byte_range is not None and byte_range != (0, 0):
            raise MediaDownloadError('range', '平台未按请求返回完整分段')
        if self.length is not None and not 0 < self.length <= MAX_FILE_BYTES:
            raise MediaDownloadError('size', '下载响应大小无效或超过单文件上限')

    def chunks(self, *, maximum=MAX_FILE_BYTES):
        if self.method == 'HEAD':
            raise MediaDownloadError('input', '下载大小探测不接受响应正文')
        if type(maximum) is not int or not 0 < maximum <= MAX_FILE_BYTES:
            raise MediaDownloadError('input', '下载单文件预算无效')
        if self.length is not None and not 0 < self.length <= maximum:
            raise MediaDownloadError('size', '下载响应大小无效或超过单文件上限')
        used = 0
        try:
            for chunk in self.raw.iter_content(64*1024):
                self.budget.consume(len(chunk))
                used += len(chunk)
                if used > maximum or self.expected is not None and used > self.expected:
                    raise MediaDownloadError('size', '下载响应超过单文件上限')
                yield chunk
            self.budget.check()
            if used == 0:
                raise MediaDownloadError('empty', '下载响应为空')
            if self.expected is not None and used != self.expected:
                raise MediaDownloadError('size', '下载响应未完整接收')
        except MediaDownloadError:
            raise
        except Exception:
            self.budget.check()
            raise MediaDownloadError('network', '下载响应未完整接收') from None


@contextmanager
def open_response(url, platform, budget, *, api=False, cookie='', page=False,
                  method='GET', byte_range=None):
    """Controlled GET/HEAD; finite media ranges and every CDN hop are checked."""
    if type(budget) is not Budget:
        raise MediaDownloadError('input', '缺少受控下载预算')
    if (method not in ('GET', 'HEAD')
            or method == 'HEAD' and (api or page or byte_range is not None)
            or byte_range is not None and (api or page or cookie
                or type(byte_range) is not tuple or len(byte_range) != 2
                or any(type(value) is not int for value in byte_range)
                or not 0 <= byte_range[0] <= byte_range[1] < MAX_FILE_BYTES)):
        raise MediaDownloadError('input', '下载方法或分段参数无效')
    host, path = target(url, platform, api=api, page=page)
    if cookie and platform == 'douyin' and (host, urlsplit(url).path) not in _EMOJI_AUTH_ROUTES:
        raise MediaDownloadError('identity', '该表情端点不接受身份信息')
    if (cookie and platform == 'bilibili' and host == 'api.live.bilibili.com'
            and (host, urlsplit(url).path) != _BILI_ROOM_AUTH_ROUTE):
        raise MediaDownloadError('identity', '该B站端点不接受身份信息')
    headers = _headers(platform, cookie, api=api)
    if byte_range is not None:
        headers['Range'] = f'bytes={byte_range[0]}-{byte_range[1]}'
    with _slot(_TRANSFERS, budget):
        for hop in range(MAX_REDIRECTS+1):
            budget.check(effect=True)
            budget.consume(request=True)
            connection = raw = None
            try:
                if method == 'GET':
                    connection, raw = _connect(host, path, headers, budget)
                else:
                    connection, raw = _connect(host, path, headers, budget, method=method)
                try:
                    response = wire.DownloadResponse(connection, raw, budget.stopped, budget.deadline)
                except Exception:
                    raise MediaDownloadError('headers', '下载响应头或编码不符合安全策略') from None
                if response.status_code in _REDIRECTS:
                    if api or page or hop == MAX_REDIRECTS:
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
                if response.status_code != 200 and not (byte_range is not None and response.status_code == 206):
                    if method == 'HEAD' and response.status_code in (405, 501):
                        raise MediaDownloadError('unsupported', '平台不支持媒体大小探测')
                    code = 'expired' if response.status_code in {401,403,410} else 'http'
                    raise MediaDownloadError(code, '下载地址已失效或平台拒绝，请重新采集后重试'
                                             if code == 'expired' else '平台未返回可下载内容')
                yield Response(response, budget, method=method, byte_range=byte_range)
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


def _emoji_document(result):
    """Bound structure before platform field traversal, in addition to bytes."""
    stack, nodes, strings = [(result, 0)], 0, 0
    while stack:
        value, depth = stack.pop()
        nodes += 1
        if nodes > 20000 or depth > 16:
            raise MediaDownloadError('parse', '表情接口结构超过安全上限')
        if type(value) is dict:
            if len(value) > 2048:
                raise MediaDownloadError('parse', '表情接口结构超过安全上限')
            for key, child in value.items():
                if type(key) is not str:
                    raise MediaDownloadError('parse', '表情接口结构已变化')
                stack.extend(((key, depth + 1), (child, depth + 1)))
        elif type(value) is list:
            if len(value) > 4096:
                raise MediaDownloadError('parse', '表情接口列表超过安全上限')
            stack.extend((child, depth + 1) for child in value)
        elif type(value) is str:
            strings += len(value.encode('utf-8'))
            if len(value) > 32768 or strings > MAX_JSON_BYTES:
                raise MediaDownloadError('parse', '表情接口文本超过安全上限')
        elif value is not None and type(value) not in (int, float, bool):
            raise MediaDownloadError('parse', '表情接口结构已变化')
    return result


def get_douyin_emoji_json(url, budget, *, cookie=''):
    """The three fixed emoji GETs; no redirect, jar or environment session."""
    host, _ = target(url, 'douyin', api=True)
    if (host, urlsplit(url).path) not in _EMOJI_AUTH_ROUTES | {
            ('webcast.amemv.com', '/webcast/room/reflow/info/')}:
        raise MediaDownloadError('target', '表情接口不在受控范围')
    with open_response(url, 'douyin', budget, api=True, cookie=cookie) as response:
        mime = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        if mime not in {'application/json', 'text/json', 'text/javascript'}:
            raise MediaDownloadError('parse', '表情接口响应类型已变化')
        body = bytearray()
        for chunk in response.chunks(maximum=MAX_JSON_BYTES):
            budget.check(effect=True)
            body.extend(chunk)
        try:
            result = json.loads(body.decode('utf-8-sig'), object_pairs_hook=_pairs,
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            if type(result) is not dict:
                raise ValueError
            result = _emoji_document(result)
        except (ValueError, UnicodeError, RecursionError):
            raise MediaDownloadError('parse', '表情接口响应结构已变化') from None
        budget.check(effect=True)
        return result


def get_douyin_emoji_page(url, budget):
    """Anonymous, exact numeric room SSR; bounded UTF-8 and no redirect."""
    with open_response(url, 'douyin', budget, page=True) as response:
        mime = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        if mime != 'text/html':
            raise MediaDownloadError('parse', '直播间页面响应类型已变化')
        body = bytearray()
        for chunk in response.chunks(maximum=1024 * 1024):
            budget.check(effect=True)
            body.extend(chunk)
        try:
            result = body.decode('utf-8-sig')
        except UnicodeError:
            raise MediaDownloadError('parse', '直播间页面编码已变化') from None
        budget.check(effect=True)
        return result
