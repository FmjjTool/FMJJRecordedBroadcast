"""Statistics-only bounded POST, using the existing pinned public TLS wire.

No redirects, cookie jar, environment proxy, or automatic credential retry.
Only the exact existing analytics route may receive its request password.
"""
from __future__ import annotations

import json
import math
import ssl
import time
from urllib.parse import urlsplit

from toolbox.quark import download_http as wire

URL = 'https://mandisa.wiki/api/internal/analytics'
MAX_BODY = 1024 * 1024
MAX_REQUEST = 4096


class AnalyticsHTTPError(ValueError):
    def __init__(self, message='统计请求未能安全完成', *, code='transport', stop_batch=True):
        super().__init__(message)
        self.code, self.stop_batch = code, stop_batch


def target(url):
    if type(url) is not str or url != URL:
        raise AnalyticsHTTPError('统计接口地址未通过安全校验', code='target')
    parts = urlsplit(url)
    return parts.hostname, parts.path


def decode(raw):
    if type(raw) is not bytes or len(raw) > MAX_BODY:
        raise AnalyticsHTTPError('统计响应超过大小预算', code='parse')
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError
            result[key] = value
        return result
    try:
        # Bound nesting before entering the recursive JSON decoder.
        text = raw.decode('utf-8')
        quoted = escaped = False
        depth = 0
        for char in text:
            if quoted:
                if escaped: escaped = False
                elif char == '\\': escaped = True
                elif char == '"': quoted = False
            elif char == '"': quoted = True
            elif char in '[{':
                depth += 1
                if depth > 16: raise ValueError
            elif char in ']}': depth -= 1
        value = json.loads(text, object_pairs_hook=pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        pending, count = [(value, 0)], 0
        while pending:
            item, level = pending.pop(); count += 1
            if level > 16 or count > 20000: raise ValueError
            kind = type(item)
            if kind is dict: pending.extend((child, level+1) for child in item.values())
            elif kind is list: pending.extend((child, level+1) for child in item)
            elif kind is float and not math.isfinite(item): raise ValueError
            elif kind is int and item.bit_length() > 64: raise ValueError
        if type(value) is not dict: raise ValueError
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise AnalyticsHTTPError('统计响应格式已变化，未保存本次数据', code='parse') from None


def post(url, body, timeout=20.0, *, cancelled=None):
    host, path = target(url)
    if type(body) is not dict or type(timeout) not in (int, float) or not .1 <= timeout <= 60:
        raise AnalyticsHTTPError('统计请求参数无效', code='input')
    try:
        data = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    except (ValueError, TypeError, UnicodeError):
        raise AnalyticsHTTPError('统计请求参数无效', code='input') from None
    if len(data) > MAX_REQUEST:
        raise AnalyticsHTTPError('统计请求正文超过大小预算', code='input')
    deadline = time.monotonic() + timeout
    connection = raw = None
    try:
        wire._check_active(cancelled, deadline)
        addresses = wire._addresses(host, cancelled, deadline)
        context = ssl.create_default_context()
        connection = wire._PinnedHTTPSConnection(host, addresses,
            min(10., max(.01, deadline-time.monotonic())), context, cancelled, deadline)
        connection.connect()
        connection._download_socket = connection.sock
        wire._watch_transfer(connection, cancelled, deadline)
        connection.putrequest('POST', path, skip_accept_encoding=True)
        headers = {'Content-Type':'application/json', 'Accept':'application/json',
                   'User-Agent':'FengMingToolbox-Analytics/1.0',
                   'Accept-Encoding':'identity', 'Connection':'close',
                   'Content-Length':str(len(data))}
        for key, value in headers.items(): connection.putheader(key, value)
        connection.endheaders(data)
        raw = connection.getresponse()
        pairs = raw.getheaders()
        if (len(pairs) > 100 or sum(len(k)+len(v) for k,v in pairs) > 32768
                or len([k for k,_ in pairs if k.lower() == 'content-type']) != 1):
            raise AnalyticsHTTPError('统计响应头无效', code='parse')
        response = wire.DownloadResponse(connection, raw, cancelled, deadline)
        status = response.status_code
        if status != 200:
            message = ('需要验证访问权限，已停止后续查询' if status in (401,403)
                       else '请求过于频繁，已停止后续查询' if status == 429
                       else '统计接口拒绝跳转' if status in (301,302,303,307,308)
                       else '统计接口暂时不可用')
            raise AnalyticsHTTPError(message, code='http_'+str(status),
                                     stop_batch=status != 400)
        if response.headers.get('content-type', '').split(';',1)[0].strip().lower() not in ('application/json','text/json'):
            raise AnalyticsHTTPError('统计响应类型无效', code='parse')
        if response.content_length is not None and response.content_length > MAX_BODY:
            raise AnalyticsHTTPError('统计响应超过大小预算', code='parse')
        data = bytearray()
        for chunk in response.iter_content(65536):
            data.extend(chunk)
            if len(data) > MAX_BODY:
                raise AnalyticsHTTPError('统计响应超过大小预算', code='parse')
        wire._check_active(cancelled, deadline)
        return decode(bytes(data))
    except AnalyticsHTTPError: raise
    except Exception:
        if cancelled is not None and cancelled():
            raise AnalyticsHTTPError('已取消查询，已核对的数据保留', code='cancelled') from None
        raise AnalyticsHTTPError() from None
    finally:
        wire._close_transport(connection, raw)
