"""Bounded, read-only desktop image preview use cases; no Qt or network."""
from __future__ import annotations

import hashlib
import threading
import time
import uuid

from .image_probe import ImageProbeError, MAX_RASTER_BYTES, raster_image, validate_raster

MAX_PREVIEW_BYTES = 64 * 1024 * 1024
MAX_PREVIEW_IMAGES = 200
_GLOBAL_BYTES = 256 * 1024 * 1024
_PIXEL_COPIES = 4  # wire/bytearray, immutable pixels and Qt's detached copy
_LOCK = threading.Lock()
_used = 0


class PreviewStopped(ValueError):
    def __init__(self):
        super().__init__("图片预览已停止")


class _Lease:
    def __init__(self, amount):
        global _used
        self.amount = 0
        with _LOCK:
            if amount > _GLOBAL_BYTES - _used:
                raise ImageProbeError("busy")
            _used += amount
            self.amount = amount

    def shrink(self, amount):
        global _used
        with _LOCK:
            if not 0 <= amount <= self.amount:
                raise ImageProbeError("protocol")
            _used -= self.amount - amount
            self.amount = amount

    def __del__(self):
        global _used
        with _LOCK:
            _used -= self.amount
            self.amount = 0


class RasterPixels:
    """Lifetime owner of validated pixels and their process-wide reservation."""
    __slots__ = ("value", "_lease")

    def __init__(self, value, lease):
        self.value = validate_raster(value)
        self._lease = lease


class PreviewBatch:
    def __init__(self):
        self.cancelled = threading.Event()
        self.identity = uuid.uuid4().hex
        self.bytes = 0
        self.body_transferred = 0
        self.images = 0
        self.deadline = time.monotonic() + 20.0

    def cancel(self):
        self.cancelled.set()

    def check(self):
        if self.cancelled.is_set() or time.monotonic() >= self.deadline:
            raise PreviewStopped()

    def decode(self, data, *, max_bytes):
        self.check()
        self.images += 1
        remaining = min(MAX_RASTER_BYTES, MAX_PREVIEW_BYTES - self.bytes)
        if self.images > MAX_PREVIEW_IMAGES or remaining < 4:
            self.cancel()
            raise PreviewStopped()
        # Charge a failed attempt too; malformed images cannot reset the budget.
        self.bytes += remaining
        lease = _Lease(remaining * _PIXEL_COPIES)
        value = raster_image(data, max_bytes=max_bytes, raster_bytes=remaining,
                             timeout=min(10.0, max(.001, self.deadline - time.monotonic())),
                             check=self.check)
        self.check()
        validate_raster(value)
        actual = len(value["data"])
        self.bytes -= remaining - actual
        lease.shrink(actual * _PIXEL_COPIES)
        return RasterPixels(value, lease)


def cached_body_resource(doc_key, page_id, image_key, cache_stamp, batch):
    """Resolve the original registered selection in an owned local worker."""
    from . import body_cache
    batch.check()
    data = body_cache.read_asset(doc_key, page_id, image_key,
                                 expected_stamp=cache_stamp, batch=batch)
    batch.check()
    return batch.decode(data, max_bytes=body_cache.MAX_ASSET_BYTES)


def cached_body_resources(doc_key, pages, cache_stamp, batch):
    from .local_access import LocalAccessError
    result, selected = {}, 0
    for page_index, page in enumerate(pages):
        for image_index, image in enumerate(page['images']):
            if image['status'] != 'downloaded':
                continue
            selected += 1
            if selected > MAX_PREVIEW_IMAGES:
                return result
            try:
                result[(page_index, image_index)] = cached_body_resource(
                    doc_key, page['id'], image['key'], cache_stamp, batch)
            except LocalAccessError as exc:
                if exc.reason in ('changed', 'timeout', 'resources', 'busy'):
                    raise
            except PreviewStopped:
                return result
            except (OSError, ValueError):
                continue
    return result


def body_resource(image, batch):
    """Read one registered, digest-bound image through pinned NTFS handles."""
    from .preview_content import local_image_path
    from toolbox.media_file_guard import locked_directory
    batch.check()
    path = local_image_path(image)
    data = bytearray()
    with locked_directory(path.parent) as directory, directory.file(path.name) as stream:
        while True:
            batch.check()
            chunk = stream.read(min(65536, 20 * 1024 * 1024 + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > 20 * 1024 * 1024:
                raise ValueError("图片预览不可用")
    batch.check()
    compressed = bytes(data)
    if not compressed or hashlib.sha256(compressed).hexdigest() != path.stem:
        raise ValueError("图片预览不可用")
    return batch.decode(compressed, max_bytes=20 * 1024 * 1024)


def body_resources(pages, batch):
    """Read each controlled cache file once; Qt never sees compressed bytes."""
    result = {}
    selected = 0
    for page_index, page in enumerate(pages):
        for image_index, image in enumerate(page.get("images") or []):
            selected += 1
            if selected > MAX_PREVIEW_IMAGES:
                return result
            try:
                result[(page_index, image_index)] = body_resource(image, batch)
            except PreviewStopped:
                return result
            except (OSError, ValueError):
                continue
    return result


def version_resources(doc_key, version, entries, batch, *, expected_stamp=""):
    from . import version_service
    result = []
    for entry in entries[:MAX_PREVIEW_IMAGES]:
        name = str(entry.get("name") or entry.get("field") or "图片")
        pixels = None
        try:
            batch.check()
            if entry.get("asset_id"):
                pixels = version_service.preview_asset(doc_key, version, entry["asset_id"], batch,
                                                       expected_stamp=expected_stamp)
        except PreviewStopped:
            result.append(("已达图片预览额度，请选择单篇或稍后重试", None))
            break
        except (OSError, ValueError):
            pass
        result.append((name, pixels))
    if len(entries) > MAX_PREVIEW_IMAGES:
        result.append(("已达图片预览数量上限", None))
    return result
