"""Bounded, read-only transport for Douyin's self, profile and user-post routes.

Credentials and optional guest tickets live only in this single operation.
The direct pinned TLS connection never consults proxies or follows redirects.
No browser, authentication storage, application configuration or Qt is used.
"""
from __future__ import annotations

import json
import math
import re
import ssl
import threading
import time
from http.cookies import SimpleCookie
from urllib.parse import urlencode

from toolbox.quark import download_http as wire

_HOST = 'www.douyin.com'
_SHARE_HOST = 'www.iesdouyin.com'
_SHARE = '/web/api/v2/user/info/'
_SELF = '/aweme/v1/web/user/profile/self/'
_PROFILE = '/aweme/v1/web/user/profile/other/'
_POSTS = '/aweme/v1/web/aweme/post/'
MAX_REQUEST_SECONDS = 20.0
MAX_SECONDS = 1800.0
MAX_REQUESTS = 5004
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_SELF_BYTES = 256 * 1024
MAX_PROFILE_BYTES = 1024 * 1024
MAX_POST_BYTES = 4 * 1024 * 1024
_SLOTS = threading.BoundedSemaphore(4)
_SEC_UID = re.compile(r'[A-Za-z0-9._-]{1,256}\Z')
_DIGITS = re.compile(r'[0-9]{1,30}\Z')
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}\Z")
_SIGNATURE = re.compile(r'[A-Za-z0-9._~+/=-]{1,4096}\Z')


class PostsHTTPError(ValueError):
    """Local fixed diagnostic; never include a response, URL or credential."""

    def __init__(self, message='Douyin request failed', *, blocked=False):
        super().__init__(message)
        self.blocked = blocked


class PostsCancelled(PostsHTTPError):
    """An explicit, sticky user cancellation, distinct from failed checks."""


class _Transient(PostsHTTPError):
    pass


class _Budget:
    def __init__(self, cancelled):
        self.cancelled = cancelled
        self.deadline = time.monotonic() + MAX_SECONDS
        self.failure = None
        self.requests = 0
        self.body_bytes = 0
        self.lock = threading.RLock()

    def check(self):
        with self.lock:
            if self.failure is None:
                if time.monotonic() >= self.deadline:
                    self.failure = 'budget'
                elif self.cancelled is not None:
                    try:
                        if self.cancelled():
                            self.failure = 'cancelled'
                    except Exception:
                        # An identity-getter failure is not a request for partials.
                        self.failure = 'check'
            if self.failure == 'cancelled':
                raise PostsCancelled('Douyin collection cancelled')
            if self.failure is not None:
                raise PostsHTTPError('Douyin operation stopped')

    def stopped(self):
        try:
            self.check()
            return False
        except PostsHTTPError:
            return True

    def request(self):
        self.check()
        with self.lock:
            if self.requests >= MAX_REQUESTS:
                self.failure = 'budget'
                raise PostsHTTPError('Douyin request budget exceeded')
            self.requests += 1
        return min(self.deadline, time.monotonic() + MAX_REQUEST_SECONDS)

    def consume(self, size):
        self.check()
        with self.lock:
            if size > MAX_TOTAL_BYTES - self.body_bytes:
                self.failure = 'budget'
                raise PostsHTTPError('Douyin response budget exceeded')
            self.body_bytes += size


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
            if depth > 32:
                raise PostsHTTPError('Douyin response structure exceeded budget')
        elif byte in (93, 125):
            depth -= 1
        elif byte in (44, 58):
            separators += 1
            if separators > 131072:
                raise PostsHTTPError('Douyin response structure exceeded budget')

    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise PostsHTTPError('Duplicate Douyin response field')
            result[key] = value
        return result

    def integer(value):
        if len(value) > 40:
            raise PostsHTTPError('Douyin response number exceeded budget')
        return int(value)

    def number(value):
        result = float(value)
        if not math.isfinite(result):
            raise PostsHTTPError('Invalid Douyin response number')
        return result

    def constant(_value):
        raise PostsHTTPError('Invalid Douyin response number')

    try:
        result = json.loads(content.decode('utf-8-sig'), object_pairs_hook=pairs,
                            parse_int=integer, parse_float=number, parse_constant=constant)
    except (ValueError, UnicodeError, RecursionError):
        raise PostsHTTPError('Invalid Douyin response structure') from None
    budget.check()
    if type(result) is not dict:
        raise PostsHTTPError('Invalid Douyin response structure')
    return result


def _headers(raw):
    pairs = raw.getheaders()
    if (len(pairs) > 64
            or any(type(k) is not str or type(v) is not str for k, v in pairs)
            or sum(len(k) + len(v) + 4 for k, v in pairs) > 16384):
        raise PostsHTTPError('Invalid Douyin response headers')
    seen = set()
    for key, value in pairs:
        lower = key.lower()
        if (not _TOKEN.fullmatch(key)
                or any(ord(ch) < 32 or ord(ch) > 126 for ch in value)
                or (lower in seen and lower in {'content-type', 'content-encoding',
                    'content-length', 'transfer-encoding', 'content-range', 'location'})):
            raise PostsHTTPError('Invalid Douyin response headers')
        seen.add(lower)
    return pairs


def _guest_cookie(pairs):
    values = [value for key, value in pairs if key.lower() == 'set-cookie']
    if len(values) > 32 or sum(map(len, values)) > 8192:
        raise PostsHTTPError('Douyin guest ticket budget exceeded')
    cookies = {}
    for value in values:
        if len(value) > 2048 or value.count(';') > 12:
            raise PostsHTTPError('Invalid Douyin guest ticket')
        parsed = SimpleCookie()
        try:
            parsed.load(value)
        except Exception:
            raise PostsHTTPError('Invalid Douyin guest ticket') from None
        if len(parsed) != 1:
            raise PostsHTTPError('Invalid Douyin guest ticket')
        for name, morsel in parsed.items():
            domain = morsel['domain'].lower()
            if domain.startswith('.'):
                domain = domain[1:]
            # Domain cookies are narrowed to the one fixed HTTPS host; no jar.
            # Missing Secure is safe here because no HTTP route can be opened.
            if (not _TOKEN.fullmatch(name) or name in cookies
                    or domain not in ('', _HOST, 'douyin.com')
                    or morsel['path'] not in ('', '/')
                    or not 0 < len(morsel.value) <= 1024
                    or any(ord(ch) < 33 or ord(ch) > 126 or ch in '";,\\'
                           for ch in morsel.value)):
                raise PostsHTTPError('Invalid Douyin guest ticket')
            cookies[name] = morsel.value
    return '; '.join(name + '=' + value for name, value in cookies.items())


def _identity(payload):
    if type(payload.get('status_code')) is not int or payload['status_code'] != 0:
        raise PostsHTTPError('Douyin login not confirmed')
    user = payload.get('user')
    if type(user) is not dict:
        raise PostsHTTPError('Douyin login not confirmed')
    result = []
    uid = None
    for field in ('uid', 'uid_str'):
        if field not in user:
            continue
        value = user[field]
        if type(value) is int:
            value = str(value)
        if type(value) is not str or not _DIGITS.fullmatch(value) or int(value) == 0:
            raise PostsHTTPError('Invalid Douyin login identity')
        value = str(int(value))
        if uid is not None and uid != value:
            raise PostsHTTPError('Inconsistent Douyin login identity')
        uid = value
    if uid is not None:
        result.append(('uid', uid))
    if 'sec_uid' in user:
        value = user['sec_uid']
        if type(value) is not str or not _SEC_UID.fullmatch(value):
            raise PostsHTTPError('Invalid Douyin login identity')
        result.append(('sec_uid', value))
    if not result:
        raise PostsHTTPError('Douyin login not confirmed')
    return tuple(result)


class PostsSession:
    """One bounded read operation; routes and signing inputs are not caller URLs."""

    def __init__(self, cookie, *, user_agent, cancelled=None, signer):
        if (type(cookie) is not str or len(cookie) > 16384
                or (cookie and not cookie.strip())
                or any(ord(ch) < 32 or ord(ch) > 126 for ch in cookie)
                or type(user_agent) is not str or not 0 < len(user_agent) <= 1024
                or any(ord(ch) < 32 or ord(ch) > 126 for ch in user_agent)
                or not callable(signer)
                or (cancelled is not None and not callable(cancelled))):
            raise PostsHTTPError('Invalid Douyin request input')
        self._cookie = cookie
        self._managed = bool(cookie)
        self._ua = user_agent
        self._signer = signer
        self._budget = _Budget(cancelled)
        self._entered = False
        self._used = False
        self._bootstrapped = False

    def __enter__(self):
        self._budget.check()
        if self._used or not _SLOTS.acquire(blocking=False):
            raise PostsHTTPError('Douyin request slots unavailable')
        self._used = self._entered = True
        return self

    def __exit__(self, *_args):
        if self._entered:
            self._entered = False
            self._cookie = ''
            _SLOTS.release()

    def _check(self):
        self._budget.check()
        if not self._entered:
            raise PostsHTTPError('Douyin request session is closed')

    def _signed(self, params):
        self._check()
        query = urlencode(params)
        try:
            signature = self._signer(query, self._ua)
        except Exception:
            self._budget.check()
            raise PostsHTTPError('Douyin signing unavailable') from None
        self._budget.check()
        if type(signature) is not str or not _SIGNATURE.fullmatch(signature):
            raise PostsHTTPError('Douyin signing unavailable')
        return query + '&' + urlencode({'a_bogus': signature})

    def _exchange(self, route, query='', *, homepage=False, strict_cleanup=False):
        self._check()
        if ((homepage and (route != '/' or query or self._managed))
                or (not homepage and route not in (_SELF, _PROFILE, _POSTS, _SHARE))
                or (route == _SHARE and self._managed)):
            raise PostsHTTPError('Invalid Douyin request route')
        host = _SHARE_HOST if route == _SHARE else _HOST
        deadline = self._budget.request()
        connection = raw = None
        try:
            addresses = wire._addresses(host, self._budget.stopped, deadline)
            self._budget.check()
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            if time.monotonic() >= deadline:
                raise PostsHTTPError('Douyin request timed out')
            connection = wire._PinnedHTTPSConnection(
                host, addresses, min(5.0, max(.001, (deadline - time.monotonic()) / 2)),
                context, self._budget.stopped, deadline)
            connection.connect()
            self._budget.check()
            if time.monotonic() >= deadline:
                raise PostsHTTPError('Douyin request timed out')
            connection._download_socket = connection.sock
            connection._download_socket.settimeout(min(5.0, max(.01, deadline - time.monotonic())))
            wire._watch_transfer(connection, self._budget.stopped, deadline)
            connection.putrequest('GET', route + ('?' + query if query else ''),
                                  skip_accept_encoding=True)
            headers = {'User-Agent': self._ua, 'Referer': 'https://' + host + '/',
                       'Accept': 'text/html' if homepage else 'application/json',
                       'Accept-Encoding': 'identity', 'Connection': 'close'}
            if host == _HOST and self._cookie:
                headers['Cookie'] = self._cookie
            for key, value in headers.items():
                self._budget.check()
                connection.putheader(key, value)
            self._budget.check()
            connection.endheaders()
            raw = connection.getresponse()
            self._budget.check()
            if time.monotonic() >= deadline:
                raise PostsHTTPError('Douyin request timed out')
            pairs = _headers(raw)
            response = wire.DownloadResponse(connection, raw, self._budget.stopped, deadline)
            if 'content-range' in response.headers:
                raise PostsHTTPError('Unexpected partial Douyin response')
            status = response.status_code
            if type(status) is not int:
                raise PostsHTTPError('Invalid Douyin response status')
            if 500 <= status <= 599:
                raise _Transient('Douyin service temporarily unavailable')
            if status != 200:
                raise PostsHTTPError('Douyin request not accepted', blocked=status == 403)
            if homepage:
                # Bootstrap needs headers only; never prebuffer arbitrary HTML.
                self._cookie = _guest_cookie(pairs)
                return None
            media = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
            if media != 'application/json' and not (media.startswith('application/')
                                                     and media.endswith('+json')):
                raise PostsHTTPError('Invalid Douyin response type', blocked=True)
            cap = {_SELF: MAX_SELF_BYTES, _PROFILE: MAX_PROFILE_BYTES, _SHARE: MAX_PROFILE_BYTES,
                   _POSTS: MAX_POST_BYTES}[route]
            if (response.content_length is not None
                    and response.content_length > min(cap, MAX_TOTAL_BYTES - self._budget.body_bytes)):
                raise PostsHTTPError('Douyin response exceeded budget')
            content = bytearray()
            for chunk in response.iter_content(8192):
                self._budget.check()
                if len(chunk) > cap - len(content):
                    raise PostsHTTPError('Douyin response exceeded budget')
                self._budget.consume(len(chunk))
                content.extend(chunk)
            self._budget.check()
            if not content or b'ArgusSecurityPlugin' in content:
                raise PostsHTTPError('Douyin request blocked', blocked=True)
            return _json(bytes(content), self._budget)
        except wire.DownloadHTTPError as exc:
            self._budget.check()
            if getattr(exc, 'retryable', False):
                raise _Transient('Douyin connection interrupted') from None
            raise PostsHTTPError('Douyin transport check failed') from None
        except (OSError, TimeoutError):
            self._budget.check()
            raise _Transient('Douyin connection unavailable') from None
        except PostsHTTPError:
            raise
        except Exception:
            self._budget.check()
            raise PostsHTTPError('Douyin transport failed') from None
        finally:
            if strict_cleanup:
                failed = False
                try:
                    stopped = getattr(connection, '_download_watch_stop', None)
                    if stopped is not None:
                        stopped.set()
                except Exception:
                    failed = True
                for resource in (raw, connection):
                    if resource is not None:
                        try:
                            resource.close()
                        except Exception:
                            failed = True
                if failed:
                    self._budget.failure = 'check'
                    raise PostsHTTPError('Douyin login cleanup failed') from None
            else:
                wire._close_transport(connection, raw)

    def login_status(self):
        """One short manager probe; publish only after strict transport cleanup."""
        self._check()
        if not self._managed:
            raise PostsHTTPError('Douyin login not configured')
        self._budget.deadline = min(self._budget.deadline, time.monotonic() + 20.0)
        query = self._signed({'device_platform': 'webapp', 'aid': '6383',
                              'version_code': '170808'})
        payload = self._exchange(_SELF, query, strict_cleanup=True)
        self._check()
        if type(payload.get('status_code')) is int and payload['status_code'] == 8:
            return {'ok': False, 'username': ''}
        _identity(payload)
        nickname = payload['user'].get('nickname', '')
        if (type(nickname) is not str or len(nickname) > 256
                or any(ord(ch) < 32 or 127 <= ord(ch) <= 159
                       or 0xD800 <= ord(ch) <= 0xDFFF or ch in '\u2028\u2029'
                       for ch in nickname)):
            raise PostsHTTPError('Invalid Douyin login display name')
        self._check()
        return {'ok': True, 'username': nickname}

    def self_identity(self):
        self._check()
        if not self._managed:
            raise PostsHTTPError('Douyin login not configured')
        query = self._signed({'device_platform': 'webapp', 'aid': '6383',
                              'version_code': '170808'})
        return _identity(self._exchange(_SELF, query))

    def profile(self, sec_uid):
        self._check()
        if type(sec_uid) is not str or not _SEC_UID.fullmatch(sec_uid):
            raise PostsHTTPError('Invalid Douyin profile target')
        query = self._signed({'device_platform': 'webapp', 'aid': '6383',
                              'version_code': '170808', 'sec_user_id': sec_uid,
                              'personal_center_strategy': '1'})
        if not self._managed and not self._bootstrapped:
            self._exchange('/', homepage=True)
            self._bootstrapped = True
        return self._exchange(_PROFILE, query)

    def shared_profile(self, sec_uid):
        """One anonymous share request; no signer, bootstrap or ticket forwarding."""
        self._check()
        if self._managed or type(sec_uid) is not str or not _SEC_UID.fullmatch(sec_uid):
            raise PostsHTTPError('Invalid Douyin share target')
        return self._exchange(_SHARE, urlencode({'sec_uid': sec_uid}))

    def posts(self, sec_uid, cursor):
        self._check()
        if (type(sec_uid) is not str or not _SEC_UID.fullmatch(sec_uid)
                or type(cursor) is not int or not 0 <= cursor < 10**30):
            raise PostsHTTPError('Invalid Douyin post target')
        if not self._managed and not self._bootstrapped:
            self._exchange('/', homepage=True)
            self._bootstrapped = True
        params = {'device_platform': 'webapp', 'aid': '6383', 'sec_user_id': sec_uid,
                  'max_cursor': str(cursor), 'locate_query': 'false',
                  'show_live_replay_strategy': '1', 'need_time_list': '1',
                  'time_list_query': '0', 'whale_cut_token': '', 'cut_version': '1',
                  'count': '20'}
        for attempt in range(2):
            query = self._signed(params)
            try:
                return self._exchange(_POSTS, query)
            except _Transient:
                self._budget.check()
                if attempt:
                    raise
                self.pause(1.0)
        raise PostsHTTPError('Douyin request failed')

    def pause(self, seconds):
        self._check()
        if (type(seconds) not in (int, float) or not math.isfinite(seconds)
                or seconds < 0 or seconds > self._budget.deadline - time.monotonic()):
            raise PostsHTTPError('Douyin pause exceeded budget')
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self._budget.check()
            time.sleep(min(.2, max(0, until - time.monotonic())))
        self._budget.check()
