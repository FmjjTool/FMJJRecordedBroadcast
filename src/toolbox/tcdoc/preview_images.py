"""Bounded, read-only desktop image preview use cases; no Qt or network."""
from __future__ import annotations

import threading
import time
import uuid

from .image_probe import ImageProbeError, MAX_RASTER_BYTES, raster_image, validate_raster

MAX_PREVIEW_BYTES = 64 * 1024 * 1024
MAX_PREVIEW_IMAGES = 200
MAX_BODY_SECONDS = 600.0
_GLOBAL_BYTES = 256 * 1024 * 1024
_PIXEL_COPIES = 4  # wire/bytearray, immutable pixels and Qt's detached copy
_LOCK = threading.Lock()
_used = 0


class PreviewStopped(ValueError):
    def __init__(self, reason='cancelled'):
        self.reason = reason if reason in ('cancelled', 'timeout', 'resources') else 'cancelled'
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


def crop_body_resource(pixels, *, width, height, position=50, check=None):
    """Crop verified pixels for a cover; retain the original for full-image view.

    No image decoder, document path, font or network target is involved. The
    additional raster and its display copies share the existing memory budget.
    """
    if (type(pixels) is not RasterPixels or type(width) is not int
            or type(height) is not int or not 1 <= width <= 32768
            or not 1 <= height <= 32768 or type(position) is not int or not 0 <= position <= 100):
        raise ImageProbeError('protocol')
    checkpoint = check or (lambda: None)
    checkpoint()
    value = validate_raster(pixels.value)
    source_width, source_height = value['width'], value['height']
    cropped_width = min(source_width, max(1, round(source_height * width / height)))
    cropped_height = min(source_height, max(1, round(source_width * height / width)))
    if (cropped_width, cropped_height) == (source_width, source_height):
        return pixels
    x = (source_width - cropped_width) // 2
    y = round((source_height - cropped_height) * position / 100)
    stride = cropped_width * 4
    lease = _Lease(stride * cropped_height * _PIXEL_COPIES)
    rows = []
    for row in range(y, y + cropped_height):
        checkpoint()
        start = row * value['stride'] + x * 4
        rows.append(value['data'][start:start + stride])
    checkpoint()
    return RasterPixels({'width': cropped_width, 'height': cropped_height, 'stride': stride,
                         'data': b''.join(rows)}, lease)


class PreviewBatch:
    def __init__(self):
        self.cancelled = threading.Event()
        self.identity = uuid.uuid4().hex
        self.bytes = 0
        self.body_transferred = 0
        self.images = 0
        self.stop_reason = ''
        self.deadline = time.monotonic() + 20.0

    def cancel(self):
        self.stop_reason = 'cancelled'
        self.cancelled.set()

    def stop(self, reason):
        reason = reason if reason in ('cancelled', 'timeout', 'resources') else 'resources'
        self.stop_reason = 'cancelled' if self.cancelled.is_set() else reason
        raise PreviewStopped(self.stop_reason)

    def check(self):
        if self.cancelled.is_set():
            raise PreviewStopped('cancelled')
        if self.stop_reason:
            raise PreviewStopped(self.stop_reason)
        if time.monotonic() >= self.deadline:
            self.stop('timeout')

    def _raster_allowance(self):
        return min(MAX_RASTER_BYTES, MAX_PREVIEW_BYTES - self.bytes)

    def decode(self, data, *, max_bytes):
        self.check()
        self.images += 1
        remaining = self._raster_allowance()
        if self.images > MAX_PREVIEW_IMAGES or remaining < 4:
            self.stop('resources')
        # Charge a failed attempt too; malformed images cannot reset the budget.
        self.bytes += remaining
        lease = _Lease(remaining * _PIXEL_COPIES)
        value = raster_image(data, max_bytes=max_bytes, raster_bytes=remaining,
                             timeout=min(10.0, max(.001, self.deadline - time.monotonic())),
                             check=self.check)
        self.check()
        validate_raster(value)
        actual = len(value["data"])
        if actual > remaining:
            raise ImageProbeError('protocol')
        self.bytes -= remaining - actual
        lease.shrink(actual * _PIXEL_COPIES)
        return RasterPixels(value, lease)


class BodyPreviewBatch(PreviewBatch):
    """Share bounded body-preview time and pixels across the selected images."""
    def __init__(self, image_count):
        from .body_preview import MAX_IMAGES
        if type(image_count) is not int or not 0 <= image_count <= MAX_IMAGES:
            raise ValueError('图片预览数量无效')
        super().__init__()
        self.selected_images = min(image_count, MAX_PREVIEW_IMAGES)
        self.deadline = time.monotonic() + min(
            MAX_BODY_SECONDS, 20.0 + 10.0 * self.selected_images)

    def check(self):
        from .body_cache import MAX_TRANSFER_BYTES
        # The chunk reader charges before checking; distinguish its exhausted
        # transfer quota from a user's explicit cancellation.
        if self.body_transferred > MAX_TRANSFER_BYTES:
            self.stop('resources')
        super().check()

    def _raster_allowance(self):
        if self.images > self.selected_images:
            return 0
        slots = self.selected_images - self.images + 1
        # Each valid RGBA raster needs at least one four-byte pixel. Failed
        # attempts retain their reservation so another image cannot reset it.
        available = (MAX_PREVIEW_BYTES - self.bytes) // max(1, slots)
        return min(MAX_RASTER_BYTES, available // 4 * 4)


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
                # A caller must never receive pixels from a cancelled or
                # expired body selection as if the batch completed normally.
                raise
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
