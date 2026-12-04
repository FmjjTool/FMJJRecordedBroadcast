"""OS-derived environment for the owned Windows proxy child.

This checks existing directory metadata only. It does not create a temporary
directory, certify its contents or close the executable's DLL trust boundary.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys

from . import launch_guard


class EnvironmentError(RuntimeError):
    pass


def _directory(kernel, value):
    path = launch_guard.local_path(value)
    if kernel.GetDriveTypeW(path.anchor) != 3:
        raise EnvironmentError("代理子任务环境目录不在本机固定磁盘，已停止操作")
    for part in [*reversed(path.parents), path]:
        attributes = kernel.GetFileAttributesW(str(part))
        if attributes == 0xFFFFFFFF or not attributes & 0x10 or attributes & 0x400:
            raise EnvironmentError("代理子任务环境目录无法安全确认，已停止操作")
    return str(path)


def _local_appdata(kernel, advapi, userenv):
    token = wintypes.HANDLE()
    try:
        kernel.GetCurrentProcess.argtypes, kernel.GetCurrentProcess.restype = [], wintypes.HANDLE
        kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
        open_token = advapi.OpenProcessToken
        open_token.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        open_token.restype = wintypes.BOOL
        expand = userenv.ExpandEnvironmentStringsForUserW
        expand.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        expand.restype = wintypes.BOOL
        if not open_token(kernel.GetCurrentProcess(), 0xE, ctypes.byref(token)) or not token.value:
            raise EnvironmentError("无法确定代理子任务的系统用户环境，已停止操作")
        buffer = ctypes.create_unicode_buffer(4097)
        # This API constructs the specified token's user environment, rather
        # than expanding the parent process's USERPROFILE/LOCALAPPDATA values.
        # Query one fixed value; do not copy a complete environment block.
        if not expand(token, "%LOCALAPPDATA%", buffer, len(buffer)) or not buffer.value:
            raise EnvironmentError("无法确定当前用户环境目录，已停止代理启动")
        return buffer.value
    finally:
        if token.value:
            try:
                closed = kernel.CloseHandle(token)
            except Exception:
                closed = False
            if not closed:
                raise EnvironmentError("代理子任务环境查询收尾失败，已停止操作") from None


def child_environment() -> dict[str, str]:
    """Return four bounded values without inheriting the caller environment."""
    if sys.platform != "win32":
        raise EnvironmentError("当前系统无法安全确定代理子任务环境，已停止操作")
    try:
        # Explicit system-directory lookup also applies to the parent-side API
        # libraries. No library name or directory comes from os.environ.
        kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True, winmode=0x800)
        advapi = ctypes.WinDLL("advapi32.dll", use_last_error=True, winmode=0x800)
        userenv = ctypes.WinDLL("userenv.dll", use_last_error=True, winmode=0x800)
        windows_directory = kernel.GetSystemWindowsDirectoryW
        windows_directory.argtypes = [wintypes.LPWSTR, wintypes.UINT]
        windows_directory.restype = wintypes.UINT
        kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        kernel.GetDriveTypeW.restype = wintypes.UINT
        kernel.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
        kernel.GetFileAttributesW.restype = wintypes.DWORD

        buffer = ctypes.create_unicode_buffer(4097)
        length = windows_directory(buffer, len(buffer))
        if (not 0 < length < len(buffer)
                or length != len(buffer.value.encode("utf-16-le")) // 2):
            raise EnvironmentError("无法确定系统Windows目录，已停止代理启动")
        windows = _directory(kernel, buffer.value)

        local = _directory(kernel, _local_appdata(kernel, advapi, userenv))
        temporary = _directory(kernel, str(launch_guard.local_path(local) / "Temp"))
        environment = {"SYSTEMROOT": windows, "WINDIR": windows,
                       "TEMP": temporary, "TMP": temporary}
        if sum(len((key + "=" + value + chr(0)).encode("utf-16-le")) // 2
               for key, value in environment.items()) > 32766:
            raise EnvironmentError("代理子任务环境超过上限，已停止操作")
        return environment
    except EnvironmentError:
        raise
    except Exception:
        raise EnvironmentError("无法安全确定代理子任务环境，已停止操作") from None
