"""图片预览下载（L3）：有界网络读取与 Pillow 解码，不依赖 Qt。"""

from __future__ import annotations

import ipaddress
import math
import socket
import time
import warnings
from io import BytesIO
from urllib.parse import urlsplit

import httpx

DEFAULT_UA = "Mozilla/5.0"
DEFAULT_MAX_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
_ALLOWED_FORMATS = {"jpeg", "png", "webp", "gif", "bmp"}


def _timeout(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("图片请求时限无效")
    value = float(value)
    if not math.isfinite(value) or not 0 < value <= 120:
        raise ValueError("图片请求时限无效")
    return value


def _max_bytes(value) -> int:
    if value is None:
        return DEFAULT_MAX_BYTES
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= 64 * 1024 * 1024:
        raise ValueError("图片大小上限无效")
    return value


def _validate_image_bytes(data: bytes) -> None:
    try:
        from PIL import Image
    except ImportError:
        raise ValueError("预览图片解码依赖不可用") from None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as image:
                if str(getattr(image, "format", "") or "").lower() not in _ALLOWED_FORMATS:
                    raise ValueError("预览图片格式不受支持")
                if image.width <= 0 or image.height <= 0 or image.width * image.height > MAX_IMAGE_PIXELS:
                    raise ValueError("预览图片像素过大")
                image.load()
    except ValueError:
        raise
    except (OSError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError("预览图片损坏或像素过大") from None


def _public_url(url: str, timeout: float, *, resolve: bool = True) -> str:
    if not isinstance(url, str) or not 1 <= len(url) <= 8192:
        raise ValueError("图片地址无效")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ValueError("图片地址无效") from None
    if (parts.scheme.lower() not in {"http", "https"} or not host
            or parts.username is not None or parts.password is not None
            or parts.fragment or port not in (None, 80, 443)):
        raise ValueError("图片地址不受支持")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        if not address.is_global:
            raise ValueError("图片地址不是公网目标")
    elif resolve:
        # Resolve before opening the client. This rejects literal and DNS-resolved
        # private targets; the HTTP client still uses its bounded timeout. A
        # resolver race cannot be eliminated without a pinned-IP transport.
        import queue
        result = queue.Queue(maxsize=1)
        def resolve():
            try:
                result.put(socket.getaddrinfo(host, port or (443 if parts.scheme.lower() == "https" else 80),
                                              type=socket.SOCK_STREAM))
            except Exception:
                result.put(None)
        thread = __import__("threading").Thread(target=resolve, daemon=True)
        thread.start()
        try:
            rows = result.get(timeout=min(timeout, 5.0))
        except queue.Empty:
            raise ValueError("图片域名解析超时") from None
        if not rows or len(rows) > 32:
            raise ValueError("图片域名无法解析")
        for row in rows:
            try:
                target = ipaddress.ip_address(row[4][0])
            except (IndexError, TypeError, ValueError):
                raise ValueError("图片域名解析失败") from None
            if not target.is_global:
                raise ValueError("图片域名解析到非公网目标")
    return url


def fetch_image(url: str, *, user_agent: str = DEFAULT_UA,
                referer: str = "", timeout: float = 30.0,
                transport=None, max_bytes=None) -> bytes:
    """下载图片字节；拒绝跳转、环境代理和超出上限的响应。"""
    timeout = _timeout(timeout)
    max_bytes = _max_bytes(max_bytes)
    url = _public_url(url, timeout, resolve=transport is None)
    headers = {"User-Agent": user_agent or DEFAULT_UA}
    if referer:
        headers["Referer"] = referer
    started = time.monotonic()
    with httpx.Client(timeout=httpx.Timeout(timeout, connect=min(timeout, 5.0)),
                      follow_redirects=False, trust_env=False,
                      transport=transport) as cli:
        content = bytearray()
        with cli.stream("GET", url, headers=headers) as resp:
            if resp.is_redirect:
                raise ValueError("预览图片不跟随跳转")
            resp.raise_for_status()
            declared = resp.headers.get("Content-Length", "")
            if declared.isdigit() and int(declared) > max_bytes:
                raise ValueError("预览图片超过大小限制")
            for chunk in resp.iter_bytes(64 * 1024):
                if time.monotonic() - started >= timeout:
                    raise ValueError("预览图片请求超过时限")
                if len(content) + len(chunk) > max_bytes:
                    raise ValueError("预览图片超过大小限制")
                content.extend(chunk)
        data = bytes(content)
        _validate_image_bytes(data)
        return data


def fetch_thumbnail(url: str, size=(44, 44), **kwargs) -> bytes:
    """仅供预览：下载限额后缩小首帧，缓存不保留原始大图/动图字节。"""
    from PIL import Image

    try:
        width, height = size
        if (isinstance(width, bool) or isinstance(height, bool)
                or not isinstance(width, int) or not isinstance(height, int)
                or not 16 <= width <= 1024 or not 16 <= height <= 1024):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("预览尺寸无效") from None

    data = fetch_image(url, max_bytes=8 * 1024 * 1024, **kwargs)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as source:
                source.load()
                source.thumbnail((width, height), Image.Resampling.LANCZOS)
                transparent = "A" in source.getbands() or "transparency" in source.info
                converted = source.convert("RGBA" if transparent else "RGB")
                try:
                    out = BytesIO()
                    converted.save(out, format="PNG")
                    return out.getvalue()
                finally:
                    converted.close()
    except ValueError:
        raise
    except (OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError("预览图片损坏或像素过大") from None
