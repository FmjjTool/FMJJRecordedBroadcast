"""Strict bounded image decoding in an owned process tree.

The caller sends bytes and numeric limits only.  The gateway is a minimal
stdlib-only executable; its spawned decoder imports Pillow, never application
configuration, account state, URLs, or storage paths.  Parent Pillow globals
are neither read nor changed.  This is resource/lifecycle isolation, not an OS
filesystem or network sandbox.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import io
import json
import math
import multiprocessing
import numbers
import os
from pathlib import Path
import queue
import struct
import subprocess
import sys
import threading
import time
import warnings
import zlib

_MAX_BYTES = 128 * 1024 * 1024
# 腾讯文档图床会返回 8192×6144（50.33 MP）及 15000×10000（150 MP）原图，
# 单图策略上限需覆盖后者；仍为固定硬上限，不放开任意尺寸。
MAX_SOURCE_PIXELS = 160_000_000
_MAX_OUTPUT = 4096
_MAX_HEADER = 1024
MAX_RASTER_SIDE = 2048
MAX_RASTER_PIXELS = 4_194_304
MAX_RASTER_BYTES = MAX_RASTER_PIXELS * 4
MAX_GENERAL_RASTER_SIDE = 8192
MAX_GENERAL_RASTER_PIXELS = 40_000_000
MAX_GENERAL_RASTER_BYTES = MAX_GENERAL_RASTER_PIXELS * 4
MAX_UPLOAD_PNG_BYTES = 20 * 1024 * 1024
MAX_PNG_WIDTH = 4096
MAX_JPEG_BYTES = 20 * 1024 * 1024
MAX_METADATA_BYTES = 64 * 1024
_METADATA_FORMATS = frozenset({"JPEG", "PNG", "GIF", "WEBP", "BMP", "TIFF", "HEIF", "AVIF", "ICO"})
_FLAG = "--tcdoc-image-probe-worker"
_SLOTS = threading.BoundedSemaphore(2)
_QUARANTINED = []
# MPO 是相机常见的多图 JPEG（文件扩展名通常仍是 .jpg），按 JPEG 容器接收并只校验主图。
_FORMATS = {"JPEG": (".jpg", "image/jpeg"), "PNG": (".png", "image/png"),
            "GIF": (".gif", "image/gif"), "WEBP": (".webp", "image/webp"),
            "BMP": (".bmp", "image/bmp"), "AVIF": (".avif", "image/avif"),
            "MPO": (".jpg", "image/jpeg")}
_GENERAL_FORMATS = {**_FORMATS, "TIFF": (".tiff", "image/tiff"),
                    "HEIF": (".heif", "image/heif"), "ICO": (".ico", "image/x-icon")}
_REASONS = {"input", "size", "format", "dimensions", "frames", "pixels", "decode",
            "timeout", "busy", "start", "resources", "protocol", "cleanup", "missing_dependency"}


class ImageProbeError(ValueError):
    """Fixed non-sensitive failure reason; never includes worker diagnostics."""

    def __init__(self, reason="decode"):
        self.reason = reason if reason in _REASONS else "decode"
        super().__init__("图片校验未通过")


def _policy(value, *, max_side_limit=32768):
    names = {"length", "max_bytes", "max_pixels", "max_side", "max_frames", "max_total_pixels"}
    if type(value) is not dict or set(value) != names:
        raise ImageProbeError("input")
    if any(type(value[key]) is not int for key in names):
        raise ImageProbeError("input")
    if not (0 < value["length"] <= value["max_bytes"] <= _MAX_BYTES
            and 0 < value["max_pixels"] <= MAX_SOURCE_PIXELS
            and 0 < value["max_side"] <= max_side_limit
            and 0 < value["max_frames"] <= 256
            and 0 < value["max_total_pixels"] <= 256_000_000):
        raise ImageProbeError("input")
    return dict(value)


def _json(data):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ImageProbeError("protocol")
            result[key] = value
        return result
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ImageProbeError("protocol")))
    except (UnicodeError, ValueError, RecursionError, OverflowError):
        raise ImageProbeError("protocol") from None


def _request_policy(value):
    if type(value) is dict and "allowed_formats" in value:
        formats = value["allowed_formats"]
        if (type(formats) is not list or not 0 < len(formats) <= len(_GENERAL_FORMATS)
                or any(type(kind) is not str or kind not in _GENERAL_FORMATS for kind in formats)
                or len(set(formats)) != len(formats) or "operation" not in value):
            raise ImageProbeError("input")
        rest = _request_policy({key: val for key, val in value.items() if key != "allowed_formats"})
        return {**rest, "allowed_formats": list(formats)}
    if type(value) is not dict or "operation" not in value:
        return _policy(value)
    if value.get("operation") == "validate":
        first_frame_only = value.get("first_frame_only", False)
        if type(first_frame_only) is not bool:
            raise ImageProbeError("input")
        extra = {"operation"} | ({"first_frame_only"} if first_frame_only else set())
        source = _policy({key: val for key, val in value.items() if key not in extra},
                         max_side_limit=16_777_216 if first_frame_only else 32768)
        if set(value) != set(source) | extra:
            raise ImageProbeError("input")
        result = {**source, "operation": "validate"}
        if first_frame_only:
            result["first_frame_only"] = True
        return result
    if value.get("operation") == "metadata":
        extra = {"operation", "require_heif"}
        if "include_exif_ifd" in value:
            extra.add("include_exif_ifd")
        source = _policy({key: val for key, val in value.items() if key not in extra})
        if (set(value) != set(source) | extra or type(value["require_heif"]) is not bool
                or ("include_exif_ifd" in value and type(value["include_exif_ifd"]) is not bool)):
            raise ImageProbeError("input")
        return dict(value)
    if value.get("operation") == "png":
        extra = {"operation", "png_bytes"}
        if "png_width" in value:
            extra.add("png_width")
        source = _policy({key: val for key, val in value.items() if key not in extra})
        if (set(value) != set(source) | extra or type(value["png_bytes"]) is not int
                or not 0 < value["png_bytes"] <= MAX_UPLOAD_PNG_BYTES
                or ("png_width" in value and
                    (type(value["png_width"]) is not int
                     or not 0 < value["png_width"] <= MAX_PNG_WIDTH))):
            raise ImageProbeError("input")
        return dict(value)
    if value.get("operation") == "jpeg":
        extra = {"operation", "jpeg_width", "jpeg_height", "jpeg_quality", "jpeg_bytes"}
        if "jpeg_preserve_size" in value:
            extra.add("jpeg_preserve_size")
            if type(value["jpeg_preserve_size"]) is not bool:
                raise ImageProbeError("input")
        source = _policy({key: val for key, val in value.items() if key not in extra})
        output_side = 32768 if value.get("jpeg_preserve_size", False) else MAX_GENERAL_RASTER_SIDE
        if (set(value) != set(source) | extra
                or any(type(value[key]) is not int for key in extra - {"operation", "jpeg_preserve_size"})
                or not 0 < value["jpeg_width"] <= output_side
                or not 0 < value["jpeg_height"] <= output_side
                or not 1 <= value["jpeg_quality"] <= 100
                or not 0 < value["jpeg_bytes"] <= MAX_JPEG_BYTES):
            raise ImageProbeError("input")
        return dict(value)
    extra = {"operation", "raster_side", "raster_pixels", "raster_bytes"}
    for flag in ("extended_formats", "auto_orient", "first_frame_only"):
        if flag in value:
            extra.add(flag)
            if type(value[flag]) is not bool:
                raise ImageProbeError("input")
    extended = value.get("extended_formats", False)
    first_frame_only = value.get("first_frame_only", False)
    source_side_limit = 16_777_216 if first_frame_only else 32768
    raster_side_limit = (16_777_216 if first_frame_only else
                         MAX_GENERAL_RASTER_SIDE if extended else MAX_RASTER_SIDE)
    source = _policy({key: val for key, val in value.items() if key not in extra},
                     max_side_limit=source_side_limit)
    if (set(value) != set(source) | extra or value["operation"] != "raster"
            or any(type(value[key]) is not int for key in extra - {
                "operation", "extended_formats", "auto_orient", "first_frame_only"})
            or not 0 < value["raster_side"] <= raster_side_limit
            or not 0 < value["raster_pixels"] <= (MAX_GENERAL_RASTER_PIXELS if extended else MAX_RASTER_PIXELS)
            or not 4 <= value["raster_bytes"] <= (MAX_GENERAL_RASTER_BYTES if extended else MAX_RASTER_BYTES)):
        raise ImageProbeError("input")
    return dict(value)


def validate_raster(value, *, extended=False):
    """Validate the only pixel DTO accepted by desktop code; no codec is used."""
    if type(extended) is not bool:
        raise ImageProbeError("input")
    if (type(value) is not dict or set(value) != {"width", "height", "stride", "data"}
            or any(type(value[key]) is not int for key in ("width", "height", "stride"))
            or type(value["data"]) is not bytes
            or not 0 < min(value["width"], value["height"])
            <= max(value["width"], value["height"]) <= (MAX_GENERAL_RASTER_SIDE if extended else MAX_RASTER_SIDE)
            or value["width"] * value["height"] > (MAX_GENERAL_RASTER_PIXELS if extended else MAX_RASTER_PIXELS)
            or value["stride"] != value["width"] * 4
            or len(value["data"]) != value["stride"] * value["height"]
            or len(value["data"]) > (MAX_GENERAL_RASTER_BYTES if extended else MAX_RASTER_BYTES)):
        raise ImageProbeError("protocol")
    return value


def _decode_raster(data, policy):
    from PIL import Image, ImageOps
    formats = _FORMATS
    if policy.get("extended_formats", False):
        _register_heif(data)
        formats = _GENERAL_FORMATS
    formats = _allowed_formats(policy, formats)
    if policy.get("first_frame_only", False):
        try:
            Image.MAX_IMAGE_PIXELS = policy["max_pixels"]
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data), formats=tuple(formats)) as source_image:
                    kind = str(source_image.format or "").upper()
                    if kind not in formats:
                        raise ImageProbeError("format")
                    source_width, source_height = source_image.size
                    if (min(source_width, source_height) <= 0
                            or source_width * source_height > policy["max_pixels"]):
                        raise ImageProbeError("dimensions")
                    source_image.seek(0)
                    # This caller historically rendered only Pillow's first frame.
                    oriented = (ImageOps.exif_transpose(source_image)
                                if policy.get("auto_orient", False) else source_image)
                    try:
                        converted = oriented.convert("RGB")
                    finally:
                        if oriented is not source_image:
                            oriented.close()
                    try:
                        width, height = converted.size
                        raw = converted.tobytes("raw", "RGB")
                    finally:
                        converted.close()
            if (width * height > policy["raster_pixels"]
                    or len(raw) > policy["raster_bytes"]):
                raise ImageProbeError("dimensions")
        except ImageProbeError:
            raise
        except (Image.DecompressionBombWarning, Image.DecompressionBombError):
            raise ImageProbeError("dimensions") from None
        except Exception:
            raise ImageProbeError("decode") from None
        source = {"format": kind, "extension": formats[kind][0],
                  "mime": formats[kind][1], "width": width,
                  "height": height, "frames": 1, "pixels": width * height}
        mode, channels = "RGB", 3
    else:
        source = _decode_bytes(data, policy, formats)
        with Image.open(io.BytesIO(data), formats=tuple(formats)) as source_image:
            source_image.seek(0)
            # EXIF auto-orientation is opt-in to preserve each existing caller's behavior.
            oriented = (ImageOps.exif_transpose(source_image)
                        if policy.get("auto_orient", False) else source_image)
            try:
                if oriented is not source_image:
                    source = {**source, "width": oriented.width, "height": oriented.height}
                # The allocation from compressed input remains inside the owned Job.
                image = oriented.convert("RGBA")
            finally:
                if oriented is not source_image:
                    oriented.close()
            side = policy["raster_side"]
            pixels = min(policy["raster_pixels"], policy["raster_bytes"] // 4)
            width, height = image.size
            scale = min(1.0, side / width, side / height, math.sqrt(pixels / (width * height)))
            shown = (max(1, int(width * scale)), max(1, int(height * scale)))
            shown = (min(shown[0], pixels), min(shown[1], pixels))
            if shown[0] * shown[1] > pixels:
                shown = ((max(1, pixels // shown[1]), shown[1]) if shown[0] >= shown[1]
                         else (shown[0], max(1, pixels // shown[0])))
            if shown != image.size:
                image = image.resize(shown, Image.Resampling.LANCZOS)
            width, height = image.size
            raw = image.tobytes("raw", "RGBA")
        mode, channels = "RGBA", 4
    raster = {"width": width, "height": height, "stride": width * channels,
              "length": len(raw), "mode": mode}
    header = json.dumps({"ok": True, "image": source, "raster": raster},
                        separators=(",", ":")).encode("ascii")
    if len(header) > _MAX_OUTPUT or len(raw) > policy["raster_bytes"]:
        raise ImageProbeError("protocol")
    return struct.pack(">I", len(header)) + header + raw


def _decode_info(data, policy, formats):
    # This function is called only inside the fresh decoder process.
    from PIL import Image, ImageFile
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    Image.MAX_IMAGE_PIXELS = policy["max_pixels"]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=tuple(formats)) as image:
                image.verify()
            with Image.open(io.BytesIO(data), formats=tuple(formats)) as image:
                kind = str(image.format or "").upper()
                if kind not in formats:
                    raise ImageProbeError("format")
                width, height = image.size
                frames = pixels = 0
                def frame_budget(frame_width, frame_height):
                    nonlocal frames, pixels
                    if frames >= policy["max_frames"]:
                        raise ImageProbeError("frames")
                    area = frame_width * frame_height
                    if (min(frame_width, frame_height) <= 0
                            or max(frame_width, frame_height) > policy["max_side"]
                            or area > policy["max_pixels"]):
                        raise ImageProbeError("dimensions")
                    pixels += area
                    if pixels > policy["max_total_pixels"]:
                        raise ImageProbeError("pixels")
                    frames += 1
                if kind == "ICO":
                    entries = image.ico.entry
                    if not 0 < len(entries) <= policy["max_frames"]:
                        raise ImageProbeError("frames")
                    for index, entry in enumerate(entries):
                        frame_budget(entry.width, entry.height)
                        frame = image.ico.frame(index)
                        if frame.size != (entry.width, entry.height):
                            raise ImageProbeError("decode")
                        frame.load()
                while kind != "ICO":
                    try:
                        image.seek(frames)
                    except EOFError:
                        break
                    frame_width, frame_height = image.size
                    frame_budget(frame_width, frame_height)
                    image.load()  # Every frame, including frames after a valid first frame.
                    if kind == "MPO":
                        # MPO 只对外提供主图；图床转码过的 MPO 常见附带失效的扩展帧索引，
                        # 不把未暴露的扩展帧当动图强校验，也不解码它们。
                        break
                if not frames:
                    raise ImageProbeError("decode")
        return {"format": kind, "width": width, "height": height,
                "frames": frames, "pixels": pixels}
    except ImageProbeError:
        raise
    except (Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise ImageProbeError("dimensions") from None
    except Exception:
        raise ImageProbeError("decode") from None


def _decode_first_frame(data, policy, formats):
    """Validate only the same first frame that legacy Pillow callers loaded."""
    from PIL import Image, ImageFile
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    Image.MAX_IMAGE_PIXELS = policy["max_pixels"]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=tuple(formats)) as image:
                kind = str(image.format or "").upper()
                if kind not in formats:
                    raise ImageProbeError("format")
                width, height = image.size
                if (min(width, height) <= 0
                        or width * height > policy["max_pixels"]):
                    raise ImageProbeError("dimensions")
                image.seek(0)
                image.load()
        extension, mime = formats[kind]
        return {"format": kind, "extension": extension, "mime": mime,
                "width": width, "height": height, "frames": 1,
                "pixels": width * height}
    except ImageProbeError:
        raise
    except (Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise ImageProbeError("dimensions") from None
    except Exception:
        raise ImageProbeError("decode") from None


def _decode_bytes(data, policy, formats=None):
    formats = _FORMATS if formats is None else formats
    info = _decode_info(data, policy, formats)
    extension, mime = formats[info["format"]]
    return {**info, "extension": extension, "mime": mime}


def _allowed_formats(policy, defaults):
    allowed = policy.get("allowed_formats")
    if allowed is None:
        return defaults
    if isinstance(defaults, dict):
        return {kind: value for kind, value in defaults.items() if kind in allowed}
    return tuple(kind for kind in defaults if kind in allowed)


def _register_heif(data, require=False):
    heif = require or (data[4:8] == b"ftyp" and data[8:12] in
        {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"})
    try:
        from pillow_heif import register_heif_opener
        register_heif_opener()
    except ImportError:
        if heif:
            raise ImageProbeError("missing_dependency") from None


def _decode_jpeg(data, policy):
    import warnings
    from PIL import Image, ImageFile
    _register_heif(data)
    formats = _allowed_formats(policy, _GENERAL_FORMATS)
    preserve_size = policy.get("jpeg_preserve_size", False)

    class BoundedOutput(io.BytesIO):
        def write(self, block):
            if len(block) > policy["jpeg_bytes"] - self.tell():
                raise ImageProbeError("size")
            return super().write(block)

    def encode(image, source_width, source_height):
        image.seek(0)
        # 已经是 RGB 的 JPEG（常见于 15000×10000 原图）直接编码，避免
        # convert("RGB") 再复制一份数百 MB 的像素而触发 worker 内存上限。
        converted = image if image.mode == "RGB" else image.convert("RGB")
        width, height = converted.size
        if preserve_size:
            if width > policy["jpeg_width"] or height > policy["jpeg_height"]:
                raise ImageProbeError("dimensions")
        else:
            converted.thumbnail((policy["jpeg_width"], policy["jpeg_height"]), Image.Resampling.LANCZOS)
        converted.info.clear()
        output = BoundedOutput()
        converted.save(output, "JPEG", quality=policy["jpeg_quality"])
        encoded = output.getvalue()
        out_width, out_height = converted.size
        row = {"width": out_width, "height": out_height, "length": len(encoded)}
        if preserve_size:
            row.update(source_width=source_width, source_height=source_height)
        header = json.dumps({"ok": True, "jpeg": row}, separators=(",", ":")).encode("ascii")
        return struct.pack(">I", len(header)) + header + encoded

    # 单帧 JPEG 只完整解码一次并直接从已解码图像编码。原先 _decode_info 先完整
    # 解码一次，随后再次打开并解码，150MP 原图会因两份像素超过 worker 内存上限。
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    Image.MAX_IMAGE_PIXELS = policy["max_pixels"]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=tuple(formats)) as header:
                single_jpeg = (str(header.format or "").upper() == "JPEG"
                               and getattr(header, "n_frames", 1) == 1)
    except Exception:
        single_jpeg = False
    if single_jpeg:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data), formats=tuple(formats)) as image:
                    image.verify()
                with Image.open(io.BytesIO(data), formats=tuple(formats)) as image:
                    if (str(image.format or "").upper() != "JPEG"
                            or getattr(image, "n_frames", 1) != 1):
                        raise ImageProbeError("format")
                    width, height = image.size
                    if (min(width, height) <= 0
                            or max(width, height) > policy["max_side"]
                            or width * height > policy["max_pixels"]):
                        raise ImageProbeError("dimensions")
                    if width * height > policy["max_total_pixels"]:
                        raise ImageProbeError("pixels")
                    image.load()  # 整帧解码校验，保留与 _decode_info 相同的截断/炸弹检查。
                    return encode(image, width, height)
        except ImageProbeError:
            raise
        except (Image.DecompressionBombWarning, Image.DecompressionBombError):
            raise ImageProbeError("dimensions") from None
        except Exception:
            raise ImageProbeError("decode") from None
    source = _decode_info(data, policy, formats)
    with Image.open(io.BytesIO(data), formats=tuple(formats)) as image:
        return encode(image, source["width"], source["height"])


def _decode_png(data, policy):
    """Bounded first-frame PNG output after all source frames are checked."""
    from PIL import Image
    try:
        from pillow_heif import register_heif_opener
        register_heif_opener()
    except ImportError:
        pass  # HEIF remains optional; never fall back to application decoding.
    Image.init()
    formats = _allowed_formats(policy, tuple(Image.OPEN))
    source = _decode_info(data, policy, formats)
    class BoundedOutput(io.BytesIO):
        def write(self, block):
            if len(block) > policy["png_bytes"] - self.tell():
                raise ImageProbeError("size")
            return super().write(block)
    with Image.open(io.BytesIO(data), formats=formats) as image:
        image.seek(0)
        alpha = image.mode in ("RGBA", "LA") or (
            image.mode == "P" and "transparency" in image.info)
        converted = image.convert("RGBA" if alpha else "RGB")
        converted.info.clear()
        source_width, source_height = converted.size
        target_width = min(source_width, policy.get("png_width", source_width))
        target_height = max(1, (source_height * target_width + source_width // 2) // source_width)
        if (target_width, target_height) != converted.size:
            resized = converted.resize((target_width, target_height), Image.Resampling.LANCZOS)
            converted.close()
            converted = resized
        output = BoundedOutput()
        try:
            converted.save(output, "PNG", optimize=True)
            encoded = output.getvalue()
        finally:
            converted.close()
    metadata = {"width": target_width, "height": target_height,
                "frames": source["frames"], "pixels": source["pixels"]}
    if "png_width" in policy:
        metadata.update(source_width=source["width"], source_height=source["height"])
    metadata["length"] = len(encoded)
    header = json.dumps({"ok": True, "png": metadata}, separators=(",", ":")).encode("ascii")
    return struct.pack(">I", len(header)) + header + encoded


def _metadata_plain(value, depth=0, nodes=None):
    """Reject the whole result on any overrun or non-plain plugin value."""
    nodes = [0] if nodes is None else nodes
    nodes[0] += 1
    if depth > 8 or nodes[0] > 4096:
        raise ImageProbeError("resources")
    if value is None or type(value) is bool:
        return value
    if isinstance(value, str):
        if len(value) > 4096:
            raise ImageProbeError("resources")
        return str(value)
    if isinstance(value, int):
        if value.bit_length() > 256:
            raise ImageProbeError("resources")
        return int(value)
    if isinstance(value, numbers.Real):
        number = float(value)
        if not math.isfinite(number):
            raise ImageProbeError("format")
        return number
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"binary_bytes": len(value)}
    if isinstance(value, dict):
        if len(value) > 4096:
            raise ImageProbeError("resources")
        result = {}
        for key, item in value.items():
            if not isinstance(key, (str, int)) or isinstance(key, bool):
                raise ImageProbeError("format")
            key = str(key)
            nodes[0] += 1
            if len(key) > 256 or key in result or nodes[0] > 4096:
                raise ImageProbeError("resources")
            result[key] = _metadata_plain(item, depth + 1, nodes)
        return result
    if isinstance(value, (tuple, list)):
        if len(value) > 4096:
            raise ImageProbeError("resources")
        return [_metadata_plain(item, depth + 1, nodes) for item in value]
    if isinstance(value, (set, frozenset)):
        if len(value) > 4096:
            raise ImageProbeError("resources")
        plain = [_metadata_plain(item, depth + 1, nodes) for item in value]
        return sorted(plain, key=lambda item: json.dumps(item, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=True, allow_nan=False))
    raise ImageProbeError("format")


def _decode_metadata(data, policy):
    try:
        from PIL import ExifTags, Image
    except ImportError:
        raise ImageProbeError("missing_dependency") from None
    heif = (policy["require_heif"] or data[4:8] == b"ftyp" and
            data[8:12] in {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"})
    try:
        from pillow_heif import register_heif_opener
        register_heif_opener()
    except ImportError:
        if heif:
            raise ImageProbeError("missing_dependency") from None
    formats = _allowed_formats(policy, _METADATA_FORMATS)
    source = _decode_info(data, policy, formats)
    with Image.open(io.BytesIO(data), formats=tuple(formats)) as picture:
        picture.seek(0)
        picture.load()
        exif = {}
        source_exif = picture.getexif()
        for key, value in source_exif.items():
            name = ExifTags.TAGS.get(key, key)
            if type(name) not in (str, int) or str(name) in exif:
                raise ImageProbeError("format")
            exif[str(name)] = value
        if policy.get("include_exif_ifd", False):
            # Ordinary camera timestamps live in ExifIFD rather than the root.
            # Keep this explicit so existing tcdoc metadata contracts do not change.
            details = source_exif.get_ifd(0x8769)
            if len(details) > 4096:
                raise ImageProbeError("resources")
            for key, value in details.items():
                name = ExifTags.TAGS.get(key, key)
                if type(name) not in (str, int):
                    raise ImageProbeError("format")
                exif[str(name)] = value
        row = {key: source[key] for key in ("width", "height", "frames", "format")}
        row.update({"mode": picture.mode, "exif": exif,
                    "properties": {key: value for key, value in picture.info.items()
                                   if key not in ("exif", "icc_profile")}})
        row = _metadata_plain(row)
    encoded = json.dumps({"ok": True, "metadata": row}, separators=(",", ":"),
                         ensure_ascii=True, allow_nan=False).encode("ascii")
    if len(encoded) > MAX_METADATA_BYTES:
        raise ImageProbeError("resources")
    return encoded


def _wire_limit(policy):
    if policy.get("operation") == "metadata":
        return MAX_METADATA_BYTES
    if policy.get("operation") == "raster":
        return _MAX_OUTPUT + 4 + policy["raster_bytes"]
    if policy.get("operation") == "png":
        return _MAX_OUTPUT + 4 + policy["png_bytes"]
    if policy.get("operation") == "jpeg":
        return _MAX_OUTPUT + 4 + policy["jpeg_bytes"]
    return _MAX_OUTPUT


def _decode_worker(channel, data, policy):
    try:
        policy = _request_policy(policy)
        if policy.get("operation") == "raster":
            channel.send_bytes(_decode_raster(data, policy))
            channel.close()
            return
        if policy.get("operation") == "png":
            channel.send_bytes(_decode_png(data, policy))
            channel.close()
            return
        if policy.get("operation") == "metadata":
            channel.send_bytes(_decode_metadata(data, policy))
            channel.close()
            return
        if policy.get("operation") == "jpeg":
            channel.send_bytes(_decode_jpeg(data, policy))
            channel.close()
            return
        if policy.get("operation") == "validate":
            _register_heif(data)
            formats = _allowed_formats(policy, _GENERAL_FORMATS)
            image = (_decode_first_frame(data, policy, formats)
                     if policy.get("first_frame_only", False)
                     else _decode_bytes(data, policy, formats))
        else:
            formats = _FORMATS
            image = _decode_bytes(data, policy, formats)
        result = {"ok": True, "image": image}
    except ImageProbeError as exc:
        result = {"ok": False, "reason": exc.reason}
    except BaseException:
        result = {"ok": False, "reason": "decode"}
    try:
        encoded = json.dumps(result, separators=(",", ":")).encode("ascii")
        if type(policy) is dict and policy.get("operation") in {"raster", "png", "jpeg"}:
            encoded = struct.pack(">I", len(encoded)) + encoded
        channel.send_bytes(encoded)
    finally:
        channel.close()


def _read_exact(stream, size):
    chunks = bytearray()
    while len(chunks) < size:
        block = stream.read(min(65536, size - len(chunks)))
        if not block:
            raise ImageProbeError("protocol")
        chunks.extend(block)
    return bytes(chunks)


def worker_main() -> int:
    """Fixed private-pipe gateway; also used by the earliest frozen entry."""
    if "--worker-batch" in sys.argv[1:]:
        return _batch_worker_main()
    decoder = channel = child = None
    try:
        source, destination = sys.stdin.buffer, sys.stdout.buffer
        length = struct.unpack(">I", _read_exact(source, 4))[0]
        if not 0 < length <= _MAX_HEADER:
            raise ImageProbeError("protocol")
        policy = _request_policy(_json(_read_exact(source, length)))
        data = _read_exact(source, policy["length"])
        if source.read(1):
            raise ImageProbeError("protocol")
        context = multiprocessing.get_context("spawn")
        if not getattr(sys, "frozen", False):
            # Avoid opening a console for the owned source-mode decoder.
            pythonw = Path(sys.executable).with_name("pythonw.exe")
            if pythonw.is_file():
                multiprocessing.set_executable(str(pythonw))
        channel, child = context.Pipe(duplex=False)
        decoder = context.Process(target=_decode_worker, args=(child, data, policy), daemon=True)
        decoder.start()
        child.close()
        child = None
        data = None
        # The supervising caller owns the absolute wall deadline and Job tree.
        limit = _wire_limit(policy)
        result = channel.recv_bytes(limit)
        decoder.join(1.0)
        if decoder.is_alive() or decoder.exitcode != 0:
            raise ImageProbeError("decode")
        pending = memoryview(result)
        while pending:
            written = destination.write(pending)
            if type(written) is not int or not 0 < written <= len(pending):
                raise ImageProbeError("protocol")
            pending = pending[written:]
        destination.flush()
        return 0
    except BaseException:
        return 1
    finally:
        if decoder is not None and decoder.pid is not None:
            if decoder.is_alive():
                decoder.kill()
            decoder.join(1.0)
        for connection in (channel, child):
            if connection is not None:
                connection.close()


class _WindowsJob:
    """Own only the new gateway/decoder tree; fail closed without limits."""

    def __init__(self):
        self.handle = None
        if os.name != "nt":
            raise ImageProbeError("resources")
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
            "SetInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
            "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            "QueryInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p], wintypes.BOOL),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = args, result
        class Basic(ctypes.Structure):
            _fields_ = [("user", ctypes.c_int64), ("job_user", ctypes.c_int64),
                        ("flags", wintypes.DWORD), ("minimum", ctypes.c_size_t),
                        ("maximum", ctypes.c_size_t), ("processes", wintypes.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                        ("scheduling", wintypes.DWORD)]
        class Counters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in
                        ("read", "write", "other", "read_bytes", "write_bytes", "other_bytes")]
        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", Counters), ("process_memory", ctypes.c_size_t),
                        ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t),
                        ("peak_job", ctypes.c_size_t)]
        handle = self.kernel.CreateJobObjectW(None, None)
        if not handle:
            raise ImageProbeError("resources")
        self.handle = handle
        limits = Extended()
        limits.basic.flags = 0x2000 | 0x100 | 0x200 | 0x8
        # Fixed gateway/decoder startup can also retain Windows venv redirectors
        # and a console host. Keep that owned startup tree bounded as one Job.
        limits.basic.processes = 4
        limits.process_memory = 768 * 1024 * 1024
        limits.job_memory = 1024 * 1024 * 1024
        if not self.kernel.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.kernel.CloseHandle(handle)
            self.handle = None
            raise ImageProbeError("resources")

    def assign(self, process):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ImageProbeError("resources")
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        if ntdll.NtResumeProcess(int(process._handle)) != 0:
            raise ImageProbeError("start")

    def stop(self, deadline):
        if self.handle is None:
            return True
        class Account(ctypes.Structure):
            _fields_ = [(name, ctypes.c_int64) for name in ("user", "kernel", "period_user", "period_kernel")] + [
                (name, wintypes.DWORD) for name in ("faults", "total", "active", "terminated")]
        self.kernel.TerminateJobObject(self.handle, 1)
        while True:
            account = Account()
            if not self.kernel.QueryInformationJobObject(self.handle, 1, ctypes.byref(account), ctypes.sizeof(account), None):
                return False
            if account.active == 0:
                if not self.kernel.CloseHandle(self.handle):
                    return False
                self.handle = None
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(.01)


def _environment():
    allowed = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "APPDATA",
               "LOCALAPPDATA", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "PROGRAMDATA",
               "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES",
               "COMMONPROGRAMFILES(X86)", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"}
    result = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    result["PYTHONDONTWRITEBYTECODE"] = "1"
    return result


def _worker_cwd():
    # Frozen modules live in the PYZ; __file__.parent is a virtual path that
    # need not exist on disk. The executable directory is the fixed app root.
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _result(data, policy):
    result = _json(data)
    if type(result) is not dict or type(result.get("ok")) is not bool:
        raise ImageProbeError("protocol")
    if result["ok"] is False:
        if (set(result) != {"ok", "reason"} or type(result["reason"]) is not str
                or result["reason"] not in _REASONS):
            raise ImageProbeError("protocol")
        raise ImageProbeError(result["reason"])
    image = result.get("image")
    general = policy.get("extended_formats", False) or policy.get("operation") == "validate"
    formats = _allowed_formats(policy, _GENERAL_FORMATS if general else _FORMATS)
    if (set(result) != {"ok", "image"} or type(image) is not dict
            or set(image) != {"format", "extension", "mime", "width", "height", "frames", "pixels"}
            or type(image["format"]) is not str or image["format"] not in formats
            or (image["extension"], image["mime"]) != formats[image["format"]]
            or any(type(image[key]) is not int for key in ("width", "height", "frames", "pixels"))
            or not 0 < min(image["width"], image["height"]) <= max(image["width"], image["height"]) <= policy["max_side"]
            or image["width"] * image["height"] > policy["max_pixels"]
            or not 0 < image["frames"] <= policy["max_frames"]
            or not max(image["width"] * image["height"], image["frames"])
            <= image["pixels"] <= policy["max_total_pixels"]):
        raise ImageProbeError("protocol")
    return image


def _raster_result(data, policy):
    if len(data) < 4:
        raise ImageProbeError("protocol")
    length = struct.unpack(">I", data[:4])[0]
    if not 0 < length <= _MAX_OUTPUT or len(data) < 4 + length:
        raise ImageProbeError("protocol")
    header = _json(data[4:4 + length])
    if type(header) is not dict or type(header.get("ok")) is not bool:
        raise ImageProbeError("protocol")
    if header["ok"] is False:
        if len(data) != 4 + length:
            raise ImageProbeError("protocol")
        return _result(data[4:], policy)
    if set(header) != {"ok", "image", "raster"}:
        raise ImageProbeError("protocol")
    source = _result(json.dumps({"ok": True, "image": header["image"]},
                                separators=(",", ":")).encode("ascii"), policy)
    raster = header["raster"]
    if (type(raster) is not dict
            or set(raster) != {"width", "height", "stride", "length", "mode"}
            or any(type(raster[key]) is not int for key in ("width", "height", "stride", "length"))):
        raise ImageProbeError("protocol")
    expected_mode = "RGB" if policy.get("first_frame_only", False) else "RGBA"
    channels = 3 if expected_mode == "RGB" else 4
    if (raster["mode"] != expected_mode
            or not 0 < raster["width"] <= min(source["width"], policy["raster_side"])
            or not 0 < raster["height"] <= min(source["height"], policy["raster_side"])
            or raster["width"] * raster["height"] > policy["raster_pixels"]
            or raster["length"] > policy["raster_bytes"]
            or raster["stride"] != raster["width"] * channels
            or raster["length"] != raster["stride"] * raster["height"]
            or raster["length"] != len(data) - 4 - length):
        raise ImageProbeError("protocol")
    if expected_mode == "RGB":
        return {"width": raster["width"], "height": raster["height"],
                "stride": raster["stride"], "data": data[4 + length:]}
    return validate_raster({"width": raster["width"], "height": raster["height"],
                            "stride": raster["stride"], "data": data[4 + length:]},
                           extended=policy.get("extended_formats", False))


def _png_result(data, policy, check=None):
    if len(data) < 4:
        raise ImageProbeError("protocol")
    length = struct.unpack(">I", data[:4])[0]
    if not 0 < length <= _MAX_OUTPUT or len(data) < 4 + length:
        raise ImageProbeError("protocol")
    header = _json(data[4:4 + length])
    if type(header) is not dict or type(header.get("ok")) is not bool:
        raise ImageProbeError("protocol")
    if not header["ok"]:
        if len(data) != 4 + length:
            raise ImageProbeError("protocol")
        return _result(data[4:], policy)
    info = header.get("png")
    resized = "png_width" in policy
    expected_fields = {"width", "height", "frames", "pixels", "length"}
    if resized:
        expected_fields |= {"source_width", "source_height"}
    if (set(header) != {"ok", "png"} or type(info) is not dict
            or set(info) != expected_fields
            or any(type(v) is not int for v in info.values())
            or not 0 < min(info["width"], info["height"]) <= max(info["width"], info["height"]) <= policy["max_side"]
            or info["width"] * info["height"] > policy["max_pixels"]
            or not 0 < info["frames"] <= policy["max_frames"]
            or not max(info["width"] * info["height"], info["frames"]) <= info["pixels"] <= policy["max_total_pixels"]
            or not 0 < info["length"] <= policy["png_bytes"]
            or info["length"] != len(data) - 4 - length):
        raise ImageProbeError("protocol")
    if resized:
        source_width, source_height = info["source_width"], info["source_height"]
        output_width = min(source_width, policy["png_width"])
        output_height = max(1, (source_height * output_width + source_width // 2) // source_width)
        if (not 0 < min(source_width, source_height)
                <= max(source_width, source_height) <= policy["max_side"]
                or source_width * source_height > policy["max_pixels"]
                or info["width"] != output_width or info["height"] != output_height
                or max(source_width * source_height, info["frames"]) > info["pixels"]):
            raise ImageProbeError("protocol")
    png = data[4 + length:]
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ImageProbeError("protocol")
    offset, chunks, seen_data = 8, 0, False
    while offset < len(png):
        if check is not None:
            check()
        if chunks >= 512:
            raise ImageProbeError("protocol")
        if len(png) - offset < 12:
            raise ImageProbeError("protocol")
        size = struct.unpack(">I", png[offset:offset + 4])[0]
        kind = png[offset + 4:offset + 8]
        end = offset + size + 12
        if end > len(png) or kind not in {b"IHDR", b"IDAT", b"IEND"}:
            raise ImageProbeError("protocol")
        body = png[offset + 8:end - 4]
        if zlib.crc32(kind + body) != struct.unpack(">I", png[end - 4:end])[0]:
            raise ImageProbeError("protocol")
        if chunks == 0:
            if (kind != b"IHDR" or size != 13
                    or struct.unpack(">IIBBBBB", body) not in {
                        (info["width"], info["height"], 8, 2, 0, 0, 0),
                        (info["width"], info["height"], 8, 6, 0, 0, 0)}):
                raise ImageProbeError("protocol")
        elif kind == b"IHDR":
            raise ImageProbeError("protocol")
        elif kind == b"IDAT":
            if not size:
                raise ImageProbeError("protocol")
            seen_data = True
        elif size != 0 or end != len(png) or not seen_data:
            raise ImageProbeError("protocol")
        offset, chunks = end, chunks + 1
    if chunks < 3 or kind != b"IEND":
        raise ImageProbeError("protocol")
    return png


def _jpeg_result(data, policy, check=None):
    if len(data) < 4:
        raise ImageProbeError("protocol")
    length = struct.unpack(">I", data[:4])[0]
    if not 0 < length <= _MAX_OUTPUT or len(data) < 4 + length:
        raise ImageProbeError("protocol")
    header = _json(data[4:4 + length])
    if type(header) is not dict or type(header.get("ok")) is not bool:
        raise ImageProbeError("protocol")
    if not header["ok"]:
        if len(data) != 4 + length:
            raise ImageProbeError("protocol")
        return _result(data[4:], policy)
    row = header.get("jpeg")
    preserve_size = policy.get("jpeg_preserve_size", False)
    expected = ({"width", "height", "length", "source_width", "source_height"}
                if preserve_size else {"width", "height", "length"})
    if (set(header) != {"ok", "jpeg"} or type(row) is not dict
            or set(row) != expected
            or any(type(value) is not int for value in row.values())
            or not 0 < row["width"] <= min(policy["jpeg_width"], policy["max_side"])
            or not 0 < row["height"] <= min(policy["jpeg_height"], policy["max_side"])
            or row["width"] * row["height"] > policy["max_pixels"]
            or (preserve_size and (row["width"] != row["source_width"]
                or row["height"] != row["source_height"]
                or row["source_width"] > policy["max_side"]
                or row["source_height"] > policy["max_side"]
                or row["source_width"] * row["source_height"] > policy["max_pixels"]))
            or not 0 < row["length"] <= policy["jpeg_bytes"]
            or row["length"] != len(data) - 4 - length):
        raise ImageProbeError("protocol")
    jpeg = data[4 + length:]
    if not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
        raise ImageProbeError("protocol")
    offset, seen_frame, seen_scan = 2, False, False
    while offset < len(jpeg):
        if check is not None:
            check()
        if seen_scan:
            offset = jpeg.find(b"\xff", offset)
            if offset < 0 or offset + 1 >= len(jpeg):
                raise ImageProbeError("protocol")
            marker = jpeg[offset + 1]
            if marker == 0 or 0xD0 <= marker <= 0xD7:
                offset += 2
                continue
            if marker == 0xD9 and offset + 2 == len(jpeg):
                return jpeg
            raise ImageProbeError("protocol")
        if offset + 4 > len(jpeg) or jpeg[offset] != 0xFF:
            raise ImageProbeError("protocol")
        marker = jpeg[offset + 1]
        size = struct.unpack(">H", jpeg[offset + 2:offset + 4])[0]
        end = offset + size + 2
        if size < 2 or end > len(jpeg) or marker not in {0xE0, 0xDB, 0xC0, 0xC4, 0xDA}:
            raise ImageProbeError("protocol")
        body = jpeg[offset + 4:end]
        if marker == 0xE0 and (len(body) != 14 or not body.startswith(b"JFIF\0")):
            raise ImageProbeError("protocol")
        if marker == 0xC0:
            if (seen_frame or len(body) != 15 or body[0] != 8 or body[5] != 3
                    or struct.unpack(">HH", body[1:5]) != (row["height"], row["width"])):
                raise ImageProbeError("protocol")
            seen_frame = True
        if marker == 0xDA:
            if not seen_frame or len(body) != 10 or body[0] != 3:
                raise ImageProbeError("protocol")
            seen_scan = True
        offset = end
    raise ImageProbeError("protocol")


def _metadata_result(data, policy):
    if not 0 < len(data) <= MAX_METADATA_BYTES:
        raise ImageProbeError("protocol")
    result = _json(data)
    if type(result) is not dict or type(result.get("ok")) is not bool:
        raise ImageProbeError("protocol")
    if not result["ok"]:
        return _result(data, policy)
    row = result.get("metadata")
    if (set(result) != {"ok", "metadata"} or type(row) is not dict
            or set(row) != {"width", "height", "frames", "format", "mode", "exif", "properties"}
            or any(type(row[key]) is not int for key in ("width", "height", "frames"))
            or type(row["format"]) is not str
            or row["format"] not in _allowed_formats(policy, _METADATA_FORMATS)
            or type(row["mode"]) is not str or not 0 < len(row["mode"]) <= 32
            or any(not 32 <= ord(char) <= 126 for char in row["mode"])
            or not 0 < min(row["width"], row["height"]) <= max(row["width"], row["height"]) <= policy["max_side"]
            or row["width"] * row["height"] > policy["max_pixels"]
            or not 0 < row["frames"] <= policy["max_frames"]
            or type(row["exif"]) is not dict or type(row["properties"]) is not dict):
        raise ImageProbeError("protocol")
    # JSON parsing does not waive nesting, node, scalar or key limits.
    return _metadata_plain(row)


def metadata_image(data: bytes, *, max_bytes=32 * 1024 * 1024, max_pixels=50_000_000,
                   max_side=32768, max_frames=256, max_total_pixels=200_000_000,
                   require_heif=False, include_exif_ifd=False, allowed_formats=None,
                   timeout=10.0, check=None) -> dict:
    """Decode all source frames and return bounded plain offline metadata."""
    if type(data) is not bytes or not data:
        raise ImageProbeError("size")
    request = {"length": len(data), "max_bytes": max_bytes,
        "max_pixels": max_pixels, "max_side": max_side, "max_frames": max_frames,
        "max_total_pixels": max_total_pixels, "operation": "metadata",
        "require_heif": require_heif}
    if type(include_exif_ifd) is not bool:
        raise ImageProbeError("input")
    if include_exif_ifd:
        request["include_exif_ifd"] = True
    if allowed_formats is not None:
        request["allowed_formats"] = list(allowed_formats) if type(allowed_formats) in (list, tuple) else allowed_formats
    policy = _request_policy(request)
    return _run_probe(data, policy, timeout, check)


def png_image(data: bytes, *, max_bytes=20 * 1024 * 1024, max_pixels=50_000_000,
              max_side=32768, max_frames=256, max_total_pixels=200_000_000,
              png_bytes=MAX_UPLOAD_PNG_BYTES, png_width=None, allowed_formats=None,
              timeout=10.0, check=None) -> bytes:
    """Convert to metadata-free PNG, optionally bounding output width in the worker."""
    if type(data) is not bytes or not data:
        raise ImageProbeError("size")
    request = {"length": len(data), "max_bytes": max_bytes,
        "max_pixels": max_pixels, "max_side": max_side, "max_frames": max_frames,
        "max_total_pixels": max_total_pixels, "operation": "png", "png_bytes": png_bytes}
    if png_width is not None:
        request["png_width"] = png_width
    if allowed_formats is not None:
        request["allowed_formats"] = list(allowed_formats) if type(allowed_formats) in (list, tuple) else allowed_formats
    policy = _request_policy(request)
    return _run_probe(data, policy, timeout, check)


def jpeg_image(data: bytes, *, max_bytes=20 * 1024 * 1024, max_pixels=40_000_000,
               max_side=8192, max_frames=128, max_total_pixels=80_000_000,
               width=1920, height=1080, quality=90, jpeg_bytes=2 * 1024 * 1024,
               allowed_formats=None, timeout=10.0, check=None, preserve_size=False) -> bytes:
    """Decode/check every frame and generate one bounded metadata-free JPEG."""
    if type(data) is not bytes or not data:
        raise ImageProbeError("size")
    request = {"length": len(data), "max_bytes": max_bytes,
        "max_pixels": max_pixels, "max_side": max_side, "max_frames": max_frames,
        "max_total_pixels": max_total_pixels, "operation": "jpeg",
        "jpeg_width": width, "jpeg_height": height, "jpeg_quality": quality,
        "jpeg_bytes": jpeg_bytes}
    if type(preserve_size) is not bool:
        raise ImageProbeError("input")
    if preserve_size:
        request["jpeg_preserve_size"] = True
    if allowed_formats is not None:
        request["allowed_formats"] = list(allowed_formats) if type(allowed_formats) in (list, tuple) else allowed_formats
    policy = _request_policy(request)
    return _run_probe(data, policy, timeout, check)


def probe_image(data: bytes, *, max_bytes=32 * 1024 * 1024, max_pixels=50_000_000,
                max_side=32768, max_frames=256, max_total_pixels=200_000_000,
                timeout=10.0, check=None) -> dict:
    """Decode all frames with a hard owned-worker deadline and bounded IPC."""
    if type(data) is not bytes or not data:
        raise ImageProbeError("size")
    policy = _policy({"length": len(data), "max_bytes": max_bytes, "max_pixels": max_pixels,
                      "max_side": max_side, "max_frames": max_frames,
                      "max_total_pixels": max_total_pixels})
    return _run_probe(data, policy, timeout, check)


def validate_image(data: bytes, *, max_bytes=20 * 1024 * 1024, max_pixels=40_000_000,
                   max_side=8192, max_frames=128, max_total_pixels=80_000_000,
                   allowed_formats=None, timeout=10.0, check=None,
                   first_frame_only=False) -> dict:
    """Check all source frames without imposing metadata collection limits."""
    if type(data) is not bytes or not data:
        raise ImageProbeError("size")
    request = {"length": len(data), "max_bytes": max_bytes,
        "max_pixels": max_pixels, "max_side": max_side, "max_frames": max_frames,
        "max_total_pixels": max_total_pixels, "operation": "validate"}
    if type(first_frame_only) is not bool:
        raise ImageProbeError("input")
    if first_frame_only:
        request["first_frame_only"] = True
    if allowed_formats is not None:
        request["allowed_formats"] = list(allowed_formats) if type(allowed_formats) in (list, tuple) else allowed_formats
    policy = _request_policy(request)
    return _run_probe(data, policy, timeout, check)


def raster_image(data: bytes, *, max_bytes=32 * 1024 * 1024, max_pixels=50_000_000,
                 max_side=32768, max_frames=256, max_total_pixels=200_000_000,
                 raster_side=MAX_RASTER_SIDE, raster_pixels=MAX_RASTER_PIXELS,
                 raster_bytes=MAX_RASTER_BYTES, extended_formats=False, allowed_formats=None,
                 auto_orient=False, first_frame_only=False,
                 timeout=10.0, check=None) -> dict:
    """Return bounded fixed-layout RGB/RGBA pixels, never compressed input."""
    if type(data) is not bytes or not data:
        raise ImageProbeError("size")
    request = {"length": len(data), "max_bytes": max_bytes,
        "max_pixels": max_pixels, "max_side": max_side, "max_frames": max_frames,
        "max_total_pixels": max_total_pixels, "operation": "raster",
        "raster_side": raster_side, "raster_pixels": raster_pixels, "raster_bytes": raster_bytes}
    if type(extended_formats) is not bool:
        raise ImageProbeError("input")
    if type(auto_orient) is not bool:
        raise ImageProbeError("input")
    if type(first_frame_only) is not bool:
        raise ImageProbeError("input")
    if extended_formats:
        request["extended_formats"] = True
    if auto_orient:
        request["auto_orient"] = True
    if first_frame_only:
        request["first_frame_only"] = True
    if allowed_formats is not None:
        request["allowed_formats"] = list(allowed_formats) if type(allowed_formats) in (list, tuple) else allowed_formats
    policy = _request_policy(request)
    return _run_probe(data, policy, timeout, check)


def _run_probe(data, policy, timeout, check):
    if type(timeout) not in (int, float) or not 0 < timeout <= 30 or not math.isfinite(timeout):
        raise ImageProbeError("input")
    deadline = time.monotonic() + timeout
    def checkpoint():
        if check is not None:
            check()
        if time.monotonic() >= deadline:
            raise ImageProbeError("timeout")
    checkpoint()
    if not _SLOTS.acquire(blocking=False):
        raise ImageProbeError("busy")
    process = job = None
    threads, output = [], bytearray()
    done, fault, overflow = threading.Event(), threading.Event(), threading.Event()
    output_limit = _wire_limit(policy)
    def read_output():
        try:
            while True:
                chunk = process.stdout.read(1024)
                if not chunk:
                    break
                if len(chunk) > output_limit - len(output):
                    overflow.set()
                elif not overflow.is_set():
                    output.extend(chunk)
        except (OSError, ValueError):
            fault.set()
        finally:
            done.set()
    def write_input():
        try:
            header = json.dumps(policy, separators=(",", ":")).encode("ascii")
            for block in (struct.pack(">I", len(header)), header, data):
                view = memoryview(block)
                while view:
                    count = process.stdin.write(view[:65536])
                    if not count:
                        raise OSError()
                    view = view[count:]
            process.stdin.close()
        except (OSError, ValueError):
            fault.set()
    try:
        job = _WindowsJob()
        executable = str(Path(sys.executable).resolve())
        command = ([executable, _FLAG] if getattr(sys, "frozen", False) else
                   [executable, "-I", "-B", str(Path(__file__).resolve()), "--worker"])
        checkpoint()
        try:
            process = subprocess.Popen(command, shell=False, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                cwd=str(_worker_cwd()), env=_environment(),
                creationflags=subprocess.CREATE_NO_WINDOW | 0x00000004)
        except (OSError, ValueError):
            raise ImageProbeError("start") from None
        job.assign(process)
        for target in (read_output, write_input):
            thread = threading.Thread(target=target, daemon=True)
            threads.append(thread)
            thread.start()
        while process.poll() is None or not done.is_set():
            checkpoint()
            if overflow.is_set() or fault.is_set():
                raise ImageProbeError("protocol")
            time.sleep(.01)
        checkpoint()
        if process.returncode != 0 or fault.is_set() or overflow.is_set():
            raise ImageProbeError("decode")
        encoded = bytes(output)
        if policy.get("operation") == "raster":
            value = _raster_result(encoded, policy)
            checkpoint()
            return value
        if policy.get("operation") == "png":
            return _png_result(encoded, policy, checkpoint)
        if policy.get("operation") == "jpeg":
            return _jpeg_result(encoded, policy, checkpoint)
        if policy.get("operation") == "metadata":
            value = _metadata_result(encoded, policy)
            checkpoint()
            return value
        return _result(encoded, policy)
    finally:
        until = time.monotonic() + 2.0
        cleaned = True
        try:
            if job is not None:
                cleaned = job.stop(until)
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=max(.01, until - time.monotonic()))
                for thread in threads:
                    thread.join(max(0, until - time.monotonic()))
                cleaned = cleaned and not any(thread.is_alive() for thread in threads)
                if cleaned:
                    for stream in (process.stdin, process.stdout):
                        if stream is not None:
                            stream.close()
        except Exception:
            cleaned = False
        if cleaned:
            _SLOTS.release()
        else:
            _QUARANTINED.append((process, job, threads))
            raise ImageProbeError("cleanup") from None


_BATCH_REQUESTS = 200
_BATCH_PIXELS = 32_000_000


def _batch_worker_main() -> int:
    """Persistent stdlib-only gateway for sequential probe requests.

    Reads the same length-prefixed policy/data frames as the one-shot worker
    and answers each with a length-prefixed result frame. It never imports
    application modules, configuration, credentials, URLs or storage paths;
    every item is still checked by the same policy and full-frame decoder.
    """
    source, destination = sys.stdin.buffer, sys.stdout.buffer
    try:
        while True:
            head = source.read(4)
            if not head:
                return 0
            if len(head) != 4:
                return 1
            length = struct.unpack(">I", head)[0]
            if not 0 < length <= _MAX_HEADER:
                return 1
            policy = _request_policy(_json(_read_exact(source, length)))
            if "operation" in policy:
                return 1
            data = _read_exact(source, policy["length"])
            try:
                image = _decode_bytes(data, policy, _FORMATS)
                result = {"ok": True, "image": image}
            except ImageProbeError as exc:
                result = {"ok": False, "reason": exc.reason}
            except BaseException:
                result = {"ok": False, "reason": "decode"}
            payload = json.dumps(result, separators=(",", ":")).encode("ascii")
            if len(payload) > _MAX_OUTPUT:
                return 1
            destination.write(struct.pack(">I", len(payload)) + payload)
            destination.flush()
    except BaseException:
        return 1


def _run_batch_probe_process(check=None):
    """启动一个受控批处理探测进程；返回 (process, job, responses, fault, reader)。"""
    job = _WindowsJob()
    executable = str(Path(sys.executable).resolve())
    command = ([executable, _FLAG, "--worker-batch"] if getattr(sys, "frozen", False)
               else [executable, "-I", "-B", str(Path(__file__).resolve()), "--worker-batch"])
    try:
        process = subprocess.Popen(command, shell=False, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
            cwd=str(_worker_cwd()), env=_environment(),
            creationflags=subprocess.CREATE_NO_WINDOW | 0x00000004)
    except (OSError, ValueError):
        job.stop(time.monotonic() + 2.0)
        raise ImageProbeError("start") from None
    try:
        job.assign(process)
    except BaseException:
        try:
            process.kill()
            process.wait(timeout=2)
        except Exception:
            pass
        job.stop(time.monotonic() + 2.0)
        raise
    responses, fault = queue.Queue(maxsize=4), threading.Event()

    def read_output():
        try:
            while True:
                head = _read_exact(process.stdout, 4)
                length = struct.unpack(">I", head)[0]
                if not 0 < length <= _MAX_OUTPUT:
                    raise ImageProbeError("protocol")
                payload = _read_exact(process.stdout, length)
                responses.put(payload)
        except BaseException:
            fault.set()
            try:
                responses.put(None, timeout=0.5)
            except Exception:
                pass

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    return process, job, responses, fault, reader


def _stop_batch_probe(process, job, reader):
    """终止批处理探测进程并等待回收；清理未确认返回 False。"""
    until = time.monotonic() + 2.0
    cleaned = True
    try:
        if process is not None and process.stdin is not None:
            try:
                process.stdin.close()
            except Exception:
                pass
        if job is not None:
            cleaned = job.stop(until) and cleaned
        if process is not None:
            if process.poll() is None:
                try:
                    process.kill()
                except Exception:
                    cleaned = False
            try:
                process.wait(timeout=max(.01, until - time.monotonic()))
            except Exception:
                cleaned = False
            if reader is not None:
                reader.join(max(0, until - time.monotonic()))
                cleaned = cleaned and not reader.is_alive()
            if cleaned:
                for stream in (process.stdin, process.stdout):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
    except Exception:
        cleaned = False
    if not cleaned:
        _QUARANTINED.append((process, job, [reader] if reader is not None else []))
    return cleaned


class _ProbeSession:
    """串行复用一个受控批处理探测进程，仍逐张完整校验策略与帧。

    进程归属、Job 内存/进程数上限、Windows 收尾与一次性 probe_image 相同；
    用完（或处理过大图 / 每 200 张）后回收重建，避免常驻内存累积。
    """

    def __init__(self):
        self._process = self._job = self._reader = None
        self._responses = None
        self._fault = None
        self._requests = 0
        self._closed = True
        self._cleanup_failed = False

    def _start(self):
        process, job, responses, fault, reader = _run_batch_probe_process()
        self._process, self._job = process, job
        self._responses, self._fault, self._reader = responses, fault, reader
        self._requests = 0
        self._closed = False

    def _shutdown(self) -> bool:
        process, job, reader = self._process, self._job, self._reader
        self._process = self._job = self._reader = None
        self._responses = None
        self._fault = None
        self._closed = True
        cleaned = _stop_batch_probe(process, job, reader)
        if not cleaned:
            self._cleanup_failed = True
        return cleaned

    def probe(self, data, *, max_bytes=32 * 1024 * 1024, max_pixels=50_000_000,
              max_side=32768, max_frames=256, max_total_pixels=200_000_000,
              timeout=10.0, check=None):
        """校验一张图片并返回与 probe_image 相同的元数据字典。"""
        if (type(timeout) not in (int, float) or not 0 < timeout <= 30
                or not math.isfinite(timeout)):
            raise ImageProbeError("input")
        if type(data) is not bytes or not data:
            raise ImageProbeError("size")
        policy = _policy({"length": len(data), "max_bytes": max_bytes,
                          "max_pixels": max_pixels, "max_side": max_side,
                          "max_frames": max_frames, "max_total_pixels": max_total_pixels})
        if self._closed or self._process is None:
            raise ImageProbeError("protocol")
        process = self._process
        deadline = time.monotonic() + timeout

        def checkpoint():
            if check is not None:
                check()
            if time.monotonic() >= deadline:
                raise ImageProbeError("timeout")

        checkpoint()
        header = json.dumps(policy, separators=(",", ":")).encode("ascii")
        payload = struct.pack(">I", len(header)) + header + data
        fault = threading.Event()

        def send():
            try:
                view = memoryview(payload)
                while view:
                    count = process.stdin.write(view[:65536])
                    if not count:
                        raise OSError()
                    view = view[count:]
            except BaseException:
                fault.set()

        writer = threading.Thread(target=send, daemon=True)
        writer.start()
        try:
            while True:
                checkpoint()
                try:
                    response = self._responses.get(timeout=min(.005, max(0, deadline - time.monotonic())))
                    break
                except queue.Empty:
                    pass
                if fault.is_set() or self._fault.is_set() or process.poll() is not None:
                    checkpoint()
                    try:
                        response = self._responses.get(timeout=0.05)
                        break
                    except queue.Empty:
                        raise ImageProbeError(
                            "decode" if process.poll() is not None else "protocol") from None
            writer.join(max(0, min(.2, deadline - time.monotonic())))
            if response is None:
                raise ImageProbeError("protocol")
            image = _result(response, policy)
        except BaseException:
            self._shutdown()
            raise
        self._requests += 1
        if self._requests >= _BATCH_REQUESTS or image["pixels"] > _BATCH_PIXELS:
            if not self._shutdown():
                raise ImageProbeError("cleanup")
            if check is not None:
                check()
            self._start()
        return image

    def close(self, check=None) -> None:
        cleaned = True
        if not self._closed or self._cleanup_failed:
            cleaned = self._shutdown() if not self._closed else False
        if self._cleanup_failed or not cleaned:
            self._cleanup_failed = True
            raise ImageProbeError("cleanup")
        if check is not None:
            check()


@contextmanager
def probe_session(*, check=None):
    """复用同一受控探测进程串行校验多张图片；并发仍受 _SLOTS 上限约束。"""
    if not _SLOTS.acquire(blocking=False):
        raise ImageProbeError("busy")
    session = _ProbeSession()
    cleaned = True
    try:
        session._start()
        try:
            yield session
        finally:
            try:
                session.close(check=check)
            except ImageProbeError:
                cleaned = False
                raise
    except BaseException:
        if not session._closed:
            try:
                session._shutdown()
            except Exception:
                cleaned = False
        raise
    finally:
        if cleaned and not session._cleanup_failed:
            _SLOTS.release()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(worker_main() if sys.argv[1:] in (["--worker"], ["--worker-batch"]) else 1)
