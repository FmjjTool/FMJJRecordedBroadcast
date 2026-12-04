"""Taobao CDN image adapter with bounded, cancellable streaming.

Only public image URLs are accepted. Platform credentials are never passed to
the HTTP client; redirects are disabled. Files belong to the caller's newly
allocated product archive, and only files created by this call are removed.
"""

from __future__ import annotations

import os
import re
import stat
import time
from pathlib import Path
from urllib.parse import urlsplit

_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_PRODUCT_BYTES = 64 * 1024 * 1024
MAX_PRODUCT_IMAGES = 120
MAX_IMAGE_PIXELS = 40_000_000
_MIMES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


class TaobaoMediaError(ValueError):
    """A safe media-adapter failure, without source URLs or paths."""


class _CheckpointStop(Exception):
    def __init__(self, error):
        self.error = error


def cdn_url(value):
    if (type(value) is not str or not 0 < len(value) <= 8192
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value)):
        raise TaobaoMediaError("商品图片地址无效，本项已停止")
    if value.startswith("//"):
        value = "https:" + value
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
        valid_host = any(host == suffix or host.endswith("." + suffix)
                         for suffix in ("alicdn.com", "taobaocdn.com", "tbcdn.cn"))
        if (parts.scheme not in {"https", "http"} or not valid_host or len(host) > 253
                or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                           for label in host.split("."))
                or parts.username is not None or parts.password is not None
                or parts.port not in (None, 443 if parts.scheme == "https" else 80)
                or parts.fragment):
            raise ValueError()
    except ValueError:
        raise TaobaoMediaError("商品图片来源不受支持，本项已停止") from None
    # The established image CDN allowlist supports TLS. Keep that host scope,
    # but never send even a legacy http URL over a cleartext connection.
    authority = host + (":443" if parts.scheme == "https" and parts.port == 443 else "")
    return "https://" + authority + (parts.path or "/") + ("?" + parts.query if parts.query else "")


def picture_urls(values):
    """Freeze and validate one bounded group before any HTTP or output."""
    if type(values) not in (list, tuple) or len(values) > MAX_PRODUCT_IMAGES:
        raise TaobaoMediaError("每件商品最多处理 120 张图片，本项已停止")
    frozen = tuple(values)
    if any(type(value) is not str for value in frozen):
        raise TaobaoMediaError("商品图片地址格式无效，本项已停止")
    return tuple(cdn_url(value) for value in frozen if value)


def regular(path):
    state = Path(path).lstat()
    if (stat.S_ISLNK(state.st_mode) or getattr(state, "st_file_attributes", 0) & _REPARSE
            or (stat.S_ISREG(state.st_mode) and state.st_nlink != 1)):
        raise TaobaoMediaError("导出位置包含不支持的链接，请调整导出目录后重试")
    return state


def plain_chain(path):
    from toolbox.media_file_guard import valid_name

    path = Path(path)
    if (not path.is_absolute() or ".." in path.parts
            or any(not valid_name(part) for part in path.parts[1:])):
        raise TaobaoMediaError("导出位置无效，请调整导出目录后重试")
    for ancestor in (*reversed(path.parents), path):
        try:
            regular(ancestor)
        except FileNotFoundError:
            continue


def ensure_directory(path):
    path = Path(path)
    plain_chain(path)
    path.mkdir(parents=True, exist_ok=True)
    plain_chain(path)
    if not path.is_dir():
        raise TaobaoMediaError("导出位置不可用，请调整导出目录后重试")
    return path


def below(path, root):
    path = Path(path)
    try:
        path.relative_to(root)
    except (TypeError, ValueError):
        raise TaobaoMediaError("商品文件位置校验失败，本项已停止") from None
    plain_chain(path)
    return path


def validate_picture(path, *, max_bytes, max_pixels, check=None):
    """Validate original compressed bytes in the owned decoder, never Pillow here."""
    from toolbox.image_safety import image_validate

    stopped = False

    def checkpoint():
        nonlocal stopped
        if check is not None:
            try:
                check()
            except BaseException:
                stopped = True
                raise

    try:
        result = image_validate(path, max_bytes=max_bytes, max_pixels=max_pixels,
            max_side=32768, max_frames=128, max_total_pixels=80_000_000,
            allowed_formats=("JPEG", "PNG", "GIF", "WEBP"), check=checkpoint)
        checkpoint()
        return result
    except Exception:
        if stopped:
            raise
        raise TaobaoMediaError("商品图片安全校验未通过，本项已停止") from None


class TaobaoImageDownloader:
    """Callable matching shopping.download_item_images' injected boundary."""

    def __init__(self, root, *, checkpoint, max_file_bytes, max_total_bytes, max_pixels,
                 output=None):
        if (not callable(checkpoint)
                or type(max_file_bytes) is not int or not 0 < max_file_bytes <= MAX_IMAGE_BYTES
                or type(max_total_bytes) is not int or not 0 < max_total_bytes <= MAX_PRODUCT_BYTES
                or type(max_pixels) is not int or not 0 < max_pixels <= MAX_IMAGE_PIXELS):
            raise TaobaoMediaError("商品图片资源限制无效，本批已停止")
        self.root = Path(root)
        plain_chain(self.root)
        self.checkpoint = checkpoint
        self.max_file_bytes = max_file_bytes
        self.max_total_bytes = max_total_bytes
        self.max_pixels = max_pixels
        self.downloaded = set()
        self.total_bytes = 0
        self._accounted_paths = set()
        self.output = output
        self._failed = False

    def _check(self):
        # Preserve the L3 caller's cancellation/auth exception verbatim without
        # mistaking InterruptedError (an OSError subclass) for an image failure.
        try:
            if self._failed:
                raise TaobaoMediaError("商品图片资源限制校验失败，本批已停止")
            self.checkpoint()
        except Exception as error:
            raise _CheckpointStop(error) from None

    def _limit(self):
        self._failed = True
        if self.output is not None:
            self.output.reject()
        raise TaobaoMediaError("商品图片超过大小上限，本批已停止")

    def __call__(self, urls, folder, prefix, log=None, threads=6, *, existing=None):
        try:
            return self._group(urls, folder, prefix, log, existing)
        except _CheckpointStop as error:
            raise error.error from None
        except TaobaoMediaError:
            raise
        except Exception:
            if self.output is not None:
                self.output.checkpoint()
            raise TaobaoMediaError("商品图片安全保存失败，本项已停止") from None

    def _group(self, urls, folder, prefix, log, existing):
        import httpx
        from shopping import UA_PC, _image_filename
        from toolbox.image_safety import read_image_bytes
        from toolbox.media_file_guard import locked_directory, valid_name

        self._check()
        urls = picture_urls(urls)
        if not valid_name(prefix):
            raise TaobaoMediaError("商品图片文件名无效，本项已停止")
        folder = below(Path(folder), self.root)
        if self.output is not None:
            folder = self.output.mkdir(folder)
        paths = []
        # Pin every output ancestor throughout cache reads, HTTP, publication
        # and failure cleanup. Unsupported filesystems/platforms fail closed.
        with locked_directory(folder, create=self.output is None) as directory:
            for number, url in enumerate(urls, 1):
                self._check()
                path = below(folder / _image_filename(prefix, number, url), self.root)
                candidate = (existing or {}).get(url)
                cached = below(Path(candidate), self.root) if candidate else path
                if cached.exists():
                    # The pinned reader validates identity/size and denies
                    # concurrent writes; account exactly those verified bytes.
                    data = read_image_bytes(cached, self.max_file_bytes, self._check)
                    validate_picture(data, max_bytes=self.max_file_bytes,
                                     max_pixels=self.max_pixels, check=self._check)
                    if cached not in self._accounted_paths:
                        self.total_bytes += len(data)
                        if self.total_bytes > self.max_total_bytes:
                            self._limit()
                        if self.output is not None:
                            self.output.account_existing(cached, max_bytes=self.max_file_bytes)
                        self._accounted_paths.add(cached)
                    self._check()
                    paths.append(str(cached))
                    self.downloaded.add(url)
                    continue
                created, complete = False, False
                try:
                    deadline = time.monotonic() + 30

                    def checkpoint():
                        self._check()
                        if time.monotonic() >= deadline:
                            raise TaobaoMediaError("商品图片处理超时，本项已停止")

                    with httpx.stream("GET", url, timeout=30, follow_redirects=False, trust_env=False,
                            headers={"User-Agent": UA_PC, "Referer": "https://item.taobao.com/",
                                     "Accept-Encoding": "identity"}) as response:
                        checkpoint()
                        response.raise_for_status()
                        if response.status_code != 200 or response.is_redirect:
                            raise TaobaoMediaError("商品图片响应无效，本项已停止")
                        if response.headers.get("content-encoding", "").strip().lower() not in ("", "identity"):
                            raise TaobaoMediaError("商品图片响应编码不受支持，本项已停止")
                        mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        if mime not in _MIMES:
                            raise TaobaoMediaError("商品图片响应格式无效，本项已停止")
                        length = response.headers.get("content-length")
                        if length is not None:
                            if not length.isascii() or not length.isdecimal() or len(length) > 10:
                                raise TaobaoMediaError("商品图片响应长度无效，本项已停止")
                            if int(length) > self.max_file_bytes:
                                raise TaobaoMediaError("商品图片超过单张大小上限，本项已停止")
                            if self.total_bytes + int(length) > self.max_total_bytes:
                                self._limit()
                        data = bytearray()
                        for chunk in response.iter_raw(64 * 1024):
                            checkpoint()
                            self.total_bytes += len(chunk)
                            if self.total_bytes > self.max_total_bytes:
                                self._limit()
                            if len(data) + len(chunk) > self.max_file_bytes:
                                raise TaobaoMediaError("商品图片超过单张大小上限，本项已停止")
                            data.extend(chunk)
                        if length is not None and int(length) != len(data):
                            raise TaobaoMediaError("商品图片响应长度无效，本项已停止")
                    data = bytes(data)
                    result = validate_picture(data, max_bytes=self.max_file_bytes,
                                              max_pixels=self.max_pixels, check=checkpoint)
                    if result["mime"] != mime:
                        raise TaobaoMediaError("商品图片响应格式无效，本项已停止")
                    checkpoint()
                    if self.output is None:
                        directory.publish_bytes(path.name, data, self.max_file_bytes)
                    else:
                        with self.output.open(path, max_bytes=self.max_file_bytes) as stream:
                            created = True
                            for offset in range(0, len(data), 64 * 1024):
                                checkpoint()
                                stream.write(data[offset:offset + 64 * 1024])
                    complete = True
                    self._check()
                    paths.append(str(path))
                    self.downloaded.add(url)
                    self._accounted_paths.add(path)
                except httpx.HTTPError:
                    self._check()
                    if log:
                        log("商品图片请求失败，已保留来源链接，可稍后重试")
                finally:
                    if created and not complete:
                        self.output.remove_owned(path)
            self._check()
        return paths
