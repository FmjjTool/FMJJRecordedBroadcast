"""抖音弹幕专用传输：限定平台目标、固定公网地址、TLS 和接收额度。

不读取账户或配置，不保存会话；调用方仅在内存中传递握手头。
"""
from __future__ import annotations

import re
import base64
import hashlib
import hmac
import os
import socket
import ssl
import time
from urllib.parse import urlsplit

MAX_FRAME_BYTES = 4 * 1024 * 1024


def checked_target(url):
    if (type(url) is not str or not 0 < len(url) <= 65536
            or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in url)
            or '\\' in url or '#' in url):
        raise ValueError("弹幕目标无效")
    try:
        target = urlsplit(url)
        host = target.hostname or ''
        valid = (target.scheme == 'wss' and target.port in (None, 443)
                 and target.username is None and target.password is None
                 and re.fullmatch(r'[a-z0-9.-]{1,253}', host)
                 and host.endswith('.douyin.com')
                 and target.path.rstrip('/') == '/webcast/im/push/v2')
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("弹幕目标不在受控平台范围内")
    return target


def cookie_fields(value):
    """只接收有界、无重复和控制字符的请求头，不回显拒绝内容。"""
    if (type(value) is not str or len(value) > 16384
            or any(ord(ch) < 32 or ord(ch) > 126 for ch in value)):
        raise ValueError("弹幕会话信息无效")
    result = {}
    if not value:
        return result
    for part in value.split(';'):
        if not part.strip():
            continue
        name, sep, content = part.strip().partition('=')
        name, content = name.strip(), content.strip()
        if (not sep or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}", name)
                or name in result):
            raise ValueError("弹幕会话信息无效")
        result[name] = content
    return result


def open_socket(url, cancelled):
    """只连接已解析的公网 IP；保留原平台主机的 SNI 与证书验证。"""
    from toolbox.quark.download_http import _addresses

    target = checked_target(url)
    deadline = time.monotonic() + 10
    addresses = _addresses(target.hostname, cancelled, deadline)
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    for family, address in addresses:
        stream = None
        try:
            if cancelled() or time.monotonic() >= deadline:
                break
            stream = socket.socket(family, socket.SOCK_STREAM)
            stream.settimeout(min(3.0, max(.01, deadline - time.monotonic())))
            stream.connect((address, 443))
            stream = context.wrap_socket(stream, server_hostname=target.hostname)
            if cancelled() or time.monotonic() >= deadline:
                stream.close()
                break
            return stream
        except (OSError, ssl.SSLError):
            if stream is not None:
                stream.close()
        except BaseException:
            if stream is not None:
                stream.close()
            raise
    raise OSError("弹幕安全连接未能建立")


def new_websocket():
    """在读取载荷前限制单帧及分片消息总量，不依赖收完后的长度检查。"""
    import websocket

    class IsolatedWebSocket(websocket.WebSocket):
        def connect(self, url, **options):
            # websocket-client 的默认握手使用进程级 CookieJar。此处不读写它，
            # 避免重连/换号时夹带其它连接留下的响应票据。
            target = checked_target(url)
            self.sock = options['socket']
            timeout = min(10.0, float(options.get('timeout', 10)))
            self.sock_opt.timeout = timeout
            self.sock.settimeout(timeout)
            key = base64.b64encode(os.urandom(16)).decode('ascii')
            path = target.path + ('?' + target.query if target.query else '')
            lines = ['GET ' + path + ' HTTP/1.1', 'Host: ' + target.hostname,
                     'Upgrade: websocket', 'Connection: Upgrade',
                     'Sec-WebSocket-Key: ' + key, 'Sec-WebSocket-Version: 13',
                     'Origin: https://live.douyin.com']
            seen = set()
            for header in options.get('header', []):
                name, separator, value = header.partition(':')
                name, value = name.lower(), value.strip()
                if (not separator or name not in ('user-agent', 'cookie') or name in seen
                        or len(header) > 32768
                        or any(ord(ch) < 32 or ord(ch) > 126 for ch in header)):
                    raise ValueError("弹幕握手头无效")
                if name == 'cookie':
                    cookie_fields(value)
                seen.add(name)
                lines.append(header)
            self.sock.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode('ascii'))
            deadline = time.monotonic() + timeout
            response = bytearray()
            while not response.endswith(b'\r\n\r\n'):
                if len(response) >= 65536 or time.monotonic() >= deadline:
                    raise websocket.WebSocketException("弹幕握手响应超限或超时")
                self.sock.settimeout(max(.01, deadline - time.monotonic()))
                piece = self.sock.recv(1)
                if not piece:
                    raise websocket.WebSocketException("弹幕握手连接关闭")
                response.extend(piece)
            rows = response.decode('latin-1').split('\r\n')
            if not re.fullmatch(r'HTTP/1\.[01] 101(?: .*)?', rows[0]):
                raise websocket.WebSocketException("弹幕握手未获平台接受")
            fields = {}
            for row in rows[1:-2]:
                name, separator, value = row.partition(':')
                name = name.lower()
                if not separator:
                    raise websocket.WebSocketException("弹幕握手响应无效")
                if name in ('upgrade', 'connection', 'sec-websocket-accept'):
                    if name in fields:
                        raise websocket.WebSocketException("弹幕握手响应无效")
                    fields[name] = value.strip()
            expected = base64.b64encode(hashlib.sha1(
                (key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode('ascii')).digest()).decode('ascii')
            if (fields.get('upgrade', '').lower() != 'websocket'
                    or 'upgrade' not in {v.strip().lower() for v in fields.get('connection', '').split(',')}
                    or not hmac.compare_digest(fields.get('sec-websocket-accept', ''), expected)):
                raise websocket.WebSocketException("弹幕握手校验失败")
            self.connected = True

    ws = IsolatedWebSocket()
    buffer = ws.frame_buffer
    read_length = buffer.recv_length
    message_bytes = 0

    def bounded_length():
        nonlocal message_bytes
        read_length()
        length = buffer.length
        fin, _, _, _, opcode, _, _ = buffer.header
        if length > MAX_FRAME_BYTES:
            raise websocket.WebSocketProtocolException("弹幕帧超过接收上限")
        if opcode in (0, 1, 2):
            if opcode in (1, 2):
                message_bytes = 0
            message_bytes += length
            if message_bytes > MAX_FRAME_BYTES:
                raise websocket.WebSocketProtocolException("弹幕消息超过接收上限")
            if fin:
                message_bytes = 0

    buffer.recv_length = bounded_length
    return ws
