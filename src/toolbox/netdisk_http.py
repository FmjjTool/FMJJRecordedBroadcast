"""网盘 API/上传的受控传输；不保存登录态，不复用 Session 的发送能力。

账户目标按方法、确切主机和路径登记；对象存储仅接受平台返回的当次票据。
复用下载传输的公网 DNS 固定、原主机 TLS 和阻塞 I/O 时限，不改下载策略。
"""
from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import math
import ssl
import stat
import threading
import time
from collections import OrderedDict
from functools import wraps
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests

from toolbox.quark import download_http as wire

MAX_RESPONSE = 4 * 1024 * 1024
MAX_FORM = 4 * 1024 * 1024
MAX_UPLOAD = 5 * 1024 ** 3
MAX_SESSION_SECONDS = 24 * 3600
MAX_PAGES = 1000
MAX_ENTRIES = 100000


class NetdiskHTTPError(RuntimeError):
    """固定错误文本；发送结果不明时禁止上层自动重放。"""
    retryable = False


_ROUTES = {
    'quark': {
        ('GET', 'pan.quark.cn', '/account/info'),
        *(('GET', 'drive-pc.quark.cn', '/1/clouddrive' + p)
          for p in ('/file/sort', '/task')),
        *(('POST', 'drive-pc.quark.cn', '/1/clouddrive' + p)
          for p in ('/file', '/file/delete', '/file/download', '/file/v2/play',
                    '/file/upload/pre', '/file/upload/getUploadUrls',
                    '/file/upload/listPart', '/file/upload/finish',
                    '/file/upload/auth', '/file/update/hash', '/share', '/share/password',
                    '/batch/file/play/info')),
    },
    'baidu': {
        *(('GET', 'pan.baidu.com', '/api/' + p)
          for p in ('gettemplatevariable', 'list', 'filemetas')),
        *(('POST', 'pan.baidu.com', '/api/' + p)
          for p in ('create', 'precreate', 'filemanager')),
        *(('POST', h + '.pcs.baidu.com', '/rest/2.0/pcs/superfile2')
          for h in ('d', 'c', 'c2', 'c3')),
    },
    'yun139': {
        *(('POST', 'personal-kd-njs.yun.139.com', '/hcy' + p)
          for p in ('/file/list', '/file/create', '/file/getUploadUrl',
                    '/file/complete', '/file/getDownloadUrl', '/recyclebin/batchTrash')),
    },
    '115': {
        ('GET', 'my.115.com', '/'), ('GET', 'webapi.115.com', '/files'),
        ('GET', 'webapi.115.com', '/files/download'),
        ('POST', 'webapi.115.com', '/files/add'), ('POST', 'webapi.115.com', '/rb/delete'),
        ('POST', 'proapi.115.com', '/app/uploadinfo'),
        ('POST', 'uplb.115.com', '/4.0/initupload.php'),
        ('GET', 'uplb.115.com', '/3.0/gettoken.php'),
        ('GET', 'appversion.115.com', '/1/web/1.0/api/chrome'),
    },
}
_PROBES = {
    'quark': ('GET', 'https://pan.quark.cn/account/info?fr=pc&platform=pc'),
    'baidu': ('GET', 'https://pan.baidu.com/api/gettemplatevariable'),
    '115': ('GET', 'https://my.115.com/?ct=ajax&ac=nav'),
    'yun139': ('POST', 'https://personal-kd-njs.yun.139.com/hcy/file/list'),
}
# 仅控制平台已返回的上传票据，不把这些后缀当成账户凭据目标。
_UPLOAD_SUFFIXES = {
    'quark': ('quark.cn', 'aliyuncs.com'),
    'yun139': ('yun.139.com', 'ecloud.10086.cn'),
    '115': ('cn-shenzhen.oss.aliyuncs.com',),
    'baidu': (),
}
_HEADERS = {'user-agent', 'accept', 'accept-language', 'referer', 'origin',
            'content-type', 'content-length', 'content-md5', 'date',
            'cookie', 'authorization'}
_PREFIXES = ('x-oss-', 'mcloud-', 'x-yun-', 'x-m4c-', 'x-huawei-')
_EXTRA_HEADERS = {'x-inner-ntwk', 'x-svctype', 'x-deviceinfo',
                  'cms-device', 'inner-hcy-router-https', 'x-svc-type'}


def validate_remote_dir(value: str) -> str:
    if (not isinstance(value, str) or len(value) > 4096 or '\\' in value
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise NetdiskHTTPError('云端路径格式异常，已停止')
    parts = value.strip('/').split('/') if value.strip('/') else []
    if len(parts) > 64 or any(p in ('', '.', '..') or len(p) > 255 for p in parts):
        raise NetdiskHTTPError('云端路径超出允许范围，已停止')
    return '/'.join(parts)


def load_json_object(content):
    def pairs(items):
        obj = {}
        for key, value in items:
            if key in obj:
                raise ValueError('duplicate key')
            obj[key] = value
        return obj
    def constant(_value):
        raise ValueError('non-finite number')
    def number(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError('non-finite number')
        return parsed
    parsed = json.loads(content.decode('utf-8'),
                        object_pairs_hook=pairs, parse_constant=constant, parse_float=number)
    if not isinstance(parsed, dict):
        raise ValueError('object required')
    return parsed


class EmptyUploadSource(NetdiskHTTPError):
    """通过路径和普通文件校验，但内容为空，禁止直接上传。"""


def validate_upload_source(local_path):
    """在任何云端副作用前检查本地源；不改变调用者的状态库路径键。"""
    try:
        path = Path(local_path).absolute()
        for component in (path, *path.parents):
            info = component.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ValueError('link')
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or not 0 <= info.st_size <= 1024 ** 4:
            raise ValueError('size')
    except Exception:
        raise NetdiskHTTPError('上传文件不是受控普通文件或大小超限') from None
    if info.st_size == 0:
        raise EmptyUploadSource('0 字节文件不能上传')
    return path, info


def bind_resume(resume, session):
    """复核已包装的断点，且在建目录或领取上传票据前读取验证。"""
    identity = session.identity
    if isinstance(resume, _BoundResume):
        if resume.identity != identity:
            raise NetdiskHTTPError('上传断点未绑定当前任务身份，已保留并拒绝使用')
        bound = resume
    else:
        bound = _BoundResume(resume, identity)
    bound.load()
    return bound


def upload_guard(function):
    signature = inspect.signature(function)
    @wraps(function)
    def guarded(self, local_path, remote_dir, *args, **kwargs):
        try:
            self.session.check_active()
            checked = validate_remote_dir(remote_dir or '')
            path, info = validate_upload_source(local_path)
            bound = signature.bind(self, path, checked, *args, **kwargs)
            resume = bound.arguments.get('resume')
            if resume is not None:
                bound.arguments['resume'] = bind_resume(resume, self.session)
            result = function(*bound.args, **bound.kwargs)
            self.session.check_active()
            if (not isinstance(result, dict) or not isinstance(result.get('fid'), str)
                    or not 0 < len(result['fid']) <= 1024
                    or any(ord(c) < 32 or ord(c) == 127 for c in result['fid'])
                    or type(result.get('size')) is not int or result['size'] != info.st_size
                    or type(result.get('instant')) is not bool
                    or ('visible' in result and result['visible'] is not True)):
                raise NetdiskHTTPError('上传完成结果未确认，断点已保留，须人工核对')
            _checked_path, after = validate_upload_source(path)
            if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != (
                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                raise NetdiskHTTPError('上传期间本地文件变化，结果须人工核对')
            if isinstance(bound.arguments.get('resume'), _BoundResume):
                bound.arguments['resume'].commit()
            return result
        except Exception as exc:
            self.session.revoke()
            if getattr(exc, 'retryable', None) is False:
                raise
            raise NetdiskHTTPError('上传未完成，结果须人工核对，断点已保留') from None
    return guarded


class _BoundResume:
    def __init__(self, resume, identity):
        self.resume, self.identity = resume, identity
        self._clear_requested = False

    def load(self):
        saved = self.resume.load()
        if not isinstance(saved, dict) or (saved and saved.get('_identity') != self.identity):
            raise NetdiskHTTPError('上传断点未绑定当前任务身份，已保留并拒绝使用')
        return saved

    def save(self, data):
        self._clear_requested = False
        self.resume.save({**data, '_identity': self.identity})

    def clear(self):
        self._clear_requested = True

    def commit(self):
        if self._clear_requested:
            self.resume.clear()


class PageGuard:
    def __init__(self, size, *, maximum=1150):
        if type(size) is not int or not 1 <= size <= maximum:
            raise NetdiskHTTPError('分页大小超出允许范围')
        self.size = size
        self.pages = self.count = 0
        self.seen = set()
        self.deadline = time.monotonic() + 300

    def timeout(self, limit):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or self.pages >= MAX_PAGES or self.count >= MAX_ENTRIES:
            raise NetdiskHTTPError('列表超过页数、条数或总时长上限，已停止')
        return min(limit, remaining)

    def take(self, batch):
        if (not isinstance(batch, list) or len(batch) > self.size
                or any(not isinstance(item, dict) for item in batch)):
            raise NetdiskHTTPError('列表响应结构异常，已停止')
        self.pages += 1
        self.count += len(batch)
        if (self.pages > MAX_PAGES or self.count > MAX_ENTRIES
                or time.monotonic() >= self.deadline):
            raise NetdiskHTTPError('列表超过页数、条数或总时长上限，已停止')
        if batch:
            fingerprint = hashlib.sha256(json.dumps(batch, sort_keys=True).encode()).digest()
            if fingerprint in self.seen:
                raise NetdiskHTTPError('列表分页停滞，已停止')
            self.seen.add(fingerprint)


class NetdiskSession(requests.Session):
    """保留现有请求构造接口，发送始终使用固定 IP 的独立 TLS 连接。"""
    def __init__(self, provider, cookie, *, _probe=False):
        super().__init__()
        if provider not in _ROUTES or not isinstance(cookie, str) or not cookie.strip():
            raise NetdiskHTTPError('网盘认证不可用')
        self.provider = provider
        self._cookie = cookie.strip()
        self._stamp = None
        self._bound = False
        self._revoked = False
        self._probe = _probe
        self._lock = threading.RLock()
        self._tickets = OrderedDict()
        self.deadline = time.monotonic() + MAX_SESSION_SECONDS
        self.cancelled = None
        self.check_active()

    def check_active(self):
        with self._lock:
            if self._revoked:
                raise NetdiskHTTPError('网盘任务身份已失效，须重新创建任务')
            try:
                cancelled = bool(self.cancelled and self.cancelled())
            except Exception:
                cancelled = True
            if time.monotonic() >= self.deadline or cancelled:
                self._revoked = True
                self._tickets.clear()
                raise NetdiskHTTPError('网盘任务已停止或超过总时长上限')
            if self._probe:
                return
            try:
                import auth
                current = auth.get_cookie(self.provider)
                stamp = getattr(auth, '_raw_cache_mtime', None)
                valid = (isinstance(current, str) and bool(current)
                         and hmac.compare_digest(current.strip().encode(), self._cookie.encode())
                         and (not self._bound or stamp == self._stamp))
            except Exception:
                valid = False
            if not valid:
                self._revoked = True
                raise NetdiskHTTPError('网盘任务身份已失效，须重新创建任务') from None
            self._bound, self._stamp = True, stamp

    def _stopped(self):
        try:
            self.check_active()
            return False
        except Exception:
            return True

    def revoke(self):
        with self._lock:
            self._revoked = True
            self._tickets.clear()

    @property
    def identity(self):
        self.check_active()
        return hashlib.sha256((self.provider + '\0' + self._cookie + '\0' + repr(self._stamp)).encode()).hexdigest()

    def authorize_upload(self, url, *, method='PUT', params=None):
        """由平台适配器在解析受控 API 的新票据后登记；不接受持久化旧地址。"""
        self.check_active()
        method = str(method).upper()
        if method not in ('PUT', 'POST'):
            raise NetdiskHTTPError('上传票据方法不受支持')
        host, _path = self._target(url)
        if (self._probe or not any(host.endswith('.' + suffix)
                                  for suffix in _UPLOAD_SUFFIXES[self.provider])):
            raise NetdiskHTTPError('上传目标尚未纳入平台安全策略')
        try:
            url = requests.Request(method, url, params=params).prepare().url
            self._target(url)
        except Exception:
            raise NetdiskHTTPError('上传票据地址格式异常') from None
        with self._lock:
            key = (method, url)
            self._tickets[key] = time.monotonic() + 3600
            self._tickets.move_to_end(key)
            while len(self._tickets) > 256:
                self._tickets.popitem(last=False)
        return url

    def send(self, request, **kwargs):
        raise NetdiskHTTPError('不允许绕过网盘受控请求入口')

    @staticmethod
    def _target(url):
        try:
            host = urlsplit(url).hostname or ''
            return wire._target(url, wire._Policy(host, frozenset(), ''))
        except Exception:
            raise NetdiskHTTPError('网盘目标不符合受控 HTTPS 策略') from None

    def request(self, method, url, **kwargs):
        self.check_active()
        method = str(method).upper()
        host, path = self._target(url)
        route = (method, host, urlsplit(url).path or '/')
        account = route in _ROUTES[self.provider]
        if self._probe and route != ( _PROBES[self.provider][0],
                urlsplit(_PROBES[self.provider][1]).hostname,
                urlsplit(_PROBES[self.provider][1]).path or '/'):
            raise NetdiskHTTPError('账户验证不能调用业务写入接口')
        timeout = kwargs.pop('timeout', 60)
        kwargs.pop('allow_redirects', None)  # 所有 API/上传都拒绝跳转，不重发请求体。
        if (kwargs.pop('verify', True) is not True or kwargs.pop('proxies', None)
                or kwargs.pop('auth', None) is not None or self.auth is not None):
            raise NetdiskHTTPError('网盘 TLS、代理或认证配置不符合安全策略')
        try:
            wire._reject_proxy(self)
        except Exception:
            raise NetdiskHTTPError('网盘代理未纳入受控传输，已拒绝连接') from None
        supplied = kwargs.pop('headers', {}) or {}
        if not isinstance(supplied, dict):
            raise NetdiskHTTPError('网盘请求头格式异常')
        credentials = account and host != 'appversion.115.com'
        headers = dict(self.headers) if credentials else {'User-Agent': 'FMJJ-Netdisk/1.0'}
        headers.update(supplied)
        if credentials:
            headers['Cookie'] = self._cookie
        elif any(str(k).lower() == 'cookie' for k in supplied):
            raise NetdiskHTTPError('上传目标不得接收账户凭据')
        clean, total = {}, 0
        for name, value in headers.items():
            lower = str(name).lower()
            if (not isinstance(name, str) or not isinstance(value, str)
                    or (lower not in _HEADERS and lower not in _EXTRA_HEADERS
                        and not lower.startswith(_PREFIXES))
                    or any(ord(c) < 32 or ord(c) == 127 for c in name + value)):
                # requests 的默认 Accept-Encoding/Connection 不参与受控请求。
                if lower in ('accept-encoding', 'connection'):
                    continue
                raise NetdiskHTTPError('网盘请求头不符合安全策略')
            try:
                total += len(name.encode('ascii')) + len(value.encode('latin-1')) + 4
            except UnicodeError:
                raise NetdiskHTTPError('网盘请求头编码异常') from None
            if total > 32768 or lower in clean:
                raise NetdiskHTTPError('网盘请求头超过上限或重复')
            clean[lower] = value
        clean['accept-encoding'] = 'identity'
        allowed = {'params', 'data', 'json'}
        if set(kwargs) - allowed:
            raise NetdiskHTTPError('网盘请求参数不符合安全策略')
        try:
            prepared = requests.Request(method, url, headers=clean, **kwargs).prepare()
            host, path = self._target(prepared.url)
            if (method, host, urlsplit(prepared.url).path or '/') != route:
                raise ValueError('route changed')
            if self._probe:
                query = parse_qs(urlsplit(prepared.url).query, keep_blank_values=True)
                fixed = parse_qs(urlsplit(_PROBES[self.provider][1]).query)
                if any(query.get(key) != value for key, value in fixed.items()):
                    raise ValueError('probe query changed')
            if not account:
                with self._lock:
                    ticket = self._tickets.get((method, prepared.url), 0)
                if ticket <= time.monotonic():
                    raise ValueError('upload ticket')
            body = prepared.body or b''
            if isinstance(body, str):
                body = body.encode('utf-8')
            length = len(body)
            limit = MAX_UPLOAD if not account or host.endswith('.pcs.baidu.com') else MAX_FORM
            if length > limit or (not isinstance(body, bytes) and not hasattr(body, 'read')):
                raise ValueError('body')
            headers = dict(prepared.headers)
            if method != 'GET' or length:
                headers['Content-Length'] = str(length)
            values = timeout if isinstance(timeout, (tuple, list)) else (timeout,)
            durations = [float(v) for v in values]
            if not durations or any(not 0 < value <= 1800 for value in durations):
                raise ValueError('timeout')
            duration = max(durations)
            deadline = min(self.deadline, time.monotonic() + duration)
        except Exception:
            raise NetdiskHTTPError('网盘请求大小、参数或时限异常') from None
        binary = route == ('POST', 'uplb.115.com', '/4.0/initupload.php')
        return self._exchange(method, host, path, headers, body, length, deadline,
                              json_response=account and not binary)

    def _exchange(self, method, host, path, headers, body, length, deadline, *, json_response):
        connection = raw = None
        try:
            addresses = wire._addresses(host, self._stopped, deadline)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs(ssl.Purpose.SERVER_AUTH)
            connection = wire._PinnedHTTPSConnection(host, addresses,
                min(30, max(.01, deadline - time.monotonic())), context, self._stopped, deadline)
            connection.connect()
            connection._download_socket = connection.sock
            wire._watch_transfer(connection, self._stopped, deadline)
            self.check_active()
            wire._check_active(self._stopped, deadline)
            connection.putrequest(method, path, skip_accept_encoding=True)
            for name, value in headers.items():
                connection.putheader(name, value)
            connection.endheaders()
            sent = 0
            while sent < length:
                self.check_active()
                wire._check_active(self._stopped, deadline)
                chunk = body[sent:sent + 65536] if isinstance(body, bytes) else body.read(min(65536, length - sent))
                self.check_active()
                wire._check_active(self._stopped, deadline)
                if not isinstance(chunk, bytes) or not chunk or sent + len(chunk) > length:
                    raise NetdiskHTTPError('上传内容与声明大小不一致，已停止')
                connection.send(chunk)
                sent += len(chunk)
            raw = connection.getresponse()
            response = wire.DownloadResponse(connection, raw, self._stopped, deadline)
            if not 200 <= response.status_code < 300:
                raise NetdiskHTTPError('网盘请求被拒绝或发生跳转；未自动重发')
            if response.content_length is not None and response.content_length > MAX_RESPONSE:
                raise NetdiskHTTPError('网盘响应超过大小上限')
            kind = response.headers.get('content-type', '').split(';')[0].strip().lower()
            if json_response and not (kind == 'application/json' or
                    kind.startswith('application/') and kind.endswith('+json')):
                raise NetdiskHTTPError('网盘响应类型已变化，已停止')
            content = bytearray()
            for chunk in response.iter_content(65536):
                self.check_active()
                content.extend(chunk)
                if len(content) > MAX_RESPONSE:
                    raise NetdiskHTTPError('网盘响应超过大小上限')
            self.check_active()
            result = requests.Response()
            result.status_code = response.status_code
            result._content = bytes(content)
            result.encoding = 'utf-8'
            # 不把响应 Set-Cookie、位置或签名 URL 留到结果/共享 Cookie jar。
            result.headers.update({k: v for k, v in response.headers.items()
                                   if k in ('content-type', 'content-length', 'etag')})
            if json_response:
                load_json_object(bytes(content))
            return result
        except NetdiskHTTPError:
            self.revoke()
            raise
        except Exception:
            self.revoke()
            raise NetdiskHTTPError('网盘连接或响应失败；操作结果不明，未自动重发') from None
        finally:
            wire._close_transport(connection, raw)


def account_probe(provider, cookie, *, headers=None, params=None, data=None):
    """管理入口验证候选登录态；只能执行登记的单次只读账户请求。"""
    if provider not in _PROBES:
        raise NetdiskHTTPError('账户验证平台未登记')
    method, url = _PROBES[provider]
    with NetdiskSession(provider, cookie, _probe=True) as session:
        session.deadline = time.monotonic() + 15
        return session.request(method, url, headers=headers, params=params, data=data, timeout=10).json()
