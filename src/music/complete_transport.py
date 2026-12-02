"""Guest-only metadata transport, independent of scraper sessions and credentials.

Only the existing HTTPS metadata routes below are accepted. There is no cookie
jar, proxy, redirect, retry, media request or filesystem persistence. Public DNS
pinning and original-host TLS reuse the audited low-level socket implementation;
the shared module's download policy/API is deliberately not used.
"""
from __future__ import annotations

import json
import math
import re
import ssl
import threading
import time
from urllib.parse import urlencode, urlsplit

from toolbox.quark import download_http as wire

MAX_BODY_BYTES = 2 * 1024**2
MAX_TOTAL_BYTES = 8 * 1024**2
MAX_REQUESTS = 64
MAX_SECONDS = 60
_REFERERS = {'c.y.qq.com': 'https://y.qq.com/',
             'music.163.com': 'https://music.163.com/',
             'www.kuwo.cn': 'https://www.kuwo.cn/',
             '5sing.kugou.com': 'https://5sing.kugou.com/'}


class MetadataHTTPError(ValueError):
    def __init__(self, code='unavailable', message='歌曲元数据请求未能安全完成'):
        self.code = code
        super().__init__(message)


class MetadataCancelled(MetadataHTTPError):
    def __init__(self):
        super().__init__('cancelled', '匹配已取消，已完成结果保留')


class Budget:
    """One invocation's cumulative, sticky limits, including failed attempts."""
    def __init__(self, cancelled=None, *, clock=time.monotonic):
        self.cancelled, self.clock = cancelled, clock
        self.deadline = clock() + MAX_SECONDS
        self.requests = self.received = 0
        self.failure = ''
        self.was_cancelled = False
        self.lock = threading.RLock()

    def check(self):
        with self.lock:
            if not self.was_cancelled and self.cancelled is not None:
                try:
                    self.was_cancelled = bool(self.cancelled())
                except Exception:
                    self.was_cancelled = True
            if self.was_cancelled:
                raise MetadataCancelled()
            if not self.failure and self.clock() >= self.deadline:
                self.failure = '歌曲匹配已达到本轮总时间预算，可继续处理剩余歌曲'
            if self.failure:
                raise MetadataHTTPError('limited', self.failure)

    def charge(self, *, received=0, request=False):
        with self.lock:
            self.check()
            if type(received) is not int or received < 0 or type(request) is not bool:
                raise MetadataHTTPError('invalid_input', '元数据预算参数无效')
            self.requests += int(request)
            self.received += received
            if self.requests > MAX_REQUESTS or self.received > MAX_TOTAL_BYTES:
                self.failure = '歌曲匹配已达到本轮累计请求预算，可继续处理剩余歌曲'
                raise MetadataHTTPError('limited', self.failure)


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _keyword(value):
    return (type(value) is str and 0 < len(value) <= 1000
            and not any(ord(c) < 32 or ord(c) == 127 for c in value))


def _fields(actual, expected):
    return type(actual) is dict and set(actual) == set(expected) and all(
        type(actual[k]) is type(v) and actual[k] == v for k, v in expected.items())


def target(method, url, params=None, data=None):
    """Validate exact route, parameter names, value types and bounded identities."""
    try:
        if type(method) is not str or type(url) is not str:
            raise ValueError
        parts = urlsplit(url)
        host = parts.hostname or ''
        wire._target(url, wire._Policy(host, frozenset(), ''))
        if host not in _REFERERS or parts.query or parts.fragment:
            raise ValueError
        params = {} if params is None else params
        data = {} if data is None else data
        if type(params) is not dict or type(data) is not dict:
            raise ValueError
        p = parts.path
        valid = False
        kind = 'json'
        if method == 'GET' and not data and host == 'c.y.qq.com':
            if p == '/soso/fcgi-bin/client_search_cp' and set(params) == {'w','format','p','n','type'}:
                valid = (_keyword(params['w']) and params['format'] == 'json'
                         and _integer(params['p'],1,10) and _integer(params['n'],1,20)
                         and type(params['type']) is int and params['type'] == 0)
            elif p == '/v8/fcg-bin/fcg_play_single_song.fcg' and set(params) == {'songmid','format'}:
                valid = (type(params['songmid']) is str and re.fullmatch(r'[A-Za-z0-9]{8,64}',params['songmid'])
                         and params['format'] == 'json')
        elif host == 'music.163.com':
            if method == 'POST' and p == '/api/search/get' and not params and set(data) == {'s','type','offset','limit'}:
                valid = (_keyword(data['s']) and type(data['type']) is int and data['type'] == 1
                         and _integer(data['offset'],0,180) and _integer(data['limit'],1,20))
            elif method == 'GET' and p == '/api/song/detail' and not data and set(params) == {'ids'}:
                valid = type(params['ids']) is str and re.fullmatch(r'\[[1-9][0-9]{0,19}\]',params['ids'])
        elif method == 'GET' and not data and host == 'www.kuwo.cn' and p == '/search/searchMusicBykeyWord':
            fixed = {'vipver':1,'client':'kt','ft':'music','cluster':0,'strategy':2012,
                     'encoding':'utf8','rformat':'json','mobi':1,'issubtitle':1,'show_copyright_off':1}
            valid = (set(params) == set(fixed)|{'pn','rn','all'}
                     and _fields({k:params[k] for k in fixed},fixed)
                     and _integer(params['pn'],0,180) and _integer(params['rn'],1,20)
                     and _keyword(params['all']))
        elif method == 'GET' and host == '5sing.kugou.com' and not params and not data:
            valid = bool(re.fullmatch(r'/(yc|fc|bz)/[1-9][0-9]{0,19}\.html',p))
            kind = 'html'
        if not valid:
            raise ValueError
        path = p + ('?' + urlencode(params) if params else '')
        body = urlencode(data).encode('ascii') if data else b''
        if len(path) > 8192 or len(body) > 8192:
            raise ValueError
        return host, path, body, kind
    except Exception:
        raise MetadataHTTPError('invalid_target','歌曲元数据目标或参数不在受控范围') from None


def decode_json(data, check):
    """Bound containers before allocation; reject duplicate keys and nonfinite JSON."""
    depth = separators = 0
    quoted = escaped = False
    for index, byte in enumerate(data):
        if index % 8192 == 0:
            check()
        if quoted:
            if escaped: escaped = False
            elif byte == 92: escaped = True
            elif byte == 34: quoted = False
        elif byte == 34: quoted = True
        elif byte in (91,123):
            depth += 1
            if depth > 20: raise MetadataHTTPError('parse_changed','元数据结构超过解析预算')
        elif byte in (93,125): depth -= 1
        elif byte in (44,58):
            separators += 1
            if separators > 20000: raise MetadataHTTPError('parse_changed','元数据项目超过解析预算')
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result: raise ValueError
            result[key] = value
        return result
    def constant(_value): raise ValueError
    try:
        result = json.loads(data.decode('utf-8-sig'),object_pairs_hook=pairs,parse_constant=constant)
        if type(result) is not dict: raise ValueError
        pending, count = [result], 0
        while pending:
            value = pending.pop()
            count += 1
            if count % 512 == 0: check()
            if count > 20000: raise ValueError
            if type(value) is dict: pending.extend(value.values())
            elif type(value) is list: pending.extend(value)
            elif type(value) is float and not math.isfinite(value): raise ValueError
            elif type(value) is int and value.bit_length() > 128: raise ValueError
        check()
        return result
    except MetadataHTTPError:
        raise
    except Exception:
        raise MetadataHTTPError('parse_changed','平台元数据响应结构无法核实') from None


class Client:
    def request(self, method, url, *, budget, params=None, data=None):
        budget.check()
        host, path, body, kind = target(method,url,params,data)
        budget.charge(request=True)
        return self._exchange(method,host,path,body,kind,budget)

    def _exchange(self, method, host, path, body, kind, budget):
        connection = raw = None
        deadline = min(budget.deadline, time.monotonic()+20)
        def stopped():
            try:
                budget.check()
                return time.monotonic() >= deadline
            except Exception:
                return True
        try:
            addresses = wire._addresses(host,stopped,deadline)
            # Unlike create_default_context(), this does not activate SSLKEYLOGFILE.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            connection = wire._PinnedHTTPSConnection(host,addresses,
                min(10,max(.01,deadline-time.monotonic())),context,stopped,deadline)
            connection.connect()
            connection._download_socket = connection.sock
            wire._watch_transfer(connection,stopped,deadline)
            connection.putrequest(method,path,skip_accept_encoding=True)
            headers = {'User-Agent':'Mozilla/5.0','Accept':'text/html' if kind == 'html' else 'application/json',
                       'Referer':_REFERERS[host],'Accept-Encoding':'identity','Connection':'close'}
            if method == 'POST':
                headers.update({'Content-Type':'application/x-www-form-urlencoded',
                                'Content-Length':str(len(body)),'X-Requested-With':'XMLHttpRequest'})
            for key, value in headers.items(): connection.putheader(key,value)
            connection.endheaders(body)
            raw = connection.getresponse()
            budget.check()
            pairs = raw.getheaders()
            if (len(pairs)>64 or sum(len(k)+len(v)+4 for k,v in pairs)>16384
                    or any(sum(k.lower()==name for k,_ in pairs)>1
                           for name in ('content-type','content-encoding'))):
                raise MetadataHTTPError('parse_changed','元数据响应头不符合安全策略')
            response = wire.DownloadResponse(connection,raw,stopped,deadline)
            if response.status_code != 200:
                raise MetadataHTTPError('unavailable','平台拒绝访问或要求重定向，未继续请求')
            expected = {'text/html'} if kind == 'html' else {
                'application/json','text/json','text/javascript','application/javascript','text/plain'}
            if response.headers.get('content-type','').split(';',1)[0].strip().lower() not in expected:
                raise MetadataHTTPError('parse_changed','元数据响应类型无法核实')
            if response.content_length is not None and response.content_length>MAX_BODY_BYTES:
                raise MetadataHTTPError('response_limited','单次元数据响应超过大小预算')
            result = bytearray()
            for chunk in response.iter_content(16384):
                budget.charge(received=len(chunk))
                if len(result)+len(chunk)>MAX_BODY_BYTES:
                    raise MetadataHTTPError('response_limited','单次元数据响应超过大小预算')
                result.extend(chunk)
            budget.check()
            return bytes(result)
        except MetadataHTTPError:
            raise
        except Exception:
            budget.check()
            raise MetadataHTTPError() from None
        finally:
            wire._close_transport(connection,raw)
