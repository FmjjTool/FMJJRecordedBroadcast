"""L5: local NTFS timestamps changed together through one no-follow handle.

The caller supplies final times or uses the pinned session's existing times.
No path-based utime, creation, replacement or partial ctypes fallback exists.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import ctypes
import math
import os
from pathlib import PureWindowsPath
import re
from types import SimpleNamespace

from .media_file_guard import _Native, valid_name

_EPOCH = 116444736000000000
_STATE_PARTS = {
    'config', 'configs', 'settings', 'auth', 'credentials', 'profile', 'profiles',
    'login', 'session', 'sessions', 'cookie', 'cookies', 'token', 'tokens',
    'account', 'accounts', '.git', '.codex', '.ssh', 'logs',
}
_STATE_FILES = {
    'cookie.txt', 'cookies.txt', 'cookies.json', 'cookie.json', 'config.json',
    'storage_state.json', 'tcdoc_state.json', 'accounts.json', 'accounts.txt',
    'credentials.json', 'token.json',
}


def _path(path):
    if (type(path) is not str or not re.match(r'^[A-Za-z]:[\\/]', path)
            or len(path) > 16000 or path != path.strip()):
        raise ValueError('请选择本地 NTFS 文件')
    value = PureWindowsPath(path)
    parts = value.parts[1:]
    if (not parts or len(parts) > 64
            or any(not valid_name(part) or any(ord(char) == 127 for char in part)
                   or part.casefold() in _STATE_PARTS | _STATE_FILES
                   or part.casefold().startswith('.fmjj-') for part in parts)):
        raise ValueError('此路径不允许修改文件时间')
    return value


def _ticks(value):
    if (type(value) not in (int, float)
            or not -11644473600 <= value <= 253402300799 or not math.isfinite(value)):
        raise ValueError('文件时间超出有效范围')
    return round(value * 10_000_000) + _EPOCH


def _value(time):
    return ((int(time.dwHighDateTime) << 32) | int(time.dwLowDateTime))


@contextmanager
def _opened(native, name, parent=None, *, directory=False):
    text = name.encode('utf-16-le')
    buffer = ctypes.create_unicode_buffer(name)
    value = native.Unicode(len(text), len(text) + 2,
                           ctypes.cast(buffer, native.w.LPWSTR))
    attrs = native.Attributes(ctypes.sizeof(native.Attributes), parent,
                              ctypes.pointer(value), 0x1040, None, None)
    status, out = native.IO(), native.w.HANDLE()
    # Attribute-only opens do not participate in all Windows sharing checks.
    # READ_DATA/LIST_DIRECTORY makes rename/delete exclusion effective.
    access = 0x100081 | (0 if directory else 0x100)
    code = int(native.n.NtCreateFile(ctypes.byref(out), access, ctypes.byref(attrs),
               ctypes.byref(status), None, 0, 3 if directory else 1, 1,
               0x21 if directory else 0x60, None, 0)) & 0xffffffff
    handle = out.value
    if code or handle in (None, 0, ctypes.c_void_p(-1).value):
        if handle not in (None, 0, ctypes.c_void_p(-1).value):
            native.k.CloseHandle(handle)
        raise ValueError('文件被占用或安全校验未通过')
    try:
        info, native_path = native.info(handle)
        if bool(info.attributes & 0x10) != directory:
            raise ValueError('文件类型不正确')
        yield handle, info, native_path
    finally:
        native.k.CloseHandle(handle)


@contextmanager
def locked_directory(path):
    """Pin every NTFS directory component with effective delete exclusion."""
    value = PureWindowsPath(path)
    native = _Native()
    device = native.device(value.drive)
    with ExitStack() as stack:
        handle, _, _ = stack.enter_context(_opened(native, device + '\\', directory=True))
        filesystem = ctypes.create_unicode_buffer(32)
        if (not native.k.GetVolumeInformationByHandleW(handle, None, 0, None, None,
                                                      None, filesystem, 32)
                or filesystem.value != 'NTFS'):
            raise ValueError('仅支持本地 NTFS 文件时间操作')
        expected = device
        for name in value.parts[1:]:
            expected += '\\' + name
            handle, _, actual = stack.enter_context(
                _opened(native, name, handle, directory=True))
            if actual != os.path.normcase(os.path.normpath(expected)):
                raise ValueError('文件目录位置已变化')
        if native.device(value.drive) != device:
            raise ValueError('文件目录位置已变化')
        yield SimpleNamespace(native=native, handle=handle)
        if native.device(value.drive) != device:
            raise ValueError('文件目录位置已变化')


class _Target:
    def __init__(self, native, handle, info, parent_identity):
        self.native, self.handle, self.info = native, handle, info
        self.parent_identity = parent_identity
        self.snapshot = {'identity': [int(info.volume), int(info.index_high), int(info.index_low)],
                         'size': (int(info.size_high) << 32) | int(info.size_low),
                         'mtime_ns': (_value(info.modified) - _EPOCH) * 100}
        self.times = tuple((_value(getattr(info, name)) - _EPOCH) / 10_000_000
                           for name in ('accessed', 'modified', 'created'))

    def set(self, atime, mtime, ctime):
        desired = [_ticks(atime), _ticks(mtime), None if ctime is None else _ticks(ctime)]
        values = []
        for ticks in desired:
            if ticks is None:
                values.append(None)
            else:
                value = self.native.w.FILETIME()
                value.dwLowDateTime, value.dwHighDateTime = ticks & 0xffffffff, ticks >> 32
                values.append(value)
        pointers = [None if value is None else ctypes.byref(value) for value in values]
        setter = self.native.k.SetFileTime
        setter.argtypes = [self.native.w.HANDLE] + [ctypes.POINTER(self.native.w.FILETIME)] * 3
        setter.restype = self.native.w.BOOL
        # One native operation sets creation/access/write timestamps together.
        if not setter(self.handle, pointers[2], pointers[0], pointers[1]):
            raise OSError('文件时间写入失败')
        current, _ = self.native.info(self.handle)
        for name, ticks in zip(('accessed', 'modified', 'created'), desired):
            if ticks is not None and _value(getattr(current, name)) != ticks:
                raise OSError('文件时间写后核查失败，请刷新核对')


@contextmanager
def timestamp_target(path, *, expected=None, expected_parent=None):
    value = _path(path)
    with locked_directory(str(value.parent)) as directory:
        native = directory.native
        parent_info, parent_path = native.info(directory.handle)
        identity = [int(parent_info.volume), int(parent_info.index_high), int(parent_info.index_low)]
        if expected_parent is not None:
            if type(expected_parent) is not list or expected_parent != identity:
                raise ValueError('文件父目录在扫描后变化，请重新预览')
        with _opened(native, value.name, directory.handle) as (handle, info, actual):
            if actual != os.path.normcase(os.path.normpath(parent_path + '\\' + value.name)):
                raise ValueError('文件位置或名称在核查时变化')
            if expected is not None:
                current = {'identity': [int(info.volume), int(info.index_high), int(info.index_low)],
                           'size': (int(info.size_high) << 32) | int(info.size_low),
                           'mtime_ns': (_value(info.modified) - _EPOCH) * 100}
                if (type(expected) is not dict or any(expected.get(key) != item
                        for key, item in current.items())):
                    raise ValueError('文件在扫描后变化，请重新预览')
            yield _Target(native, handle, info, identity)
