"""L4 session proxy: exact video-account HTML + private same-origin callbacks.

Other public HTTPS hosts remain opaque. No headers, traffic, or bridge responses
are logged/saved. Reuses the bounded listener, DNS and socket lifecycle only;
does not change the public-account reading observer or its certificate.
"""
from __future__ import annotations

import http.client
import html
import json
import base64
import hashlib
import re
import secrets
import socket
import ssl
import struct
import threading
import time
import zlib

from toolbox.wechat_capture_proxy import (
    WechatCaptureProxy, _CaptureServer, _CaptureHandler, _connect_host,
)
from toolbox.wechat_video_protocol import (
    VIDEO_HOST, LITEAPP_HOST, MAX_PAYLOAD, DIAGNOSTIC_STAGES, BRIDGE_EVENTS,
    bridge_script, extract_videos,
)

_HTML_LIMIT = 8 * 1024 * 1024
_HOP = frozenset(('connection', 'proxy-connection', 'keep-alive', 'transfer-encoding',
                  'te', 'trailer', 'upgrade', 'proxy-authorization', 'proxy-authenticate'))


def _headers(stream):
    lines, total = [], 0
    while True:
        line = stream.readline(32769)
        total += len(line)
        if not line or total > 32768 or not line.endswith(b'\r\n'):
            raise ValueError
        if line == b'\r\n':
            return lines
        if line[:1] in (b' ', b'\t'):
            raise ValueError
        key, colon, value = line[:-2].partition(b':')
        if (not colon or not re.fullmatch(rb"[!#$%&'*+.^_|~0-9A-Za-z-]+", key)
                or any(c < 32 and c != 9 or c == 127 for c in value)):
            raise ValueError
        lines.append((key.decode('ascii').lower(), value.strip().decode('latin1')))


def _csp(value, nonce):
    directives = [d.split() for d in value.split(';') if d.split()]
    names = {d[0].lower() for d in directives}
    default = next((d[1:] for d in directives if d[0].lower() == 'default-src'), None)
    def script_sources(sources):
        # Adding a nonce disables an otherwise effective unsafe-inline. Preserve
        # those pages' existing inline scripts, which already permit our script.
        if ("'unsafe-inline'" in sources and not any(
                s.startswith(("'nonce-", "'sha256-", "'sha384-", "'sha512-")) for s in sources)):
            return sources
        return [s for s in sources if s != "'none'"] + ["'nonce-" + nonce + "'"]
    for words in directives:
        if words[0].lower() in ('script-src', 'script-src-elem'):
            words[1:] = script_sources(words[1:])
        elif words[0].lower() == 'connect-src':
            words[1:] = [s for s in words[1:] if s != "'none'"] + ["'self'"]
    if default is not None:
        if 'script-src' not in names:
            directives.append(['script-src'] + script_sources(default))
        if 'connect-src' not in names:
            directives.append(['connect-src'] + [s for s in default if s != "'none'"] + ["'self'"])
    return '; '.join(' '.join(d) for d in directives)


def _meta_csp(body, nonce):
    tag_pattern = r'''<meta\b(?:[^>"']|"[^"]*"|'[^']*')*>'''
    attr_pattern = r'''([\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))'''
    def replace(tag_match):
        tag = tag_match.group()
        attrs = {m.group(1).lower(): m for m in re.finditer(attr_pattern, tag)}
        equiv, content = attrs.get('http-equiv'), attrs.get('content')
        if equiv is None or content is None:
            return tag
        def value(match):
            return next(v for v in match.groups()[1:] if v is not None)
        if html.unescape(value(equiv)).lower() != 'content-security-policy':
            return tag
        policy = html.escape(_csp(html.unescape(value(content)), nonce), quote=True)
        return tag[:content.start()] + 'content="' + policy + '"' + tag[content.end():]
    return re.sub(tag_pattern, replace, body.decode('latin1'), flags=re.I).encode('latin1')


def inject_html(body, path, nonce, capability=''):
    marker = re.search(br'<head(?:\s[^>]*)?>', body, re.I)
    if marker is None:
        return body
    body = _meta_csp(body, nonce)
    marker = re.search(br'<head(?:\s[^>]*)?>', body, re.I)
    script = b'<script nonce="' + nonce.encode('ascii') + b'">' + bridge_script(path, capability) + b'</script>'
    return body[:marker.end()] + script + body[marker.end():]


def _capture_message(owner, body):
    try:
        event = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        return
    if (isinstance(event, dict) and set(event) == {'event'}
            and isinstance(event['event'], str) and event['event'] in BRIDGE_EVENTS):
        owner._record_stage(event['event'])
        return
    owner._record_stage('media_callbacks')
    for video in extract_videos(body):
        owner._record_stage('valid_media')
        owner._on_capture(video)


def _frame(opcode, body):
    length = len(body)
    header = bytes((0x80 | opcode, length)) if length < 126 else (
        bytes((0x80 | opcode, 126)) + struct.pack('!H', length) if length < 65536 else
        bytes((0x80 | opcode, 127)) + struct.pack('!Q', length))
    return header + body


def _exact(stream, count):
    value = bytearray()
    while len(value) < count:
        part = stream.read(count - len(value))
        if not part:
            raise ValueError
        value.extend(part)
    return bytes(value)


class _WebsocketReader:
    def __init__(self, owner, connection):
        self.owner, self.connection = owner, connection
        self.deadline = time.monotonic() + 125
        connection.settimeout(0.2)

    def read(self, count):
        while not self.owner._stopping.is_set() and time.monotonic() < self.deadline:
            try:
                return self.connection.recv(count)
            except (socket.timeout, ssl.SSLWantReadError):
                continue
        raise ValueError


def _websocket(owner, client, stream, headers):
    """One private channel; never reconnect or forward a media callback upstream."""
    origins = ('https://' + VIDEO_HOST, 'https://' + LITEAPP_HOST)
    if (headers.get('upgrade', '').lower() != 'websocket'
            or 'upgrade' not in headers.get('connection', '').lower().replace(' ', '').split(',')
            or headers.get('sec-websocket-version') != '13'
            or headers.get('origin') not in origins):
        return
    key = headers.get('sec-websocket-key', '')
    try:
        if len(key) != 24 or len(base64.b64decode(key, validate=True)) != 16:
            return
    except (ValueError, TypeError):
        return
    accept = base64.b64encode(hashlib.sha1(
        (key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode('ascii')).digest())
    client.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n'
                   b'Connection: Upgrade\r\nSec-WebSocket-Accept: ' + accept + b'\r\n\r\n')
    client.sendall(_frame(1, owner.callback_capability.encode('ascii')))
    # SSLSocket.recv can resume after timeout; a timed-out makefile cannot.
    # Poll a short timeout so Windows SSL reads never hold restoration hostage.
    stream = _WebsocketReader(owner, client)
    fragmented = None
    for _ in range(1024):
        if owner._stopping.is_set():
            return
        first, second = _exact(stream, 2)
        final, opcode = bool(first & 128), first & 15
        if first & 112 or not second & 128:
            return
        length = second & 127
        if length == 126:
            length = struct.unpack('!H', _exact(stream, 2))[0]
        elif length == 127:
            length = struct.unpack('!Q', _exact(stream, 8))[0]
        if length > MAX_PAYLOAD or (opcode >= 8 and (not final or length > 125)):
            return
        mask = _exact(stream, 4)
        data = bytes(value ^ mask[index % 4] for index, value in enumerate(_exact(stream, length)))
        if opcode == 8:
            client.sendall(_frame(8, b''))
            return
        if opcode == 9:
            client.sendall(_frame(10, data))
            continue
        if opcode == 10:
            continue
        if opcode == 1 and fragmented is None:
            fragmented = bytearray()
        elif opcode != 0 or fragmented is None:
            return
        if len(fragmented) + len(data) > MAX_PAYLOAD:
            return
        fragmented.extend(data)
        if final:
            _capture_message(owner, bytes(fragmented))
            fragmented = None


class _VideoHandler(_CaptureHandler):
    def handle(self):
        owner, client, upstream = self.server.owner, self.request, None
        owner._track(client)
        owner._record_stage('proxy_connections')
        try:
            client.settimeout(8)
            # Read precisely the CONNECT headers; never consume TLS bytes.
            raw = bytearray()
            while not raw.endswith(b'\r\n\r\n'):
                if owner._stopping.is_set() or len(raw) >= 32768:
                    return
                piece = client.recv(1)
                if not piece:
                    return
                raw.extend(piece)
            method, authority, version = bytes(raw).split(b'\r\n', 1)[0].decode('ascii').split(' ')
            host = _connect_host(authority)
            if method != 'CONNECT' or host is None or version not in ('HTTP/1.0', 'HTTP/1.1'):
                return
            if host == VIDEO_HOST:
                owner._record_stage('video_connects')
            # Establish verified TLS before acknowledging the intercepted host.
            for address in owner._resolve_public(host)[:4]:
                try:
                    upstream = owner._socket_factory((address, 443), timeout=5)
                    owner._track(upstream)
                    break
                except OSError:
                    continue
            if upstream is None:
                return
            if host == VIDEO_HOST:
                old = upstream
                upstream = owner._upstream_context.wrap_socket(old, server_hostname=host)
                owner._replace(old, upstream)
                owner._record_stage('upstream_tls')
            client.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            if host != VIDEO_HOST:
                return self._relay(owner, client, upstream, None)
            old = client
            client = owner._server_context.wrap_socket(old, server_side=True)
            owner._replace(old, client)
            owner._record_stage('client_tls')
            self._video_request(owner, client, upstream)
        except Exception:
            owner._record_stage('proxy_errors')  # Never expose URLs or headers.
        finally:
            for sock in (client, upstream):
                if sock is not None:
                    owner._untrack(sock)
                    try:
                        sock.close()
                    except OSError:
                        pass

    @staticmethod
    def _video_request(owner, client, upstream):
        # Do not prefetch websocket frames into a BufferedReader: the upgraded
        # channel uses the cancellable raw SSL reader above.
        with client.makefile('rb', buffering=0) as stream:
            line = stream.readline(32769)
            if len(line) > 32768 or not line.endswith(b'\r\n'):
                return
            method, target, version = line[:-2].decode('ascii').split(' ')
            if (method not in ('GET', 'POST', 'HEAD', 'OPTIONS')
                    or not target.startswith('/') or target.startswith('//')
                    or version not in ('HTTP/1.0', 'HTTP/1.1')):
                return
            headers = _headers(stream)
            values = {}
            for name, value in headers:
                if name in ('host', 'content-length', 'transfer-encoding', 'origin',
                            'sec-websocket-key', 'sec-websocket-version', 'upgrade') and name in values:
                    return
                values[name] = value
            if values.get('host', '').lower().split(':', 1)[0] not in (VIDEO_HOST, LITEAPP_HOST):
                return
            owner._record_stage('http_requests')
            if 'transfer-encoding' in values:
                client.sendall(b'HTTP/1.1 501 Not Implemented\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
                return
            length = values.get('content-length', '0')
            if not re.fullmatch(r'[0-9]{1,8}', length) or int(length) > MAX_PAYLOAD:
                return
            body = _exact(stream, int(length))
            if target == owner.callback_path:
                if method == 'GET' and not body:
                    return _websocket(owner, client, stream, values)
                if (method == 'POST' and values.get('content-type', '').split(';')[0] == 'application/json'
                        and values.get('origin', 'https://' + VIDEO_HOST)
                        in ('https://' + VIDEO_HOST, 'https://' + LITEAPP_HOST)):
                    _capture_message(owner, body)
                    client.sendall(b'HTTP/1.1 204 No Content\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n')
                return
            if target.startswith('/__fmjj_video_'):
                # A cached page may hold a previous session's endpoint. Its
                # private bridge body must never be forwarded to the website.
                owner._record_stage('stale_callback')
                client.sendall(b'HTTP/1.1 410 Gone\r\nCache-Control: no-store\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
                return
            output = [(k, v) for k, v in headers if k not in _HOP
                      and k not in ('accept-encoding', 'if-none-match', 'if-modified-since')]
            request = method + ' ' + target + ' HTTP/1.1\r\n'
            request += ''.join(k + ': ' + v + '\r\n' for k, v in output)
            upstream.sendall((request + 'Accept-Encoding: identity\r\nConnection: close\r\n\r\n').encode('latin1') + body)
            response = http.client.HTTPResponse(upstream, method=method)
            response.begin()
            is_html = response.status == 200 and response.getheader('Content-Type', '').lower().startswith('text/html')
            if is_html:
                owner._record_stage('html_responses')
            content = response.read(_HTML_LIMIT + 1) if is_html else b''
            changed, nonce = False, secrets.token_urlsafe(18)
            if is_html and len(content) <= _HTML_LIMIT:
                encoding = response.getheader('Content-Encoding', '').lower()
                plain = content
                if encoding in ('gzip', 'deflate'):
                    decoder = zlib.decompressobj(31 if encoding == 'gzip' else 15)
                    plain = decoder.decompress(content, _HTML_LIMIT + 1)
                    if not decoder.eof or decoder.unconsumed_tail or len(plain) > _HTML_LIMIT:
                        plain = None
                elif encoding not in ('', 'identity'):
                    plain = None
                if plain is not None:
                    injected = inject_html(plain, owner.callback_path, nonce, owner.callback_capability)
                    changed = injected != plain
                    if changed:
                        content = injected
                        owner._record_stage('html_injected')
            result = f'HTTP/1.1 {response.status} {response.reason}\r\n'
            for key, value in response.getheaders():
                name = key.lower()
                if name in _HOP or name == 'content-length':
                    continue
                if changed and name in ('content-encoding', 'etag', 'content-md5', 'cache-control', 'accept-ranges'):
                    continue
                if changed and name in ('content-security-policy', 'content-security-policy-report-only'):
                    value = _csp(value, nonce)
                result += key + ': ' + value + '\r\n'
            if changed:
                result += 'Cache-Control: no-store\r\n'
            result += 'Connection: close\r\n\r\n'
            client.sendall(result.encode('latin1') + content)
            if not changed:
                while not owner._stopping.is_set():
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    client.sendall(chunk)
            response.close()


class VideoCaptureProxy(WechatCaptureProxy):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.callback_path = '/__fmjj_video_' + secrets.token_urlsafe(24)
        self.callback_capability = secrets.token_urlsafe(32)

    def _record_stage(self, stage):
        if stage in DIAGNOSTIC_STAGES and self._on_diagnostic is not None:
            try:
                self._on_diagnostic(stage)
            except Exception:
                pass

    def start(self):
        if self._server is not None or self._stopping.is_set():
            raise RuntimeError('视频捕获服务尚未停止')
        self._server = _CaptureServer(self)
        self._server.RequestHandlerClass = _VideoHandler
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={'poll_interval': 0.1}, daemon=True,
                                        name='wechat-video-proxy')
        try:
            self._thread.start()
        except Exception:
            self._server.server_close()
            raise
        return self
