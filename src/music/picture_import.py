"""Desktop picture-import use case; returns drafts without writing tags/files.

Existing pictures count toward the draft budget but are never decoded, changed
or discarded here. Local reads use the pinned-file boundary, and compressed
input is validated only in the owned decoder worker. No Qt or configuration IO.
The deadline is cooperative for native local file IO and caller callbacks.
"""
from __future__ import annotations

import os
import time

from toolbox.image_safety import ImageSafetyError, image_validate, read_image_bytes
from .tags_io import Pic

MAX_PICTURES = 64
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_DRAFT_BYTES = 64 * 1024 * 1024
MAX_BATCH_PIXELS = 160_000_000
BATCH_TIMEOUT = 30.0
IMAGE_TIMEOUT = 10.0
_FORMATS = ("JPEG", "PNG", "GIF", "WEBP", "BMP")


class PictureImportError(ValueError):
    """Fixed reason without paths, file contents or decoder diagnostics."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__("图片导入未通过")


def import_picture_files(paths, *, existing=(), existing_groups=None,
                         check=None, progress=None) -> list[Pic]:
    """Validate an entire batch before returning any new pictures.

    ``check`` may raise to cancel; ``progress(done, total)`` receives counts.
    Both callbacks run on the calling thread. Source bytes are retained exactly
    for the existing tag-save flow; MIME comes from the checked actual format.
    Worker failures never fall back to an in-process or unbounded decoder.
    """
    if (type(paths) not in (list, tuple) or type(existing) not in (list, tuple)
            or (existing_groups is not None and
                (type(existing_groups) not in (list, tuple) or not existing_groups
                 or any(type(group) not in (list, tuple) for group in existing_groups)
                 or existing))
            or (check is not None and not callable(check))
            or (progress is not None and not callable(progress))):
        raise PictureImportError("input")
    groups = ((tuple(existing),) if existing_groups is None else
              tuple(tuple(group) for group in existing_groups))
    if any(len(group) + len(paths) > MAX_PICTURES for group in groups):
        raise PictureImportError("count")
    paths = tuple(paths)
    groups = tuple(tuple(group) for group in groups)
    deadline = time.monotonic() + BATCH_TIMEOUT

    def checkpoint():
        if check is not None:
            check()
        if time.monotonic() >= deadline:
            raise PictureImportError("timeout")

    checkpoint()
    if any(len(group) + len(paths) > MAX_PICTURES for group in groups):
        raise PictureImportError("count")
    group_bytes = []
    for group in groups:
        used = 0
        for picture in group:
            if type(picture) is not Pic or type(picture.data) is not bytes:
                raise PictureImportError("input")
            used += len(picture.data)
            if used > MAX_DRAFT_BYTES:
                raise PictureImportError("size")
        group_bytes.append(used)
    if any(type(path) is not str for path in paths):
        raise PictureImportError("input")
    imported = []
    pixels_left = MAX_BATCH_PIXELS
    imported_bytes = 0
    if progress is not None:
        progress(0, len(paths))
    for path in paths:
        checkpoint()
        byte_limit = min(MAX_IMAGE_BYTES, MAX_DRAFT_BYTES - imported_bytes)
        if byte_limit <= 0:
            raise PictureImportError("size")
        if pixels_left <= 0:
            raise PictureImportError("pixels")
        try:
            data = read_image_bytes(path, max_bytes=byte_limit, check=checkpoint)
            checkpoint()
            info = image_validate(
                data, max_bytes=byte_limit, max_pixels=40_000_000, max_side=8192,
                max_frames=128, max_total_pixels=min(80_000_000, pixels_left),
                allowed_formats=_FORMATS,
                timeout=min(IMAGE_TIMEOUT, max(0.000001, deadline - time.monotonic())),
                check=checkpoint,
            )
        except ImageSafetyError as exc:
            raise PictureImportError(exc.reason) from None
        checkpoint()
        if any(used + imported_bytes + len(data) > MAX_DRAFT_BYTES
               for used in group_bytes):
            raise PictureImportError("size")
        imported_bytes += len(data)
        pixels_left -= info["pixels"]
        imported.append(Pic(data, info["mime"], 3, os.path.basename(path)))
        if progress is not None:
            progress(len(imported), len(paths))
    checkpoint()
    return imported
