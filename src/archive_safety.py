"""Bounded ZIP I/O (L5), with no application/configuration side effects.

Callers own business limits and any output; member names are never output paths.
"""
from __future__ import annotations

import io
import hashlib
from contextlib import contextmanager
import ctypes
import math
import os
from pathlib import Path
import stat
import struct
import threading
import time
import zipfile


class ArchiveSafetyError(ValueError):
    def __init__(self):
        super().__init__("压缩包格式或资源限制不安全")


_INPUT_BLOCKED = threading.Event()
_RETAINED_INPUTS = []


def _retain_input(owner):
    _INPUT_BLOCKED.set()
    if not any(item is owner for item in _RETAINED_INPUTS):
        _RETAINED_INPUTS.append(owner)


def _input_directory(path):
    from toolbox.recording_sidecar_output import ReadOnlyRecordingDirectory, _BLOCKED
    from toolbox.recording_file_guard import _RecordingApi
    from toolbox.recording_cover_storage import (
        _UnicodeString, _ObjectAttributes, _IoStatusBlock, _INVALID_HANDLE)

    class InputDirectory(ReadOnlyRecordingDirectory):
        def open(self):
            if self._opened or self._closed or not self.path or _BLOCKED.is_set():
                return False
            try:
                self._api = _RecordingApi()
                api = self._api
                if api._drive_type(self.path[:2] + chr(92)) != 3:
                    raise ArchiveSafetyError()
                if self._components:
                    root = api.open_root(self.path[:2], writable=False)
                else:
                    root = api._create(chr(92)*2 + '?' + chr(92) + self.path[:2] + chr(92),
                        0x1000A0, 3, None, 3, 0x02200000, None)
                    if root in (None, _INVALID_HANDLE):
                        raise ArchiveSafetyError()
                self._handles.append(root)
                self._check_directory(root)
                for index, leaf in enumerate(self._components):
                    if index != len(self._components) - 1:
                        handle = api.open_relative(self._handles[-1], leaf, directory=True, writable=False)
                    else:
                        # READ/TRAVERSE only. WRITE sharing on the final parent
                        # allows a separate output owner in the same directory;
                        # the held leaf still excludes writers and deletion.
                        encoded, buffer = leaf.encode('utf-16-le'), ctypes.create_unicode_buffer(leaf)
                        name = _UnicodeString(len(encoded), len(encoded)+2, ctypes.cast(buffer, ctypes.c_void_p))
                        attrs = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), self._handles[-1],
                            ctypes.pointer(name), 0x1040, None, None)
                        io_status, target = _IoStatusBlock(), ctypes.c_void_p()
                        status = api._nt_create(ctypes.byref(target), 0x1000A0, ctypes.byref(attrs),
                            ctypes.byref(io_status), None, 0x10, 3, 1, 0x200021, None, 0)
                        if status < 0 or target.value in (None, _INVALID_HANDLE):
                            raise ArchiveSafetyError()
                        handle = target.value
                    self._handles.append(handle)
                    self._check_directory(handle)
                self.identity = api.identity(self._handles[-1])
                self._opened = True
                return True
            except BaseException:
                self.close()
                return False

    return InputDirectory(path)


class _ArchiveInput:
    """Read-only file and ancestor pins; no unsafe platform fallback.

    The native file pin excludes existing and new writers/deleters before the
    Python stream is opened. A failed stream/file close retains its ancestors
    and blocks further archive inputs, even when a later close retry succeeds.
    """
    def __init__(self, path, limit, *, allow_empty=False):
        self.path, self.limit, self.allow_empty = path, limit, allow_empty
        self.directory = self.handle = self.stream = None
        self.cleanup_ok = True
        self.size = 0

    def open(self):
        if (self.directory is not None or _INPUT_BLOCKED.is_set() or os.name != 'nt'
                or type(self.limit) is not int or not 0 < self.limit < 2**63
                or type(self.allow_empty) is not bool):
            raise ArchiveSafetyError()
        try:
            # Lazy reuse avoids application/configuration imports and the
            # archive-output module's reverse import of ArchiveSafetyError.
            from toolbox.recording_cover_storage import _local_path

            parsed = _local_path(os.path.abspath(os.fspath(self.path)))
            if parsed is None:
                raise ArchiveSafetyError()
            self.path = Path(parsed[0])
            self.directory = _input_directory(self.path.parent)
            if self.directory.open() is not True:
                raise ArchiveSafetyError()
            api = self.directory._api
            self.handle = api.open_file(self.directory._handles[-1], self.path.name)
            self.identity, self.size = api.file_info(self.handle)
            if not (0 if self.allow_empty else 1) <= self.size <= self.limit:
                raise ArchiveSafetyError()
            # The pinned leaf excludes writers and deletion. Verify the Python
            # stream against its native identity before consuming any bytes.
            self.stream = self.path.open('rb')
            import msvcrt
            if api.file_info(msvcrt.get_osfhandle(self.stream.fileno())) != (self.identity, self.size):
                raise ArchiveSafetyError()
            info = os.fstat(self.stream.fileno())
            self.stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            if info.st_size != self.size or info.st_nlink != 1:
                raise ArchiveSafetyError()
            self.check()
            return self.stream
        except BaseException:
            self.close()
            raise ArchiveSafetyError() from None

    def check(self):
        if (not self.cleanup_ok or self.stream is None or self.handle is None
                or _INPUT_BLOCKED.is_set()):
            raise ArchiveSafetyError()
        try:
            api = self.directory._api
            self.directory._check_directory(self.directory._handles[-1])
            if api.file_info(self.handle) != (self.identity, self.size):
                raise ArchiveSafetyError()
            info = os.fstat(self.stream.fileno())
            if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != self.stamp:
                raise ArchiveSafetyError()
        except Exception:
            raise ArchiveSafetyError() from None

    def close(self):
        if self.stream is not None:
            try:
                self.stream.close()
                self.stream = None
            except BaseException:
                self.cleanup_ok = False
        if self.stream is None and self.handle is not None:
            try:
                self.directory._api.close(self.handle)
                self.handle = None
            except BaseException:
                self.cleanup_ok = False
        if self.stream is None and self.handle is None and self.directory is not None:
            try:
                closed = self.directory.close()
            except BaseException:
                closed = False
            if closed is not True:
                self.cleanup_ok = False
        if not self.cleanup_ok:
            _retain_input(self)
        return self.cleanup_ok


@contextmanager
def archive_input(path, limit, *, allow_empty=False):
    """Yield a read-only stream pinned on Windows local fixed disks.

    This is an input lifetime boundary, not archive-format validation. Callers
    still own their format, byte/time budgets and any output capabilities.
    """
    owner = _ArchiveInput(path, limit, allow_empty=allow_empty)
    stream = owner.open()
    try:
        yield stream
        owner.check()
    finally:
        if owner.close() is not True:
            raise ArchiveSafetyError()


_DEVICES = {"con", "prn", "aux", "nul", "clock$", "conin$", "conout$",
            *(f"{prefix}{n}" for prefix in ("com", "lpt") for n in "123456789¹²³")}


def safe_component(value, *, max_length=160):
    if (not isinstance(value, str) or not value or len(value) > max_length
            or value in (".", "..") or value.rstrip(" .") != value
            or any(ord(ch) < 32 or ord(ch) == 127 or ch in '<>:"/\\|?*' for ch in value)
            or value.split(".", 1)[0].casefold() in _DEVICES):
        raise ArchiveSafetyError()
    try:
        if len(value.encode("utf-16-le")) // 2 > max_length:
            raise ArchiveSafetyError()
    except UnicodeError:
        raise ArchiveSafetyError() from None
    return value


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def checked_path(path, *, directory=False, missing=False):
    path = Path(os.path.abspath(os.fspath(path)))
    for current in (*reversed(path.parents), path):
        try:
            info = current.lstat()
        except FileNotFoundError:
            if missing:
                continue
            raise ArchiveSafetyError() from None
        if is_link(info) or (current != path and not stat.S_ISDIR(info.st_mode)):
            raise ArchiveSafetyError()
        if current == path and not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
            raise ArchiveSafetyError()
    return path


def identity(path):
    info = Path(path).lstat()
    if is_link(info):
        raise ArchiveSafetyError()
    return info.st_dev, info.st_ino


def unlink_owned(path, stamp):
    """Skip an observed replacement; pathname races are not handle-isolated."""
    try:
        if identity(path) == stamp:
            Path(path).unlink()
    except (OSError, ArchiveSafetyError):
        pass


def read_file(path, limit):
    with archive_input(path, limit) as source:
        size = os.fstat(source.fileno()).st_size
        data = source.read(limit + 1)
        if len(data) != size:
            raise ArchiveSafetyError()
    return data


def file_digest(path, limit):
    """Compare large cache files without retaining a second expanded media copy."""
    digest, done = hashlib.sha256(), 0
    deadline = time.monotonic() + 60
    with archive_input(path, limit, allow_empty=True) as source:
        size = os.fstat(source.fileno()).st_size
        while True:
            if time.monotonic() >= deadline:
                raise ArchiveSafetyError()
            chunk = source.read(min(65536, limit - done + 1))
            if not chunk:
                break
            done += len(chunk)
            if done > limit:
                raise ArchiveSafetyError()
            digest.update(chunk)
        if done != size:
            raise ArchiveSafetyError()
    return done, digest.digest()


def decode_image(data, *, max_bytes, max_pixels, max_side=16384):
    """Decode only a bounded first frame; caller closes the detached RGB image."""
    import warnings
    from PIL import Image, ImageFile
    if not data or len(data) > max_bytes or ImageFile.LOAD_TRUNCATED_IMAGES:
        raise ArchiveSafetyError()
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        for verify in (True, False):
            with Image.open(io.BytesIO(data)) as opened:
                width, height = opened.size
                if (opened.format not in {"JPEG", "PNG", "WEBP", "BMP", "HEIF", "HEIC", "GIF", "TIFF"}
                        or not 0 < width <= max_side or not 0 < height <= max_side
                        or width * height > max_pixels or getattr(opened, "n_frames", 1) > 128):
                    raise ArchiveSafetyError()
                if verify:
                    opened.verify()
                else:
                    opened.seek(0)
                    opened.load()
                    if ImageFile.LOAD_TRUNCATED_IMAGES or opened.size != (width, height):
                        raise ArchiveSafetyError()
                    result = opened.convert("RGB").copy()
                    result.info.clear()
                    return result


class BoundedZip:
    """One held input stream, preflight, and cumulative actual output accounting."""
    def __init__(self, path, *, max_archive, max_entries, max_member, max_total,
                 max_ratio, seconds=60):
        limits = (max_archive, max_entries, max_member, max_total, max_ratio)
        if (any(type(value) is not int or value <= 0 for value in limits)
                or isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                or not math.isfinite(seconds) or not 0 < seconds <= 86400):
            raise ArchiveSafetyError()
        self.path = path
        self.max_archive, self.max_entries = max_archive, max_entries
        self.max_member, self.max_total, self.max_ratio = max_member, max_total, max_ratio
        self.deadline = time.monotonic() + seconds
        self.stream = self.archive = None
        self._input = None
        self._used = False
        self.cleanup_ok = True
        self.infos, self.expanded = {}, 0

    def check(self):
        if not self.cleanup_ok or self.stream is None or time.monotonic() >= self.deadline:
            raise ArchiveSafetyError()
        if self.stream is not None:
            self._input.check()
            info = os.fstat(self.stream.fileno())
            if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != self.stamp:
                raise ArchiveSafetyError()

    def _preflight_directory(self, file_size):
        """Bound actual directory bytes and records before stdlib allocation."""
        tail_start = max(0, file_size - 65557)
        self.stream.seek(tail_start)
        tail = self.stream.read(65557)
        offset = tail.rfind(b"PK\x05\x06")
        if offset < 0 or offset + 22 > len(tail):
            raise ArchiveSafetyError()
        _, disk, directory_disk, count_disk, count, size, start, comment = struct.unpack(
            "<4s4H2LH", tail[offset:offset + 22])
        if (offset + 22 + comment != len(tail) or disk or directory_disk
                or count_disk != count):
            raise ArchiveSafetyError()
        end = tail_start + offset
        if end >= 20:
            self.stream.seek(end - 20)
            locator = self.stream.read(20)
        else:
            locator = b""
        if locator.startswith(b"PK\x06\x07"):
            _, locator_disk, record_offset, disks = struct.unpack("<4sLQL", locator)
            if end < 76 or locator_disk or disks != 1 or record_offset != end - 76:
                raise ArchiveSafetyError()
            self.stream.seek(record_offset)
            record = self.stream.read(56)
            if len(record) != 56:
                raise ArchiveSafetyError()
            (signature, record_size, _, _, disk64, directory_disk64,
             count_disk64, count64, size64, start64) = struct.unpack("<4sQ2H2L4Q", record)
            if (signature != b"PK\x06\x06" or record_size != 44
                    or disk64 or directory_disk64 or count_disk64 != count64
                    or count not in (count64, 0xffff)
                    or size not in (size64, 0xffffffff)
                    or start not in (start64, 0xffffffff)):
                raise ArchiveSafetyError()
            count, size, start = count64, size64, start64
            end -= 76
        elif count == 0xffff or size == 0xffffffff or start == 0xffffffff:
            raise ArchiveSafetyError()
        if (not 0 < count <= self.max_entries
                or not 0 < size <= min(self.max_archive, 8 * 1024**2)
                or start < 0 or start + size != end):
            raise ArchiveSafetyError()
        self.stream.seek(start)
        used = actual = 0
        while used < size:
            self.check()
            actual += 1
            if actual > self.max_entries or used + 46 > size:
                raise ArchiveSafetyError()
            header = self.stream.read(46)
            if len(header) != 46 or header[:4] != b"PK\x01\x02":
                raise ArchiveSafetyError()
            name_bytes, extra_bytes, comment_bytes = struct.unpack_from("<3H", header, 28)
            step = 46 + name_bytes + extra_bytes + comment_bytes
            if not name_bytes or used + step > size:
                raise ArchiveSafetyError()
            self.stream.seek(step - 46, 1)
            used += step
        if used != size or actual != count or self.stream.tell() != end:
            raise ArchiveSafetyError()
        self.check()

    def _open_directory(self):
        """Pin and preflight once before any ZIP reader allocates member objects."""
        if self._used:
            raise ArchiveSafetyError()
        self._used = True
        self._input = _ArchiveInput(self.path, self.max_archive)
        self.stream = self._input.open()
        self.stamp = self._input.stamp
        self.check()
        self._preflight_directory(self._input.size)

    def __enter__(self):
        if self._used:
            raise ArchiveSafetyError()
        try:
            self._open_directory()
            self.archive = zipfile.ZipFile(self.stream)
            entries = self.archive.infolist()
            if not entries or len(entries) > self.max_entries:
                raise ArchiveSafetyError()
            seen, files, total = set(), set(), 0
            for item in entries:
                self.check()
                name = item.filename
                if (not name or len(name) > 2048 or name.startswith("/") or "\\" in name
                        or getattr(item, "orig_filename", name) != name):
                    raise ArchiveSafetyError()
                parts = (name[:-1] if name.endswith("/") else name).split("/")
                if len(parts) > 32:
                    raise ArchiveSafetyError()
                for part in parts:
                    safe_component(part, max_length=255)
                folded = name.rstrip("/").casefold()
                mode = item.external_attr >> 16
                file_type = stat.S_IFMT(mode)
                if (folded in seen or any("/".join(parts[:n]).casefold() in files for n in range(1, len(parts)))
                        or item.flag_bits & 1 or item.external_attr & 0x400
                        or file_type not in (0, stat.S_IFDIR, stat.S_IFREG)
                        or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or item.file_size < 0 or item.compress_size < 0
                        or item.file_size > self.max_member
                        or item.file_size > max(1, item.compress_size) * self.max_ratio):
                    raise ArchiveSafetyError()
                if not item.is_dir():
                    if file_type == stat.S_IFDIR or any(x.startswith(folded + "/") for x in seen):
                        raise ArchiveSafetyError()
                    files.add(folded)
                    total += item.file_size
                elif file_type == stat.S_IFREG or item.file_size:
                    raise ArchiveSafetyError()
                if total > self.max_total:
                    raise ArchiveSafetyError()
                seen.add(folded)
                self.infos[name] = item
            return self
        except BaseException:
            self._close()
            raise

    def copy(self, name, output, *, limit=None):
        self.check()
        item = self.infos[name]
        limit = min(self.max_member, self.max_member if limit is None else limit)
        if limit <= 0 or item.is_dir() or item.file_size > limit:
            raise ArchiveSafetyError()
        done = 0
        with self.archive.open(item) as incoming:
            while True:
                self.check()
                allowance = min(limit - done, self.max_total - self.expanded)
                chunk = incoming.read(min(65536, allowance + 1))
                if not chunk:
                    break
                done += len(chunk)
                self.expanded += len(chunk)
                if done > limit or self.expanded > self.max_total:
                    raise ArchiveSafetyError()
                written = output.write(chunk)
                if type(written) is not int or written != len(chunk):
                    raise ArchiveSafetyError()
        if done != item.file_size:
            raise ArchiveSafetyError()
        self.check()
        return done

    def read(self, name, *, limit=None):
        output = io.BytesIO()
        self.copy(name, output, limit=limit)
        return output.getvalue()

    def _close(self):
        if self.archive is not None:
            try:
                self.archive.close()
                self.archive = None
            except BaseException:
                self.cleanup_ok = False
        if self.stream is not None:
            try:
                self.stream.close()
                self.stream = None
            except BaseException:
                self.cleanup_ok = False
        if self._input is not None:
            try:
                closed = self._input.close()
            except BaseException:
                closed = False
            if closed is not True:
                self.cleanup_ok = False
        if not self.cleanup_ok:
            _retain_input(self)
            raise ArchiveSafetyError()

    def __exit__(self, kind, value, traceback):
        try:
            if kind is None:
                self.check()
        finally:
            self._close()


@contextmanager
def zip_directory_input(path, *, max_archive, max_entries, seconds=60):
    """Hold and preflight one input before another ZIP reader allocates.

    This bounds central-directory allocation and input lifetime only. Callers
    must validate member paths, encryption, sizes and every payload themselves.
    The yielded stream is the same pinned stream used by the preflight.
    """
    gate = BoundedZip(path, max_archive=max_archive, max_entries=max_entries,
                      max_member=max_archive, max_total=max_archive, max_ratio=1,
                      seconds=seconds)
    try:
        gate._open_directory()
        gate.stream.seek(0)
        yield gate.stream
        gate.check()
    finally:
        gate._close()
