"""Fixed AcFun playback/posts transport; no account storage or ambient proxy.

Only the caller's in-memory Cookie can reach the one fixed HTTPS page host.
The transport owns its connection and never follows redirects or stores tickets.
"""
from __future__ import annotations

import re
import ssl
import threading
import time
from urllib.parse import urlencode

from toolbox.quark import download_http as wire

_HOST = 'www.acfun.cn'
_USER_AGENT = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
               '(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36')
MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_POSTS_PAGE_BYTES = 1024 * 1024
MAX_SECONDS = 30.0
MAX_STAGE_SECONDS = 10.0
_SLOTS = threading.BoundedSemaphore(2)
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_CRITICAL_HEADERS = frozenset({
    'content-type', 'content-encoding', 'content-length', 'transfer-encoding',
    'content-range', 'location',
})
_FAILURE = 'AcFun 作品页请求未能安全完成'
_POSTS_FAILURE = 'AcFun 主页请求未能安全完成'


class _Budget:
    def __init__(self):
        self.deadline = time.monotonic() + MAX_SECONDS
        self.stage_end = self.deadline

    def stopped(self):
        return time.monotonic() >= min(self.deadline, self.stage_end)

    def check(self):
        if self.stopped():
            raise RuntimeError(_FAILURE)

    def stage(self):
        now = time.monotonic()
        if now >= min(self.deadline, self.stage_end):
            raise RuntimeError(_FAILURE)
        self.stage_end = min(self.deadline, now + MAX_STAGE_SECONDS)


def _headers(raw):
    pairs = raw.getheaders()
    if (len(pairs) > 64
            or any(type(key) is not str or type(value) is not str for key, value in pairs)
            or sum(len(key) + len(value) + 4 for key, value in pairs) > 16384):
        raise RuntimeError(_FAILURE)
    headers = {}
    for key, value in pairs:
        lower = key.lower()
        if (not _TOKEN.fullmatch(key)
                or any(ord(char) < 32 or ord(char) > 126 for char in value)
                or (lower in headers and lower in _CRITICAL_HEADERS)):
            raise RuntimeError(_FAILURE)
        headers[lower] = value
    if 'content-range' in headers:
        raise RuntimeError(_FAILURE)
    return headers


def _close_owned_transport(connection, raw):
    # The shared wire helper suppresses close errors. This owner must refuse
    # success after any close failure and still attempt every owned resource.
    sockets = (getattr(connection, '_download_socket', None),
               getattr(connection, 'sock', None))
    stopped = getattr(connection, '_download_watch_stop', None)
    failed = False
    if stopped is not None:
        try:
            stopped.set()
        except Exception:
            failed = True
    seen = set()
    for resource in (raw, connection, *sockets):
        if resource is not None and id(resource) not in seen:
            seen.add(id(resource))
            try:
                resource.close()
            except Exception:
                failed = True
    if failed:
        raise RuntimeError(_FAILURE) from None


def fetch_play_page(ac_id, cookie='') -> bytes:
    """Return at most 4 MiB from GET /v/ac<ID> on the fixed AcFun host."""
    return _fetch_page(ac_id, cookie)


def fetch_posts_page(uid, cursor='', cookie='') -> bytes:
    """Return at most 1 MiB of JSON from one fixed user-dynamics route."""
    # None is the internal playback discriminator, never a valid posts cursor.
    if type(cursor) is not str:
        raise RuntimeError(_POSTS_FAILURE) from None
    return _fetch_page(uid, cookie, cursor=cursor)


def _fetch_page(ac_id, cookie='', *, cursor=None) -> bytes:
    posts = cursor is not None
    failure = _POSTS_FAILURE if posts else _FAILURE
    max_bytes = MAX_POSTS_PAGE_BYTES if posts else MAX_PAGE_BYTES
    content_type = 'application/json' if posts else 'text/html'
    connection = raw = None
    acquired = False
    try:
        if type(ac_id) is int:
            ac_id = str(ac_id)
        if (type(ac_id) is not str or re.fullmatch(r'[0-9]{1,20}', ac_id) is None
                or type(cookie) is not str or len(cookie) > 16384
                or any(ord(char) < 32 or ord(char) > 126 for char in cookie)
                or (posts and (type(cursor) is not str or len(cursor) > 2048
                    or any(ord(char) < 32 or ord(char) > 126 for char in cursor)))):
            raise RuntimeError(failure)
        if posts:
            referer_path = '/u/' + ac_id
            path = referer_path + '/dynamics'
            if cursor:
                path += '?' + urlencode({'pcursor': cursor})
        else:
            path = referer_path = '/v/ac' + ac_id
        if not _SLOTS.acquire(blocking=False):
            raise RuntimeError(failure)
        acquired = True
        budget = _Budget()
        # DNS, CA setup and pinned TCP/TLS share the first stage. Native calls
        # remain cooperative; the socket timeout bounds TCP/TLS once started.
        budget.stage()
        addresses = wire._addresses(_HOST, budget.stopped, budget.deadline)
        budget.check()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        budget.check()
        connection = wire._PinnedHTTPSConnection(
            _HOST, addresses, max(.001, min(MAX_STAGE_SECONDS,
                budget.stage_end - time.monotonic())), context,
            budget.stopped, budget.deadline)
        connection.connect()
        budget.check()
        connection._download_socket = connection.sock
        connection._download_socket.settimeout(max(.001, min(MAX_STAGE_SECONDS,
            budget.deadline - time.monotonic())))
        budget.stage()
        wire._watch_transfer(connection, budget.stopped, budget.deadline)
        connection.putrequest('GET', path, skip_accept_encoding=True)
        headers = {
            'User-Agent': _USER_AGENT, 'Referer': 'https://' + _HOST + referer_path,
            'Accept': content_type, 'Accept-Encoding': 'identity', 'Connection': 'close',
        }
        if posts:
            headers['X-Requested-With'] = 'XMLHttpRequest'
        if cookie:
            headers['Cookie'] = cookie
        for key, value in headers.items():
            budget.check()
            connection.putheader(key, value)
        budget.check()
        connection.endheaders()
        raw = connection.getresponse()
        budget.check()
        checked_headers = _headers(raw)
        response = wire.DownloadResponse(connection, raw, budget.stopped, budget.deadline)
        if (type(response.status_code) is not int or response.status_code != 200
                or checked_headers.get('content-type', '').split(';', 1)[0].strip().lower() != content_type
                or (response.content_length is not None and response.content_length > max_bytes)):
            raise RuntimeError(failure)
        budget.stage()
        body = bytearray()
        for chunk in response.iter_content(16384):
            budget.check()
            if len(chunk) > max_bytes - len(body):
                raise RuntimeError(failure)
            body.extend(chunk)
        budget.check()
        return bytes(body)
    except Exception:
        raise RuntimeError(failure) from None
    finally:
        try:
            _close_owned_transport(connection, raw)
        except Exception:
            raise RuntimeError(failure) from None
        finally:
            if acquired:
                _SLOTS.release()
