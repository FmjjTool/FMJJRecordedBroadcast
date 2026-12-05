"""Shared image boundary: pinned reads and the existing owned image worker.

Only source bytes and numeric budgets cross the worker pipe. Callers receive
plain metadata, fixed-layout RGBA pixels or freshly encoded bounded output; no
external compressed image is decoded by the application process. This module
does not download images, locate configuration or write source/cache files.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import stat
import time

from .media_file_guard import locked_directory, valid_name
from .tcdoc.image_probe import (ImageProbeError, MAX_GENERAL_RASTER_SIDE,
    MAX_GENERAL_RASTER_PIXELS, jpeg_image, metadata_image, png_image, raster_image, validate_image)

ImageSafetyError = ImageProbeError
_MAX_BYTES = 128 * 1024 * 1024
_DEFAULT_BYTES = 20 * 1024 * 1024
_FORMATS = ("JPEG", "PNG", "GIF", "WEBP", "BMP", "AVIF", "TIFF", "HEIF", "ICO")


def _formats(allowed):
    if allowed is None:
        return _FORMATS
    if (type(allowed) not in (tuple, list) or not 0 < len(allowed) <= len(_FORMATS)
            or any(type(kind) is not str or kind not in _FORMATS for kind in allowed)
            or len(set(allowed)) != len(allowed)):
        raise ImageSafetyError("input")
    return tuple(allowed)


def read_image_bytes(path, max_bytes=_DEFAULT_BYTES, check=None) -> bytes:
    """Read one regular local NTFS file while denying writes/replacement.

    Every directory component and the source remain pinned by native handles.
    Links, devices, remote paths and unsupported filesystems fail closed.
    Relative paths are anchored once to the caller's current directory.
    Cancellation exceptions raised by ``check`` propagate unchanged.
    """
    if (type(max_bytes) is not int or not 0 < max_bytes <= _MAX_BYTES
            or (check is not None and not callable(check))):
        raise ImageSafetyError("input")
    cancelled = False
    def checkpoint():
        nonlocal cancelled
        if check is not None:
            try:
                check()
            except BaseException:
                cancelled = True
                raise
    checkpoint()
    try:
        raw = os.fspath(path)
        if (type(raw) is not str or not raw or "\0" in raw
                or ".." in raw.replace("\\", "/").split("/")):
            raise ImageSafetyError("input")
        source = Path(os.path.abspath(raw))
        if not valid_name(source.name):
            raise ImageSafetyError("input")
        with locked_directory(source.parent) as directory:
            checkpoint()
            with directory.file(source.name) as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise ImageSafetyError("input")
                if not 0 < before.st_size <= max_bytes:
                    raise ImageSafetyError("size")
                data = bytearray()
                while True:
                    checkpoint()
                    block = stream.read(min(1024 * 1024, max_bytes - len(data) + 1))
                    if not block:
                        break
                    data.extend(block)
                    if len(data) > max_bytes:
                        raise ImageSafetyError("size")
                after = os.fstat(stream.fileno())
                if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                        != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                        or len(data) != before.st_size):
                    raise ImageSafetyError("input")
                checkpoint()
                result = bytes(data)
        checkpoint()
        return result
    except ImageSafetyError:
        raise
    except Exception:
        if cancelled:
            raise
        raise ImageSafetyError("input") from None


def _source(source, max_bytes, timeout, check):
    if (type(timeout) not in (int, float) or not 0 < timeout <= 30
            or not math.isfinite(timeout) or type(max_bytes) is not int
            or not 0 < max_bytes <= _MAX_BYTES
            or (check is not None and not callable(check))):
        raise ImageSafetyError("input")
    deadline = time.monotonic() + timeout
    def checkpoint():
        if check is not None:
            check()
        if time.monotonic() >= deadline:
            raise ImageSafetyError("timeout")
    checkpoint()
    if type(source) is bytes:
        data = source
        if not 0 < len(data) <= max_bytes:
            raise ImageSafetyError("size")
    else:
        data = read_image_bytes(source, max_bytes, checkpoint)
    checkpoint()
    return data, max(0.000001, deadline - time.monotonic()), checkpoint


def image_validate(source, *, max_bytes=_DEFAULT_BYTES, max_pixels=40_000_000,
                   max_side=8192, max_frames=128, max_total_pixels=80_000_000,
                   allowed_formats=None, timeout=10.0, check=None) -> dict:
    """Check every frame and return dimensions/format, without collecting EXIF.

    Large or unsupported descriptive metadata does not make a valid image fail
    this validation-only operation. Pixel/frame/byte and worker limits apply.
    """
    formats = _formats(allowed_formats)
    data, remaining, checkpoint = _source(source, max_bytes, timeout, check)
    return validate_image(data, max_bytes=max_bytes, max_pixels=max_pixels, max_side=max_side,
        max_frames=max_frames, max_total_pixels=max_total_pixels, allowed_formats=formats,
        timeout=remaining, check=checkpoint)


def image_raster(source, *, max_bytes=_DEFAULT_BYTES, max_pixels=40_000_000,
                 max_side=8192, max_frames=128, max_total_pixels=80_000_000,
                 side=2048, allowed_formats=None, auto_orient=False,
                 timeout=10.0, check=None) -> dict:
    """Return strict RGBA ``{width, height, stride, data}`` after all-frame checks.

    The default is a 2048-side preview. Explicit ``side=8192`` preserves source
    resolution within the 40 MP output cap; no upscaling is performed.
    Read checkpoints cooperate with the caller deadline; synchronous native
    file opens/reads and caller callbacks cannot be forcibly interrupted. The
    worker has the remaining absolute wall deadline. Owned cleanup may take
    up to a further two seconds and cleanup failure never returns an image.
    ``allowed_formats`` is a non-empty subset of the fixed Pillow format names;
    it is applied before opening compressed input in the worker.
    """
    if (type(side) is not int or not 0 < side <= MAX_GENERAL_RASTER_SIDE
            or type(auto_orient) is not bool):
        raise ImageSafetyError("input")
    formats = _formats(allowed_formats)
    data, remaining, checkpoint = _source(source, max_bytes, timeout, check)
    pixels = min(side * side, MAX_GENERAL_RASTER_PIXELS)
    return raster_image(data, max_bytes=max_bytes, max_pixels=max_pixels, max_side=max_side,
        max_frames=max_frames, max_total_pixels=max_total_pixels, raster_side=side,
        raster_pixels=pixels, raster_bytes=pixels * 4, extended_formats=True,
        allowed_formats=formats, auto_orient=auto_orient, timeout=remaining, check=checkpoint)


def image_metadata(source, *, max_bytes=_DEFAULT_BYTES, max_pixels=40_000_000,
                   max_side=8192, max_frames=128, max_total_pixels=80_000_000,
                   require_heif=False, allowed_formats=None, timeout=10.0, check=None) -> dict:
    """Return bounded plain EXIF/properties, including ordinary ExifIFD tags."""
    formats = _formats(allowed_formats)
    data, remaining, checkpoint = _source(source, max_bytes, timeout, check)
    return metadata_image(data, max_bytes=max_bytes, max_pixels=max_pixels, max_side=max_side,
        max_frames=max_frames, max_total_pixels=max_total_pixels, require_heif=require_heif,
        include_exif_ifd=True, allowed_formats=formats, timeout=remaining, check=checkpoint)


def image_png(source, *, max_bytes=_DEFAULT_BYTES, max_pixels=40_000_000,
              max_side=8192, max_frames=128, max_total_pixels=80_000_000,
              png_bytes=_DEFAULT_BYTES, png_width=None, allowed_formats=None,
              timeout=10.0, check=None) -> bytes:
    """Generate a first-frame PNG after checking every source frame."""
    formats = _formats(allowed_formats)
    data, remaining, checkpoint = _source(source, max_bytes, timeout, check)
    return png_image(data, max_bytes=max_bytes, max_pixels=max_pixels, max_side=max_side,
        max_frames=max_frames, max_total_pixels=max_total_pixels, png_bytes=png_bytes,
        png_width=png_width, allowed_formats=formats, timeout=remaining, check=checkpoint)


def image_jpeg(source, *, width=1920, height=1080, quality=90, jpeg_bytes=2 * 1024 * 1024,
               max_bytes=_DEFAULT_BYTES, max_pixels=40_000_000, max_side=8192,
               max_frames=128, max_total_pixels=80_000_000, allowed_formats=None,
               timeout=10.0, check=None, preserve_size=False) -> bytes:
    """Generate a bounded RGB JPEG; original dimensions are explicit opt-in."""
    if type(preserve_size) is not bool:
        raise ImageSafetyError("input")
    formats = _formats(allowed_formats)
    data, remaining, checkpoint = _source(source, max_bytes, timeout, check)
    return jpeg_image(data, max_bytes=max_bytes, max_pixels=max_pixels, max_side=max_side,
        max_frames=max_frames, max_total_pixels=max_total_pixels, width=width, height=height,
        quality=quality, jpeg_bytes=jpeg_bytes, allowed_formats=formats, preserve_size=preserve_size,
        timeout=remaining, check=checkpoint)
