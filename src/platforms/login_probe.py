"""Read-only, bounded login probes for the account manager's candidate cookies.

Only the registered fixed routes may receive the supplied in-memory credential.
Uses direct pinned sockets, never environment/system proxies, a cookie jar,
redirects, retries, browser state or authentication storage.
"""
from __future__ import annotations

import json
import math
import ssl
import threading
import time
from urllib.parse import urlencode

from toolbox.quark import download_http as wire

MAX_BODY_BYTES = 256 * 1024
MAX_SECONDS = 10.0
_SLOTS = threading.BoundedSemaphore(4)
_REASONS = frozenset({
    'invalid_input', 'missing_fields', 'busy', 'cancelled', 'timeout',
    'network', 'platform_restricted', 'response_incompatible',
    'identity_mismatch', 'cleanup_failed', 'unsupported', 'unknown',
    'web_verification_unsupported', 'profile_unconfirmed',
})
_ROUTES = {
    'bilibili': ('api.bilibili.com', '/x/web-interface/nav', 'https://www.bilibili.com/'),
    'acfun': ('www.acfun.cn', '/rest/pc-direct/user/personalInfo', 'https://www.acfun.cn/'),
    'weibo': ('m.weibo.cn', '/api/config', 'https://m.weibo.cn/'),
    '5sing': ('5sservice.kugou.com', '/user/checkstatus', 'https://5sing.kugou.com/'),
    'qqgroup': ('qun.qq.com', '/cgi-bin/qun_mgr/get_group_list', 'https://qun.qq.com/member.html'),
    'kuwo': ('www.kuwo.cn', '/api/www/user/account/info?httpsStatus=1', 'https://www.kuwo.cn/'),
    'qq': ('c.y.qq.com', '/rsc/fcgi-bin/fcg_get_profile_homepage.fcg', 'https://y.qq.com/'),
    'netease': ('music.163.com', '/api/nuser/account/get', 'https://music.163.com/'),
}
_KUWO_BROWSER_ROUTE = (
    'vip1.kuwo.cn', '/vip/v2/sysinfo',
    'https://vip1.kuwo.cn/vip/added/vip_2016/index.jsp?from=1',
)


class _ProbeError(ValueError):
    """Fixed, local failure; no remote text, URL or credential is exposed."""

    def __init__(self, message, *, reason='response_incompatible'):
        super().__init__(message)
        self.reason = reason if type(reason) is str and reason in _REASONS else 'unknown'


class _AuthRequired(_ProbeError):
    pass


class _Budget:
    def __init__(self, cancelled):
        self.deadline = time.monotonic() + MAX_SECONDS
        self.cancelled = cancelled
        self.revoked = False
        self.reason = None
        self.lock = threading.RLock()
        self.body_bytes = 0

    def check(self):
        with self.lock:
            if self.reason is None and not self.revoked and self.cancelled is not None:
                try:
                    self.revoked = bool(self.cancelled())
                except Exception:
                    self.revoked = True
                if self.revoked:
                    self.reason = 'cancelled'
            if self.reason is None and self.revoked:
                self.reason = 'cancelled'
            if self.reason is None and time.monotonic() >= self.deadline:
                self.reason = 'timeout'
            if self.reason is not None:
                self.revoked = True
                raise _ProbeError('Login probe stopped', reason=self.reason)

    def stopped(self):
        try:
            self.check()
            return False
        except _ProbeError:
            return True


def _json(content, budget):
    # Bound nesting and container allocation before the JSON decoder runs.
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
            if depth > 20:
                raise _ProbeError('Login response structure exceeded budget')
        elif byte in (93, 125):
            depth -= 1
        elif byte in (44, 58):
            separators += 1
            if separators > 8192:
                raise _ProbeError('Login response structure exceeded budget')

    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise _ProbeError('Duplicate login response field')
            result[key] = value
        return result

    def integer(value):
        if len(value) > 40:
            raise _ProbeError('Login response number exceeded budget')
        return int(value)

    def number(value):
        result = float(value)
        if not math.isfinite(result):
            raise _ProbeError('Invalid login response number')
        return result

    def constant(_value):
        raise _ProbeError('Invalid login response number')

    value = json.loads(content.decode('utf-8-sig'), object_pairs_hook=pairs,
                       parse_int=integer, parse_float=number, parse_constant=constant)
    budget.check()
    if type(value) is not dict:
        raise _ProbeError('Invalid login response structure')
    return value


class _FivesingPlainResponse:
    """Adapt this fixed service's observed plain-JSON encoding typo only."""

    def __init__(self, raw, pairs):
        self._raw = raw
        self.status = raw.status
        self._pairs = [(key, 'identity' if key.lower() == 'content-encoding'
                        else value) for key, value in pairs]

    def getheaders(self):
        return self._pairs

    def isclosed(self):
        return self._raw.isclosed()

    def read1(self, size):
        return self._raw.read1(size)


def _qq_hash(key):
    value = 5381
    for char in key:
        value = (value * 33 + ord(char)) & 0x7fffffff
    return value


def _exchange(provider, cookie, user_agent, budget, *, weibo_uid=None):
    host, path, referer = _ROUTES[provider]
    form = None
    kuwo_browser = False
    if provider == 'kuwo':
        uid, session, token = _kuwo_credentials(cookie)
        kuwo_browser = bool(uid and session)
        if kuwo_browser:
            host, path, referer = _KUWO_BROWSER_ROUTE
            path += '?' + urlencode({'op': 'gui', 'uid': uid, 'sid': session})
    if provider == 'netease':
        # Retain the existing legacy self request; this is not the website's
        # newer encrypted weapi protocol or a caller-supplied profile lookup.
        form = b''
    if provider == 'qqgroup':
        bkn, _name = _qqgroup_cookie(cookie)
        form = ('bkn=' + bkn + '&gc=&st=0&end=20&sort=0').encode('ascii')
    if provider == 'qq':
        uid, old_key, new_key = _qq_session(cookie)
        # userid=0 asks for this session's profile, never a public target.
        path += '?' + urlencode({
            'format': 'json', 'cid': '205360838', 'userid': '0', 'uin': uid,
            'reqfrom': '1', 'reqtype': '0', 'ct': '20', 'cv': '2276',
            'platform': 'yqq.json', 'g_tk': _qq_hash(old_key),
            'g_tk_new_20200303': _qq_hash(new_key)})
    if weibo_uid is not None:
        if provider != 'weibo':
            raise _ProbeError('Invalid login profile route')
        path = '/api/users/show?uid=' + _weibo_uid(weibo_uid)
    connection = raw = None
    phase = 'network'
    try:
        budget.check()
        addresses = wire._addresses(host, budget.stopped, budget.deadline)
        budget.check()
        # Unlike create_default_context, this does not enable SSLKEYLOGFILE.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        # The shared connection applies this timeout to TCP and then TLS.
        # Reserve room for both blocking phases inside the remaining budget.
        connection = wire._PinnedHTTPSConnection(
            host, addresses, min(5.0, max(.001, (budget.deadline - time.monotonic()) / 2)),
            context, budget.stopped, budget.deadline)
        connection.connect()
        budget.check()
        connection._download_socket = connection.sock
        connection._download_socket.settimeout(min(5.0, max(.01, budget.deadline - time.monotonic())))
        wire._watch_transfer(connection, budget.stopped, budget.deadline)
        connection.putrequest('POST' if form is not None else 'GET', path,
                              skip_accept_encoding=True)
        headers = {'User-Agent': user_agent, 'Accept': 'application/json',
                   'Referer': referer,
                   'Accept-Encoding': 'identity', 'Connection': 'close'}
        if not kuwo_browser:
            headers['Cookie'] = cookie
        # The fixed Kuwo browser servlet consumes only uid/sid query fields.
        # Do not forward unrelated website cookies to the membership host.
        if form is not None:
            headers.update({'Origin': 'https://' + host,
                            'Content-Type': 'application/x-www-form-urlencoded',
                            'Content-Length': str(len(form))})
        if provider == 'kuwo' and not kuwo_browser:
            headers['csrf'] = token
        for key, value in headers.items():
            budget.check()
            connection.putheader(key, value)
        budget.check()
        if form is not None:
            connection.endheaders(form)
        else:
            connection.endheaders()
        raw = connection.getresponse()
        budget.check()
        if provider == 'netease':
            phase = 'response'
        pairs = raw.getheaders()
        phase = 'response'
        if (len(pairs) > 64 or sum(len(k) + len(v) + 4 for k, v in pairs) > 16384
                or any(sum(k.lower() == name for k, _ in pairs) > 1 for name in
                       ('content-type', 'content-encoding', 'content-length', 'transfer-encoding'))):
            raise _ProbeError('Invalid login response headers')
        response_raw = raw
        if (provider == '5sing' and host == '5sservice.kugou.com'
                and path == '/user/checkstatus'
                and type(raw.status) is int and raw.status == 200
                and any(key.lower() == 'content-encoding' and value.lower() == 'text/plain'
                        for key, value in pairs)
                and any(key.lower() == 'content-type'
                        and value.split(';', 1)[0].strip().lower() == 'application/json'
                        for key, value in pairs)):
            # The official checkstatus service labels uncompressed JSON as
            # Content-Encoding:text/plain. Do not change the shared transport,
            # decode anything, or accept this label for any other provider.
            response_raw = _FivesingPlainResponse(raw, pairs)
        response = wire.DownloadResponse(connection, response_raw, budget.stopped, budget.deadline)
        if provider in ('5sing', 'qqgroup', 'kuwo', 'qq', 'netease') and (type(response.status_code) is not int
                                                or 'content-range' in response.headers):
            raise _ProbeError('Invalid login response status')
        if response.status_code == 401:
            raise _AuthRequired('Login required')
        if response.status_code in (403, 429):
            raise _ProbeError('Login response restricted', reason='platform_restricted')
        if type(response.status_code) is int and 500 <= response.status_code <= 599:
            raise _ProbeError('Login service unavailable', reason='network')
        if response.status_code != 200:
            raise _ProbeError('Login response unavailable')
        media = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        # This exact legacy servlet labels its JSON text/html. Still require
        # strict bounded JSON below; never execute HTML, JSONP or script text.
        if media != 'application/json' and not (kuwo_browser and media == 'text/html'):
            raise _ProbeError('Invalid login response type')
        if (response.content_length is not None
                and response.content_length > MAX_BODY_BYTES - budget.body_bytes):
            raise _ProbeError('Login response exceeded budget')
        content = bytearray()
        phase = 'body'
        for chunk in response.iter_content(8192):
            budget.check()
            if len(chunk) > MAX_BODY_BYTES - budget.body_bytes:
                raise _ProbeError('Login response exceeded budget')
            budget.body_bytes += len(chunk)
            content.extend(chunk)
        budget.check()
        phase = 'response'
        return _json(bytes(content), budget)
    except _ProbeError:
        raise
    except wire.DownloadHTTPError as error:
        budget.check()
        reason = ('network' if phase == 'network' or
                  (phase == 'body' and error.retryable is True)
                  else 'response_incompatible')
        raise _ProbeError('Login exchange unavailable', reason=reason) from None
    except Exception:
        budget.check()
        raise _ProbeError('Login exchange unavailable',
                          reason='network' if phase == 'network' else
                          'response_incompatible') from None
    finally:
        if provider in ('5sing', 'qqgroup', 'kuwo', 'qq', 'netease'):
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
                budget.revoked = True
                budget.reason = 'cleanup_failed'
                raise _ProbeError('Login probe cleanup failed', reason='cleanup_failed') from None
        else:
            wire._close_transport(connection, raw)


def _name(value):
    if (type(value) is not str or len(value) > 256
            or any(ord(ch) < 32 or ord(ch) == 127 or ch in '\u0085\u2028\u2029' for ch in value)):
        raise _ProbeError('Invalid login profile name')
    return value.strip()


def _weibo_uid(value):
    if type(value) is int:
        value = str(value)
    if (type(value) is not str or not 0 < len(value) <= 40
            or any(ch < '0' or ch > '9' for ch in value)):
        raise _ProbeError('Invalid login profile identity')
    value = value.lstrip('0')
    if not value:
        raise _ProbeError('Invalid login profile identity')
    return value


def _weibo_data(payload):
    # Existing responses may omit the envelope code; when present it must agree.
    if 'ok' in payload and (type(payload['ok']) is not int or payload['ok'] != 1):
        raise _ProbeError('Unrecognized login response code')
    data = payload.get('data')
    if type(data) is not dict:
        raise _ProbeError('Invalid login profile structure')
    return data


def _weibo_identity(data, user):
    identities = [_weibo_uid(data[key]) for key in ('uid',) if key in data]
    identities.extend(_weibo_uid(user[key]) for key in ('id', 'idstr') if key in user)
    if identities and any(value != identities[0] for value in identities):
        raise _ProbeError('Inconsistent login profile identity')
    return identities[0] if identities else None


def _weibo_profile(payload, cookie, user_agent, budget):
    data = _weibo_data(payload)
    if type(data.get('login')) is not bool:
        raise _ProbeError('Invalid login profile structure')
    if data['login'] is False:
        return {'ok': False, 'username': ''}
    user = data.get('user')
    if user is None:
        user = {}
    if type(user) is not dict:
        raise _ProbeError('Invalid login profile structure')
    uid = _weibo_identity(data, user)
    name = _name(user.get('screen_name', ''))
    if not name and uid is not None:
        # config can identify the session without embedding a user profile.
        # This optional nickname lookup shares its slot, deadline and body cap.
        try:
            profile = _weibo_data(_exchange('weibo', cookie, user_agent, budget,
                                            weibo_uid=uid))
            returned_uid = _weibo_identity({}, profile)
            if returned_uid != uid:
                raise _ProbeError('Inconsistent login profile identity')
            name = _name(profile.get('screen_name', ''))
        except Exception:
            budget.check()
            name = ''
    return {'ok': True, 'username': name}


def _fivesing_profile(payload):
    if type(payload.get('isLogin')) is not bool:
        raise _ProbeError('Invalid login profile structure')
    if payload['isLogin'] is False:
        return {'ok': False, 'username': ''}
    uid = payload.get('id')
    if type(uid) is int:
        uid = str(uid)
    if (type(uid) is not str or not 0 < len(uid) <= 20 or uid[0] == '0'
            or any(ch < '0' or ch > '9' for ch in uid)):
        raise _ProbeError('Invalid login profile identity')
    names = []
    for key in ('NickName', 'nickName', 'nickname', 'UserName', 'userName',
                'username', 'name'):
        if key not in payload:
            continue
        value = payload[key]
        if (type(value) is not str or len(value) > 256
                or any(ord(ch) < 32 or 127 <= ord(ch) <= 159
                       or 0xD800 <= ord(ch) <= 0xDFFF or ch in '\u2028\u2029'
                       for ch in value)):
            raise _ProbeError('Invalid login profile name')
        names.append(value.strip())
    return {'ok': True, 'username': next((name for name in names if name), '')}


def _qqgroup_cookie(cookie):
    fields = {}
    for part in cookie.split(';'):
        key, separator, value = part.strip().partition('=')
        if key.strip() not in ('skey', 'p_skey', 'uin'):
            continue
        if not separator or key != key.strip() or key in fields:
            raise _ProbeError('Invalid QQ login fields')
        fields[key] = value
    skey = fields.get('skey') or fields.get('p_skey')
    if not skey:
        raise _ProbeError('QQ login verification unavailable')
    name = ''
    if 'uin' in fields:
        uin = fields['uin']
        if uin.startswith(('o', 'O')):
            uin = uin[1:]
        if (not 0 < len(uin) <= 20 or any(ch < '0' or ch > '9' for ch in uin)
                or not uin.lstrip('0')):
            raise _ProbeError('Invalid QQ login label')
        name = 'QQ ' + uin.lstrip('0')
    bkn = 5381
    for char in skey:
        bkn = (bkn * 33 + ord(char)) & 0x7fffffff
    return str(bkn), name


def _qqgroup_profile(payload, name):
    ec = payload.get('ec')
    if type(ec) is not int:
        raise _ProbeError('Invalid QQ login response code')
    if ec == 4:
        return {'ok': False, 'username': ''}
    if ec != 0:
        raise _ProbeError('Unrecognized QQ login response code')
    return {'ok': True, 'username': name}


def _kuwo_credentials(cookie):
    """Validate all relevant fields before selecting one fixed route, no fallback."""
    if (type(cookie) is not str or not 0 < len(cookie) <= 16384
            or any(ord(ch) < 32 or ord(ch) > 126 for ch in cookie)):
        raise _ProbeError('Invalid login verification field', reason='invalid_input')
    fields = {}
    for part in cookie.split(';'):
        key, separator, value = part.lstrip(' ').partition('=')
        if key.strip() not in ('userid', 'websid', 'kw_token'):
            continue
        if not separator or key != key.strip() or key in fields:
            raise _ProbeError('Invalid login verification field', reason='invalid_input')
        fields[key] = value
    uid, session, token = (fields.get(key, '') for key in ('userid', 'websid', 'kw_token'))
    if (uid and (not 0 < len(uid) <= 20
                 or any(ch < '0' or ch > '9' for ch in uid) or not uid.lstrip('0'))):
        raise _ProbeError('Invalid login verification field', reason='invalid_input')
    for key in ('websid', 'kw_token'):
        value = fields.get(key, '')
        if ((value or key == 'kw_token' and key in fields)
                and (not 0 < len(value) <= 4096
                     or any(ord(ch) < 33 or ord(ch) > 126 for ch in value))):
            raise _ProbeError('Invalid login verification field', reason='invalid_input')
    if not (uid and session) and not token:
        raise _ProbeError('Login verification unavailable', reason='missing_fields')
    # Prefer the complete browser pair, even if the legacy csrf field coexists.
    # Their presence chooses a protocol; only the server can confirm validity.
    return uid.lstrip('0'), session, token


def _kuwo_browser_profile(payload, uid):
    """Management display only: accept a session-dependent, bound profile."""
    meta = payload.get('meta')
    if (type(meta) is not dict or type(meta.get('code')) is not int
            or meta['code'] != 200 or 'data' not in payload):
        raise _ProbeError('Unrecognized login response code')
    data = payload['data']
    if data is None:
        # The invalid/absent-session controls also return code=200, data=null.
        # This is not enough to establish an expiry contract for every account.
        raise _ProbeError('Login profile unconfirmed', reason='profile_unconfirmed')
    if type(data) is not dict:
        raise _ProbeError('Invalid login profile structure')
    identities = []
    for key in ('UID', 'uid', 'ID', 'id', 'USERID', 'userId', 'userid'):
        if key not in data:
            continue
        value = data[key]
        if type(value) is int:
            value = str(value)
        if (type(value) is not str or not 0 < len(value) <= 20
                or any(ch < '0' or ch > '9' for ch in value) or not value.lstrip('0')):
            raise _ProbeError('Invalid login profile identity')
        identities.append(value.lstrip('0'))
    if any(value != uid for value in identities):
        raise _ProbeError('Inconsistent login profile identity', reason='identity_mismatch')
    names = []
    for key in ('NICKNAME', 'NAME'):
        if key not in data:
            continue
        value = data[key]
        if (type(value) is not str or len(value) > 256
                or any(ord(ch) < 32 or 127 <= ord(ch) <= 159
                       or 0xD800 <= ord(ch) <= 0xDFFF or ch in '\u2028\u2029'
                       for ch in value)):
            raise _ProbeError('Invalid login profile name')
        names.append(value.strip())
    name = next((value for value in names if value), '')
    if not identities or not name:
        raise _ProbeError('Login profile unconfirmed', reason='profile_unconfirmed')
    return {'ok': True, 'username': name}


def _kuwo_profile(payload):
    # This is a display probe, not a stable principal for business writes.
    if payload.get('success') is not True:
        raise _ProbeError('Login response unavailable')
    if 'code' in payload and (type(payload['code']) is not int or payload['code'] != 200):
        raise _ProbeError('Unrecognized login response code')
    data = payload.get('data')
    if type(data) is not dict:
        raise _ProbeError('Invalid login profile structure')
    names = []
    for key in ('username', 'name', 'nickName'):
        if key not in data:
            continue
        value = data[key]
        if (type(value) is not str or len(value) > 256
                or any(ord(ch) < 32 or 127 <= ord(ch) <= 159
                       or 0xD800 <= ord(ch) <= 0xDFFF or ch in '\u2028\u2029'
                       for ch in value)):
            raise _ProbeError('Invalid login profile name')
        names.append(value.strip())
    name = next((value for value in names if value), '')
    if not name:
        raise _ProbeError('Login profile unavailable')
    return {'ok': True, 'username': name}


def _qq_uid(value, *, local=False):
    reason = 'invalid_input' if local else 'response_incompatible'
    if type(value) is int:
        value = str(value)
    if type(value) is not str:
        raise _ProbeError('Invalid login profile identity', reason=reason)
    if local and value.startswith(('o', 'O')):
        value = value[1:]
    if (not 0 < len(value) <= 20 or any(ch < '0' or ch > '9' for ch in value)
            or (not local and value[0] == '0')):
        raise _ProbeError('Invalid login profile identity', reason=reason)
    value = value.lstrip('0')
    if not value:
        raise _ProbeError('Invalid login profile identity', reason=reason)
    return value


def _qq_session(cookie):
    if (type(cookie) is not str or not 0 < len(cookie) <= 16384
            or any(ord(ch) < 32 or ord(ch) > 126 for ch in cookie)):
        raise _ProbeError('Invalid login verification fields', reason='invalid_input')
    ids = ('uin', 'qqmusic_uin', 'wxuin', 'p_uin')
    keys = ('qqmusic_key', 'p_skey', 'skey', 'p_lskey', 'lskey',
            'qm_keyst', 'music_key', 'musickey')
    fields = {}
    for part in cookie.split(';'):
        key, separator, value = part.lstrip(' ').partition('=')
        if key.strip() not in (*ids, *keys, 'wxopenid'):
            continue
        if not separator or key != key.strip() or key in fields:
            raise _ProbeError('Invalid login verification fields', reason='invalid_input')
        fields[key] = value
    if any(len(value) > 4096 or any(ord(ch) < 33 or ord(ch) > 126 for ch in value)
           for key, value in fields.items() if key in (*keys, 'wxopenid') and value):
        raise _ProbeError('Login verification unavailable', reason='invalid_input')
    # The official webpage selects the active identity; distinct cookie names
    # can belong to different QQ/WeChat sessions and need not have equal values.
    if fields.get('wxopenid'):
        uid = fields.get('wxuin') or fields.get('p_uin')
    else:
        uid = (fields.get('uin') or fields.get('p_uin')
               or fields.get('qqmusic_uin') or fields.get('wxuin'))
    # Official old/new g_tk use different priorities. The final three names
    # retain this application's pre-existing candidate-format compatibility.
    legacy_key = next((fields[name] for name in ('qm_keyst', 'music_key', 'musickey')
                       if fields.get(name)), '')
    old_key = fields.get('skey') or fields.get('qqmusic_key') or ''
    new_key = next((fields[name] for name in
                    ('qqmusic_key', 'p_skey', 'skey', 'p_lskey', 'lskey')
                    if fields.get(name)), '')
    if not new_key:
        old_key = new_key = legacy_key
    if not uid or not (old_key or new_key):
        raise _ProbeError('Login verification unavailable', reason='missing_fields')
    return _qq_uid(uid, local=True), old_key, new_key


def _qq_credentials(cookie):
    uid, _old_key, new_key = _qq_session(cookie)
    return uid, new_key


def _qq_profile(payload, uid):
    # Management display only; business identity verification is independent.
    code = payload.get('code')
    if type(code) is not int:
        raise _ProbeError('Invalid login response code')
    if code in (1000, -1000):
        return {'ok': False, 'username': ''}
    if code != 0 or ('subcode' in payload
                    and (type(payload['subcode']) is not int or payload['subcode'] != 0)):
        raise _ProbeError('Unrecognized login response code')
    data = payload.get('data')
    if type(data) is not dict or type(data.get('creator')) is not dict:
        raise _ProbeError('Invalid login profile structure')
    creator = data['creator']
    returned_uid = creator.get('uin')
    if type(returned_uid) is int and returned_uid == 0:
        # The fixed userid=0 self route can redact the numeric identity while
        # returning its encrypted identity. Accept only the observed successful
        # shape, never string/bool zero or a local nickname/credential fallback.
        # This confirms the current session for management display only; the
        # independent business identity contract still requires a stable ID.
        encrypted_uid = creator.get('encrypt_uin')
        if (type(payload.get('subcode')) is not int or payload['subcode'] != 0
                or type(encrypted_uid) is not str or not 0 < len(encrypted_uid) <= 256
                or any(ord(ch) < 33 or ord(ch) > 126 for ch in encrypted_uid)):
            raise _ProbeError('Invalid login profile identity')
    elif _qq_uid(returned_uid) != uid:
        raise _ProbeError('Inconsistent login profile identity', reason='identity_mismatch')
    name = creator.get('nick', '')
    if (type(name) is not str or len(name) > 256
            or any(ord(ch) < 32 or 127 <= ord(ch) <= 159
                   or 0xD800 <= ord(ch) <= 0xDFFF or ch in '\u2028\u2029'
                   for ch in name)):
        raise _ProbeError('Invalid login profile name')
    return {'ok': True, 'username': name.strip()}


def _netease_profile(payload):
    # Preserve legacy successful profile shapes within stricter wire bounds.
    # Business identity and the website's encrypted self flow remain separate.
    code = payload.get('code')
    if type(code) is not int:
        raise _ProbeError('Invalid login response code')
    if code in (301, 302, 401):
        return {'ok': False, 'username': ''}
    if code == 429:
        raise _ProbeError('Login response restricted', reason='platform_restricted')
    profile = payload.get('profile')
    if code != 200 or type(profile) is not dict:
        raise _ProbeError('Invalid login profile structure')
    uid = _qq_uid(profile.get('userId'))
    account = payload.get('account')
    if account is not None:
        if type(account) is not dict:
            raise _ProbeError('Invalid login profile structure')
        if _qq_uid(account.get('id')) != uid:
            raise _ProbeError('Inconsistent login profile identity', reason='identity_mismatch')
    name = profile.get('nickname', '')
    if type(name) is not str or len(name) > 160:
        name = ''
    name = ''.join(ch for ch in name if ord(ch) >= 32)
    if any(127 <= ord(ch) <= 159 or 0xD800 <= ord(ch) <= 0xDFFF
           or ch in '\u2028\u2029' for ch in name):
        name = ''
    return {'ok': True, 'username': name}


def _profile(provider, payload):
    field = 'code' if provider == 'bilibili' else 'result'
    code = payload.get(field)
    if type(code) is not int:
        raise _ProbeError('Invalid login response code')
    if code in ((-101,) if provider == 'bilibili' else (-401, 401)):
        return {'ok': False, 'username': ''}
    if code != 0:
        raise _ProbeError('Unrecognized login response code')
    if provider == 'bilibili':
        data = payload.get('data')
        if type(data) is not dict or type(data.get('isLogin')) is not bool:
            raise _ProbeError('Invalid login profile structure')
        if data['isLogin'] is False:
            return {'ok': False, 'username': ''}
        return {'ok': True, 'username': _name(data.get('uname', ''))}
    info = payload.get('info', payload.get('userInfo'))
    if type(info) is not dict:
        raise _ProbeError('Invalid login profile structure')
    names = [_name(info[key]) for key in ('userName', 'name') if key in info]
    if 'user' in info:
        if type(info['user']) is not dict:
            raise _ProbeError('Invalid login profile structure')
        if 'name' in info['user']:
            names.append(_name(info['user']['name']))
    return {'ok': True, 'username': next((name for name in names if name), '')}


def verify_login(provider: str, cookie: str, *, user_agent: str = 'Mozilla/5.0',
                 cancelled=None, timeout=None, with_reason=False) -> dict:
    """Verify an unsaved candidate; ambiguity stays unknown, without side effects."""
    def unknown(reason):
        result = {'ok': None, 'username': ''}
        if with_reason is True:
            result['reason'] = reason if reason in _REASONS else 'unknown'
        return result

    if type(with_reason) is not bool:
        return unknown('invalid_input')
    if (type(provider) is not str or provider not in _ROUTES
            or type(cookie) is not str or len(cookie) > 16384
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in cookie)
            or type(user_agent) is not str or not 0 < len(user_agent) <= 1024
            or any(ord(ch) < 32 or ord(ch) >= 127 for ch in user_agent)
            or (cancelled is not None and not callable(cancelled))):
        return unknown('invalid_input' if type(provider) is not str or provider in _ROUTES
                       else 'unsupported')
    if provider in ('5sing', 'qqgroup', 'kuwo', 'qq', 'netease'):
        if ((cookie and not cookie.strip()) or any(ord(ch) > 126 for ch in cookie)):
            return unknown('invalid_input')
    else:
        cookie = cookie.strip()
    if with_reason or provider in ('qqgroup', 'kuwo', 'qq', 'netease'):
        if timeout is not None and (type(timeout) not in (int, float)
                                    or not 0 < timeout <= 30 or not math.isfinite(timeout)):
            return unknown('invalid_input')
    if not cookie:
        return {'ok': False, 'username': ''}
    try:
        cookie.encode('latin-1')
    except UnicodeError:
        return unknown('invalid_input')
    if provider == 'qqgroup':
        try:
            _bkn, qq_name = _qqgroup_cookie(cookie)
        except Exception:
            return unknown('invalid_input')
    if provider == 'kuwo':
        try:
            kuwo_uid, kuwo_session, _token = _kuwo_credentials(cookie)
        except _ProbeError as error:
            return unknown(error.reason)
        except Exception:
            return unknown('unknown')
    if provider == 'qq':
        try:
            qq_uid, _key = _qq_credentials(cookie)
        except _ProbeError as error:
            return unknown(error.reason)
        except Exception:
            return unknown('unknown')
    budget = _Budget(cancelled)
    if (with_reason or provider in ('qqgroup', 'kuwo', 'qq', 'netease')) and timeout is not None:
        budget.deadline = min(budget.deadline, time.monotonic() + timeout)
    if with_reason:
        wait_until = min(budget.deadline, time.monotonic() + 1.0)
        try:
            while True:
                budget.check()
                if _SLOTS.acquire(blocking=False):
                    break
                remaining = wait_until - time.monotonic()
                if remaining <= 0:
                    budget.check()
                    return unknown('busy')
                if _SLOTS.acquire(timeout=min(.05, remaining)):
                    break
        except _ProbeError as error:
            return unknown(error.reason)
    elif not _SLOTS.acquire(blocking=False):
        return unknown('busy')
    try:
        budget.check()
        payload = _exchange(provider, cookie, user_agent, budget)
        if provider == '5sing':
            result = _fivesing_profile(payload)
        elif provider == 'qqgroup':
            result = _qqgroup_profile(payload, qq_name)
        elif provider == 'kuwo':
            result = (_kuwo_browser_profile(payload, kuwo_uid) if kuwo_uid and kuwo_session
                      else _kuwo_profile(payload))
        elif provider == 'qq':
            result = _qq_profile(payload, qq_uid)
        elif provider == 'netease':
            result = _netease_profile(payload)
        else:
            result = (_weibo_profile(payload, cookie, user_agent, budget)
                      if provider == 'weibo' else _profile(provider, payload))
        budget.check()
        return result
    except _AuthRequired:
        try:
            budget.check()
        except _ProbeError as error:
            return unknown(error.reason)
        return {'ok': False, 'username': ''}
    except _ProbeError as error:
        if error.reason == 'cleanup_failed':
            return unknown('cleanup_failed')
        try:
            budget.check()
        except _ProbeError as stopped:
            return unknown(stopped.reason)
        return unknown(error.reason)
    except Exception:
        try:
            budget.check()
        except _ProbeError as error:
            return unknown(error.reason)
        return unknown('unknown')
    finally:
        _SLOTS.release()
