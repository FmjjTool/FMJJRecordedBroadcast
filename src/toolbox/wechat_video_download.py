"""L4 bounded CDN transfer, verified pinned TLS, atomic non-overwriting output."""
from __future__ import annotations

import http.client
import os
from pathlib import Path
import re
import socket
import ssl
import tempfile
import threading
import time
from urllib.parse import urljoin, urlsplit

from toolbox.wechat_capture_proxy import _public_addresses
from toolbox.wechat_video_protocol import VideoError, media_url

_DNS_SLOTS = threading.BoundedSemaphore(4)
_MAX_FILE = 20 * 1024**3


def _addresses(host, cancelled):
    if not _DNS_SLOTS.acquire(blocking=False):
        raise VideoError('网络解析繁忙，请稍后重试')
    done, result = threading.Event(), []

    def resolve():
        try:
            result.extend(_public_addresses(host, socket.getaddrinfo))
        except Exception:
            pass
        finally:
            _DNS_SLOTS.release()
            done.set()
    try:
        threading.Thread(target=resolve, daemon=True, name='wechat-video-dns').start()
    except Exception:
        _DNS_SLOTS.release()
        raise VideoError('无法启动媒体域名解析，请稍后重试') from None
    deadline = time.monotonic() + 3
    while not done.wait(0.1):
        if cancelled() or time.monotonic() >= deadline:
            raise VideoError('下载已停止' if cancelled() else '媒体域名解析超时')
    if not result:
        raise VideoError('媒体域名不可用或指向非公网地址')
    return result


def _open(url, cancelled):
    parts = urlsplit(media_url(url))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    context.keylog_filename = None
    context.set_alpn_protocols(['http/1.1'])
    for address in _addresses(parts.hostname, cancelled)[:4]:
        if cancelled():
            raise VideoError('下载已停止')
        raw = None
        connection = http.client.HTTPSConnection(parts.hostname, timeout=10, context=context)
        try:
            raw = socket.create_connection((address, 443), timeout=5)
            connection.sock = context.wrap_socket(raw, server_hostname=parts.hostname)
            connection.sock.settimeout(10)
            raw = None
            connection.request('GET', parts.path + ('?' + parts.query if parts.query else ''),
                               headers={'Accept': 'video/mp4,application/octet-stream',
                                        'Accept-Encoding': 'identity',
                                        'User-Agent': 'Mozilla/5.0',
                                        'Referer': 'https://channels.weixin.qq.com/'})
            return connection, connection.getresponse()
        except Exception:
            connection.close()
            if raw is not None:
                raw.close()
    raise VideoError('无法连接媒体服务，请重新捕获后重试')


def cipher_available():
    try:
        from toolbox.wechat_video_cipher import generate_keystream  # noqa: F401
        return True
    except ImportError:
        return False


def download_video(item, directory, stem, *, cancelled=lambda: False, progress=None, opener=None):
    """Return final Path only after length/MP4 validation; never overwrite."""
    opener = opener or _open
    if (not isinstance(stem, str) or not stem or len(stem) > 180
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', stem)
            or stem.endswith((' ', '.')) or stem in ('.', '..')
            or re.fullmatch(r'(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?', stem)):
        raise VideoError('视频文件名无效')
    url = media_url(item['url'])
    seed = item.get('decode_key', '')
    if seed:
        if not cipher_available():
            raise VideoError('此视频需要媒体解码，当前版本尚不支持')
        from toolbox.wechat_video_cipher import generate_keystream
        mask = generate_keystream(int(seed), 131072)
    else:
        mask = b''
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    connection = response = None
    temporary = None
    try:
        for redirect in range(4):
            if cancelled():
                raise VideoError('下载已停止')
            connection, response = opener(url, cancelled)
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader('Location', '')
                response.close()
                connection.close()
                url = media_url(urljoin(url, location))
                continue
            break
        else:
            raise VideoError('媒体重定向次数过多')
        if response.status != 200:
            raise VideoError('媒体地址已失效或不可访问，请重新捕获')
        kind = response.getheader('Content-Type', '').split(';')[0].lower()
        if kind and not (kind.startswith('video/') or kind in ('application/octet-stream', 'binary/octet-stream')):
            raise VideoError('媒体服务没有返回视频文件')
        if response.getheader('Content-Encoding', 'identity').lower() not in ('identity', ''):
            raise VideoError('媒体传输格式不支持')
        raw_length = response.getheader('Content-Length', '')
        if raw_length and (not raw_length.isdigit() or int(raw_length) > _MAX_FILE):
            raise VideoError('媒体大小无效或超过20GB限制')
        total = int(raw_length) if raw_length else 0
        descriptor, temporary = tempfile.mkstemp(prefix='.fmjj-video-', suffix='.part', dir=directory)
        received = 0
        first = bytearray()
        with os.fdopen(descriptor, 'wb') as output:
            while True:
                if cancelled():
                    raise VideoError('下载已停止')
                chunk = response.read(65536)
                if not chunk:
                    break
                if received < len(mask):
                    portion = min(len(chunk), len(mask) - received)
                    chunk = bytes(a ^ b for a, b in zip(chunk[:portion], mask[received:received + portion])) + chunk[portion:]
                if len(first) < 12:
                    first.extend(chunk[:12 - len(first)])
                    if len(first) >= 8 and first[4:8] != b'ftyp':
                        raise VideoError('媒体解码或MP4格式校验失败，未保存文件')
                received += len(chunk)
                if received > _MAX_FILE:
                    raise VideoError('媒体超过20GB限制')
                output.write(chunk)
                if progress:
                    progress(received, total)
            if received < 12 or (raw_length and received != total):
                raise VideoError('媒体传输不完整，请重新下载')
            output.flush()
            os.fsync(output.fileno())
        for count in range(1000):
            if cancelled():
                raise VideoError('下载已停止')
            suffix = '' if count == 0 else f' ({count})'
            final = directory / (stem + suffix + '.mp4')
            try:
                # Both files share a filesystem: atomic fail-if-exists publish.
                os.link(temporary, final)
                return final
            except FileExistsError:
                continue
        raise VideoError('同名文件过多，请选择其他导出位置')
    except VideoError:
        raise
    except Exception:
        raise VideoError('视频下载失败，请检查网络或重新捕获') from None
    finally:
        for resource in (response, connection):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    pass
        if temporary is not None:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass
