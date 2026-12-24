"""Windows file identity and sharing locks held across owned proxy creation.

This module only pins local disk objects. Publisher trust is checked by the
installer while these handles remain open; a path lock alone is not trust.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
from pathlib import Path, PureWindowsPath
import re
import sys
import threading


def _is_reserved(name):
    # PureWindowsPath.is_reserved 在 3.15 已移除；3.13+ 使用 os.path.isreserved。
    check = getattr(os.path, "isreserved", None)
    return check(name) if check is not None else PureWindowsPath(name).is_reserved()


_owners_lock = threading.RLock()
_owners = []
_blocked = False


class LaunchGuardError(RuntimeError):
    pass


def local_path(value: str) -> Path:
    if (sys.platform != "win32" or type(value) is not str or not 0 < len(value) <= 4096
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise LaunchGuardError("代理启动路径未通过安全校验，已停止操作")
    path = PureWindowsPath(value)
    parts = value.replace("/", "\\").split("\\")
    if (not re.fullmatch(r"[A-Za-z]:", path.drive) or path.root != "\\"
            or not 2 <= len(path.parts) <= 64
            or any(part in ("", ".", "..") or ":" in part or part.endswith((".", " "))
                   or _is_reserved(part) for part in parts[1:])):
        raise LaunchGuardError("代理启动仅支持本地绝对路径，已停止操作")
    return Path(str(path))


@contextmanager
def locked_executable(value: str):
    """Deny file writes/replacement and ancestor renames until launch completes."""
    global _blocked
    target = local_path(value)
    handles, close = [], None
    handle = None
    owner = {"handles": handles, "unknown": []}
    with _owners_lock:
        if _blocked or len(_owners) >= 4:
            error = LaunchGuardError("代理启动文件资源状态未确认，已停止操作")
            error.cleanup_incomplete = bool(_blocked)
            raise error
        _owners.append(owner)
    try:
        class FileInfo(ctypes.Structure):
            _fields_ = [("attributes", wintypes.DWORD), ("created", wintypes.FILETIME),
                        ("accessed", wintypes.FILETIME), ("written", wintypes.FILETIME),
                        ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
                        ("size_low", wintypes.DWORD), ("links", wintypes.DWORD),
                        ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes, close.restype = [wintypes.HANDLE], wintypes.BOOL
        info_of = kernel.GetFileInformationByHandle
        info_of.argtypes, info_of.restype = [wintypes.HANDLE, ctypes.POINTER(FileInfo)], wintypes.BOOL
        final = kernel.GetFinalPathNameByHandleW
        final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        final.restype = wintypes.DWORD
        drive_type = kernel.GetDriveTypeW
        drive_type.argtypes, drive_type.restype = [wintypes.LPCWSTR], wintypes.UINT
        file_type = kernel.GetFileType
        file_type.argtypes, file_type.restype = [wintypes.HANDLE], wintypes.DWORD
        if drive_type(target.anchor) != 3:  # DRIVE_FIXED; no remote/removable indirection.
            raise LaunchGuardError("代理内核必须位于本机固定磁盘，已停止操作")
        for part in [*reversed(target.parents), target]:
            is_file = part == target
            # READ_DATA/LIST_DIRECTORY + READ_ATTRIBUTES participate in share
            # checks. Directories allow READ/WRITE but never DELETE; the image
            # allows READ only. Default handles are not inheritable.
            handle = create(str(part), 0x81, 1 if is_file else 3, None, 3, 0x02200000, None)
            if handle in (None, ctypes.c_void_p(-1).value):
                raise LaunchGuardError("无法固定代理内核文件，请检查占用与路径后重试")
            handles.append(handle)
            info = FileInfo()
            if (not info_of(handle, ctypes.byref(info)) or file_type(handle) != 1
                    or info.attributes & 0x400 or bool(info.attributes & 0x10) == is_file
                    or not (info.index_high or info.index_low)):
                raise LaunchGuardError("代理启动路径包含链接或无法核验的文件，已停止操作")
            if is_file and (info.links != 1 or not (info.size_high or info.size_low)):
                raise LaunchGuardError("代理内核文件类型不安全，已停止操作")
            buffer = ctypes.create_unicode_buffer(4097)
            length = final(handle, buffer, len(buffer), 0)
            actual = buffer.value
            if actual.startswith("\\\\?\\"):
                actual = actual[4:]
            if (not 0 < length < len(buffer)
                    or os.path.normcase(os.path.normpath(actual)) != os.path.normcase(str(part))):
                raise LaunchGuardError("代理启动路径发生变化或包含别名，已停止操作")
            handle = None
        yield target
    except (OSError, AttributeError, ImportError):
        raise LaunchGuardError("当前环境无法安全固定代理启动文件，已停止操作") from None
    finally:
        # Preserve a pending process-cleanup failure, including its uncertain
        # state. On an otherwise successful launch, a release failure makes
        # the caller reap its newly created child instead of reporting success.
        release_failed = False
        pending = sys.exception()
        fatal = None
        if handle not in (None, ctypes.c_void_p(-1).value) and handle not in handles:
            handles.extend((handle,))
        if close is not None:
            while handles:
                handle = handles.pop()
                try:
                    if not close(handle):
                        owner["unknown"].append(handle)
                        release_failed = True
                except BaseException as exc:
                    owner["unknown"].append(handle)
                    release_failed = True
                    if not isinstance(exc, Exception) and fatal is None:
                        fatal = exc
        with _owners_lock:
            if release_failed:
                _blocked = True
            else:
                _owners.remove(owner)
        if release_failed:
            error = (pending if pending is not None and not isinstance(pending, Exception) else
                     fatal if fatal is not None else pending if pending is not None else
                     LaunchGuardError("代理启动文件句柄未能释放，已停止本次操作"))
            error.cleanup_incomplete = True
            raise error from None
