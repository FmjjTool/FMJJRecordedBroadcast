"""Qt-free image delivery: anonymous bounded input, worker RGBA, simple PNG.

Only this use case writes its disposable clipboard PNGs. Original encoded bytes
are never delivered to Qt, browsers, clipboard file consumers or OS viewers.
PNG output contains only fixed IHDR, RGBA scanlines, IDAT and IEND, with no input
metadata or codec/plugin execution in the application process.
"""
from __future__ import annotations

import re
import ssl
import struct
import time
import uuid
import zlib
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .image_probe import MAX_RASTER_BYTES, validate_raster
from .preview_images import PreviewBatch, PreviewStopped, RasterPixels

MAX_SOURCE_BYTES = 20 * 1024 * 1024
MAX_TRANSFER_BYTES = 64 * 1024 * 1024
MAX_SAFE_PNG_BYTES = MAX_RASTER_BYTES + 65536
MAX_IMAGES = 200
_CDNS = ("hdslb.com", "bilivideo.com", "sinaimg.cn", "douyinpic.com",
         "douyincdn.com", "byteimg.com", "ibytedtos.com", "kwaicdn.com",
         "xhscdn.com", "xhscdn.net", "gtimg.cn", "qqmusic.qq.com",
         "music.126.net", "kugou.com", "kugou.net", "kuwo.cn",
         "kuwo.com", "alicdn.com", "meituan.net", "piaoxingqiu.com")
_MIMES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp",
                    "image/bmp", "image/avif", "application/octet-stream"})
_REFERERS = (("gtimg.cn", "https://y.qq.com/"),
             ("music.126.net", "https://music.163.com/"),
             ("kugou.com", "https://www.kugou.com/"),
             ("kuwo.cn", "https://www.kuwo.cn/"),
             ("sinaimg.cn", "https://weibo.com/"),
             ("hdslb.com", "https://www.bilibili.com/"),
             ("bilivideo.com", "https://www.bilibili.com/"),
             ("douyinpic.com", "https://www.douyin.com/"),
             ("kwaicdn.com", "https://www.kuaishou.com/"),
             ("xhscdn.com", "https://www.xiaohongshu.com/"))


class DeliveryBatch(PreviewBatch):
    def __init__(self, check=None):
        super().__init__()
        self.transferred = 0
        self._checkpoint = check

    def check(self):
        super().check()
        if self._checkpoint is not None:
            self._checkpoint()

    def consume(self, count):
        self.transferred += count
        self.check()
        if self.transferred > MAX_TRANSFER_BYTES:
            self.cancel()
            raise PreviewStopped()

    def stopped(self):
        try:
            self.check()
            return False
        except Exception:
            return True


def safe_png(pixels, *, check=None):
    """Encode validated fixed-layout RGBA without reading an image container."""
    if type(pixels) is not RasterPixels:
        raise ValueError("图片预览不可用")
    value = validate_raster(pixels.value)
    checkpoint = check or (lambda: None)
    compressor = zlib.compressobj(1)
    chunks = []
    view = memoryview(value["data"])
    for offset in range(0, len(view), value["stride"]):
        checkpoint()
        chunks.append(compressor.compress(b"\0"))
        chunks.append(compressor.compress(view[offset:offset + value["stride"]]))
    chunks.append(compressor.flush())
    compressed = b"".join(chunks)
    checkpoint()

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    ihdr = struct.pack(">IIBBBBB", value["width"], value["height"], 8, 6, 0, 0, 0)
    result = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")
    if len(result) > MAX_SAFE_PNG_BYTES:
        raise ValueError("图片预览不可用")
    return result


def _target(url):
    if (type(url) is not str or not 0 < len(url) <= 16384
            or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in url)
            or "\\" in url or "#" in url):
        raise ValueError("图片地址不符合安全策略")
    if url.startswith("//"):
        url = "https:" + url
    # Known public media links historically used HTTP; only upgrade to TLS.
    if url.startswith("http://"):
        url = "https://" + url[7:]
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        valid = (parts.scheme == "https" and parts.port in (None, 443)
                 and parts.username is None and parts.password is None
                 and len(host) <= 253
                 and re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", host)
                 and any(host == suffix or host.endswith("." + suffix) for suffix in _CDNS)
                 and parts.netloc.lower() in (host, host + ":443"))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("图片目标尚未纳入受控 HTTPS 域名范围")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return url, host, path


def fetch_source(url, batch):
    """Fetch anonymous media using pinned public IP and original-host TLS."""
    from toolbox.quark import download_http as wire
    current, host, path = _target(url)
    for hop in range(4):
        batch.check()
        connection = raw = None
        try:
            addresses = wire._addresses(host, batch.stopped, batch.deadline)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            context.keylog_filename = None
            connection = wire._PinnedHTTPSConnection(host, addresses,
                min(5.0, max(.01, batch.deadline - time.monotonic())), context,
                batch.stopped, batch.deadline)
            connection.connect()
            batch.check()
            connection._download_socket = connection.sock
            connection._download_socket.settimeout(min(5.0, max(.01, batch.deadline - time.monotonic())))
            wire._watch_transfer(connection, batch.stopped, batch.deadline)
            headers = {"User-Agent": "FMJJ-Image-Delivery/1", "Accept": "image/*",
                       "Accept-Encoding": "identity", "Connection": "close"}
            for suffix, referer in _REFERERS:
                if host == suffix or host.endswith("." + suffix):
                    headers["Referer"] = referer
                    break
            connection.request("GET", path, headers=headers)
            raw = connection.getresponse()
            batch.check()
            response = wire.DownloadResponse(connection, raw, batch.stopped, batch.deadline)
            if response.status_code in (301, 302, 303, 307, 308):
                if hop == 3:
                    raise ValueError("图片跳转超过安全上限")
                current, host, path = _target(urljoin(current, response.headers.get("location", "")))
                continue
            if (response.status_code != 200
                    or response.headers.get("content-type", "").split(";", 1)[0].strip().lower() not in _MIMES
                    or response.content_length is not None and not 0 < response.content_length <= MAX_SOURCE_BYTES):
                raise ValueError("图片响应不符合安全策略")
            data = bytearray()
            for chunk in response.iter_content(65536):
                batch.consume(len(chunk))
                if len(chunk) > MAX_SOURCE_BYTES - len(data):
                    raise ValueError("图片超过大小上限")
                data.extend(chunk)
            batch.check()
            if not data:
                raise ValueError("图片为空")
            return bytes(data)
        except Exception:
            batch.check()
            raise ValueError("图片下载未完成") from None
        finally:
            if connection is not None:
                wire._close_transport(connection, raw)
    raise ValueError("图片下载未完成")


def _local_source(value, root, batch):
    from toolbox.media_file_guard import locked_directory
    project = Path(root).absolute()
    path = Path(value)
    if not path.is_absolute():
        path = project / path
    # Only existing downloaded public media can enter the copy use case.
    media = project / "download" / "已获取数据"
    try:
        relative = path.relative_to(media)
    except ValueError:
        raise ValueError("图片文件不在允许的媒体目录") from None
    if any(part in (".", "..") for part in relative.parts):
        raise ValueError("图片文件路径无效")
    data = bytearray()
    with locked_directory(path.parent) as directory, directory.file(path.name) as stream:
        while True:
            batch.check()
            chunk = stream.read(min(65536, MAX_SOURCE_BYTES + 1 - len(data)))
            if not chunk:
                break
            batch.consume(len(chunk))
            data.extend(chunk)
            if len(data) > MAX_SOURCE_BYTES:
                raise ValueError("图片超过大小上限")
    if not data:
        raise ValueError("图片为空")
    return bytes(data)


@dataclass(frozen=True, repr=False)
class CopyImage:
    path: str
    pixels: RasterPixels | None
    _owner: object


class _PinnedImage:
    def __init__(self, path, expected):
        from toolbox.media_file_guard import locked_directory
        self.stack = ExitStack()
        try:
            directory = self.stack.enter_context(locked_directory(path.parent))
            stream = self.stack.enter_context(directory.file(path.name))
            if stream.read(MAX_SAFE_PNG_BYTES + 1) != expected:
                raise ValueError("图片输出发生变化")
        except BaseException:
            self.stack.close()
            raise

    def __del__(self):
        self.stack.close()


def publish_png(data, folder, name):
    from toolbox.media_file_guard import locked_directory
    with locked_directory(Path(folder).absolute(), create=True) as directory:
        return directory.publish_bytes(name, data, MAX_SAFE_PNG_BYTES)


def prepare_copy_images(values, batch, *, project_root=None):
    """Return metadata-free PNG files; no source path reaches a consumer."""
    if type(values) not in (list, tuple) or not 0 < len(values) <= MAX_IMAGES:
        raise ValueError("单次最多复制 200 张图片")
    if project_root is None:
        from toolbox.config_manager import get_app_root
        project_root = get_app_root()
    from toolbox.config_manager import EXPORT_CATEGORIES, get_export_dir_readonly
    from . import resource_guard
    root = Path(get_export_dir_readonly()) / EXPORT_CATEGORIES["tcdoc"]
    folder = root / "中间层" / "图片缓存" / "剪贴板"
    identity = uuid.uuid4().hex
    results = []
    for index, value in enumerate(values, 1):
        batch.check()
        try:
            if type(value) is not str or not value or len(value) > 16384:
                raise ValueError("图片来源无效")
            data = (fetch_source(value, batch) if value.startswith(("https://", "http://", "//"))
                    else _local_source(value, project_root, batch))
            pixels = batch.decode(data, max_bytes=MAX_SOURCE_BYTES)
            encoded = safe_png(pixels, check=batch.check)
            batch.check()
            with resource_guard.reserve(len(encoded), root=root, check=batch.check):
                path = publish_png(encoded, folder, f"{identity}-{index:03d}.png")
                owner = _PinnedImage(path, encoded)
            results.append(CopyImage(str(path), pixels if len(values) == 1 else None, owner))
        except resource_guard.ResourceLimitError:
            batch.cancel()
            raise
        except (OSError, ValueError):
            batch.check()
            continue
    batch.check()
    return results, len(values) - len(results)
