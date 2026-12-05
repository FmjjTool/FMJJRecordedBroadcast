"""Taobao-only workbook image snapshots; no application-process image decode.

The existing image worker owns validation and PNG encoding. openpyxl receives
only immutable, metadata-free PNG output and never reopens a source path. These
budgets apply to one workbook, independently of the downloader's budgets.
"""
from __future__ import annotations

import io
from pathlib import Path
import struct

from openpyxl.drawing.image import Image

from .image_safety import ImageSafetyError, image_png, read_image_bytes

MAX_IMAGES = 120
MAX_DISPLAY_WIDTH = 380
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_PNG_BYTES = 64 * 1024 * 1024
MAX_WORKBOOK_BYTES = 32 * 1024 * 1024
_FORMATS = ("JPEG", "PNG", "GIF", "WEBP")
_FATAL = {"timeout", "busy", "start", "resources", "protocol", "cleanup",
          "missing_dependency"}


class TaobaoWorkbookImageError(ValueError):
    """Fixed safe failure; no source paths, URLs or decoder diagnostics."""


class _SnapshotImage(Image):
    def __init__(self, data, check):
        # image_png checks the complete PNG chunk structure, CRCs and IHDR
        # against worker metadata. Reading its dimensions needs no decoder.
        self.width, self.height = struct.unpack(">II", data[16:24])
        self.format = "png"
        self._png = data
        self._check = check

    def _data(self):
        self._check()
        return self._png


class TaobaoWorkbookImages:
    def __init__(self, check=None, *, max_pixels=40_000_000):
        self._check = check
        self._check_failed = self.failed = False
        self.count = self.source_bytes = self.png_bytes = 0
        if type(max_pixels) is not int or not 0 < max_pixels <= 40_000_000:
            self.reject()
        self.max_pixels = max_pixels

    def checkpoint(self):
        if self.failed:
            self.reject()
        if self._check is not None:
            try:
                self._check()
            except BaseException:
                self._check_failed = self.failed = True
                raise

    def reject(self):
        self.failed = True
        raise TaobaoWorkbookImageError("商品 Excel 图片资源或安全校验失败，本项已停止") from None

    def image(self, path):
        """Return an owned PNG image, or None for an ordinary invalid picture.

        Source bytes remain charged even when their decode fails. Safety
        infrastructure failures and total-budget exhaustion stop the workbook;
        caller cancellation/checkpoint exceptions always propagate unchanged.
        """
        self.checkpoint()
        self.count += 1
        if self.count > MAX_IMAGES:
            self.reject()
        source_limit = min(MAX_IMAGE_BYTES, MAX_SOURCE_BYTES - self.source_bytes)
        png_limit = min(MAX_IMAGE_BYTES, MAX_PNG_BYTES - self.png_bytes)
        if source_limit <= 0 or png_limit <= 0:
            self.reject()
        try:
            data = read_image_bytes(path, source_limit, self.checkpoint)
        except ImageSafetyError as error:
            if self._check_failed:
                raise
            if error.reason in _FATAL or (error.reason == "size" and source_limit < MAX_IMAGE_BYTES):
                self.reject()
            return None
        self.source_bytes += len(data)
        self.checkpoint()
        try:
            png = image_png(data, max_bytes=MAX_IMAGE_BYTES, max_pixels=self.max_pixels,
                max_side=32768, max_frames=128, max_total_pixels=80_000_000,
                png_bytes=png_limit, png_width=MAX_DISPLAY_WIDTH,
                allowed_formats=_FORMATS, check=self.checkpoint)
        except ImageSafetyError as error:
            if self._check_failed:
                raise
            if error.reason in _FATAL or error.reason == "size":
                self.reject()
            return None
        except ImportError:
            if self._check_failed:
                raise
            self.reject()
        self.checkpoint()
        # The worker boundary enforces this before IPC; also guard admission
        # so a changed dependency cannot bypass the retained-byte budget.
        if (type(png) is not bytes or not 33 <= len(png) <= png_limit
                or not png.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")):
            self.reject()
        width, height = struct.unpack(">II", png[16:24])
        if not (0 < min(width, height) <= max(width, height) <= 32768
                and width * height <= self.max_pixels):
            self.reject()
        self.png_bytes += len(png)
        return _SnapshotImage(png, self.checkpoint)


def publish_workbook(workbook, path, check):
    """Bound the XLSX in memory, then publish without replacing an old file."""
    from .export_output import save_workbook
    from .media_file_guard import locked_directory

    class BoundedWorkbook(io.BytesIO):
        def write(self, data):
            check()
            if len(data) > MAX_WORKBOOK_BYTES - self.tell():
                raise TaobaoWorkbookImageError("商品 Excel 超过 32 MiB 上限，本项已停止")
            return super().write(data)

    destination = Path(path).absolute()
    with BoundedWorkbook() as stream:
        save_workbook(workbook, stream, check)
        check()
        data = stream.getvalue()
    check_failed = False
    def checkpoint():
        nonlocal check_failed
        try:
            check()
        except BaseException:
            check_failed = True
            raise
    try:
        with locked_directory(destination.parent, create=True) as directory:
            checkpoint()
            directory.publish_bytes(destination.name, data, MAX_WORKBOOK_BYTES)
    except (OSError, ValueError):
        if check_failed:
            raise
        raise TaobaoWorkbookImageError("商品 Excel 无法安全保存或目标已存在，本项未覆盖") from None
