"""Bounded image snapshots and workbook output for Douyin/Bili exports.

Compressed pictures are decoded only by the existing isolated image worker.
openpyxl receives newly encoded immutable PNG bytes and never a source path.
This is a shopping format policy over the shared image/file/ZIP boundaries.
"""
from __future__ import annotations

import io
import math
import os
from pathlib import Path
import struct

from openpyxl.drawing.image import Image

from toolbox.image_safety import ImageSafetyError, image_png, read_image_bytes

MAX_ROWS = 2000
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_PNG_BYTES = 64 * 1024 * 1024
MAX_TEXT_BYTES = 16 * 1024 * 1024
MAX_WORKBOOK_BYTES = 32 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
_FORMATS = ("JPEG", "PNG", "GIF", "WEBP")
_FATAL = {"timeout", "busy", "start", "resources", "protocol", "cleanup",
          "missing_dependency"}


class ShoppingWorkbookError(ValueError):
    """Fixed safe failure, without source paths or decoder diagnostics."""


class _SnapshotImage(Image):
    def __init__(self, png, check):
        # image_png already validates PNG chunks/CRCs and worker dimensions.
        self.width, self.height = struct.unpack(">II", png[16:24])
        self.format = "png"
        self._png, self._check = png, check

    def _data(self):
        self._check()
        return self._png


class ShoppingWorkbookImages:
    def __init__(self, check=None):
        self._check = check
        self.callback_failed = self.failed = False
        self.count = self.source_bytes = self.png_bytes = self.text_bytes = 0

    def reject(self):
        self.failed = True
        raise ShoppingWorkbookError("商品 Excel 资源或安全校验失败，本项已停止") from None

    def checkpoint(self):
        if self.failed:
            self.reject()
        if self._check is not None:
            try:
                self._check()
            except BaseException:
                self.callback_failed = self.failed = True
                raise

    def supplied(self, images, count):
        """Copy a bounded zero-based bytes map; {} forbids path fallback."""
        if type(count) is not int or not 0 <= count <= MAX_ROWS:
            self.reject()
        if images is None:
            return None
        if type(images) is not dict or len(images) > count:
            self.reject()
        result, total = {}, 0
        for index, data in images.items():
            self.checkpoint()
            if (type(index) is not int or not 0 <= index < count
                    or type(data) is not bytes or not 0 < len(data) <= MAX_IMAGE_BYTES):
                self.reject()
            total += len(data)
            if total > MAX_SOURCE_BYTES:
                self.reject()
            result[index] = data
        return result

    def snapshot(self, source, *, remaining=MAX_PNG_BYTES):
        """Freeze a path or validate caller bytes; ordinary bad images are optional.

        Source bytes remain charged after decode failure. Infrastructure errors,
        exhausted aggregate budgets and callback failures stop the workbook.
        """
        self.checkpoint()
        self.count += 1
        if (os.name != "nt" or self.count > MAX_ROWS
                or type(remaining) is not int or remaining <= 0):
            self.reject()
        source_limit = min(MAX_IMAGE_BYTES, MAX_SOURCE_BYTES - self.source_bytes)
        png_limit = min(MAX_IMAGE_BYTES, MAX_PNG_BYTES - self.png_bytes, remaining)
        if source_limit <= 0 or png_limit <= 0:
            self.reject()
        try:
            if type(source) is bytes:
                data = source
                if not 0 < len(data) <= source_limit:
                    raise ImageSafetyError("size")
            else:
                data = read_image_bytes(source, source_limit, self.checkpoint)
        except ImageSafetyError as error:
            if self.callback_failed:
                raise
            if error.reason in _FATAL or (error.reason == "size" and source_limit < MAX_IMAGE_BYTES):
                self.reject()
            return None
        self.source_bytes += len(data)
        self.checkpoint()
        try:
            png = image_png(data, max_bytes=MAX_IMAGE_BYTES, max_pixels=MAX_IMAGE_PIXELS,
                max_side=32768, max_frames=128, max_total_pixels=80_000_000,
                png_bytes=png_limit, allowed_formats=_FORMATS, check=self.checkpoint)
        except ImageSafetyError as error:
            if self.callback_failed:
                raise
            if error.reason in _FATAL or error.reason == "size":
                self.reject()
            return None
        except ImportError:
            if self.callback_failed:
                raise
            self.reject()
        self.checkpoint()
        if (type(png) is not bytes or not 33 <= len(png) <= png_limit
                or not png.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")):
            self.reject()
        width, height = struct.unpack(">II", png[16:24])
        if not (0 < min(width, height) <= max(width, height) <= 32768
                and width * height <= MAX_IMAGE_PIXELS):
            self.reject()
        self.png_bytes += len(png)
        return png

    def image(self, source):
        png = self.snapshot(source)
        return _SnapshotImage(png, self.checkpoint) if png is not None else None

    def append(self, sheet, values):
        """Reject truncation/oversized input and keep text literal on both clients."""
        self.checkpoint()
        for value in values:
            if type(value) is str:
                if len(value) > 32767:
                    self.reject()
                self.text_bytes += len(value.encode("utf-8"))
                if self.text_bytes > MAX_TEXT_BYTES:
                    self.reject()
            elif (value is not None and type(value) is not bool
                    and (type(value) not in (int, float) or abs(value) > 10 ** 15
                         or not math.isfinite(value))):
                self.reject()
        sheet.append(values)
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"
                cell.hyperlink = None


def local_image_path(model, root=None):
    """Spelling/containment only; the shared read pins every path component."""
    directory, name = model.local_dir, model.image_file
    if not directory or not name:
        return None
    if (type(directory) is not str or type(name) is not str
            or Path(name).name != name or any(c in name for c in '/\\<>:"|?*')
            or name in (".", "..") or any(ord(c) < 32 for c in name)
            or ".." in directory.replace("\\", "/").split("/")):
        return None
    path = Path(os.path.abspath(Path(directory) / name))
    if root is not None and not path.is_relative_to(Path(os.path.abspath(root))):
        return None
    return path


def save(workbook, path, images, *, output=None, prepare_workbook=None):
    """Prepare in memory, save once with bounded ZIP growth, then publish."""
    from toolbox.export_output import save_workbook
    from toolbox.media_file_guard import locked_directory

    images.checkpoint()
    if prepare_workbook is not None:
        prepare_workbook(workbook)
    images.checkpoint()
    if output is not None:
        output.mkdir(Path(path).parent)
        with output.open(Path(path), max_bytes=MAX_WORKBOOK_BYTES) as stream:
            save_workbook(workbook, stream, images.checkpoint)
        return

    class BoundedWorkbook(io.BytesIO):
        def write(self, data):
            images.checkpoint()
            if len(data) > MAX_WORKBOOK_BYTES - self.tell():
                images.reject()
            return super().write(data)

    destination = Path(path).absolute()
    with BoundedWorkbook() as stream:
        save_workbook(workbook, stream, images.checkpoint)
        images.checkpoint()
        data = stream.getvalue()
    try:
        with locked_directory(destination.parent, create=True) as directory:
            images.checkpoint()
            directory.publish_bytes(destination.name, data, MAX_WORKBOOK_BYTES)
    except (OSError, ValueError):
        if images.callback_failed:
            raise
        raise ShoppingWorkbookError("商品 Excel 无法安全保存或目标已存在，本项未覆盖") from None
