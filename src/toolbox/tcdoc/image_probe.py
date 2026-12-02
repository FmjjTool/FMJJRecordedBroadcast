"""Strict bounded image decoding in an owned process tree.

The caller sends bytes and numeric limits only.  The gateway is a minimal
stdlib-only executable; its spawned decoder imports Pillow, never application
configuration, account state, URLs, or storage paths.  Parent Pillow globals
are neither read nor changed.  This is resource/lifecycle isolation, not an OS
filesystem or network sandbox.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import io
import json
import math
import multiprocessing
import numbers
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time
import warnings
import zlib

_MAX_BYTES = 128 * 1024 * 1024
_MAX_OUTPUT = 4096
_MAX_HEADER = 1024
MAX_RASTER_SIDE = 2048
MAX_RASTER_PIXELS = 4_194_304
MAX_RASTER_BYTES = MAX_RASTER_PIXELS * 4
MAX_UPLOAD_PNG_BYTES = 20 * 1024 * 1024
MAX_METADATA_BYTES = 64 * 1024
_METADATA_FORMATS = frozenset({"JPEG", "PNG", "GIF", "WEBP", "BMP", "TIFF", "HEIF", "AVIF", "ICO"})
_FLAG = "--tcdoc-image-probe-worker"
_SLOTS = threading.BoundedSemaphore(2)
_QUARANTINED = []
_FORMATS = {"JPEG": (".jpg", "image/jpeg"), "PNG": (".png", "image/png"),
            "GIF": (".gif", "image/gif"), "WEBP": (".webp", "image/webp"),
            "BMP": (".bmp", "image/bmp"), "AVIF": (".avif", "image/avif")}
_REASONS = {"input", "size", "format", "dimensions", "frames", "pixels", "decode",
            "timeout", "busy", "start", "resources", "protocol", "cleanup", "missing_dependency"}


class ImageProbeError(ValueError):
    """Fixed non-sensitive failure reason; never includes worker diagnostics."""

    def __init__(self, reason="decode"):
        self.reason = reason if reason in _REASONS else "decode"
        super().__init__("图片校验未通过")


def _policy(value):
    names = {"length", "max_bytes", "max_pixels", "max_side", "max_frames", "max_total_pixels"}
    if type(value) is not dict or set(value) != names:
        raise ImageProbeError("input")
    if any(type(value[key]) is not int for key in names):
        raise ImageProbeError("input")
    if not (0 < value["length"] <= value["max_bytes"] <= _MAX_BYTES
            and 0 < value["max_pixels"] <= 80_000_000
            and 0 < value["max_side"] <= 32768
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
    if type(value) is not dict or "operation" not in value:
        return _policy(value)
    if value.get("operation") == "metadata":
        extra = {"operation", "require_heif"}
        source = _policy({key: val for key, val in value.items() if key not in extra})
        if set(value) != set(source) | extra or type(value["require_heif"]) is not bool:
            raise ImageProbeError("input")
        return dict(value)
    if value.get("operation") == "png":
        extra = {"operation", "png_bytes"}
        source = _policy({key: val for key, val in value.items() if key not in extra})
        if (set(value) != set(source) | extra or type(value["png_bytes"]) is not int
                or not 0 < value["png_bytes"] <= MAX_UPLOAD_PNG_BYTES):
            raise ImageProbeError("input")
        return dict(value)
    extra = {"operation", "raster_side", "raster_pixels", "raster_bytes"}
    source = _policy({key: val for key, val in value.items() if key not in extra})
    if (set(value) != set(source) | extra or value["operation"] != "raster"
            or any(type(value[key]) is not int for key in extra - {"operation"})
            or not 0 < value["raster_side"] <= MAX_RASTER_SIDE
            or not 0 < value["raster_pixels"] <= MAX_RASTER_PIXELS
            or not 4 <= value["raster_bytes"] <= MAX_RASTER_BYTES):
        raise ImageProbeError("input")
    return dict(value)


def validate_raster(value):
    """Validate the only pixel DTO accepted by desktop code; no codec is used."""
    if (type(value) is not dict or set(value) != {"width", "height", "stride", "data"}
            or any(type(value[key]) is not int for key in ("width", "height", "stride"))
            or type(value["data"]) is not bytes
            or not 0 < min(value["width"], value["height"])
            <= max(value["width"], value["height"]) <= MAX_RASTER_SIDE
            or value["width"] * value["height"] > MAX_RASTER_PIXELS
            or value["stride"] != value["width"] * 4
            or len(value["data"]) != value["stride"] * value["height"]
            or len(value["data"]) > MAX_RASTER_BYTES):
        raise ImageProbeError("protocol")
    return value


def _decode_raster(data, policy):
    from PIL import Image
    source = _decode_bytes(data, policy)
    with Image.open(io.BytesIO(data), formats=tuple(_FORMATS)) as image:
        image.seek(0)
        # The allocation from compressed input remains inside the owned Job.
        image = image.convert("RGBA")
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
    raster = {"width": width, "height": height, "stride": width * 4,
              "length": len(raw), "mode": "RGBA"}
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


def _decode_bytes(data, policy):
    info = _decode_info(data, policy, _FORMATS)
    extension, mime = _FORMATS[info["format"]]
    return {**info, "extension": extension, "mime": mime}


def _decode_png(data, policy):
    """Upload conversion only: full size, first frame, all source frames checked."""
    from PIL import Image
    try:
        from pillow_heif import register_heif_opener
        register_heif_opener()
    except ImportError:
        pass  # HEIF remains optional; never fall back to application decoding.
    Image.init()
    formats = tuple(Image.OPEN)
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
        output = BoundedOutput()
        converted.save(output, "PNG", optimize=True)
        encoded = output.getvalue()
    metadata = {key: source[key] for key in ("width", "height", "frames", "pixels")}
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
    source = _decode_info(data, policy, _METADATA_FORMATS)
    with Image.open(io.BytesIO(data), formats=tuple(_METADATA_FORMATS)) as picture:
        picture.seek(0)
        picture.load()
        exif = {}
        for key, value in picture.getexif().items():
            name = ExifTags.TAGS.get(key, key)
            if type(name) not in (str, int) or str(name) in exif:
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
        result = {"ok": True, "image": _decode_bytes(data, policy)}
    except ImageProbeError as exc:
        result = {"ok": False, "reason": exc.reason}
    except BaseException:
        result = {"ok": False, "reason": "decode"}
    try:
        encoded = json.dumps(result, separators=(",", ":")).encode("ascii")
        if type(policy) is dict and policy.get("operation") in {"raster", "png"}:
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
        destination.write(result)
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
        limits.basic.processes = 2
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
    if (set(result) != {"ok", "image"} or type(image) is not dict
            or set(image) != {"format", "extension", "mime", "width", "height", "frames", "pixels"}
            or type(image["format"]) is not str or image["format"] not in _FORMATS
            or (image["extension"], image["mime"]) != _FORMATS[image["format"]]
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
            or any(type(raster[key]) is not int for key in ("width", "height", "stride", "length"))
            or raster["mode"] != "RGBA"
            or not 0 < raster["width"] <= min(source["width"], policy["raster_side"])
            or not 0 < raster["height"] <= min(source["height"], policy["raster_side"])
            or raster["width"] * raster["height"] > policy["raster_pixels"]
            or raster["length"] > policy["raster_bytes"]
            or raster["length"] != len(data) - 4 - length):
        raise ImageProbeError("protocol")
    return validate_raster({"width": raster["width"], "height": raster["height"],
                            "stride": raster["stride"], "data": data[4 + length:]})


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
    if (set(header) != {"ok", "png"} or type(info) is not dict
            or set(info) != {"width", "height", "frames", "pixels", "length"}
            or any(type(v) is not int for v in info.values())
            or not 0 < min(info["width"], info["height"]) <= max(info["width"], info["height"]) <= policy["max_side"]
            or info["width"] * info["height"] > policy["max_pixels"]
            or not 0 < info["frames"] <= policy["max_frames"]
            or not max(info["width"] * info["height"], info["frames"]) <= info["pixels"] <= policy["max_total_pixels"]
            or not 0 < info["length"] <= policy["png_bytes"]
            or info["length"] != len(data) - 4 - length):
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
            or type(row["format"]) is not str or row["format"] not in _METADATA_FORMATS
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
                   require_heif=False, timeout=10.0, check=None) -> dict:
    """Decode all source frames and return bounded plain offline metadata."""
    if type(data) is not bytes or not data:
        raise ImageProbeError("size")
    policy = _request_policy({"length": len(data), "max_bytes": max_bytes,
        "max_pixels": max_pixels, "max_side": max_side, "max_frames": max_frames,
        "max_total_pixels": max_total_pixels, "operation": "metadata",
        "require_heif": require_heif})
    return _run_probe(data, policy, timeout, check)


def png_image(data: bytes, *, max_bytes=20 * 1024 * 1024, max_pixels=50_000_000,
              max_side=32768, max_frames=256, max_total_pixels=200_000_000,
              png_bytes=MAX_UPLOAD_PNG_BYTES, timeout=10.0, check=None) -> bytes:
    """Convert upload-only formats inside the owned Job without resizing."""
    if type(data) is not bytes or not data:
        raise ImageProbeError("size")
    policy = _request_policy({"length": len(data), "max_bytes": max_bytes,
        "max_pixels": max_pixels, "max_side": max_side, "max_frames": max_frames,
        "max_total_pixels": max_total_pixels, "operation": "png", "png_bytes": png_bytes})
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


def raster_image(data: bytes, *, max_bytes=32 * 1024 * 1024, max_pixels=50_000_000,
                 max_side=32768, max_frames=256, max_total_pixels=200_000_000,
                 raster_side=MAX_RASTER_SIDE, raster_pixels=MAX_RASTER_PIXELS,
                 raster_bytes=MAX_RASTER_BYTES, timeout=10.0, check=None) -> dict:
    """Return bounded fixed-layout RGBA, never a compressed image for Qt."""
    if type(data) is not bytes or not data:
        raise ImageProbeError("size")
    policy = _request_policy({"length": len(data), "max_bytes": max_bytes,
        "max_pixels": max_pixels, "max_side": max_side, "max_frames": max_frames,
        "max_total_pixels": max_total_pixels, "operation": "raster",
        "raster_side": raster_side, "raster_pixels": raster_pixels, "raster_bytes": raster_bytes})
    return _run_probe(data, policy, timeout, check)


def _run_probe(data, policy, timeout, check):
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 30:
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
                cwd=str(Path(__file__).resolve().parent), env=_environment(),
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
            return _raster_result(encoded, policy)
        if policy.get("operation") == "png":
            return _png_result(encoded, policy, checkpoint)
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


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(worker_main() if sys.argv[1:] == ["--worker"] else 1)
