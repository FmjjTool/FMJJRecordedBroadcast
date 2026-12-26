"""桌面长图拼接。只读原图，列表与预览仅驻留内存，派生 PNG 由 CropDestination 发布。"""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageOps

from . import image_crop_files
from .image_crop_bounds import valid_size
from .image_crop_output import CropDestination, CropExportCancelled, CropOutputError
from .image_stitch_layout import (
    MAX_COUNT, MAX_GAP, MAX_IMAGES, MAX_MARGIN, MAX_OUTPUT_PIXELS, MAX_OUTPUT_SIDE, MAX_RADIUS,
    RATIOS, WHITE_RGB, StitchError, StitchItem, StitchLayout, StitchOptions, plan_layout,
)
from .native_media_directory import locked_directory

DEFAULT_NAME = "长图拼接.png"
MAX_BYTES = 64 * 1024 * 1024


def _check(cancel):
    if cancel.is_set():
        raise CropExportCancelled("已取消长图拼接")


def _read(path, expected_digest=None):
    """尺寸校验先于解码。导出时校验即将解码的同一份字节，避免复用过期的布局。"""
    try:
        data = image_crop_files.read_image_bytes(path, MAX_BYTES)
        digest = hashlib.sha256(data).digest()
        if expected_digest is not None and digest != expected_digest:
            raise StitchError("原图已变化，请移除后重新添加")
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP", "BMP")) as raw:
            if (not valid_size(*raw.size) or getattr(raw, "n_frames", 1) != 1
                    or raw.mode not in ("1", "L", "LA", "P", "RGB", "RGBA", "CMYK")):
                raise StitchError("图片格式或尺寸不支持拼接")
            ImageOps.exif_transpose(raw, in_place=True)
            image = raw.convert("RGBA")
            image.info.clear()
            return image, digest
    except StitchError:
        raise
    except Exception:
        raise StitchError("原图不可用，请检查文件或重新添加") from None


def _restore_inputs(paths, expected, seen):
    # 恢复只允许逐个读回已记录的文件。路径变成目录时也不能递归发现新图片。
    inputs = image_crop_files.CropInputs()
    for path in paths:
        digest = expected.get(path) if isinstance(path, str) else None
        if not isinstance(digest, bytes) or len(digest) != 32:
            inputs.skipped += 1
            continue
        key = image_crop_files.path_key(path)
        if key in seen:
            inputs.duplicates += 1
        else:
            seen.add(key)
            inputs.paths.append(path)
    return inputs


def import_images(paths, existing, *, cancel, progress, expected=None):
    """按导入顺序追加候选，文件夹递归、排序及路径去重沿用裁切页。"""
    if (not isinstance(paths, (list, tuple)) or not isinstance(existing, (list, tuple))
            or len(existing) > MAX_IMAGES or any(not isinstance(i, StitchItem) for i in existing)):
        raise StitchError("图片列表无效，请重新添加")
    try:
        seen = {image_crop_files.path_key(i.path) for i in existing}
        if expected is None:
            inputs = image_crop_files.discover_images(paths, product=True, existing=seen, cancel=cancel)
        else:
            if not isinstance(expected, dict) or max(len(paths), len(expected)) > MAX_IMAGES:
                raise StitchError("无法恢复长图列表，请重新添加图片")
            expected = expected.copy()
            inputs = _restore_inputs(paths, expected, seen)
    except (TypeError, ValueError, OSError):
        raise StitchError("无法查找图片，请检查文件和目录") from None
    available = MAX_IMAGES - len(existing)
    items = []
    for index, path in enumerate(inputs.paths, 1):
        if cancel.is_set():
            break
        if len(items) == available:
            inputs.limited = True
            inputs.skipped += len(inputs.paths) - index + 1
            progress(len(inputs.paths), len(inputs.paths))
            break
        try:
            image, digest = _read(path, expected[path] if expected is not None else None)
            with image:
                width, height = image.size
                image.thumbnail((640, 960), Image.Resampling.LANCZOS)
                preview = io.BytesIO()
                image.save(preview, "PNG", compress_level=1)
                items.append(StitchItem(path, width, height, preview.getvalue(), digest))
        except (StitchError, ValueError, OSError):
            inputs.skipped += 1
        if index == len(inputs.paths) or index % max(1, len(inputs.paths) // 100) == 0:
            progress(index, len(inputs.paths))
    return inputs, items


def _round_corners(image, radius):
    # 仅对四个角做 4 倍超采样，避免为整张长图分配放大遮罩。
    radius = min(radius, image.width // 2, image.height // 2)
    if not radius:
        return
    side = radius * 4
    mask = Image.new("L", (side, side))
    ImageDraw.Draw(mask).ellipse((0, 0, side * 2 - 1, side * 2 - 1), fill=255)
    mask = mask.resize((radius, radius), Image.Resampling.BOX)
    right, bottom = image.width - radius, image.height - radius
    for x, y in ((0, 0), (0, bottom), (right, bottom), (right, 0)):
        corner = image.crop((x, y, x + radius, y + radius))
        corner.putalpha(ImageChops.multiply(corner.getchannel("A"), mask))
        image.paste(corner, (x, y))
        mask = mask.transpose(Image.Transpose.ROTATE_90)


def _paste(canvas, item, rect, box, radius, cancel):
    x, y, width, height = rect
    if not isinstance(item.digest, bytes) or len(item.digest) != 32:
        raise StitchError("缺少原图校验信息，请重新添加图片")
    image, _ = _read(item.path, item.digest)
    _check(cancel)
    if image.size != (item.width, item.height):
        raise StitchError("原图尺寸已变化，请移除后重新添加")
    if box != (0, 0, item.width, item.height):
        image = image.crop(box)
    if image.size != (width, height):
        image = image.resize((width, height), Image.Resampling.LANCZOS)
    _round_corners(image, radius)
    canvas.paste(image, (x, y), None if canvas.mode == "RGBA" else image)


def export_png(items, options: StitchOptions, path, *, cancel, progress) -> str:
    """逐张重读原图，全部完成后再编码到目标目录，校验通过后以新文件名发布。"""
    _check(cancel)
    if isinstance(items, list) and len(items) <= MAX_IMAGES:
        items = tuple(items)
    layout = plan_layout(items, options)
    if len(items) < 2:
        raise StitchError("请至少添加两张图片")
    try:
        target = Path(path)
        if target.suffix.lower() != ".png":
            raise StitchError("请选择 PNG 文件名")
        with locked_directory(target.parent), CropDestination(target, unique=True, cancel=cancel) as dest:
            mode, background = ("RGBA", (0, 0, 0, 0)) if options.transparent else ("RGB", options.background)
            with Image.new(mode, (layout.width, layout.height), background) as canvas:
                placements = zip(items, layout.rects, layout.boxes, strict=True)
                for index, (item, rect, box) in enumerate(placements, 1):
                    _check(cancel)
                    try:
                        _paste(canvas, item, rect, box, options.radius, cancel)
                    except StitchError as exc:
                        raise StitchError(f"第 {index} 张{exc}") from None
                    progress(index, len(items) + 1)

                def encode(fd, fmt, quality):
                    with os.fdopen(fd, "w+b", closefd=False) as stream:
                        canvas.save(stream, fmt)
                        stream.seek(0)
                        with Image.open(stream, formats=("PNG",)) as check:
                            check.verify()
                            return check.size == canvas.size and check.mode == canvas.mode

                saved = dest.save(encode, "PNG", -1)
                if not saved:
                    raise StitchError("长图编码失败，请检查磁盘空间后重试")
    except (StitchError, CropExportCancelled):
        raise
    except CropOutputError as exc:
        raise StitchError(str(exc)) from None
    except Exception:
        raise StitchError("无法导出长图，请检查本地目录、文件名和可用空间") from None
    progress(len(items) + 1, len(items) + 1)
    return saved
