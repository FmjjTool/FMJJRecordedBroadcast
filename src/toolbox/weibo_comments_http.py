"""Bounded in-memory transport for Weibo comment reads; never saves sessions."""
from __future__ import annotations

import json
import re
import time
from urllib.parse import urljoin, urlsplit

import httpx

MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_REQUESTS = 200
MAX_SECONDS = 180
UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15'
_HOSTS = {'weibo.com', 'www.weibo.com', 'm.weibo.cn', 'video.weibo.com',
          'h5.video.weibo.com', 't.cn'}
_ROUTES = {'/api/statuses/show', '/comments/hotflow',
           '/api/comments/show', '/comments/hotFlowChild'}
_MESSAGES = {
    'input': '微博抓取参数不符合安全要求',
    'network': '微博请求失败，请检查网络后重试',
    'auth': '微博需要登录或登录已失效',
    'blocked': '微博暂时拒绝访问，请稍后重试',
    'rate': '微博请求过于频繁，请稍后再试',
    'parse': '微博响应结构无法识别，请稍后重试',
    'redirect': '微博请求被重定向，已停止本次请求',
    'limit': '微博抓取已达本轮资源或时限上限',
    'identity': '微博登录状态已变化，请重新抓取',
    'cancelled': '微博抓取已取消',
    'not_found': '微博内容不存在或已删除',
}

class CommentHTTPError(RuntimeError):
    def __init__(self, code):
        self.code = code if code in _MESSAGES else 'network'
        super().__init__(_MESSAGES[self.code])

def numeric(value, *, zero=True):
    text = str(value) if type(value) in (int, str) else ''
    if not re.fullmatch(r'[0-9]{1,24}', text) or (not zero and int(text) == 0):
        raise CommentHTTPError('input')
    return text

def checked_url(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme != 'https' or parts.hostname not in _HOSTS
                or parts.username or parts.password or parts.port not in (None, 443)
                or len(url) > 4096 or any(ord(c) < 32 for c in url)):
            raise ValueError
        return parts
    except (TypeError, ValueError):
        raise CommentHTTPError('input') from None

class CommentsClient:
    def __init__(self, cookie='', *, should_stop=None, identity_check=None):
        if (type(cookie) is not str or len(cookie) > 16384
                or any(ord(c) < 32 or ord(c) > 126 for c in cookie)):
            raise CommentHTTPError('input')
        self.cookie = cookie
        self.should_stop, self.identity_check = should_stop, identity_check
        self.deadline = time.monotonic() + MAX_SECONDS
        self.requests = self.received = 0
        self.client = httpx.Client(timeout=httpx.Timeout(15, connect=5),
                                   follow_redirects=False, verify=True,
                                   headers={'User-Agent': UA, 'Accept-Encoding': 'identity'})

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.cookie = ''
        self.client.close()

    def check(self):
        if self.should_stop and self.should_stop():
            raise CommentHTTPError('cancelled')
        if time.monotonic() >= self.deadline:
            raise CommentHTTPError('limit')
        if self.identity_check:
            try:
                same = self.identity_check()
            except Exception:
                same = False
            if not same:
                raise CommentHTTPError('identity')

    def _exchange(self, method, url, *, params=None, data=None, anonymous=False, redirect=False):
        self.check()
        parts = checked_url(url)
        valid = (parts.hostname == 'm.weibo.cn' and parts.path in _ROUTES
                 and method == 'GET' and not parts.query and type(params) is dict)
        if valid:
            expected = {'/api/statuses/show': {'id'}, '/api/comments/show': {'id', 'page'},
                        '/comments/hotflow': {'id', 'mid', 'max_id', 'max_id_type'},
                        '/comments/hotFlowChild': {'cid', 'max_id', 'max_id_type'}}[parts.path]
            valid = set(params) == expected
            if valid:
                for value in params.values():
                    numeric(value)
                if 'page' in params and not 1 <= int(params['page']) <= 50:
                    raise CommentHTTPError('input')
                if any(int(params[name]) == 0 for name in ('id', 'mid', 'cid') if name in params):
                    raise CommentHTTPError('input')
                if 'max_id_type' in params and int(params['max_id_type']) > 100:
                    raise CommentHTTPError('input')
        elif parts.hostname == 'h5.video.weibo.com' and parts.path == '/api/component':
            valid = (method == 'POST' and anonymous and type(params) is dict
                     and set(params) == {'page'} and type(params['page']) is str
                     and re.fullmatch(r'/show/[0-9]{1,8}:[0-9]{1,24}', params['page']) is not None
                     and type(data) is dict and set(data) == {'data'})
            if valid:
                fid = params['page'][len('/show/'):]
                valid = data['data'] == json.dumps({'Component_Play_Playinfo': {'oid': fid}})
        elif redirect:
            valid = anonymous and method == 'GET' and params is None and data is None
        if not valid:
            raise CommentHTTPError('input')
        if self.requests >= MAX_REQUESTS:
            raise CommentHTTPError('limit')
        self.requests += 1
        headers = {'Referer': 'https://m.weibo.cn/', 'X-Requested-With': 'XMLHttpRequest'}
        if parts.hostname == 'h5.video.weibo.com':
            # The component endpoint rejects the mobile browser UA used by
            # m.weibo.cn; preserve the player's desktop request contract.
            headers.update({'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                            'AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36',
                            'Referer': 'https://h5.video.weibo.com' + params['page'],
                            'page-referer': params['page'],
                            'Accept': 'application/json, text/plain, */*'})
        if parts.hostname == 'm.weibo.cn' and self.cookie and not anonymous:
            headers['Cookie'] = self.cookie
        # Response cookies are deliberately discarded before every request.
        self.client.cookies.clear()
        try:
            with self.client.stream(method, url, params=params, data=data, headers=headers) as response:
                self.check()
                if 300 <= response.status_code < 400:
                    if redirect:
                        location = urljoin(url, response.headers.get('location', ''))
                        checked_url(location)
                        return location
                    raise CommentHTTPError('redirect')
                if response.status_code in (401, 403):
                    raise CommentHTTPError('auth' if response.status_code == 401 else 'blocked')
                if response.status_code == 429:
                    raise CommentHTTPError('rate')
                if response.status_code != 200:
                    raise CommentHTTPError('network')
                if redirect:
                    return str(response.url)
                media = response.headers.get('content-type', '').partition(';')[0].strip().lower()
                if media not in {'application/json', 'text/json'}:
                    raise CommentHTTPError('parse')
                length = response.headers.get('content-length')
                if length and (not length.isascii() or not length.isdigit()
                               or int(length) > MAX_PAGE_BYTES):
                    raise CommentHTTPError('limit')
                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=16384):
                    self.check()
                    if len(body) + len(chunk) > MAX_PAGE_BYTES or self.received + len(chunk) > MAX_TOTAL_BYTES:
                        raise CommentHTTPError('limit')
                    body.extend(chunk)
                    self.received += len(chunk)
                self.check()
                document = json.loads(body)
                if type(document) is not dict:
                    raise CommentHTTPError('parse')
                stack, nodes = [(document, 0)], 0
                while stack:
                    value, depth = stack.pop()
                    nodes += 1
                    if nodes > 100000 or depth > 32:
                        raise CommentHTTPError('limit')
                    if type(value) is dict:
                        stack.extend((v, depth + 1) for v in value.values())
                    elif type(value) is list:
                        stack.extend((v, depth + 1) for v in value)
                return document
        except CommentHTTPError:
            raise
        except (ValueError, UnicodeError, RecursionError):
            raise CommentHTTPError('parse') from None
        except httpx.HTTPError:
            raise CommentHTTPError('network') from None
        finally:
            self.client.cookies.clear()

    def get(self, path, params):
        return self._exchange('GET', 'https://m.weibo.cn' + path, params=params)

    def playinfo(self, fid):
        return self._exchange('POST', 'https://h5.video.weibo.com/api/component',
            params={'page': '/show/' + fid},
            data={'data': json.dumps({'Component_Play_Playinfo': {'oid': fid}})}, anonymous=True)

    def resolve(self, url):
        for _ in range(4):
            result = self._exchange('GET', url, anonymous=True, redirect=True)
            if result == url:
                return result
            url = result
        raise CommentHTTPError('redirect')
