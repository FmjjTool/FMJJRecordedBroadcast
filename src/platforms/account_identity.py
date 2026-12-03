"""L4 bounded guest-only account identity lookup; never reads authentication.

Only existing NetEase/QQ/Kuwo search and Bili/NetEase name contracts are used.
No browser fallback, redirect, retry, credential jar or response persistence.
"""
from __future__ import annotations

import re
import ssl
import threading
import time
from urllib.parse import urlencode, urlsplit

from music import complete_transport as transport

_REFERERS = {'music.163.com': 'https://music.163.com/',
             'c.y.qq.com': 'https://y.qq.com/',
             'www.kuwo.cn': 'https://www.kuwo.cn/',
             'api.bilibili.com': 'https://www.bilibili.com/'}
_SLOTS = threading.BoundedSemaphore(2)
_KUWO_SEARCH = '/search/searchMusicBykeyWord'
_KUWO_FIXED = {'vipver': 1, 'client': 'kt', 'ft': 'music', 'cluster': 0,
               'strategy': 2012, 'encoding': 'utf8', 'rformat': 'json',
               'mobi': 1, 'issubtitle': 1, 'show_copyright_off': 1}


def _text(value, maximum=120):
    if (type(value) is not str or not value.strip() or len(value) > maximum
            or any(ord(c) < 32 or ord(c) == 127 or c in '|\u0085\u2028\u2029' for c in value)):
        raise ValueError
    return value.strip()


def _number(value):
    if type(value) not in (str, int) or re.fullmatch(r'[1-9][0-9]{0,19}', str(value)) is None:
        raise ValueError
    return str(value)


class Budget(transport.Budget):
    def __init__(self):
        super().__init__()
        self.deadline = self.clock() + 20

    def charge(self, *, received=0, request=False):
        super().charge(received=received, request=request)
        if self.requests > 4 or self.received > 4 * 1024**2:
            self.failure = '账号查询达到本轮请求预算'
            self.check()


def target(host, path, params):
    """Exact identity-route allowlist, including all query parameter types."""
    valid = False
    if type(host) is not str or type(path) is not str or type(params) is not dict:
        raise ValueError('账号查询目标无效')
    if host == 'music.163.com':
        if path == '/api/search/get/web' and set(params) == {'type', 's', 'limit', 'offset'}:
            valid = (type(params['type']) is int and params['type'] in (100, 1002)
                     and type(params['limit']) is int and params['limit'] == 8
                     and type(params['offset']) is int and params['offset'] == 0
                     and bool(_text(params['s'])))
        elif re.fullmatch(r'/api/v1/artist/[1-9][0-9]{0,19}', path) or re.fullmatch(r'/api/v1/user/detail/[1-9][0-9]{0,19}', path):
            valid = not params
    elif host == 'c.y.qq.com' and path == '/soso/fcgi-bin/client_search_cp':
        valid = (set(params) == {'w', 'format', 'p', 'n', 'type'}
                 and bool(_text(params['w'])) and params['format'] == 'json'
                 and type(params['p']) is int and params['p'] == 1
                 and type(params['n']) is int and params['n'] == 10
                 and type(params['type']) is int and params['type'] == 1)
    elif host == 'api.bilibili.com' and path == '/x/web-interface/card':
        valid = set(params) == {'mid'} and bool(_number(params['mid']))
    elif host == 'www.kuwo.cn' and path == _KUWO_SEARCH:
        # The existing metadata allowlist owns the full fixed HTTPS contract.
        # Account lookup is narrower: one page of ten song-derived candidates.
        valid = (type(params.get('pn')) is int and params['pn'] == 0
                 and type(params.get('rn')) is int and params['rn'] == 10
                 and bool(_text(params.get('all'))))
        if valid:
            transport.target('GET', 'https://www.kuwo.cn' + _KUWO_SEARCH, params=params)
    if not valid or host not in _REFERERS:
        raise ValueError('账号查询目标不在受控范围')
    return path + ('?' + urlencode(params) if params else '')


class GuestWire:
    """Reuse the metadata transport's pinned socket/TLS/response primitives."""
    def request(self, host, path, params, budget):
        path = target(host, path, params)
        if host == 'www.kuwo.cn':
            # Public request rechecks its allowlist and charges exactly once.
            return transport.Client().request('GET', 'https://www.kuwo.cn' + _KUWO_SEARCH,
                                              params=params, budget=budget)
        budget.charge(request=True)
        # Known metadata hosts use the original, unmodified audited exchange.
        if host in ('music.163.com', 'c.y.qq.com'):
            return transport.Client()._exchange('GET', host, path, b'', 'json', budget)
        wire, connection, raw = transport.wire, None, None
        deadline = min(budget.deadline, time.monotonic() + 15)
        def stopped():
            try:
                budget.check()
                return time.monotonic() >= deadline
            except Exception:
                return True
        try:
            addresses = wire._addresses(host, stopped, deadline)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            connection = wire._PinnedHTTPSConnection(host, addresses,
                min(10, max(.01, deadline-time.monotonic())), context, stopped, deadline)
            connection.connect()
            connection._download_socket = connection.sock
            wire._watch_transfer(connection, stopped, deadline)
            connection.putrequest('GET', path, skip_accept_encoding=True)
            for key, value in {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json',
                    'Referer': _REFERERS[host], 'Accept-Encoding': 'identity', 'Connection': 'close'}.items():
                connection.putheader(key, value)
            connection.endheaders(b'')
            raw = connection.getresponse()
            budget.check()
            pairs = raw.getheaders()
            if (len(pairs) > 64 or sum(len(k)+len(v)+4 for k, v in pairs) > 16384
                    or any(sum(k.lower() == name for k, _ in pairs) > 1
                           for name in ('content-type', 'content-encoding', 'content-length'))):
                raise ValueError
            response = wire.DownloadResponse(connection, raw, stopped, deadline)
            if response.status_code != 200:
                raise transport.MetadataHTTPError('unavailable', '平台拒绝查询，未继续请求')
            if response.headers.get('content-type', '').split(';', 1)[0].strip().lower() not in {
                    'application/json', 'text/json', 'text/javascript', 'application/javascript', 'text/plain'}:
                raise ValueError
            if response.content_length is not None and response.content_length > transport.MAX_BODY_BYTES:
                raise transport.MetadataHTTPError('response_limited', '账号响应超过大小预算')
            result = bytearray()
            for chunk in response.iter_content(16384):
                budget.charge(received=len(chunk))
                if len(result) + len(chunk) > transport.MAX_BODY_BYTES:
                    raise transport.MetadataHTTPError('response_limited', '账号响应超过大小预算')
                result.extend(chunk)
            budget.check()
            return bytes(result)
        except transport.MetadataHTTPError:
            raise
        except Exception:
            budget.check()
            raise transport.MetadataHTTPError('unavailable', '账号查询未能安全完成') from None
        finally:
            wire._close_transport(connection, raw)


class AccountIdentityAdapter:
    def __init__(self, client=None):
        self._client = client or GuestWire()

    def _json(self, host, path, params, budget):
        target(host, path, params)
        raw = self._client.request(host, path, params, budget)
        if type(raw) is not bytes or len(raw) > transport.MAX_BODY_BYTES:
            raise transport.MetadataHTTPError('response_limited')
        return transport.decode_json(raw, budget.check)

    def search(self, platform, query):
        try:
            _text(query)
            if platform not in ('netease', 'qq', 'kuwo'):
                return {'ok': False, 'status': 'unsupported', 'results': [], 'message': '此平台暂不支持安全搜索'}
            if not _SLOTS.acquire(blocking=False):
                return {'ok': False, 'status': 'busy', 'results': [], 'message': '账号查询繁忙，请稍后重试'}
            try:
                budget, rows, seen = Budget(), [], set()
                if platform == 'netease':
                    for kind in (100, 1002):
                        value = self._json('music.163.com', '/api/search/get/web',
                            {'type': kind, 's': query, 'limit': 8, 'offset': 0}, budget)
                        if value.get('code') != 200 or type(value.get('result')) is not dict:
                            raise ValueError
                        key = 'artists' if kind == 100 else 'userprofiles'
                        source = value['result'].get(key)
                        if type(source) is not list or len(source) > 8:
                            raise ValueError
                        for item in source:
                            pid = _number(item.get('id' if kind == 100 else 'userId'))
                            name = _text(item.get('name' if kind == 100 else 'nickname'))
                            route = 'artist' if kind == 100 else 'user/home'
                            url = f'https://music.163.com/#/{route}?id={pid}'
                            if url not in seen:
                                rows.append({'name': name, 'url': url, 'platform': platform,
                                             'kind': 'artist' if kind == 100 else 'user'})
                                seen.add(url)
                elif platform == 'qq':
                    value = self._json('c.y.qq.com', '/soso/fcgi-bin/client_search_cp',
                        {'w': query, 'format': 'json', 'p': 1, 'n': 10, 'type': 1}, budget)
                    if value.get('code') != 0:
                        raise ValueError
                    source = value['data']['song']['list']
                    if type(source) is not list or len(source) > 10:
                        raise ValueError
                    for song in source:
                        singers = song['singer']
                        if type(singers) is not list or len(singers) > 20:
                            raise ValueError
                        for singer in singers:
                            mid, name = singer['mid'], _text(singer['name'])
                            if type(mid) is not str or re.fullmatch(r'[A-Za-z0-9]{8,64}', mid) is None:
                                raise ValueError
                            if mid not in seen:
                                rows.append({'name': name, 'url': 'https://y.qq.com/n/ryqq/singer/' + mid,
                                             'platform': platform, 'kind': 'singer'})
                                seen.add(mid)
                else:
                    value = self._json('www.kuwo.cn', _KUWO_SEARCH,
                        dict(_KUWO_FIXED, pn=0, rn=10, all=_text(query)), budget)
                    source = value.get('abslist')
                    if type(source) is not list or len(source) > 10:
                        raise ValueError
                    identities = {}
                    for item in source:
                        if type(item) is not dict:
                            raise ValueError
                        pid, name = _number(item.get('ARTISTID')), _text(item.get('ARTIST'))
                        name.encode('utf-8')
                        if pid in identities and identities[pid] != name:
                            raise ValueError
                        if pid not in identities:
                            identities[pid] = name
                            rows.append({'name': name, 'url': 'https://www.kuwo.cn/singer_detail/' + pid,
                                         'platform': platform, 'kind': 'singer'})
                message = ('已从歌曲匹配结果提取歌手候选，可能不完整'
                           if platform == 'kuwo' else '公开账号查询完成')
                return {'ok': True, 'status': 'complete', 'results': rows[:20], 'message': message}
            finally:
                _SLOTS.release()
        except transport.MetadataHTTPError as error:
            return {'ok': False, 'status': error.code, 'results': [], 'message': '账号查询未完成，请稍后重试'}
        except Exception:
            return {'ok': False, 'status': 'parse_changed', 'results': [], 'message': '平台账号结构无法核实'}

    def name(self, platform, url):
        try:
            parts = urlsplit(url)
            if (parts.scheme != 'https' or parts.username or parts.password or parts.port is not None
                    or len(url) > 2048 or any(ord(c) < 32 for c in url)):
                raise ValueError
            params = {}
            if platform == 'bilibili' and parts.hostname == 'space.bilibili.com':
                match = re.fullmatch(r'/([1-9][0-9]{0,19})(?:/(?:video|dynamic))?/?', parts.path)
                if not match or parts.query or parts.fragment:
                    raise ValueError
                host, path, params = 'api.bilibili.com', '/x/web-interface/card', {'mid': match[1]}
                field = ('data', 'card', 'name')
            elif platform == 'netease' and parts.hostname == 'music.163.com':
                route = parts.fragment if parts.fragment else parts.path + ('?' + parts.query if parts.query else '')
                match = re.fullmatch(r'/(artist|user/home)\?id=([1-9][0-9]{0,19})', route)
                if not match:
                    raise ValueError
                host = 'music.163.com'
                path = ('/api/v1/artist/' if match[1] == 'artist' else '/api/v1/user/detail/') + match[2]
                field = ('artist', 'name') if match[1] == 'artist' else ('profile', 'nickname')
            else:
                return {'ok': False, 'status': 'unsupported', 'name': '', 'message': '此平台暂不支持安全取名'}
            if not _SLOTS.acquire(blocking=False):
                return {'ok': False, 'status': 'busy', 'name': '', 'message': '账号查询繁忙，请稍后重试'}
            try:
                value = self._json(host, path, params, Budget())
                if value.get('code') != (0 if platform == 'bilibili' else 200):
                    raise ValueError
                for key in field:
                    value = value[key]
                return {'ok': True, 'status': 'complete', 'name': _text(value), 'message': '已取得公开账号名称'}
            finally:
                _SLOTS.release()
        except transport.MetadataHTTPError as error:
            return {'ok': False, 'status': error.code, 'name': '', 'message': '账号取名未完成，请稍后重试'}
        except Exception:
            return {'ok': False, 'status': 'parse_changed', 'name': '', 'message': '平台账号结构无法核实'}
