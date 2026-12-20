"""Private, bounded media inputs for owned Windows FFmpeg children.

Remote URLs stay in memory. A loopback relay only serves the bound child PID;
all upstream connections use validated public addresses without environment
proxies or account credentials. HLS references are rewritten before delivery.
Local inputs remain pinned and cannot enable nested network protocols.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager, ExitStack
import ctypes
import http.client
import ipaddress
import math
import os
from pathlib import Path
import re
import socket
import threading
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

from .recording_cover_http import _resolve, _connect
from .recording_sidecar_output import locked_recording_directory as locked_directory

_BLOCKED = threading.Event()
_RETAINED = []
_MAX_BYTES = 128 * 1024**3
_MAX_RESOURCE = 64 * 1024**3
_MAX_PLAYLIST = 1024**2
_MAX_RATE = 32 * 1024**2
_HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z')
_RANGE = re.compile(r'bytes=([0-9]{1,12})-([0-9]{0,12})\Z')
# Each family is an execution allowlist, not a statement about CDN ownership.
# Unknown domains fail closed until an adapter/fixture review adds them.
_FAMILIES = (
    ('bilivideo.com', 'bilivideo.cn', 'biliapi.net', 'biliapi.com'),
    ('douyincdn.com', 'douyinvod.com', 'bytefcdn.com', 'bytecdn.cn', 'amemv.com'),
    ('kwai.net', 'ksyuncdn.com', 'gifshow.com', 'kuaishouzt.com', 'kwai-livestream.com'),
    ('weibocdn.com', 'scdn.co', 'sina.com.cn', 'sina.com'),
    ('xhscdn.com', 'xiaohongshu.com'),
    ('126.net', '163.com', 'netease.com'),
    ('myqcloud.com', 'wscdns.com', 'bdydns.com', 'myalicdn.com', 'kcdnvip.com',
     'cntv.cn', 'cctv.com', 'cctv.cn'),
)
# Douyin currently emits this dedicated live-edge host family alongside the
# older CDN families above. Keep the exception constrained to media pull hosts
# instead of allowing arbitrary subdomains of douyinliving.com.
_DOUYIN_LIVING_EDGE = re.compile(
    r'pull-flv-[a-z0-9]+(?:-admin)?\.douyinliving\.com\Z')
_DOUYIN_PULL_EDGE = re.compile(
    r'(?:pull-flv-[a-z0-9]+(?:-admin)?\.(?:douyincdn|douyinliving)\.com'
    r'|pull-hs-[a-z0-9]+\.flive\.douyincdn\.com'
    r'|pull-h5\.douyincdn\.com)\Z')
# These dispatch names are accepted only immediately after an authenticated
# pull-host redirect. They are never standalone media sources or family roots.
_DOUYIN_DISPATCH_EDGE = re.compile(
    r'(?:[a-f0-9]{32}\.v\.smtcdns\.net|[a-z0-9]{32,63}\.mediaainet\.com'
    r'|(?:[0-9]{1,3}-){4}[a-z0-9]{4,16}\.ksyungslb\.com'
    r'|rc[0-9]{1,6}[a-z]-[0-9]{1,4}\.jomodns\.com)\Z')
_REFS = frozenset({'https://live.douyin.com/', 'https://live.bilibili.com/',
    'https://live.kuaishou.com/', 'https://weibo.com/',
    'https://www.xiaohongshu.com/', 'https://look.163.com/',
    'https://tv.cctv.com/'})
_TAGS = frozenset({'EXTM3U', 'EXT-X-VERSION', 'EXT-X-TARGETDURATION',
    'EXT-X-MEDIA-SEQUENCE', 'EXT-X-DISCONTINUITY-SEQUENCE', 'EXT-X-ENDLIST',
    'EXT-X-PLAYLIST-TYPE', 'EXT-X-I-FRAMES-ONLY', 'EXT-X-INDEPENDENT-SEGMENTS',
    'EXT-X-START', 'EXTINF', 'EXT-X-BYTERANGE', 'EXT-X-DISCONTINUITY',
    'EXT-X-PROGRAM-DATE-TIME', 'EXT-X-DATERANGE', 'EXT-X-GAP',
    'EXT-X-STREAM-INF', 'EXT-X-MEDIA', 'EXT-X-I-FRAME-STREAM-INF',
    'EXT-X-MAP', 'EXT-X-KEY', 'EXT-X-SESSION-KEY', 'EXT-X-SERVER-CONTROL',
    'EXT-X-PART-INF', 'EXT-X-PART', 'EXT-X-PRELOAD-HINT', 'EXT-X-RENDITION-REPORT'})
_URI_TAGS = frozenset({'EXT-X-MEDIA', 'EXT-X-I-FRAME-STREAM-INF', 'EXT-X-MAP',
    'EXT-X-KEY', 'EXT-X-SESSION-KEY', 'EXT-X-PART', 'EXT-X-PRELOAD-HINT',
    'EXT-X-RENDITION-REPORT'})


class MediaInputError(RuntimeError):
    def __init__(self, code='input'):
        self.code = code if code in {'input', 'network', 'playlist', 'budget',
            'cancelled', 'timeout', 'cleanup', 'client'} else 'network'
        super().__init__('媒体输入安全校验或传输失败（%s）' % self.code)


def _public_ipv4_host(host):
    try:
        address = ipaddress.ip_address(host)
        return bool(isinstance(address, ipaddress.IPv4Address) and address.is_global
                    and not any((address.is_private, address.is_loopback, address.is_reserved,
                                 address.is_link_local, address.is_multicast,
                                 address.is_unspecified)))
    except (TypeError, ValueError):
        return False


def _target(url, family=None, *, allow_douyin_edge_redirect=False):
    try:
        if (not isinstance(url, str) or not 0 < len(url) <= 16384
                or any(ord(c) <= 32 or ord(c) >= 127 for c in url)
                or '\\' in url or '#' in url):
            raise ValueError
        p = urlsplit(url)
        host = (p.hostname or '').lower()
        if (p.scheme not in ('http', 'https')
                or (not _HOST.fullmatch(host) and not _public_ipv4_host(host))
                or len(host) > 253 or p.username is not None or p.password is not None
                or p.port not in (None, 443 if p.scheme == 'https' else 80)):
            raise ValueError
        if _public_ipv4_host(host):
            selected = 1 if allow_douyin_edge_redirect and family == 1 else None
        else:
            selected = next((i for i, group in enumerate(_FAMILIES)
                if any(host == suffix or host.endswith('.' + suffix) for suffix in group)), None)
        if selected is None and _DOUYIN_LIVING_EDGE.fullmatch(host):
            selected = 1
        if (selected is None and allow_douyin_edge_redirect and family == 1
                and _DOUYIN_DISPATCH_EDGE.fullmatch(host)):
            selected = 1
        if selected is None or (family is not None and selected != family):
            raise ValueError
        path = p.path or '/'
        if p.query:
            path += '?' + p.query
        return host, path, p.scheme, selected
    except Exception:
        raise MediaInputError('input') from None


def _secure_media_source(url):
    """Authenticate dedicated Douyin pull hosts before trusting edge redirects."""
    host, _path, scheme, family = _target(url)
    if family != 1 or scheme != 'http' or not _DOUYIN_PULL_EDGE.fullmatch(host):
        return url
    parsed = urlsplit(url)
    upgraded = urlunsplit(('https', host, parsed.path, parsed.query, ''))
    _target(upgraded, family=family)
    return upgraded


def _headers(values):
    if values is None:
        return {}
    if not isinstance(values, dict) or len(values) > 2:
        raise MediaInputError('input')
    result = {}
    for key, value in values.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise MediaInputError('input')
        low = key.lower()
        if (low not in {'user-agent', 'referer'} or low in result
                or len(value) > 512 or any(ord(c) < 32 or ord(c) >= 127 for c in value)
                or (low == 'referer' and value not in _REFS)):
            raise MediaInputError('input')
        if value:
            result[low] = value
    return result


def _client_pid(client_port, server_port):
    """Look up the exact IPv4 loopback client TCP tuple; no process-name matching."""
    if os.name != 'nt':
        raise MediaInputError('client')
    api = ctypes.WinDLL('iphlpapi', use_last_error=True).GetExtendedTcpTable
    api.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.c_bool,
                    ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    api.restype = ctypes.c_ulong
    size = ctypes.c_ulong()
    if api(None, ctypes.byref(size), False, socket.AF_INET, 5, 0) not in (0, 122):
        raise MediaInputError('client')
    if not 4 <= size.value <= 16 * 1024**2:
        raise MediaInputError('client')
    buf = ctypes.create_string_buffer(size.value)
    if api(buf, ctypes.byref(size), False, socket.AF_INET, 5, 0):
        raise MediaInputError('client')
    count = ctypes.c_uint32.from_buffer(buf).value
    if count > (size.value - 4) // 24:
        raise MediaInputError('client')
    loop = int.from_bytes(socket.inet_aton('127.0.0.1'), 'little')
    for index in range(count):
        row = (ctypes.c_uint32 * 6).from_buffer(buf, 4 + index * 24)
        if (row[0] == 5 and row[1] == row[3] == loop
                and socket.ntohs(row[2] & 65535) == client_port
                and socket.ntohs(row[4] & 65535) == server_port):
            return row[5]
    raise MediaInputError('client')


class _Relay:
    def __init__(self, source, headers, timeout, cancel):
        _host, _path, _scheme, self.family = _target(source)
        self._headers = _headers(headers)
        self._deadline = time.monotonic() + timeout
        self._cancel = cancel
        self._stop = threading.Event()
        self._bound = threading.Event()
        self._owner = None
        self._lock = threading.RLock()
        self._sockets = set()
        self._watches = set()
        self._responses = set()
        self._cleanup_fault = False
        self._routes = OrderedDict({0: (source, 0)})
        self._urls = {source: 0}
        self._route_bytes = len(source)
        self._serial = 0
        self._total = self._requests = 0
        self._rate_start = time.monotonic()
        self._rate_bytes = 0
        self.error = ''
        self._threads = []
        self._server = None
        try:
            self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            self._server.bind(('127.0.0.1', 0))
            self._server.listen(4)
            self._server.settimeout(0.2)
            self.port = self._server.getsockname()[1]
            self.input_args = ['-protocol_whitelist', 'http,tcp',
                '-format_whitelist', 'flv,mpegts,hls,mov,aac,mp3',
                '-rw_timeout', '15000000', '-i', self._local(0)]
            for index in range(4):
                thread = threading.Thread(target=self._serve, daemon=True,
                    name='media-input-relay-%d' % index)
                self._threads.append(thread)
                thread.start()
        except Exception:
            if not self.close():
                raise MediaInputError('cleanup') from None
            raise MediaInputError('network') from None

    def _local(self, key):
        # FFmpeg's HLS demuxer requires a media extension. Only a fixed set is
        # exposed; no source path, query, or signature crosses into argv/HLS.
        url, _depth = self._routes[key]
        suffix = Path(urlsplit(url).path).suffix.lower()
        if suffix not in {'.m3u8', '.ts', '.mp4', '.m4s', '.aac', '.mp3', '.flv'}:
            suffix = '.ts'
        return 'http://127.0.0.1:%d/media/%d%s' % (self.port, key, suffix)

    def bind(self, owner):
        if self._bound.is_set() or type(owner.pid) is not int or owner.pid <= 0:
            raise MediaInputError('client')
        self._owner = owner
        self._bound.set()

    def _cancelled(self):
        try:
            return self._stop.is_set() or bool(self._cancel is not None and self._cancel())
        except Exception:
            return True

    def _check(self):
        if self._cleanup_fault:
            raise MediaInputError('cleanup')
        if self._cancelled():
            raise MediaInputError('cancelled')
        if time.monotonic() >= self._deadline:
            raise MediaInputError('timeout')

    def _register(self, url, depth):
        _target(url, self.family)
        if depth > 8:
            raise MediaInputError('playlist')
        with self._lock:
            key = self._urls.get(url)
            if key is not None:
                # Cache reuse must not reset ancestry depth on cyclic playlists.
                previous, old_depth = self._routes[key]
                self._routes[key] = (previous, max(depth, old_depth))
                self._routes.move_to_end(key)
                return self._local(key)
            self._serial += 1
            if self._serial > 1000000:
                raise MediaInputError('budget')
            key = self._serial
            self._routes[key] = (url, depth)
            self._urls[url] = key
            self._route_bytes += len(url)
            while len(self._routes) > 4096 or self._route_bytes > 8 * 1024**2:
                old = next(k for k in self._routes if k != 0)
                removed, _ = self._routes.pop(old)
                self._urls.pop(removed, None)
                self._route_bytes -= len(removed)
            return self._local(key)

    def _playlist(self, body, base, depth):
        try:
            text = body.decode('utf-8-sig', 'strict')
            lines = text.splitlines()
            if not lines or lines[0].strip() != '#EXTM3U' or len(lines) > 8192:
                raise ValueError
            out = []
            for line in lines:
                self._check()
                line = line.strip()
                if len(line) > 16384 or any(ord(c) < 32 or ord(c) >= 127 for c in line):
                    raise ValueError
                if not line:
                    out.append('')
                elif not line.startswith('#'):
                    out.append(self._register(urljoin(base, line), depth + 1))
                elif line.startswith('#EXT'):
                    tag = line[1:].split(':', 1)[0]
                    if tag not in _TAGS or '{$' in line:
                        raise ValueError
                    if 'URI' in line:
                        if tag not in _URI_TAGS:
                            raise ValueError
                        pattern = r'(?:(?<=:)|(?<=,))URI="([^"\r\n]+)"(?=,|$)'
                        matches = list(re.finditer(pattern, line))
                        if len(matches) != 1 or line.count('URI=') != 1:
                            raise ValueError
                        match = matches[0]
                        replacement = self._register(urljoin(base, match.group(1)), depth + 1)
                        line = line[:match.start(1)] + replacement + line[match.end(1):]
                    if tag in {'EXT-X-KEY', 'EXT-X-SESSION-KEY'}:
                        # Encrypted segments cannot be inspected before FFmpeg
                        # decrypts them. Keep them out of this relay's demux
                        # boundary until a private segment transport exists.
                        if not re.search(r'(?:[:,])METHOD=NONE(?:,|$)', line):
                            raise ValueError
                        if 'KEYFORMAT=' in line and 'KEYFORMAT="identity"' not in line:
                            raise ValueError
                    out.append(line)
                else:
                    # Comments never need to carry source URLs or metadata.
                    out.append('#')
            result = ('\n'.join(out) + '\n').encode('ascii')
            if len(result) > 2 * _MAX_PLAYLIST:
                raise ValueError
            return result
        except MediaInputError:
            raise
        except Exception:
            raise MediaInputError('playlist') from None

    def _open(self, url, range_value):
        current = _secure_media_source(url)
        allow_edge_redirect = False
        for hop in range(4):
            self._check()
            host, path, scheme, family = _target(
                current, self.family, allow_douyin_edge_redirect=allow_edge_redirect)
            trusted_douyin_edge = bool(family == 1 and scheme == 'https'
                                      and _DOUYIN_PULL_EDGE.fullmatch(host))
            allow_edge_redirect = False
            addresses = _resolve(host, self._cancelled, self._deadline)
            sock = stop = watcher = response = None
            try:
                if scheme == 'https':
                    sock = _connect(host, addresses, self._cancelled, self._deadline)
                else:
                    family, address = addresses[0]
                    sock = socket.socket(family, socket.SOCK_STREAM)
                    with self._lock:
                        self._sockets.add(sock)
                    stop, watcher = self._watch(sock)
                    sock.settimeout(min(5, max(.01, self._deadline - time.monotonic())))
                    sock.connect((address, 80) if family == socket.AF_INET else (address, 80, 0, 0))
                    if ipaddress.ip_address(sock.getpeername()[0]) != ipaddress.ip_address(address):
                        raise MediaInputError('network')
                with self._lock:
                    self._sockets.add(sock)
                sock.settimeout(min(10, max(.01, self._deadline - time.monotonic())))
                if watcher is None:
                    stop, watcher = self._watch(sock)
                request = 'GET %s HTTP/1.1\r\nHost: %s\r\n' % (path, host)
                request += 'Accept: */*\r\nAccept-Encoding: identity\r\nConnection: close\r\n'
                for key, value in self._headers.items():
                    request += '%s: %s\r\n' % (key, value)
                if range_value:
                    request += 'Range: %s\r\n' % range_value
                sock.sendall((request + '\r\n').encode('ascii'))
                response = http.client.HTTPResponse(sock)
                with self._lock:
                    self._responses.add(response)
                response.begin()
                pairs = response.getheaders()
                if len(pairs) > 100 or sum(len(k) + len(v) + 4 for k, v in pairs) > 65536:
                    raise MediaInputError('network')
                headers = {}
                for key, value in pairs:
                    key = key.lower()
                    if (any(ord(c) < 32 or ord(c) == 127 for c in key + value)
                            or (key in headers and key in {'content-length', 'content-type',
                                'content-encoding', 'transfer-encoding', 'location', 'content-range'})):
                        raise MediaInputError('network')
                    headers[key] = value.strip()
                length = headers.get('content-length')
                if (length is not None and (not re.fullmatch(r'[0-9]{1,12}', length)
                        or int(length) > _MAX_RESOURCE)):
                    raise MediaInputError('budget')
                if (headers.get('content-encoding', 'identity').lower() != 'identity'
                        or headers.get('transfer-encoding', '').lower() not in ('', 'chunked')
                        or ('transfer-encoding' in headers and length is not None)):
                    raise MediaInputError('network')
                if response.status in (301, 302, 303, 307, 308):
                    location = headers.get('location', '')
                    if not location or hop >= 3:
                        raise MediaInputError('network')
                    current = urljoin(current, location)
                    allow_edge_redirect = trusted_douyin_edge
                    next_host, _next_path, next_scheme, _ = _target(
                        current, self.family, allow_douyin_edge_redirect=allow_edge_redirect)
                    if next_scheme == 'http' and (_DOUYIN_PULL_EDGE.fullmatch(next_host)
                            or _DOUYIN_DISPATCH_EDGE.fullmatch(next_host)):
                        parsed = urlsplit(current)
                        current = urlunsplit(('https', next_host, parsed.path, parsed.query, ''))
                    if not self._release(sock, stop, watcher, response):
                        raise MediaInputError('cleanup')
                    continue
                if response.status not in (200, 206):
                    raise MediaInputError('network')
                return response, headers, sock, stop, watcher, current
            except Exception:
                if not self._release(sock, stop, watcher, response):
                    raise MediaInputError('cleanup') from None
                self._check()
                raise MediaInputError('network') from None
        raise MediaInputError('network')

    def _fault(self):
        with self._lock:
            self._cleanup_fault = True
        _BLOCKED.set()
        if self not in _RETAINED:
            _RETAINED.append(self)

    def _watch(self, sock):
        stopped = threading.Event()

        def worker():
            while not stopped.wait(.05):
                if self._cancelled() or time.monotonic() >= self._deadline:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    try:
                        sock.close()
                    except Exception:
                        self._fault()
                    return

        watcher = threading.Thread(target=worker, daemon=True, name='media-input-watch')
        with self._lock:
            self._watches.add((sock, stopped, watcher))
        try:
            watcher.start()
        except Exception:
            stopped.set()
            with self._lock:
                self._watches.discard((sock, stopped, watcher))
            raise MediaInputError('network') from None
        return stopped, watcher

    def _release(self, sock, stop, watcher, response=None):
        ok = True
        if stop is not None:
            stop.set()
        if response is not None:
            try:
                response.close()
            except Exception:
                ok = False
                with self._lock:
                    self._responses.add(response)
            else:
                with self._lock:
                    self._responses.discard(response)
        if sock is not None:
            try:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
            except Exception:
                ok = False
                with self._lock:
                    self._sockets.add(sock)
            else:
                with self._lock:
                    self._sockets.discard(sock)
        if watcher is not None:
            try:
                if watcher is not threading.current_thread():
                    watcher.join(.5)
                if watcher.is_alive():
                    ok = False
                else:
                    with self._lock:
                        self._watches.discard((sock, stop, watcher))
            except Exception:
                ok = False
        if not ok:
            self._fault()
        return ok

    def _budget(self, count):
        self._check()
        with self._lock:
            self._total += count
            if self._total > _MAX_BYTES:
                raise MediaInputError('budget')
            now = time.monotonic()
            if now - self._rate_start >= 1:
                self._rate_start, self._rate_bytes = now, 0
            self._rate_bytes += count
            delay = max(0, self._rate_bytes / _MAX_RATE - (now - self._rate_start))
        if delay:
            self._stop.wait(min(delay, 1))
            self._check()

    def _request(self, client):
        data = bytearray()
        while b'\r\n\r\n' not in data:
            piece = client.recv(min(2048, 8193 - len(data)))
            if not piece:
                raise MediaInputError('client')
            data.extend(piece)
            if len(data) > 8192:
                raise MediaInputError('client')
        lines = bytes(data).decode('ascii', 'strict').split('\r\n')
        parts = lines[0].split(' ')
        if len(parts) != 3 or parts[0] != 'GET' or parts[2] not in ('HTTP/1.0', 'HTTP/1.1'):
            raise MediaInputError('client')
        match = re.fullmatch(r'/media/([0-9]{1,7})(?:.(?:m3u8|ts|mp4|m4s|aac|mp3|flv))?', parts[1])
        if not match:
            raise MediaInputError('client')
        range_value = None
        seen = set()
        for line in lines[1:]:
            if not line:
                break
            key, sep, value = line.partition(':')
            key, value = key.lower(), value.strip()
            if not sep or key in seen or key in {'origin', 'cookie', 'authorization',
                    'transfer-encoding', 'content-length', 'proxy-authorization'}:
                raise MediaInputError('client')
            seen.add(key)
            if key == 'host' and value != '127.0.0.1:%d' % self.port:
                raise MediaInputError('client')
            if key == 'range':
                if not _RANGE.fullmatch(value):
                    raise MediaInputError('client')
                range_value = value
        with self._lock:
            self._requests += 1
            if self._requests > 1000000:
                raise MediaInputError('budget')
            route = self._routes.get(int(match.group(1)))
            if route is None:
                raise MediaInputError('client')
            self._routes.move_to_end(int(match.group(1)))
        return route, range_value

    def _respond(self, client):
        (url, depth), range_value = self._request(client)
        response = sock = stop = watcher = None
        try:
            response, headers, sock, stop, watcher, current = self._open(url, range_value)
            prefix = bytearray()
            while len(prefix) < 512:
                chunk = response.read1(512 - len(prefix))
                self._budget(len(chunk))
                if not chunk:
                    break
                prefix.extend(chunk)
            first = bytes(prefix)
            mime = headers.get('content-type', '').split(';', 1)[0].lower()
            playlist = (first.lstrip(b'\xef\xbb\xbf\r\n\t ').startswith(b'#EXTM3U')
                or mime in {'application/vnd.apple.mpegurl', 'application/x-mpegurl',
                            'audio/mpegurl', 'audio/x-mpegurl'}
                or urlsplit(current).path.lower().endswith('.m3u8'))
            if playlist:
                body = bytearray(first)
                while True:
                    self._check()
                    chunk = response.read1(min(65536, _MAX_PLAYLIST - len(body) + 1))
                    if not chunk:
                        break
                    body.extend(chunk)
                    self._budget(len(chunk))
                    if len(body) > _MAX_PLAYLIST:
                        raise MediaInputError('budget')
                if ('content-length' in headers
                        and len(body) != int(headers['content-length'])):
                    raise MediaInputError('network')
                result = self._playlist(bytes(body), current, depth)
                client.sendall(('HTTP/1.1 200 OK\r\nConnection: close\r\n'
                    'Content-Type: application/vnd.apple.mpegurl\r\nContent-Length: %d\r\n\r\n' % len(result)).encode('ascii'))
                client.sendall(result)
                return
            recognized = (first.startswith(b'FLV')
                or (len(first) >= 188 and first[0] == 0x47
                    and (len(first) < 376 or first[188] == 0x47))
                or (len(first) >= 12 and first[4:8] in {b'ftyp', b'styp', b'moof'})
                or first.startswith(b'ID3')
                or (len(first) >= 2 and first[0] == 0xff and first[1] & 0xf6 == 0xf0))
            if not recognized:
                raise MediaInputError('network')
            reply = 'HTTP/1.1 %d OK\r\nConnection: close\r\nContent-Type: application/octet-stream\r\n' % response.status
            declared = headers.get('content-length')
            if declared is not None:
                reply += 'Content-Length: %s\r\n' % declared
            if response.status == 206:
                value = headers.get('content-range', '')
                if not re.fullmatch(r'bytes [0-9]{1,12}-[0-9]{1,12}/(?:[0-9]{1,12}|\*)', value):
                    raise MediaInputError('network')
                reply += 'Content-Range: %s\r\n' % value
            client.sendall((reply + '\r\n').encode('ascii'))
            count = len(first)
            client.sendall(first)
            while True:
                self._check()
                chunk = response.read1(min(65536, _MAX_RESOURCE - count + 1))
                if not chunk:
                    break
                count += len(chunk)
                self._budget(len(chunk))
                if count > _MAX_RESOURCE:
                    raise MediaInputError('budget')
                client.sendall(chunk)
            if declared is not None and count != int(declared):
                raise MediaInputError('network')
        finally:
            if not self._release(sock, stop, watcher, response):
                raise MediaInputError('cleanup') from None

    def _serve(self):
        while not self._stop.is_set():
            client = None
            try:
                self._check()
                client, peer = self._server.accept()
                client.settimeout(2)
                with self._lock:
                    self._sockets.add(client)
                if not self._bound.wait(3):
                    raise MediaInputError('client')
                self._check()
                owner = self._owner
                if owner is None or owner.poll() is not None or _client_pid(peer[1], self.port) != owner.pid:
                    raise MediaInputError('client')
                client.settimeout(10)
                self._respond(client)
            except socket.timeout:
                if client is not None and not self._stop.is_set():
                    self.error = 'timeout'
                    self._stop.set()
            except Exception as error:
                # Rejected foreign clients cannot cancel the legitimate owner.
                normal_disconnect = (isinstance(error, (BrokenPipeError, ConnectionResetError))
                    or self._stop.is_set())
                if client is not None and not isinstance(error, MediaInputError) and not normal_disconnect:
                    self.error = 'network'
                elif (isinstance(error, MediaInputError) and error.code != 'client'
                        and not self._stop.is_set()):
                    self.error = error.code
                if self.error:
                    self._stop.set()
            finally:
                if client is not None:
                    self._release(client, None, None)

    def close(self):
        self._stop.set()
        self._bound.set()
        sockets = [self._server]
        with self._lock:
            sockets.extend(self._sockets)
            watches = list(self._watches)
            responses = list(self._responses)
        ok = not self._cleanup_fault
        for sock in sockets:
            ok = self._release(sock, None, None) and ok
        for sock, stop, watcher in watches:
            ok = self._release(sock, stop, watcher) and ok
        for thread in self._threads:
            if thread.ident is not None and thread is not threading.current_thread():
                thread.join(5)
                if thread.is_alive():
                    ok = False
        for response in responses:
            ok = self._release(None, None, None, response) and ok
        with self._lock:
            ok = ok and not self._cleanup_fault and not self._sockets and not self._watches and not self._responses
        if ok:
            with self._lock:
                self._routes.clear()
                self._urls.clear()
                self._headers.clear()
                self._owner = None
        else:
            self._fault()
        return ok


class _Local:
    def __init__(self, path):
        self.input_args = ['-protocol_whitelist', 'file', '-format_whitelist',
            'mov,matroska,webm,avi,flv,mpegts,mpeg,aac,mp3,wav', '-i', str(path)]

    def bind(self, owner):
        return None


@contextmanager
def media_input(source, *, headers=None, timeout=86400, cancel=None):
    if (_BLOCKED.is_set() or isinstance(timeout, bool)
            or not isinstance(timeout, (float, int)) or not math.isfinite(timeout)
            or not 0 < timeout <= 86400 or (cancel is not None and not callable(cancel))):
        raise MediaInputError('input')
    if not isinstance(source, str) or not source or len(source) > 32760:
        raise MediaInputError('input')
    if source.startswith(('http://', 'https://')):
        relay = _Relay(source, headers, timeout, cancel)
        try:
            yield relay
        finally:
            try:
                closed = relay.close()
            except Exception:
                relay._fault()
                closed = False
            if not closed:
                raise MediaInputError('cleanup') from None
            if relay.error:
                raise MediaInputError(relay.error) from None
    else:
        path = Path(source)
        if (headers or not path.is_absolute() or path.suffix.lower() not in
                {'.mp4', '.mkv', '.mov', '.avi', '.webm', '.ts', '.flv', '.m4v',
                 '.aac', '.m4a', '.mp3', '.wav'}):
            raise MediaInputError('input')
        stack = ExitStack()
        try:
            directory = stack.enter_context(locked_directory(path.parent))
            pinned = stack.enter_context(directory.file(path.name))
            if not 0 < pinned.size <= _MAX_RESOURCE:
                raise MediaInputError('budget')
        except Exception as error:
            try:
                stack.close()
            except Exception:
                _BLOCKED.set()
                _RETAINED.append(stack)
                raise MediaInputError('cleanup') from None
            raise MediaInputError(getattr(error, 'code', 'input')) from None
        try:
            yield _Local(pinned.path)
        finally:
            try:
                stack.close()
            except Exception:
                _BLOCKED.set()
                _RETAINED.append(stack)
                raise MediaInputError('cleanup') from None


class _Direct(_Relay):
    """The same outbound boundary for the Python FLV tag writer."""
    def __init__(self, source, headers, timeout, cancel):
        _host, _path, _scheme, self.family = _target(source)
        self._headers = _headers(headers)
        self._deadline = time.monotonic() + timeout
        self._cancel = cancel
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._sockets = set()
        self._watches = set()
        self._responses = set()
        self._cleanup_fault = False
        self._total = 0
        self._rate_start = time.monotonic()
        self._rate_bytes = 0
        self.response, self.headers, self.sock, self.watch_stop, self.watcher, _ = self._open(source, None)
        self._count = 0
        self._declared = self.headers.get('content-length')
        if self.response.status != 200:
            if not self.close():
                raise MediaInputError('cleanup')
            raise MediaInputError('network')

    def read(self, size=65536):
        if type(size) is not int or not 0 < size <= 65536:
            raise MediaInputError('input')
        self._check()
        try:
            chunk = self.response.read1(size)
            self._count += len(chunk)
            self._budget(len(chunk))
            if self._count > _MAX_RESOURCE or (not chunk and self._declared is not None
                    and self._count != int(self._declared)):
                raise MediaInputError('budget')
            return chunk
        except MediaInputError:
            raise
        except Exception:
            raise MediaInputError('network') from None

    def close(self):
        self._stop.set()
        ok = self._release(self.sock, self.watch_stop, self.watcher, self.response)
        if ok and not self._cleanup_fault:
            self._headers.clear()
            return True
        self._fault()
        return False


@contextmanager
def open_media_stream(source, *, headers=None, timeout=86400, cancel=None):
    if (isinstance(timeout, bool) or not isinstance(timeout, (float, int))
            or not math.isfinite(timeout) or not 0 < timeout <= 86400
            or (cancel is not None and not callable(cancel)) or _BLOCKED.is_set()):
        raise MediaInputError('input')
    stream = _Direct(source, headers, timeout, cancel)
    try:
        yield stream
    finally:
        try:
            closed = stream.close()
        except Exception:
            closed = False
        if not closed:
            _BLOCKED.set()
            if stream not in _RETAINED:
                _RETAINED.append(stream)
            raise MediaInputError('cleanup') from None
