"""Bounded, credential-free image IO for shopping archives (L5).

Platform owners supply CDN domains and archive boundaries. Existing validated
images are reused in place; newly downloaded images are atomic metadata-free JPEG.
"""
from __future__ import annotations

import io
import os
from pathlib import Path
import tempfile
from urllib.parse import urljoin, urlsplit
import warnings

import httpx

from toolbox.shopping_archive import inside

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000


def _cancel(callback):
    if callback and callback():
        raise InterruptedError("已取消商品保存，已完成的文件保留")


def _url(value, domains):
    value = str(value or "").strip()
    if value.startswith("//"):
        value = "https:" + value
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        if (parsed.scheme in {"http", "https"} and not parsed.username
                and not parsed.password and parsed.port in {None, 80, 443}
                and any(host == domain or host.endswith("." + domain)
                        for domain in domains)):
            return parsed._replace(scheme="https", fragment="").geturl()
    except ValueError:
        pass
    raise ValueError("商品图片来源不受支持，已停止下载")


def _picture(raw, *, convert=False):
    from PIL import Image
    if not 0 < len(raw) <= MAX_IMAGE_BYTES:
        raise ValueError("商品图片超过 20 MB 或内容为空")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as image:
                if not 0 < image.width * image.height <= MAX_IMAGE_PIXELS:
                    raise ValueError("商品图片像素过大，已停止保存")
                image.verify()
            if not convert:
                return None
            with Image.open(io.BytesIO(raw)) as image:
                image.load()
                rgb = image.convert("RGB")
                try:
                    output = io.BytesIO()
                    rgb.save(output, "JPEG", quality=95)
                    result = output.getvalue()
                finally:
                    rgb.close()
                if len(result) > MAX_IMAGE_BYTES:
                    raise ValueError("商品图片转换后超过 20 MB，已停止保存")
                return result
    except (OSError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError("商品图片损坏或像素过大，已停止保存") from None


def fetch_image_bytes(url, *, allowed_domains, user_agent="Mozilla/5.0",
                      referer="", is_cancelled=None):
    """Read bounded, validated image bytes without writing a cache or credentials."""
    domains = tuple(str(domain).lower() for domain in allowed_domains)
    current = _url(url, domains)
    headers = {"User-Agent": user_agent}
    if referer:
        headers["Referer"] = referer
    raw = None
    try:
        with httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0),
                          follow_redirects=False) as client:
            for _ in range(4):
                _cancel(is_cancelled)
                current = _url(current, domains)
                with client.stream("GET", current, headers=headers) as response:
                    if response.is_redirect:
                        current = urljoin(current, response.headers.get("location", ""))
                        continue
                    if response.status_code != 200:
                        raise ValueError("商品图片暂时无法下载，请稍后重试")
                    if not response.headers.get("content-type", "").lower().startswith("image/"):
                        raise ValueError("商品图片返回了其他内容，已停止保存")
                    content = bytearray()
                    for block in response.iter_bytes(65536):
                        _cancel(is_cancelled)
                        if len(content) + len(block) > MAX_IMAGE_BYTES:
                            raise ValueError("商品图片超过 20 MB，已停止下载")
                        content.extend(block)
                    raw = bytes(content)
                    break
    except httpx.HTTPError:
        raise ValueError("商品图片网络请求失败，请稍后重试") from None
    if raw is None:
        raise ValueError("商品图片跳转过多，请稍后重试")
    _picture(raw)
    return raw


def download_image(url, path, *, root, allowed_domains, user_agent="Mozilla/5.0",
                   referer="", is_cancelled=None, legacy_paths=()):
    """Reuse an existing valid image, or safely download one into ``root``."""
    path = inside(path, root)
    _cancel(is_cancelled)
    for candidate in (path, *legacy_paths):
        candidate = inside(candidate, root)
        if candidate.is_file():
            try:
                if 0 < candidate.stat().st_size <= MAX_IMAGE_BYTES:
                    with candidate.open("rb") as stream:
                        _picture(stream.read(MAX_IMAGE_BYTES + 1))
                    return candidate
            except (OSError, ValueError):
                pass
    if not url:
        return None
    raw = fetch_image_bytes(url, allowed_domains=allowed_domains, user_agent=user_agent,
                            referer=referer, is_cancelled=is_cancelled)
    content = _picture(raw, convert=True)
    _cancel(is_cancelled)
    path.parent.mkdir(parents=True, exist_ok=True)
    inside(path, root)
    fd, temporary = tempfile.mkstemp(prefix=".image-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        _cancel(is_cancelled)
        inside(path, root)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return path
