"""Bounded shopping image transport, worker validation and no-clobber archive IO.

Platform owners supply CDN domains and archive boundaries. Existing validated
images are reused in place; newly downloaded images are metadata-free JPEGs.
Compressed image bytes are decoded only by the existing owned image worker.
"""
from __future__ import annotations

import httpx
import re
import time
from urllib.parse import urljoin, urlsplit

from toolbox.image_safety import (ImageSafetyError, image_jpeg, image_validate,
                                  read_image_bytes)
from toolbox.media_file_guard import locked_directory
from toolbox.shopping_archive import inside

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_IMAGE_SIDE = 32768
MAX_IMAGE_FRAMES = 128
MAX_IMAGE_TOTAL_PIXELS = 80_000_000
_FORMATS = ("JPEG", "PNG", "GIF", "WEBP", "BMP", "AVIF", "TIFF", "HEIF", "ICO")
_MIME_ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg",
                 "image/x-ms-bmp": "image/bmp",
                 "image/vnd.microsoft.icon": "image/x-icon"}
_LENGTH = re.compile(r"[0-9]+\Z", re.ASCII)
_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\Z", re.ASCII)
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_HTTP_MIME = frozenset({"image/jpeg", "image/jpg", "image/pjpeg", "image/png",
    "image/gif", "image/webp", "image/bmp", "image/x-ms-bmp", "image/avif",
    "image/heif", "image/tiff", "image/x-icon", "image/vnd.microsoft.icon"})


class _Budget:
    def __init__(self, seconds, is_cancelled=None):
        self.deadline = time.monotonic() + seconds
        self.is_cancelled = is_cancelled

    def check(self):
        if self.is_cancelled is not None and self.is_cancelled():
            raise InterruptedError("已取消商品图片处理")
        if time.monotonic() >= self.deadline:
            raise ValueError("商品图片处理超时，已停止操作")

    def remaining(self):
        self.check()
        return max(0.000001, self.deadline - time.monotonic())


def _url(value, domains):
    value = str(value or "").strip()
    if len(value) > 8192:
        raise ValueError("商品图片来源不受支持，已停止下载")
    if value.startswith("//"):
        value = "https:" + value
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        if (parsed.scheme in {"http", "https"}
                and parsed.username is None and parsed.password is None
                and parsed.port in {None, 80, 443}
                and any(host == domain or host.endswith("." + domain) for domain in domains)):
            return parsed._replace(scheme="https", fragment="").geturl()
    except ValueError:
        pass
    raise ValueError("商品图片来源不受支持，已停止下载")


def _picture(raw, *, convert=False, check=None, expected_mime=None):
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_IMAGE_BYTES:
        raise ValueError("商品图片超过 20 MB 或内容为空")
    info = image_validate(raw, max_bytes=MAX_IMAGE_BYTES, max_pixels=MAX_IMAGE_PIXELS,
        max_side=MAX_IMAGE_SIDE, max_frames=MAX_IMAGE_FRAMES,
        max_total_pixels=MAX_IMAGE_TOTAL_PIXELS, allowed_formats=_FORMATS,
        timeout=10.0, check=check)
    if expected_mime is not None:
        actual = info["mime"]
        declared = _MIME_ALIASES.get(expected_mime, expected_mime)
        if declared != actual:
            raise ValueError("商品图片格式与响应类型不一致，已停止保存")
    if not convert:
        return None
    result = image_jpeg(raw, width=MAX_IMAGE_SIDE, height=MAX_IMAGE_SIDE, quality=95,
        jpeg_bytes=MAX_IMAGE_BYTES, max_bytes=MAX_IMAGE_BYTES,
        max_pixels=MAX_IMAGE_PIXELS, max_side=MAX_IMAGE_SIDE,
        max_frames=MAX_IMAGE_FRAMES, max_total_pixels=MAX_IMAGE_TOTAL_PIXELS,
        allowed_formats=_FORMATS, timeout=10.0, check=check,
        preserve_size=True)
    if not 0 < len(result) <= MAX_IMAGE_BYTES:
        raise ValueError("商品图片转换后超过 20 MB，已停止保存")
    return result


def _content_type(response):
    raw = response.headers.get("content-type", "")
    mime = raw.split(";", 1)[0].strip().lower()
    if mime not in _HTTP_MIME:
        raise ValueError("商品图片返回了其他内容，已停止保存")
    return _MIME_ALIASES.get(mime, mime)


def _response_length(response):
    headers = response.headers
    value = headers.get("content-length")
    transfer = headers.get("transfer-encoding", "").strip().lower()
    if transfer and transfer != "chunked":
        raise ValueError("商品图片传输格式不受支持，已停止下载")
    if transfer and value is not None:
        raise ValueError("商品图片响应长度不一致，已停止下载")
    if value is None:
        return None
    value = value.strip()
    if not _LENGTH.fullmatch(value) or len(value) > len(str(MAX_IMAGE_BYTES)):
        raise ValueError("商品图片响应长度无效，已停止下载")
    length = int(value)
    if not 0 < length <= MAX_IMAGE_BYTES:
        raise ValueError("商品图片超过 20 MB，已停止下载")
    return length


def _fetch_image_bytes(url, *, allowed_domains, user_agent, referer, budget):
    if type(allowed_domains) not in (tuple, list) or not 0 < len(allowed_domains) <= 64:
        raise ValueError("商品图片来源不受支持，已停止下载")
    domains = tuple(domain.lower() for domain in allowed_domains
                    if type(domain) is str and len(domain) <= 253)
    if (len(domains) != len(allowed_domains)
            or any(not _DOMAIN.fullmatch(domain) for domain in domains)):
        raise ValueError("商品图片来源不受支持，已停止下载")
    current = _url(url, domains)
    headers = {"User-Agent": user_agent, "Accept-Encoding": "identity"}
    if referer:
        headers["Referer"] = referer
    try:
        with httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0),
                          follow_redirects=False, trust_env=False) as client:
            for _ in range(4):
                budget.check()
                current = _url(current, domains)
                client.cookies.clear()
                remaining = budget.remaining()
                # HTTPX's read timeout limits one blocking read, not the whole
                # response. Keep each wait short so the next budget check can
                # enforce the shared fetch/decode/publish deadline.
                timeout = httpx.Timeout(timeout=min(2.0, remaining),
                    connect=min(10.0, remaining))
                with client.stream("GET", current, headers=headers, timeout=timeout) as response:
                    status = response.status_code
                    if status in _REDIRECTS:
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError("商品图片跳转地址无效，已停止下载")
                        current = _url(urljoin(current, location), domains)
                        continue
                    if status != 200:
                        raise ValueError("商品图片暂时无法下载，请稍后重试")
                    mime = _content_type(response)
                    encoding = response.headers.get("content-encoding", "").strip().lower()
                    if encoding not in {"", "identity"}:
                        raise ValueError("商品图片压缩传输不受支持，已停止下载")
                    expected_length = _response_length(response)
                    content = bytearray()
                    for block in response.iter_raw(65536):
                        budget.check()
                        if type(block) is not bytes:
                            raise ValueError("商品图片响应格式无效，已停止下载")
                        if len(block) > MAX_IMAGE_BYTES - len(content):
                            raise ValueError("商品图片超过 20 MB，已停止下载")
                        content.extend(block)
                    budget.check()
                    if (not content or expected_length is not None
                            and len(content) != expected_length):
                        raise ValueError("商品图片响应长度不一致，已停止下载")
                    raw = bytes(content)
                    break
                # httpx stores Set-Cookie in its jar even for streamed replies.
                client.cookies.clear()
            else:
                raise ValueError("商品图片跳转过多，请稍后重试")
    except httpx.HTTPError:
        raise ValueError("商品图片网络请求失败，请稍后重试") from None
    try:
        _picture(raw, check=budget.check, expected_mime=mime)
    except ImageSafetyError as exc:
        raise ValueError("商品图片损坏、超限或安全校验不可用，已停止处理") from exc
    budget.check()
    return raw


def fetch_image_bytes(url, *, allowed_domains, user_agent="Mozilla/5.0",
                      referer="", is_cancelled=None):
    """Fetch one CDN image under a total deadline and validate it in the worker."""
    budget = _Budget(30.0, is_cancelled)
    return _fetch_image_bytes(url, allowed_domains=allowed_domains, user_agent=user_agent,
                              referer=referer, budget=budget)


def _cached_image(candidate, *, strict, budget):
    # lstat only distinguishes a missing legacy path; all reads are then pinned
    # and validated by the shared NTFS image boundary. Links fail closed.
    try:
        candidate.lstat()
    except FileNotFoundError:
        return None
    raw = read_image_bytes(candidate, MAX_IMAGE_BYTES, budget.check)
    try:
        _picture(raw, check=budget.check)
        return candidate
    except ImageSafetyError as exc:
        if not strict and getattr(exc, "reason", None) in {
                "decode", "format", "size", "dimensions", "frames", "pixels"}:
            return None
        raise ValueError("商品图片缓存无法安全读取，已停止操作") from exc


def download_image(url, path, *, root, allowed_domains, user_agent="Mozilla/5.0",
                   referer="", is_cancelled=None, legacy_paths=()):
    """Reuse a pinned valid cache or publish a fresh metadata-free JPEG once."""
    path = inside(path, root)
    budget = _Budget(60.0, is_cancelled)
    for candidate in (path, *legacy_paths):
        candidate = inside(candidate, root)
        cached = _cached_image(candidate, strict=candidate == path, budget=budget)
        if cached is not None:
            return cached
    budget.check()
    if not url:
        return None
    raw = _fetch_image_bytes(url, allowed_domains=allowed_domains, user_agent=user_agent,
                             referer=referer, budget=budget)
    content = _picture(raw, convert=True, check=budget.check)
    budget.check()
    try:
        with locked_directory(path.parent, create=True) as directory:
            budget.check()
            directory.publish_bytes(path.name, content, MAX_IMAGE_BYTES)
    except FileExistsError:
        raise ValueError("商品图片目标已存在，已拒绝覆盖") from None
    except ImageSafetyError as exc:
        raise ValueError("商品图片目录无法安全访问，已停止保存") from exc
    return path
