"""Minimal Windows child environment derived from OS APIs and the user token.

No parent environment values, application configuration or credentials are read.
Directory metadata checks do not authenticate local executables or their DLLs.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys

from .recording_cover_storage import _local_path


class ChildEnvironmentError(RuntimeError):
    def __init__(self):
        super().__init__('无法安全确定外部程序的系统环境，已停止执行')


def _directory(kernel, value):
    parsed = _local_path(value)
    if parsed is None:
        raise ChildEnvironmentError()
    path, parts = parsed
    anchor = path[:3]
    if kernel.GetDriveTypeW(anchor) != 3:
        raise ChildEnvironmentError()
    current = anchor
    for part in ('', *parts):
        if part:
            current = current.rstrip('\\') + '\\' + part
        attributes = kernel.GetFileAttributesW(current)
        if attributes == 0xFFFFFFFF or not attributes & 0x10 or attributes & 0x400:
            raise ChildEnvironmentError()
    return path


def _system_directory(kernel, name):
    function = getattr(kernel, name)
    function.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    function.restype = wintypes.UINT
    buffer = ctypes.create_unicode_buffer(4097)
    length = function(buffer, len(buffer))
    if (not 0 < length < len(buffer)
            or length != len(buffer.value.encode('utf-16-le')) // 2):
        raise ChildEnvironmentError()
    return _directory(kernel, buffer.value)


def _local_appdata(kernel, advapi, userenv):
    token = wintypes.HANDLE()
    try:
        kernel.GetCurrentProcess.argtypes = []
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        open_token = advapi.OpenProcessToken
        open_token.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        open_token.restype = wintypes.BOOL
        expand = userenv.ExpandEnvironmentStringsForUserW
        expand.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        expand.restype = wintypes.BOOL
        if not open_token(kernel.GetCurrentProcess(), 0xE, ctypes.byref(token)) or not token.value:
            raise ChildEnvironmentError()
        buffer = ctypes.create_unicode_buffer(4097)
        if not expand(token, '%LOCALAPPDATA%', buffer, len(buffer)) or not buffer.value:
            raise ChildEnvironmentError()
        return _directory(kernel, buffer.value)
    finally:
        if token.value:
            try:
                closed = kernel.CloseHandle(token)
            except Exception:
                closed = False
            if not closed:
                raise ChildEnvironmentError() from None


def system_process_environment() -> dict[str, str]:
    """Return only OS Windows/PATH and the current token's existing Temp.

    No fallback to inherited directories is permitted when an API fails. This
    creates no directory and does not establish a private temporary workspace.
    """
    if sys.platform != 'win32':
        raise ChildEnvironmentError()
    try:
        kernel = ctypes.WinDLL('kernel32.dll', use_last_error=True, winmode=0x800)
        advapi = ctypes.WinDLL('advapi32.dll', use_last_error=True, winmode=0x800)
        userenv = ctypes.WinDLL('userenv.dll', use_last_error=True, winmode=0x800)
        kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        kernel.GetDriveTypeW.restype = wintypes.UINT
        kernel.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
        kernel.GetFileAttributesW.restype = wintypes.DWORD
        windows = _system_directory(kernel, 'GetSystemWindowsDirectoryW')
        system = _system_directory(kernel, 'GetSystemDirectoryW')
        local = _local_appdata(kernel, advapi, userenv)
        temporary = _directory(kernel, local.rstrip('\\') + '\\Temp')
        environment = {'SYSTEMROOT': windows, 'WINDIR': windows,
                       'PATH': system + ';' + windows, 'TEMP': temporary, 'TMP': temporary}
        if sum(len((key + '=' + value + chr(0)).encode('utf-16-le')) // 2
               for key, value in environment.items()) > 32766:
            raise ChildEnvironmentError()
        return environment
    except ChildEnvironmentError:
        raise
    except Exception:
        raise ChildEnvironmentError() from None
