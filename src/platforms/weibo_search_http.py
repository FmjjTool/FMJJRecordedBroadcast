"""Bounded, direct transport for the three existing Weibo video-search routes.

No arbitrary URLs, response cookie jar, browser fallback or credential persistence.
The shared parser receives this client only for its optional long-text request.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import math
import re
import socket
import ssl
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

from toolbox.quark import download_http as wire

MAX_SECONDS = 60.0
MAX_REQUEST_SECONDS = 15.0
MAX_REQUESTS = 56
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_LONG_BYTES = 512 * 1024
MAX_VISITOR_BYTES = 64 * 1024
MAX_TEXT = 128 * 1024
_SEARCH = 'https://m.weibo.cn/api/container/getIndex'
_EXTEND = 'https://m.weibo.cn/statuses/extend'
_VISITOR_HOST = 'visitor.passport.weibo.cn'
_JSON_TYPES = frozenset({'application/json', 'text/json'})
_VISITOR_TYPES = _JSON_TYPES | {'application/javascript', 'text/javascript', 'text/plain'}
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_TICKET = re.compile(r'[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]{1,4096}\Z')
_UA = ('Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) '
       'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 '
       'Mobile/15E148 Safari/604.1')
_MESSAGES = {
    'target': '微博搜索目标不符合安全策略',
    'identity': '微博搜索登录身份已变化或不可读取',
    'budget': '微博搜索超过本轮资源或时限预算',
    'boundary': '微博搜索网络边界无法安全确认',
    'cleanup': '微博搜索连接清理无法确认',
    'closed': '微博搜索会话已停止',
    'redirect': '微博搜索请求失败：已拒绝重定向响应',
    'blocked': '微博搜索接口被拦（未获取到数据）',
    'parse_changed': '微博搜索响应结构无法核实',
    'network': '微博搜索请求失败',
}


class SearchHTTPError(RuntimeError):
    def __init__(self, code: str):
        self.code = code if code in _MESSAGES else 'network'
        super().__init__(_MESSAGES[self.code])


def search_input(keyword, count):
    if (type(keyword) is not str or not keyword.strip() or len(keyword) > 256
            or any(ord(c) < 32 or ord(c) == 127 for c in keyword)
            or type(count) is not int or not 1 <= count <= 1000):
        raise SearchHTTPError('target')
    try:
        if len(keyword.encode('utf-8')) > 2048:
            raise ValueError
    except UnicodeError:
        raise SearchHTTPError('target') from None
    return keyword.strip()


class _Budget:
    def __init__(self):
        self.deadline = time.monotonic() + MAX_SECONDS
        self.failure = None
        self.requests = self.received = 0
        self.lock = threading.RLock()

    def fail(self, code):
        with self.lock:
            if self.failure is None:
                self.failure = code
        raise SearchHTTPError(self.failure) from None

    def check(self):
        with self.lock:
            if self.failure is not None:
                raise SearchHTTPError(self.failure)
            if time.monotonic() >= self.deadline:
                self.fail('budget')

    def stopped(self):
        try:
            self.check()
            return False
        except SearchHTTPError:
            return True

    def charge(self, *, request=False, size=0):
        with self.lock:
            self.check()
            if request:
                if self.requests >= MAX_REQUESTS:
                    self.fail('budget')
                self.requests += 1
            if type(size) is not int or size < 0 or size > MAX_TOTAL_BYTES - self.received:
                self.fail('budget')
            self.received += size


class _Connection(wire._PinnedHTTPSConnection):
    """Register each socket before blocking connect, TLS or HTTP operations."""
    def __init__(self, host, addresses, context, budget, deadline):
        super().__init__(host, addresses, min(5., max(.001, deadline-time.monotonic())),
                         context, budget.stopped, deadline)
        self._budget, self._deadline = budget, deadline

    def _watch(self, sock):
        previous = getattr(self, '_download_watch_stop', None)
        self.sock = self._download_socket = sock
        if previous is not None:
            previous.set()
        wire._watch_transfer(self, self._budget.stopped, self._deadline)

    def connect(self):
        # All DNS answers have already been checked. One pinned address means no
        # hidden reconnect, re-resolution or alternate proxy path.
        self._budget.check()
        family, address = self._addresses[0]
        raw = socket.socket(family, socket.SOCK_STREAM)
        self._watch(raw)
        raw.settimeout(min(5., max(.001, self._deadline-time.monotonic())))
        raw.connect((address, 443) if family == socket.AF_INET else (address, 443, 0, 0))
        self._budget.check()
        try:
            matches = ipaddress.ip_address(raw.getpeername()[0]) == ipaddress.ip_address(address)
        except (ValueError, TypeError, IndexError):
            matches = False
        if not matches:
            self._budget.fail('boundary')
        secured = self._context.wrap_socket(raw, server_hostname=self.host,
                                            do_handshake_on_connect=False)
        self._watch(secured)
        secured.settimeout(min(5., max(.001, self._deadline-time.monotonic())))
        secured.do_handshake()
        self._budget.check()


def _json(content, budget):
    depth = separators = 0
    quoted = escaped = False
    for index, byte in enumerate(content):
        if index % 8192 == 0:
            budget.check()
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (91, 123):
            depth += 1
            if depth > 24:
                budget.fail('budget')
        elif byte in (93, 125):
            depth -= 1
        elif byte in (44, 58):
            separators += 1
            if separators > 30000:
                budget.fail('budget')

    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    def integer(value):
        if len(value) > 32:
            budget.fail('budget')
        return int(value)

    def number(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError
        return parsed

    def constant(_value):
        raise ValueError

    try:
        result = json.loads(content.decode('utf-8-sig'), object_pairs_hook=pairs,
                            parse_int=integer, parse_float=number, parse_constant=constant)
        if type(result) is not dict:
            raise ValueError
        pending, count = [result], 0
        while pending:
            item = pending.pop()
            count += 1
            if count % 256 == 0:
                budget.check()
            if count > 30000:
                budget.fail('budget')
            if type(item) is dict:
                if any(len(key) > 1024 for key in item):
                    budget.fail('budget')
                pending.extend(item.values())
            elif type(item) is list:
                pending.extend(item)
            elif type(item) is str and len(item) > MAX_TEXT:
                budget.fail('budget')
        budget.check()
        return result
    except SearchHTTPError:
        raise
    except (ValueError, UnicodeError, RecursionError):
        raise SearchHTTPError('parse_changed') from None


def _mapping(value):
    if type(value) is not dict:
        raise SearchHTTPError('parse_changed')
    return value


def _optional_mapping(value):
    return {} if value is None else _mapping(value)


def _optional_list(value):
    if value is None:
        return []
    if type(value) is not list:
        raise SearchHTTPError('parse_changed')
    return value


def _text_fields(value, fields):
    for name in fields:
        if name in value and (type(value[name]) is not str or len(value[name]) > MAX_TEXT):
            raise SearchHTTPError('parse_changed')


def _status(value):
    """Validate the fields consumed by the unmodified shared DTO parser."""
    value = _mapping(value)
    for name in ('bid', 'mid', 'id'):
        if name in value and (type(value[name]) not in (str, int)
                or re.fullmatch(r'[A-Za-z0-9]{1,32}', str(value[name])) is None):
            raise SearchHTTPError('parse_changed')
    if value.get('bid') and type(value['bid']) is not str:
        raise SearchHTTPError('parse_changed')
    _text_fields(value, ('text', 'raw_text', 'status_title', 'source', 'created_at',
                         'region_name', 'original_pic'))
    if 'isLongText' in value and type(value['isLongText']) is not bool:
        raise SearchHTTPError('parse_changed')
    if value.get('isLongText') and not value.get('longText'):
        mid = value.get('mid') or value.get('id') or ''
        if re.fullmatch(r'[0-9]{1,32}', str(mid)) is None:
            raise SearchHTTPError('parse_changed')
    if 'longText' in value:
        _text_fields(_optional_mapping(value['longText']), ('longTextContent',))
    for name in ('attitudes_count', 'comments_count', 'reposts_count', 'favorites_count'):
        number = value.get(name, 0)
        if number is None and name == 'favorites_count':
            continue
        if type(number) not in (int, str) or re.fullmatch(r'[0-9]{1,16}', str(number)) is None:
            raise SearchHTTPError('parse_changed')
    user = _optional_mapping(value.get('user'))
    _text_fields(user, ('screen_name', 'name', 'avatar_hd', 'profile_image_url'))
    if 'id' in user and (type(user['id']) not in (str, int) or len(str(user['id'])) > 32):
        raise SearchHTTPError('parse_changed')
    page = _optional_mapping(value.get('page_info'))
    _text_fields(page, ('type', 'url'))
    for name in ('duration', 'play_count'):
        if name in page and (type(page[name]) not in (int, float, str)
                or type(page[name]) is float and not math.isfinite(page[name])):
            raise SearchHTTPError('parse_changed')
        if name in page:
            number = page[name]
            if type(number) is str:
                if len(number) > 64:
                    raise SearchHTTPError('parse_changed')
                if name == 'play_count':
                    match = re.match(r'([0-9.]+)', number)
                    number = match.group(1) if match else '0'
            try:
                number = float(number)
                if not math.isfinite(number) or not 0 <= number <= 10**18:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                raise SearchHTTPError('parse_changed') from None
    for name in ('media_info', 'urls', 'page_pic'):
        part = (_optional_mapping(page.get(name)) if name != 'page_pic'
                else _mapping(page.get(name, {})))
        if name == 'urls' and any(type(item) is not str for item in part.values()):
            # media_info has unrelated numeric metadata; only consumed URL keys
            # are strings, while unknown fields remain bounded raw data.
            raise SearchHTTPError('parse_changed')
        if name == 'page_pic':
            _text_fields(part, ('url',))
        if name == 'media_info':
            _text_fields(part, ('stream_url_hd', 'stream_url', 'mp4_720p_mp4',
                'mp4_hd_mp4', 'mp4_sd_mp4', 'mp4_url', 'h5_url', 'pic_url'))
    annotations = _optional_list(value.get('annotations'))
    if type(annotations) is not list or len(annotations) > 100:
        raise SearchHTTPError('parse_changed')
    if annotations and type(annotations[0]) is list:
        if any(type(group) is not list or len(group) > 100 for group in annotations):
            raise SearchHTTPError('parse_changed')
        annotations = [item for group in annotations for item in group]
    for annotation in annotations:
        _text_fields(_mapping(annotation), ('client_mblogid',))
    objects = _optional_list(value.get('url_objects'))
    if type(objects) is not list or len(objects) > 100:
        raise SearchHTTPError('parse_changed')
    for obj in objects:
        inner = _optional_mapping(_optional_mapping(_mapping(obj).get('object')).get('object'))
        for name in ('urls', 'stream', 'image'):
            part = _optional_mapping(inner.get(name))
            if name == 'urls' and any(type(item) is not str for item in part.values()):
                raise SearchHTTPError('parse_changed')
            if name != 'urls':
                _text_fields(part, ('url', 'hd_url') if name == 'stream' else ('url',))
    pics = value.get('pics', [])
    infos = _optional_mapping(value.get('pic_infos'))
    if type(pics) is not list or len(pics) > 100 or len(infos) > 100:
        raise SearchHTTPError('parse_changed')
    for pic in pics + list(infos.values()):
        pic = _mapping(pic)
        _text_fields(pic, ('pid', 'type', 'video', 'videoSrc', 'url'))
        for name in ('largest', 'large', 'middle', 'original'):
            _text_fields(_mapping(pic.get(name, {})), ('url',))
    return value


def _search_document(document):
    if type(document.get('ok')) is not int:
        raise SearchHTTPError('parse_changed')
    if document['ok'] != 1:
        raise SearchHTTPError('blocked')
    cards = _mapping(document.get('data')).get('cards')
    if type(cards) is not list or len(cards) > 100:
        raise SearchHTTPError('parse_changed')
    total = 0
    for card in cards:
        card = _mapping(card)
        group = _optional_list(card.get('card_group'))
        if type(group) is not list or len(group) > 100:
            raise SearchHTTPError('parse_changed')
        for entry in [card] + group:
            entry = _mapping(entry)
            if 'mblog' in entry and entry['mblog'] is not None:
                _status(entry['mblog'])
                total += 1
                if total > 200:
                    raise SearchHTTPError('parse_changed')
    return document


class _Response:
    status_code = 200

    def __init__(self, document):
        self._document = document

    def json(self):
        return self._document


class SearchClient:
    def __init__(self, identity, lease):
        self._budget = _Budget()
        self._identity, self._lease = identity, lease
        self._closed = False
        self._visitor_attempted = False
        try:
            self._cookie = identity.value
            if (type(self._cookie) is not str or len(self._cookie) > 16384
                    or any(ord(c) < 32 or ord(c) > 126 for c in self._cookie)
                    or not callable(lease)):
                raise ValueError
        except Exception:
            self._budget.fail('identity')
        self.check()

    def check(self):
        self._budget.check()
        if self._closed:
            self._budget.fail('closed')
        try:
            with self._lease('weibo', self._identity):
                self._budget.check()
        except SearchHTTPError:
            raise
        except Exception:
            self._budget.fail('identity')

    def close(self):
        self._closed = True
        self._cookie = ''
        self._identity = self._lease = None

    def _route(self, host, path, maximum, media_types, visitor):
        """Recheck the exact route at the actual network execution boundary."""
        try:
            if (type(host) is not str or type(path) is not str or len(path) > 4096
                    or type(visitor) is not bool):
                raise ValueError
            if host == _VISITOR_HOST:
                wanted = '/visitor/genvisitor2?' + urlencode({'cb': 'visitor_callback',
                    'from': 'weibo', 'tid': '', 'return_url': 'https://m.weibo.cn/'})
                valid = (visitor and path == wanted and maximum == MAX_VISITOR_BYTES
                         and media_types == _VISITOR_TYPES)
            elif host == 'm.weibo.cn' and not visitor:
                parts = urlsplit(path)
                pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
                query = dict(pairs)
                valid = not (parts.scheme or parts.netloc or parts.fragment) and len(query) == len(pairs)
                if parts.path == '/api/container/getIndex':
                    valid = (valid and set(query) == {'containerid', 'page_type', 'page'}
                             and query['page_type'] == 'searchall' and query['page'] in {'1','2','3','4','5'}
                             and query['containerid'].startswith('100103type=60&q=')
                             and maximum == MAX_PAGE_BYTES and media_types == _JSON_TYPES)
                    if valid:
                        search_input(query['containerid'][len('100103type=60&q='):], 1)
                elif parts.path == '/statuses/extend':
                    valid = (valid and set(query) == {'id'}
                             and re.fullmatch(r'[0-9]{1,32}', query['id']) is not None
                             and maximum == MAX_LONG_BYTES and media_types == _JSON_TYPES)
                else:
                    valid = False
                valid = valid and path == parts.path + '?' + urlencode(pairs)
            else:
                valid = False
            if not valid:
                raise ValueError
        except (TypeError, ValueError, SearchHTTPError):
            self._budget.fail('target')

    def _exchange(self, host, path, maximum, media_types, *, visitor=False):
        self.check()
        self._route(host, path, maximum, media_types, visitor)
        self._budget.charge(request=True)
        deadline = min(self._budget.deadline, time.monotonic() + MAX_REQUEST_SECONDS)
        connection = raw = None
        def active():
            self._budget.check()
            if time.monotonic() >= deadline:
                self._budget.fail('budget')
        try:
            try:
                with self._lease('weibo', self._identity):
                    active()
                    try:
                        addresses = wire._addresses(host, self._budget.stopped, deadline)
                    except Exception:
                        self._budget.fail('boundary')
                    active()
                    try:
                        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                        context.load_default_certs()
                        context.minimum_version = ssl.TLSVersion.TLSv1_2
                        if (not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED
                                or context.minimum_version < ssl.TLSVersion.TLSv1_2):
                            raise ValueError
                    except Exception:
                        self._budget.fail('boundary')
                    connection = _Connection(host, addresses, context, self._budget, deadline)
                    connection.connect()
                    active()
                    headers = {'User-Agent': _UA, 'Accept': ', '.join(sorted(media_types)),
                               'Referer': 'https://m.weibo.cn/', 'Accept-Encoding': 'identity',
                               'Connection': 'close'}
                    if host == 'm.weibo.cn' and self._cookie:
                        headers['Cookie'] = self._cookie
                    connection.putrequest('GET', path, skip_accept_encoding=True)
                    for name, value in headers.items():
                        active()
                        connection.putheader(name, value)
                    connection.endheaders()
                    active()
                    raw = connection.getresponse()
                    active()
                    pairs = raw.getheaders()
                    if len(pairs) > 64 or sum(len(k)+len(v)+4 for k, v in pairs) > 16384:
                        self._budget.fail('budget')
                    seen = set()
                    for name, value in pairs:
                        key = name.lower()
                        if (not _TOKEN.fullmatch(name)
                                or any(ord(c) < 32 or ord(c) > 126 for c in value)
                                or key in seen and key in {'content-type', 'content-length',
                                    'content-encoding', 'transfer-encoding', 'location'}):
                            self._budget.fail('boundary')
                        seen.add(key)
                    if 300 <= raw.status < 400:
                        raise SearchHTTPError('redirect')
                    if raw.status != 200:
                        raise SearchHTTPError('network')
                    try:
                        response = wire.DownloadResponse(connection, raw, self._budget.stopped, deadline)
                    except Exception:
                        self._budget.fail('boundary')
                    content_type = response.headers.get('content-type', '')
                    mime, _, parameters = content_type.partition(';')
                    if mime.strip().lower() not in media_types:
                        raise SearchHTTPError('parse_changed')
                    charset = re.search(r'(?:^|;)\s*charset\s*=\s*["\']?([^;"\' ]+)', parameters, re.I)
                    if charset and charset.group(1).lower() not in {'utf-8', 'utf8'}:
                        raise SearchHTTPError('parse_changed')
                    if response.content_length is not None and response.content_length > maximum:
                        self._budget.fail('budget')
                    body = bytearray()
                    for chunk in response.iter_content(16384):
                        active()
                        self._budget.charge(size=len(chunk))
                        if len(chunk) > maximum - len(body):
                            self._budget.fail('budget')
                        body.extend(chunk)
                    active()
                # The lease's exit check has completed before data is accepted.
                self.check()
                return bytes(body)
            except SearchHTTPError:
                raise
            except (ssl.SSLError, ssl.CertificateError):
                self._budget.fail('boundary')
            except (OSError, http.client.HTTPException, wire.DownloadHTTPError):
                active()
                raise SearchHTTPError('network') from None
            except Exception:
                self._budget.fail('identity')
        finally:
            failed = False
            stop = getattr(connection, '_download_watch_stop', None)
            if stop is not None:
                try:
                    stop.set()
                except BaseException:
                    failed = True
            for resource in (raw, connection):
                if resource is not None:
                    try:
                        resource.close()
                    except BaseException:
                        failed = True
            if failed:
                self._budget.fail('cleanup')

    def visitor_cookie(self):
        self.check()
        if self._identity.value or self._visitor_attempted:
            self._budget.fail('target')
        self._visitor_attempted = True
        path = '/visitor/genvisitor2?' + urlencode({'cb': 'visitor_callback',
            'from': 'weibo', 'tid': '', 'return_url': 'https://m.weibo.cn/'})
        try:
            body = self._exchange(_VISITOR_HOST, path, MAX_VISITOR_BYTES, _VISITOR_TYPES, visitor=True)
            text = body.decode('utf-8', errors='strict')
            match = re.fullmatch(r'\s*visitor_callback\((.*)\)\s*;?\s*', text, re.DOTALL)
            if match is None:
                raise SearchHTTPError('parse_changed')
            document = _json(match.group(1).encode('utf-8'), self._budget)
            data = _mapping(document.get('data'))
            sub, subp = data.get('sub'), data.get('subp', '')
            if subp is None:
                subp = ''
            if (type(sub) is not str or not _TICKET.fullmatch(sub)
                    or type(subp) is not str or subp and not _TICKET.fullmatch(subp)):
                raise SearchHTTPError('parse_changed')
            self.check()
            self._cookie = f'SUB={sub}; SUBP={subp}'
            return self._cookie
        except (UnicodeError, SearchHTTPError):
            self.check()
            return ''

    def get(self, url, *, params=None):
        self.check()
        if type(url) is not str:
            self._budget.fail('target')
        if url == _SEARCH:
            if (type(params) is not dict or len(params) != 3
                    or set(params) != {'containerid', 'page_type', 'page'}
                    or type(params['page_type']) is not str or params['page_type'] != 'searchall'
                    or type(params['page']) is not int
                    or not 1 <= params['page'] <= 5 or type(params['containerid']) is not str
                    or not params['containerid'].startswith('100103type=60&q=')):
                self._budget.fail('target')
            try:
                search_input(params['containerid'][len('100103type=60&q='):], 1)
            except SearchHTTPError:
                self._budget.fail('target')
            path = '/api/container/getIndex?' + urlencode(params)
            body = self._exchange('m.weibo.cn', path, MAX_PAGE_BYTES, _JSON_TYPES)
            document = _search_document(_json(body, self._budget))
        else:
            if len(url) > len(_EXTEND) + 36:
                self._budget.fail('target')
            try:
                parts = urlsplit(url)
                pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
                valid = (type(url) is str and len(url) <= len(_EXTEND) + 36
                         and parts.scheme == 'https' and parts.netloc == 'm.weibo.cn'
                         and parts.path == '/statuses/extend' and not parts.fragment
                         and params is None and len(pairs) == 1 and pairs[0][0] == 'id'
                         and re.fullmatch(r'[0-9]{1,32}', pairs[0][1]) is not None
                         and url == _EXTEND + '?id=' + pairs[0][1])
            except (TypeError, ValueError):
                valid = False
            if not valid:
                self._budget.fail('target')
            body = self._exchange('m.weibo.cn', '/statuses/extend?' + urlencode(pairs),
                                  MAX_LONG_BYTES, _JSON_TYPES)
            document = _json(body, self._budget)
            if type(document.get('ok')) is not int:
                raise SearchHTTPError('parse_changed')
            if document['ok'] != 1:
                raise SearchHTTPError('blocked')
            data = _mapping(document.get('data'))
            if type(data.get('longTextContent')) is not str:
                raise SearchHTTPError('parse_changed')
        self.check()
        return _Response(document)
