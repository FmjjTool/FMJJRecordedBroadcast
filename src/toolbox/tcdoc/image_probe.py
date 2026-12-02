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
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time
import warnings

_MAX_BYTES = 128 * 1024 * 1024
_MAX_OUTPUT = 4096
_MAX_HEADER = 1024
MAX_RASTER_SIDE = 2048
MAX_RASTER_PIXELS = 4_194_304
MAX_RASTER_BYTES = MAX_RASTER_PIXELS * 4
_FLAG = "--tcdoc-image-probe-worker"
_SLOTS = threading.BoundedSemaphore(2)
_QUARANTINED = []
_FORMATS = {"JPEG": (".jpg", "image/jpeg"), "PNG": (".png", "image/png"),
            "GIF": (".gif", "image/gif"), "WEBP": (".webp", "image/webp"),
            "BMP": (".bmp", "image/bmp"), "AVIF": (".avif", "image/avif")}
_REASONS = {"input", "size", "format", "dimensions", "frames", "pixels", "decode",
            "timeout", "busy", "start", "resources", "protocol", "cleanup"}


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


def _decode_bytes(data, policy):
    # This function is called only inside the fresh decoder process.
    from PIL import Image, ImageFile
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    Image.MAX_IMAGE_PIXELS = policy["max_pixels"]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=tuple(_FORMATS)) as image:
                image.verify()
            with Image.open(io.BytesIO(data), formats=tuple(_FORMATS)) as image:
                kind = str(image.format or "").upper()
                if kind not in _FORMATS:
                    raise ImageProbeError("format")
                width, height = image.size
                frames = pixels = 0
                while True:
                    try:
                        image.seek(frames)
                    except EOFError:
                        break
                    if frames >= policy["max_frames"]:
                        raise ImageProbeError("frames")
                    frame_width, frame_height = image.size
                    area = frame_width * frame_height
                    if (min(frame_width, frame_height) <= 0
                            or max(frame_width, frame_height) > policy["max_side"]
                            or area > policy["max_pixels"]):
                        raise ImageProbeError("dimensions")
                    pixels += area
                    if pixels > policy["max_total_pixels"]:
                        raise ImageProbeError("pixels")
                    image.load()  # Every frame, including frames after a valid first frame.
                    frames += 1
                if not frames:
                    raise ImageProbeError("decode")
        extension, mime = _FORMATS[kind]
        return {"format": kind, "extension": extension, "mime": mime,
                "width": width, "height": height, "frames": frames, "pixels": pixels}
    except ImageProbeError:
        raise
    except (Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise ImageProbeError("dimensions") from None
    except Exception:
        raise ImageProbeError("decode") from None


def _decode_worker(channel, data, policy):
    try:
        policy = _request_policy(policy)
        if policy.get("operation") == "raster":
            channel.send_bytes(_decode_raster(data, policy))
            channel.close()
            return
        result = {"ok": True, "image": _decode_bytes(data, policy)}
    except ImageProbeError as exc:
        result = {"ok": False, "reason": exc.reason}
    except BaseException:
        result = {"ok": False, "reason": "decode"}
    try:
        encoded = json.dumps(result, separators=(",", ":")).encode("ascii")
        if type(policy) is dict and policy.get("operation") == "raster":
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
        limit = (_MAX_OUTPUT + 4 + policy["raster_bytes"]
                 if policy.get("operation") == "raster" else _MAX_OUTPUT)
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
    output_limit = (_MAX_OUTPUT + 4 + policy["raster_bytes"]
                    if policy.get("operation") == "raster" else _MAX_OUTPUT)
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
        return (_raster_result(encoded, policy) if policy.get("operation") == "raster"
                else _result(encoded, policy))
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
