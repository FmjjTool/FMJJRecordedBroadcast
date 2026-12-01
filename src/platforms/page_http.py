"""受控读取平台公开 HTML 页面；不跟随跳转、不保存或复用登录态。"""
from __future__ import annotations

import hmac
import re
import ssl
import threading
import time
from urllib.parse import urlsplit

from toolbox.quark import download_http as wire

MAX_URL_LENGTH = 16 * 1024
MAX_PATH_LENGTH = 4096
MAX_QUERY_LENGTH = 12 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_REQUEST_SECONDS = 20.0
KUAISHOU_GUEST_COOKIE = 'kpf=PC_WEB; clientid=3; did=web_66ce2b981cc6326ce81c6593ec91501c'
_PAGE_POLICIES = {
    'kuaishou': {
        'hosts': frozenset({'kuaishou.com', 'www.kuaishou.com'}),
        'path': re.compile(r'^/(?:f/[A-Za-z0-9_-]+|short-video/[A-Za-z0-9]+|profile/[A-Za-z0-9]+)/*$'),
        'referer': 'https://www.kuaishou.com/',
        'guest_cookie': KUAISHOU_GUEST_COOKIE,
    },
    'xiaohongshu': {
        'hosts': frozenset({'xiaohongshu.com', 'www.xiaohongshu.com'}),
        'path': re.compile(r'^/(?:discovery/item|explore)/[A-Fa-f0-9]+/*$|^/user/profile/[A-Fa-f0-9]+/*$'),
        'referer': 'https://www.xiaohongshu.com/',
        'guest_cookie': '',
    },
}
_ALLOWED_CHARSETS = {'utf-8': 'utf-8', 'utf8': 'utf-8',
                     'gbk': 'gbk', 'gb2312': 'gb18030', 'gb18030': 'gb18030'}
_CHARSET_RE = re.compile(r'(?:^|;)\s*charset\s*=\s*["\']?([A-Za-z0-9._-]+)', re.I)


class PageHTTPError(RuntimeError):
    """固定文本的安全失败，不携带 URL、Cookie 或服务端响应。"""


class _PageRequest:
    def __init__(self, provider: str, cookie: str):
        if provider not in _PAGE_POLICIES:
            raise PageHTTPError('平台页面请求未登记，已停止')
        if not isinstance(cookie, str) or len(cookie) > 16 * 1024 or any(
                ord(ch) < 32 or ord(ch) == 127 for ch in cookie):
            raise PageHTTPError('平台页面认证状态无效，已停止')
        self.provider = provider
        self.cookie = cookie.strip()
        self.deadline = time.monotonic() + MAX_REQUEST_SECONDS
        self._lock = threading.RLock()
        self._revoked = False
        self._stamp = None
        self._bound = False
        self.check_active()

    def check_active(self):
        with self._lock:
            if self._revoked:
                raise PageHTTPError('平台页面认证状态已失效，已停止')
            if time.monotonic() >= self.deadline:
                self._revoked = True
                raise PageHTTPError('平台页面请求超过时限，已停止')
            if not self.cookie:
                return
            try:
                import auth
                current = auth.get_cookie(self.provider)
                stamp = getattr(auth, '_raw_cache_mtime', None)
                matches = (isinstance(current, str) and bool(current)
                           and hmac.compare_digest(current.strip().encode('utf-8'),
                                                   self.cookie.encode('utf-8'))
                           and (not self._bound or stamp == self._stamp))
            except Exception:
                matches = False
                stamp = None
            if not matches:
                self._revoked = True
                raise PageHTTPError('平台页面认证状态已失效，已停止') from None
            self._bound = True
            self._stamp = stamp

    def stopped(self):
        try:
            self.check_active()
            return False
        except PageHTTPError:
            return True


def _target(provider: str, url: str) -> tuple[str, str]:
    policy = _PAGE_POLICIES.get(provider)
    if (policy is None or not isinstance(url, str) or not url
            or len(url) > MAX_URL_LENGTH or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in url)
            or '\\' in url or '#' in url):
        raise PageHTTPError('平台页面地址不符合安全策略，已停止')
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').lower()
        port = parts.port
        valid = (parts.scheme.lower() == 'https' and port in (None, 443)
                 and parts.username is None and parts.password is None
                 and host in policy['hosts'] and not parts.fragment
                 and len(parts.path) <= MAX_PATH_LENGTH
                 and len(parts.query) <= MAX_QUERY_LENGTH
                 and policy['path'].fullmatch(parts.path or '/') is not None)
    except (ValueError, UnicodeError):
        valid = False
    if not valid:
        raise PageHTTPError('平台页面目标或路径不受支持，已停止')
    target = parts.path or '/'
    if parts.query:
        target += '?' + parts.query
    return host, target


def _decode_html(content: bytes, content_type: str) -> str:
    media_type = content_type.split(';', 1)[0].strip().lower()
    if media_type not in ('text/html', 'application/xhtml+xml'):
        raise PageHTTPError('平台页面响应类型异常，已停止')
    charset = 'utf-8'
    match = _CHARSET_RE.search(content_type.partition(';')[2])
    if match:
        charset = _ALLOWED_CHARSETS.get(match.group(1).lower(), '')
    if not charset:
        raise PageHTTPError('平台页面响应编码不受支持，已停止')
    if content.startswith(b'\xef\xbb\xbf'):
        charset = 'utf-8-sig'
    try:
        return content.decode(charset, errors='strict')
    except (UnicodeError, LookupError):
        raise PageHTTPError('平台页面响应编码异常，已停止') from None


def fetch_html(provider: str, url: str, *, cookie: str = '', user_agent: str = '',
                guest_cookie: str = '') -> str:
    """单次限时 GET；账户身份须复核，游客仅接受平台注册的固定公开票据。"""
    host, path = _target(provider, url)
    if (not isinstance(guest_cookie, str) or guest_cookie
            and guest_cookie != _PAGE_POLICIES[provider]['guest_cookie']):
        raise PageHTTPError('平台页面游客票据未登记，已停止')
    if guest_cookie and cookie:
        raise PageHTTPError('平台页面票据组合不受支持，已停止')
    request = _PageRequest(provider, cookie)
    selected_cookie = request.cookie or guest_cookie
    if len(selected_cookie) > 16 * 1024 or any(
            ord(ch) < 32 or ord(ch) == 127 for ch in selected_cookie):
        raise PageHTTPError('平台页面票据格式异常，已停止')
    headers = {
        'User-Agent': user_agent[:1024] if isinstance(user_agent, str) and user_agent else 'Mozilla/5.0',
        'Accept': 'text/html,application/xhtml+xml',
        'Accept-Language': 'zh-CN,zh;q=0.9',
        'Referer': _PAGE_POLICIES[provider]['referer'],
        'Accept-Encoding': 'identity',
    }
    if selected_cookie:
        headers['Cookie'] = selected_cookie
    if sum(len(k) + len(v) + 4 for k, v in headers.items()) > 32768:
        raise PageHTTPError('平台页面请求头超过上限，已停止')

    connection = raw = response = None
    try:
        request.check_active()
        addresses = wire._addresses(host, request.stopped, request.deadline)
        request.check_active()
        context = ssl.create_default_context()
        connection = wire._PinnedHTTPSConnection(
            host, addresses, min(wire.CONNECT_TIMEOUT, max(.01, request.deadline - time.monotonic())),
            context, request.stopped, request.deadline)
        request.check_active()
        connection.connect()
        request.check_active()
        connection._download_socket = connection.sock
        connection._download_socket.settimeout(min(wire.READ_TIMEOUT,
                                                    max(.01, request.deadline - time.monotonic())))
        wire._watch_transfer(connection, request.stopped, request.deadline)
        connection.putrequest('GET', path, skip_accept_encoding=True)
        for name, value in headers.items():
            request.check_active()
            connection.putheader(name, value)
        request.check_active()
        connection.endheaders()
        request.check_active()
        raw = connection.getresponse()
        request.check_active()
        response = wire.DownloadResponse(connection, raw, request.stopped, request.deadline)
        if response.status_code in (301, 302, 303, 307, 308):
            raise PageHTTPError('平台页面要求跳转，已拒绝访问')
        if not 200 <= response.status_code < 300:
            raise PageHTTPError('平台页面请求失败，已停止')
        content_type = response.headers.get('content-type', '')
        if response.content_length is not None and response.content_length > MAX_RESPONSE_BYTES:
            raise PageHTTPError('平台页面响应超过大小上限，已停止')
        if response.headers.get('content-encoding', 'identity').strip().lower() != 'identity':
            raise PageHTTPError('平台页面响应压缩方式不受支持，已停止')
        content = bytearray()
        for chunk in response.iter_content(64 * 1024):
            request.check_active()
            if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                raise PageHTTPError('平台页面响应超过大小上限，已停止')
            content.extend(chunk)
        request.check_active()
        return _decode_html(bytes(content), content_type)
    except PageHTTPError:
        request._revoked = True
        raise
    except Exception:
        try:
            request.check_active()
        except PageHTTPError:
            raise
        raise PageHTTPError('平台页面连接或响应失败，已停止') from None
    finally:
        if connection is not None:
            wire._close_transport(connection, raw)
