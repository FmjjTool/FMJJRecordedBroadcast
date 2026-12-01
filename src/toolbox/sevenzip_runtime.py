"""Windows 7-Zip selection and held-file execution boundary.

Absolute PATH/Program Files entries are a local-software trust choice, not a
publisher signature. PE shape and local receipts never authenticate a vendor.
There is currently no reviewed publisher pin for the application bundle, so an
existing bundled/managed program is refused rather than relabelled as local.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import stat
import struct
import sys


class SevenZipRuntimeError(RuntimeError):
    pass


_ERROR = '7-Zip 本地程序或执行目录未通过安全检查'
_MANAGED = '内置 7-Zip 缺少独立可信清单，已停止执行'
_RESERVED = {'con', 'prn', 'aux', 'nul', 'clock$',
             *(f'com{i}' for i in range(1, 10)), *(f'lpt{i}' for i in range(1, 10))}


def _path(value):
    raw = os.fspath(value)
    if (not isinstance(raw, str) or not raw or len(raw) > 32760
            or raw.startswith(('\\\\', '//'))
            or any(ord(c) < 32 or ord(c) == 127 or c in '<>"|?*' for c in raw)):
        raise SevenZipRuntimeError(_ERROR)
    path = Path(raw)
    if (not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ':'
            or not path.drive[0].isascii() or not path.drive[0].isalpha()
            or any(part in ('.', '..') or part.rstrip(' .') != part or ':' in part
                   or part.split('.', 1)[0].casefold() in _RESERVED
                   for part in raw.replace('\\', '/').split('/')[1:] if part)):
        raise SevenZipRuntimeError(_ERROR)
    return path


def _exists(path):
    try:
        path.lstat()
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def _candidate(bundled):
    if os.name != 'nt':
        raise SevenZipRuntimeError(_ERROR)
    bundled = _path(bundled)
    selected = bundled / '7z.exe'
    if _exists(selected):
        return selected
    raw = os.environ.get('PATH', '')
    if len(raw) > 131072 or len(raw.split(';')) > 2048:
        raise SevenZipRuntimeError(_ERROR)
    directories, seen = [], set()
    for entry in raw.split(';'):
        if len(entry) >= 2 and entry[0] == entry[-1] == '"':
            entry = entry[1:-1]
        try:
            directory = _path(entry)
        except (OSError, TypeError, ValueError, SevenZipRuntimeError):
            continue
        if directory == Path.cwd() or directory in seen:
            continue
        seen.add(directory)
        directories.append(directory)
    for key in ('ProgramFiles', 'ProgramFiles(x86)'):
        raw = os.environ.get(key)
        if raw:
            try:
                directory = _path(raw) / '7-Zip'
            except (OSError, TypeError, ValueError, SevenZipRuntimeError):
                continue
            if directory not in seen:
                directories.append(directory)
                seen.add(directory)
    for directory in directories:
        selected = directory / '7z.exe'
        if _exists(selected):
            return selected
    raise SevenZipRuntimeError('未找到可安全选择的 Windows 7-Zip 本地程序')


class _Info(ctypes.Structure):
    _fields_ = [('attributes', wintypes.DWORD),
                ('creation', wintypes.FILETIME), ('access', wintypes.FILETIME),
                ('write', wintypes.FILETIME), ('volume', wintypes.DWORD),
                ('size_high', wintypes.DWORD), ('size_low', wintypes.DWORD),
                ('links', wintypes.DWORD), ('index_high', wintypes.DWORD),
                ('index_low', wintypes.DWORD)]


def _identity(info):
    return (info.volume, info.index_high, info.index_low, info.size_high,
            info.size_low, info.write.dwHighDateTime, info.write.dwLowDateTime,
            info.attributes, info.links)


class Program:
    """Pin source, DLL and ancestor identities until the child has exited.

    Directory handles deny delete sharing; program/DLL handles also deny write.
    This is not isolation from an already malicious same-token process or from
    OS/DLL components outside the selected local installation.
    """
    def __init__(self, bundled, cwd=None):
        self.bundled, self.requested_cwd = bundled, cwd
        self._handles = []
        self._paths = {}

    def _api(self):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        for name, args, result in (
                ('CreateFileW', [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                 wintypes.HANDLE], wintypes.HANDLE),
                ('GetFileInformationByHandle', [wintypes.HANDLE, ctypes.POINTER(_Info)], wintypes.BOOL),
                ('GetFileType', [wintypes.HANDLE], wintypes.DWORD),
                ('GetDriveTypeW', [wintypes.LPCWSTR], wintypes.UINT),
                ('CloseHandle', [wintypes.HANDLE], wintypes.BOOL),
                ('GetSystemDirectoryW', [wintypes.LPWSTR, wintypes.UINT], wintypes.UINT),
                ('GetWindowsDirectoryW', [wintypes.LPWSTR, wintypes.UINT], wintypes.UINT)):
            function = getattr(kernel, name)
            function.argtypes, function.restype = args, result
        return kernel

    def _pin(self, path, directory):
        if path in self._paths:
            return
        before = path.lstat()
        if (stat.S_ISLNK(before.st_mode) or getattr(before, 'st_file_attributes', 0) & 0x400
                or (not directory and (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1))
                or (directory and not stat.S_ISDIR(before.st_mode))):
            raise SevenZipRuntimeError(_ERROR)
        flags = 0x00200000 | (0x02000000 if directory else 0)  # OPEN_REPARSE_POINT / BACKUP_SEMANTICS
        handle = self._kernel.CreateFileW(str(path), 0x80 if directory else 0x80000000,
                                          3 if directory else 1, None, 3, flags, None)
        if not handle or handle == ctypes.c_void_p(-1).value:
            raise SevenZipRuntimeError(_ERROR)
        self._handles.append(handle)
        info = _Info()
        if (self._kernel.GetFileType(handle) != 1
                or not self._kernel.GetFileInformationByHandle(handle, ctypes.byref(info))
                or info.attributes & 0x400 or bool(info.attributes & 0x10) != directory
                or (not directory and info.links != 1)):
            raise SevenZipRuntimeError(_ERROR)
        after = path.lstat()
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise SevenZipRuntimeError(_ERROR)
        self._paths[path] = (handle, _identity(info), (after.st_dev, after.st_ino))

    def _directories(self, path):
        for directory in reversed((path, *path.parents)):
            self._pin(directory, True)

    def _pe(self, path, dll):
        info = path.stat()
        if not 512 <= info.st_size <= 128 * 1024**2:
            raise SevenZipRuntimeError(_ERROR)
        with path.open('rb') as stream:
            header = stream.read(64)
            if len(header) != 64 or header[:2] != b'MZ':
                raise SevenZipRuntimeError(_ERROR)
            offset = struct.unpack_from('<I', header, 60)[0]
            if not 64 <= offset <= min(1024**2, info.st_size - 26):
                raise SevenZipRuntimeError(_ERROR)
            stream.seek(offset)
            header = stream.read(26)
            if len(header) != 26 or header[:4] != b'PE\0\0':
                raise SevenZipRuntimeError(_ERROR)
            machine, sections, _, _, _, size, flags = struct.unpack_from('<HHIIIHH', header, 4)
            if (machine != 0x8664 or struct.unpack_from('<H', header, 24)[0] != 0x20b
                    or not 1 <= sections <= 96 or not 2 <= size <= 4096
                    or offset + 24 + size + sections * 40 > info.st_size
                    or not flags & 2 or bool(flags & 0x2000) != dll):
                raise SevenZipRuntimeError(_ERROR)

    def _inventory(self):
        items = []
        with os.scandir(self.path.parent) as entries:
            for entry in entries:
                if len(items) >= 4096:
                    raise SevenZipRuntimeError(_ERROR)
                if entry.name.casefold() in ('codecs', 'formats'):
                    raise SevenZipRuntimeError(_ERROR)
                if Path(entry.name).suffix.casefold() == '.dll' and entry.name.casefold() != '7z.dll':
                    raise SevenZipRuntimeError(_ERROR)
                info = entry.stat(follow_symlinks=False)
                items.append((entry.name, info.st_dev, info.st_ino, info.st_mode))
        return sorted(items)

    def _system_directory(self, name):
        buffer = ctypes.create_unicode_buffer(32768)
        size = getattr(self._kernel, name)(buffer, len(buffer))
        if not 0 < size < len(buffer):
            raise SevenZipRuntimeError(_ERROR)
        return _path(buffer.value)

    def __enter__(self):
        try:
            self.path = _candidate(self.bundled)
            app = (Path(sys.executable).absolute().parent if getattr(sys, 'frozen', False)
                   else Path(__file__).absolute().parents[2])
            managed = (_path(self.bundled), app/'bin', app/'7zip', app/'7-Zip')
            parts = [part.casefold() for part in self.path.parts]
            if (any(self.path.is_relative_to(root) for root in managed)
                    or any(parts[index:index+2] in (['fengmingtoolbox','7zip'], ['fengmingtoolbox','7-zip'])
                           for index in range(len(parts)-1))):
                raise SevenZipRuntimeError(_MANAGED)
            self._kernel = self._api()
            if self._kernel.GetDriveTypeW(self.path.anchor) != 3:
                raise SevenZipRuntimeError(_ERROR)
            self._directories(self.path.parent)
            inventory = self._inventory()
            for path, dll in ((self.path, False), (self.path.with_name('7z.dll'), True)):
                self._pin(path, False)
                self._pe(path, dll)
            if inventory != self._inventory():
                raise SevenZipRuntimeError(_ERROR)
            self._inventory_before = inventory
            self.cwd = self.path.parent if self.requested_cwd is None else _path(self.requested_cwd)
            if self._kernel.GetDriveTypeW(self.cwd.anchor) != 3:
                raise SevenZipRuntimeError(_ERROR)
            self._directories(self.cwd)
            system = self._system_directory('GetSystemDirectoryW')
            windows = self._system_directory('GetWindowsDirectoryW')
            self.env = {'SystemRoot': str(windows), 'WINDIR': str(windows),
                        'PATH': str(system), 'TEMP': str(self.cwd), 'TMP': str(self.cwd),
                        'NoDefaultCurrentDirectoryInExePath': '1'}
            self.check()
            return self
        except Exception as exc:
            self.close()
            if isinstance(exc, SevenZipRuntimeError):
                raise
            raise SevenZipRuntimeError(_ERROR) from None

    def check(self):
        if _candidate(self.bundled) != self.path or self._inventory() != self._inventory_before:
            raise SevenZipRuntimeError(_ERROR)
        for path, (handle, expected, identity) in self._paths.items():
            info = _Info()
            current = path.lstat()
            if (not self._kernel.GetFileInformationByHandle(handle, ctypes.byref(info))
                    or _identity(info) != expected
                    or (current.st_dev, current.st_ino) != identity
                    or getattr(current, 'st_file_attributes', 0) & 0x400):
                raise SevenZipRuntimeError(_ERROR)

    def close(self):
        failed = []
        for handle in reversed(self._handles):
            if not self._kernel.CloseHandle(handle):
                failed.append(handle)
        self._handles = list(reversed(failed))
        return not failed

    def __exit__(self, kind, value, traceback):
        if not self.close() and kind is None:
            raise SevenZipRuntimeError('7-Zip 程序句柄收尾失败')


def select(bundled):
    with Program(bundled) as program:
        return str(program.path)
