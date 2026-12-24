"""Small Windows task-log sink: filter first, then exclusively append within a cap.

Existing logs are never read, truncated, renamed or deleted. A full file
continues in a new process-specific part; busy/unsafe paths still fail closed.
"""

from __future__ import annotations

import os
import stat
import threading
import time
from datetime import datetime
from pathlib import Path, PureWindowsPath

from toolbox.output_privacy import clean_text, final_log_text


def _is_reserved(name):
    # PureWindowsPath.is_reserved 在 3.15 已移除；3.13+ 使用 os.path.isreserved。
    check = getattr(os.path, "isreserved", None)
    return check(name) if check is not None else PureWindowsPath(name).is_reserved()


MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_LINE_BYTES = 16 * 1024
_REJECTED = "[日志内容已拒绝]"
_LOCK = threading.Lock()
_PARTS = {}
_SESSION = f"{os.getpid()}_{time.time_ns()}"


def _clean_message(message):
    if type(message) is not str or len(message) > MAX_LINE_BYTES:
        return _REJECTED
    message = clean_text(message).replace("\r", "\\r").replace("\n", "\\n")
    message = clean_text(message)
    if len(message.encode("utf-8")) > MAX_LINE_BYTES:
        return _REJECTED
    return message


def clean_message(message):
    """Filter callbacks as well as the disk record, without formatting objects."""
    try:
        return _clean_message(message)
    except Exception:
        return _REJECTED


def _checked_path(path):
    path = Path(path).absolute()
    if (os.name != "nt" or len(path.drive) != 2 or path.drive[1] != ":"
            or ".." in path.parts or len(path.parents) > 128
            or path.suffix.lower() != ".log" or ":" in path.name
            or path.name.endswith((".", " ")) or _is_reserved(path.name)):
        raise OSError("日志路径校验失败")
    for parent in path.parents:
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise OSError("日志路径校验失败")
    return path


def _open_exclusive(path, *, create_new=False):
    """An unshared, no-follow Windows handle; optionally refuse any existing file."""
    import ctypes
    from ctypes import wintypes
    import msvcrt

    path = _checked_path(path)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                       wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    # OPEN_ALWAYS, no sharing, OPEN_REPARSE_POINT: never follow the final link.
    handle = create(str(path), 0xC0000000, 0, None,
                    1 if create_new else 4, 0x00200080, None)
    if handle == ctypes.c_void_p(-1).value:
        raise OSError("日志文件不可用")
    fd = None
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
        handle = None  # The descriptor now owns the native handle.
        info = os.fstat(fd)
        actual = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1
                or getattr(actual, "st_file_attributes", 0) & 0x400
                or (actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino)):
            raise OSError("日志文件校验失败")
        _checked_path(path)
        return fd
    except BaseException:
        if fd is not None:
            os.close(fd)
        elif handle is not None:
            close(handle)
        raise


def append_line(path, message, *, max_bytes=MAX_FILE_BYTES):
    """Append or continue in a new bounded part. Unsafe paths and IO fail closed."""
    fd = None
    locked = False
    close_failed = False

    def _append(message):
        nonlocal fd, locked
        try:
            if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_FILE_BYTES:
                return False
            message = _clean_message(message)
            line = clean_text(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}") + "\n"
            if final_log_text(line) != line:
                return False
            data = line.encode("utf-8")
            if len(data) > MAX_LINE_BYTES or len(data) > max_bytes:
                return False
            locked = _LOCK.acquire(timeout=0.25)
            if not locked:
                return False
            base = _checked_path(path)
            current, part = _PARTS.get(base, (base, 0))
            fd = _open_exclusive(current)
            size = os.fstat(fd).st_size
            if size > max_bytes - len(data):
                os.close(fd)
                fd = None
                if base not in _PARTS and len(_PARTS) >= 256:
                    return False
                part += 1
                current = base.with_name(f"{base.stem}_{_SESSION}_part{part:05d}.log")
                fd = _open_exclusive(current, create_new=True)
                _PARTS[base] = current, part
            os.lseek(fd, 0, os.SEEK_END)
            offset = 0
            while offset < len(data):
                written = os.write(fd, data[offset:])
                if type(written) is not int or not 0 < written <= len(data) - offset:
                    return False
                offset += written
            return True
        except Exception:
            return False

    try:
        result = _append(message)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                close_failed = True
        if locked:
            _LOCK.release()
    if close_failed:
        return False
    return result
