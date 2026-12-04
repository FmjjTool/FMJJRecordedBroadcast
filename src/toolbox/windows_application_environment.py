"""OS-derived directories required by owned application and browser children.

No inherited environment or application configuration is read. User profile is
queried from an explicit token. Only OS directory registry values are queried,
without environment expansion; paths are checked as local ordinary directories.
This is not directory pinning or DLL authentication.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys
import threading
import re
import winreg

from .windows_process_environment import (ChildEnvironmentError, _directory,
                                          system_process_environment)

_BLOCKED = threading.Event()
_RETAINED = []
_MACHINE_FOLDERS = {
    'PROGRAMDATA': (r'SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList', 'ProgramData'),
    'PROGRAMFILES': (r'SOFTWARE\Microsoft\Windows\CurrentVersion', 'ProgramFilesDir'),
    'PROGRAMFILES(X86)': (r'SOFTWARE\Microsoft\Windows\CurrentVersion', 'ProgramFilesDir (x86)'),
    'COMMONPROGRAMFILES': (r'SOFTWARE\Microsoft\Windows\CurrentVersion', 'CommonFilesDir'),
    'COMMONPROGRAMFILES(X86)': (r'SOFTWARE\Microsoft\Windows\CurrentVersion', 'CommonFilesDir (x86)'),
}
_USER_FOLDERS = {'LOCALAPPDATA': 'Local AppData', 'APPDATA': 'AppData'}
_FOLDERS = frozenset(_MACHINE_FOLDERS) | frozenset(_USER_FOLDERS) | {'USERPROFILE'}


def _registry_directory(hive, path, name):
    key = None
    try:
        key = winreg.OpenKey(hive, path, 0, winreg.KEY_QUERY_VALUE | winreg.KEY_WOW64_64KEY)
        value, kind = winreg.QueryValueEx(key, name)
        if (kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or type(value) is not str
                or not value or len(value.encode('utf-16-le')) // 2 > 4096):
            raise ChildEnvironmentError()
        return value
    finally:
        if key is not None:
            try:
                key.Close()
            except BaseException:
                # Never retry an uncertain native resource close.
                _RETAINED.append(key)
                _BLOCKED.set()
                raise ChildEnvironmentError() from None


def _expand_directory(value, known):
    if type(value) is not str or len(value.encode('utf-16-le')) // 2 > 4096:
        raise ChildEnvironmentError()
    def replace(match):
        name = match.group(1).upper()
        if name not in known:
            raise ChildEnvironmentError()
        return known[name]
    expanded = re.sub(r'%([^%]+)%', replace, value)
    if '%' in expanded:
        raise ChildEnvironmentError()
    return expanded


def application_process_environment() -> dict[str, str]:
    """Return minimal OS environment plus token-derived application folders.

    Supports the project's Windows desktop target; any unknown path/API/cleanup
    failure rejects startup rather than reverting to inherited values.
    """
    if sys.platform != 'win32' or _BLOCKED.is_set():
        raise ChildEnvironmentError()
    token = wintypes.HANDLE()
    kernel = None
    try:
        environment = system_process_environment()
        kernel = ctypes.WinDLL('kernel32.dll', use_last_error=True, winmode=0x800)
        advapi = ctypes.WinDLL('advapi32.dll', use_last_error=True, winmode=0x800)
        userenv = ctypes.WinDLL('userenv.dll', use_last_error=True, winmode=0x800)
        kernel.GetCurrentProcess.argtypes, kernel.GetCurrentProcess.restype = [], wintypes.HANDLE
        kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
        kernel.GetDriveTypeW.argtypes, kernel.GetDriveTypeW.restype = [wintypes.LPCWSTR], wintypes.UINT
        kernel.GetFileAttributesW.argtypes, kernel.GetFileAttributesW.restype = [wintypes.LPCWSTR], wintypes.DWORD
        advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi.OpenProcessToken.restype = wintypes.BOOL
        userenv.GetUserProfileDirectoryW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR,
                                                    ctypes.POINTER(wintypes.DWORD)]
        userenv.GetUserProfileDirectoryW.restype = wintypes.BOOL
        if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0xE,
                                        ctypes.byref(token)) or not token.value:
            raise ChildEnvironmentError()
        buffer = ctypes.create_unicode_buffer(4097)
        size = wintypes.DWORD(len(buffer))
        if not userenv.GetUserProfileDirectoryW(token, buffer, ctypes.byref(size)) or not buffer.value:
            raise ChildEnvironmentError()
        profile = _directory(kernel, buffer.value)
        known = {'SYSTEMDRIVE': environment['SYSTEMROOT'][:2],
                 'SYSTEMROOT': environment['SYSTEMROOT'], 'WINDIR': environment['WINDIR'],
                 'USERPROFILE': profile}
        environment['USERPROFILE'] = profile
        for name, (path, value_name) in _MACHINE_FOLDERS.items():
            value = _registry_directory(winreg.HKEY_LOCAL_MACHINE, path, value_name)
            environment[name] = _directory(kernel, _expand_directory(value, known))
        for name, value_name in _USER_FOLDERS.items():
            value = _registry_directory(winreg.HKEY_CURRENT_USER,
                r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders', value_name)
            environment[name] = _directory(kernel, _expand_directory(value, known))
        if sum(len((key + '=' + value + chr(0)).encode('utf-16-le')) // 2
               for key, value in environment.items()) > 32766:
            raise ChildEnvironmentError()
        return environment
    except ChildEnvironmentError:
        raise
    except Exception:
        raise ChildEnvironmentError() from None
    finally:
        if token.value:
            try:
                closed = kernel.CloseHandle(token)
            except BaseException:
                closed = False
            if not closed:
                _RETAINED.append(token)
                _BLOCKED.set()
                raise ChildEnvironmentError() from None
