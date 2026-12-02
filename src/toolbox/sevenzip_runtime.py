"""Windows 7-Zip 的固定句柄验证与执行生命周期边界。

绝对 PATH / Program Files 中的软件仍属于用户选择的本地信任域；PE 外形和
本地回执均不能认证发布者。内置程序只接受独立清单列明的已知目录与双文件。
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import hashlib
import math
import os
from pathlib import Path
import stat
import struct
import sys
import threading
import time

try:
    from .component_assets import SEVENZIP_MEMBERS
except ImportError:
    SEVENZIP_MEMBERS = None


class SevenZipRuntimeError(RuntimeError):
    pass


_ERROR = '7-Zip 本地程序或执行目录未通过安全检查'
_MANAGED = '内置 7-Zip 未通过固定可信清单检查，已停止执行'
_CLEANUP = '7-Zip 原生资源收尾未能确认，已阻止后续执行'
_RESERVED = {'con', 'prn', 'aux', 'nul', 'clock$',
             *(f'com{i}' for i in range(1, 10)), *(f'lpt{i}' for i in range(1, 10))}
_GATE = threading.RLock()
_BLOCKED = threading.Event()
_RETAINED = []
_MAX_MEMBER = 128 * 1024**2
_JOB_GRACE = 5.0
_JOB_POLLS = 501
_MAX_THREADS = 65536


def _retain(owner):
    """不明资源永久留在本进程；禁止后续执行，不能由重试洗白。"""
    with _GATE:
        _BLOCKED.set()
        if not any(item is owner for item in _RETAINED):
            _RETAINED.append(owner)


def ensure_available():
    """只检查进程级阻断，可在 Program 正常关闭后作最终返回门禁。"""
    with _GATE:
        if _BLOCKED.is_set():
            raise SevenZipRuntimeError(_CLEANUP)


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


class _Accounting(ctypes.Structure):
    _fields_ = [('TotalUserTime', ctypes.c_int64),
                ('TotalKernelTime', ctypes.c_int64),
                ('ThisPeriodTotalUserTime', ctypes.c_int64),
                ('ThisPeriodTotalKernelTime', ctypes.c_int64),
                ('TotalPageFaultCount', wintypes.DWORD),
                ('TotalProcesses', wintypes.DWORD),
                ('ActiveProcesses', wintypes.DWORD),
                ('TotalTerminatedProcesses', wintypes.DWORD)]


class _ThreadEntry(ctypes.Structure):
    _fields_ = [('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD),
                ('th32ThreadID', wintypes.DWORD), ('th32OwnerProcessID', wintypes.DWORD),
                ('tpBasePri', wintypes.LONG), ('tpDeltaPri', wintypes.LONG),
                ('dwFlags', wintypes.DWORD)]


def _identity(info):
    return (info.volume, info.index_high, info.index_low, info.size_high,
            info.size_low, info.write.dwHighDateTime, info.write.dwLowDateTime,
            info.attributes, info.links)


def _kernel_api():
    # 明确要求 System32 搜索；不接受当前目录或应用目录中的同名 DLL。
    kernel = ctypes.WinDLL('kernel32.dll', use_last_error=True, winmode=0x800)
    for name, args, result in (
            ('CreateFileW', [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                             ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                             wintypes.HANDLE], wintypes.HANDLE),
            ('GetFileInformationByHandle', [wintypes.HANDLE, ctypes.POINTER(_Info)], wintypes.BOOL),
            ('GetFileType', [wintypes.HANDLE], wintypes.DWORD),
            ('GetDriveTypeW', [wintypes.LPCWSTR], wintypes.UINT),
            ('SetFilePointerEx', [wintypes.HANDLE, ctypes.c_int64,
                                  ctypes.POINTER(ctypes.c_int64), wintypes.DWORD], wintypes.BOOL),
            ('ReadFile', [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                           ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p], wintypes.BOOL),
            ('CloseHandle', [wintypes.HANDLE], wintypes.BOOL),
            ('GetSystemDirectoryW', [wintypes.LPWSTR, wintypes.UINT], wintypes.UINT),
            ('GetWindowsDirectoryW', [wintypes.LPWSTR, wintypes.UINT], wintypes.UINT),
            ('CreateJobObjectW', [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
            ('TerminateJobObject', [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            ('QueryInformationJobObject', [wintypes.HANDLE, ctypes.c_int,
                                           ctypes.c_void_p, wintypes.DWORD,
                                           ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            ('CreateToolhelp32Snapshot', [wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
            ('Thread32First', [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)], wintypes.BOOL),
            ('Thread32Next', [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)], wintypes.BOOL),
            ('OpenThread', [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            ('GetProcessIdOfThread', [wintypes.HANDLE], wintypes.DWORD),
            ('GetThreadId', [wintypes.HANDLE], wintypes.DWORD),
            ('ResumeThread', [wintypes.HANDLE], wintypes.DWORD)):
        function = getattr(kernel, name)
        function.argtypes, function.restype = args, result
    return kernel


def _valid_handle(handle):
    value = handle.value if isinstance(handle, ctypes.c_void_p) else handle
    return type(value) is int and 0 < value < ctypes.c_void_p(-1).value


def _bundled_directory():
    if getattr(sys, 'frozen', False):
        root = getattr(sys, '_MEIPASS', None)
        if root is None:
            raise SevenZipRuntimeError(_MANAGED)
        return _path(root) / 'toolbox' / 'bin'
    return _path(Path(__file__).absolute().parent / 'bin')


def _member_pins():
    members = SEVENZIP_MEMBERS
    if not isinstance(members, Mapping) or set(members) != {'7z.exe', '7z.dll'}:
        raise SevenZipRuntimeError(_MANAGED)
    copied = {}
    for name in ('7z.exe', '7z.dll'):
        item = members[name]
        if not isinstance(item, tuple) or len(item) != 2:
            raise SevenZipRuntimeError(_MANAGED)
        size, digest = item
        if (not isinstance(size, int) or isinstance(size, bool)
                or not 512 <= size <= _MAX_MEMBER
                or not isinstance(digest, str) or len(digest) != 64
                or any(char not in '0123456789abcdef' for char in digest)):
            raise SevenZipRuntimeError(_MANAGED)
        copied[name] = (size, digest)
    return copied


class Program:
    """固定程序、DLL 和祖先身份，直到整个子进程生命周期结束。

    目录拒绝删除共享，程序与 DLL 额外拒绝写共享。这不隔离同令牌恶意进程，
    也不认证所选本地安装以外的操作系统组件。
    """
    def __init__(self, bundled, cwd=None, *, deadline=None, stop_event=None):
        now = time.monotonic()
        if deadline is None:
            deadline = now + 15.0
        if (not isinstance(deadline, (int, float)) or isinstance(deadline, bool)
                or deadline <= 0 or deadline > now + 1800.0 or not math.isfinite(deadline)):
            raise SevenZipRuntimeError(_ERROR)
        if stop_event is not None and not callable(getattr(stop_event, 'is_set', None)):
            raise SevenZipRuntimeError(_ERROR)
        self.bundled, self.requested_cwd = bundled, cwd
        self.deadline, self.stop_event = float(deadline), stop_event
        self._handles = []
        self._pending_handle = None
        self._paths = {}
        self._kernel = None
        self._started = False
        self._ready = False
        self._closed = False
        self._cleanup_ok = True
        self._hashes = {}
        self._lock = threading.RLock()

    def _api(self):
        return _kernel_api()

    def _budget(self):
        # 长时间读操作只读 sticky Event，不在实例锁内反向申请全局门锁。
        if _BLOCKED.is_set():
            raise SevenZipRuntimeError(_CLEANUP)
        if time.monotonic() >= self.deadline:
            raise SevenZipRuntimeError(_ERROR)
        if self.stop_event is not None and self.stop_event.is_set() is not False:
            raise SevenZipRuntimeError(_ERROR)

    def _open(self, *, ready=False):
        if (not self._started or self._closed or not self._cleanup_ok
                or self._kernel is None or (ready and not self._ready)):
            raise SevenZipRuntimeError(_ERROR)
        self._budget()

    def _pin(self, path, directory):
        self._open()
        if path in self._paths:
            return
        before = path.lstat()
        if (stat.S_ISLNK(before.st_mode) or getattr(before, 'st_file_attributes', 0) & 0x400
                or (not directory and (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1))
                or (directory and not stat.S_ISDIR(before.st_mode))):
            raise SevenZipRuntimeError(_ERROR)
        flags = 0x00200000 | (0x02000000 if directory else 0)
        self._pending_handle = self._kernel.CreateFileW(
            str(path), 0x80 if directory else 0x80000000,
            3 if directory else 1, None, 3, flags, None)
        if not _valid_handle(self._pending_handle):
            self._pending_handle = None
            raise SevenZipRuntimeError(_ERROR)
        handle = self._pending_handle
        self._handles.append(handle)
        self._pending_handle = None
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
        self._budget()

    def _directories(self, path):
        for directory in reversed((path, *path.parents)):
            self._pin(directory, True)

    def _read_at(self, path, offset, count):
        """仅从本 owner 持有的文件句柄读；包括 SHA 与 PE 的所有输入。"""
        with self._lock:
            self._open()
            if (not isinstance(offset, int) or isinstance(offset, bool)
                    or not isinstance(count, int) or isinstance(count, bool)
                    or not 1 <= count <= 65536):
                raise SevenZipRuntimeError(_ERROR)
            owned = self._paths.get(path)
            if owned is None:
                raise SevenZipRuntimeError(_ERROR)
            handle, expected, path_identity = owned
            size = (expected[3] << 32) | expected[4]
            eof = offset == size and count == 1
            if (expected[7] & 0x10 or offset < 0 or offset > size
                    or (offset + count > size and not eof)):
                raise SevenZipRuntimeError(_ERROR)
            before = _Info()
            current = path.lstat()
            if (not self._kernel.GetFileInformationByHandle(handle, ctypes.byref(before))
                    or _identity(before) != expected
                    or (current.st_dev, current.st_ino) != path_identity
                    or not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                    or getattr(current, 'st_file_attributes', 0) & 0x400):
                raise SevenZipRuntimeError(_ERROR)
            position = ctypes.c_int64()
            if (not self._kernel.SetFilePointerEx(handle, offset, ctypes.byref(position), 0)
                    or position.value != offset):
                raise SevenZipRuntimeError(_ERROR)
            self._budget()
            buffer = ctypes.create_string_buffer(count)
            actual = wintypes.DWORD()
            if (not self._kernel.ReadFile(handle, buffer, count, ctypes.byref(actual), None)
                    or actual.value != (0 if eof else count)):
                raise SevenZipRuntimeError(_ERROR)
            after = _Info()
            current = path.lstat()
            if (not self._kernel.GetFileInformationByHandle(handle, ctypes.byref(after))
                    or _identity(after) != expected
                    or (current.st_dev, current.st_ino) != path_identity
                    or not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                    or getattr(current, 'st_file_attributes', 0) & 0x400):
                raise SevenZipRuntimeError(_ERROR)
            self._budget()
            return buffer.raw[:actual.value]

    def _pe(self, path, dll):
        owned = self._paths.get(path)
        if owned is None:
            raise SevenZipRuntimeError(_ERROR)
        size = (owned[1][3] << 32) | owned[1][4]
        if not 512 <= size <= _MAX_MEMBER:
            raise SevenZipRuntimeError(_ERROR)
        header = self._read_at(path, 0, 64)
        if header[:2] != b'MZ':
            raise SevenZipRuntimeError(_ERROR)
        offset = struct.unpack_from('<I', header, 60)[0]
        if not 64 <= offset <= min(1024**2, size - 26):
            raise SevenZipRuntimeError(_ERROR)
        header = self._read_at(path, offset, 26)
        if header[:4] != b'PE\0\0':
            raise SevenZipRuntimeError(_ERROR)
        machine, sections, _, _, _, optional_size, flags = struct.unpack_from('<HHIIIHH', header, 4)
        if (machine != 0x8664 or struct.unpack_from('<H', header, 24)[0] != 0x20b
                or not 1 <= sections <= 96 or not 2 <= optional_size <= 4096
                or offset + 24 + optional_size + sections * 40 > size
                or not flags & 2 or bool(flags & 0x2000) != dll):
            raise SevenZipRuntimeError(_ERROR)

    def _sha256(self, path):
        owned = self._paths.get(path)
        if owned is None:
            raise SevenZipRuntimeError(_ERROR)
        size = (owned[1][3] << 32) | owned[1][4]
        if not 512 <= size <= _MAX_MEMBER:
            raise SevenZipRuntimeError(_ERROR)
        digest = hashlib.sha256()
        offset = 0
        while offset < size:
            chunk = self._read_at(path, offset, min(65536, size - offset))
            digest.update(chunk)
            offset += len(chunk)
        if self._read_at(path, size, 1) != b'':
            raise SevenZipRuntimeError(_ERROR)
        return size, digest.hexdigest()

    def _inventory(self):
        self._budget()
        items = []
        with os.scandir(self.path.parent) as entries:
            for entry in entries:
                self._budget()
                if len(items) >= 4096:
                    raise SevenZipRuntimeError(_ERROR)
                if entry.name.casefold() in ('codecs', 'formats'):
                    raise SevenZipRuntimeError(_ERROR)
                if entry.name.casefold() in ('7z.exe.local', '7z.exe.manifest', '7z.dll.manifest'):
                    raise SevenZipRuntimeError(_ERROR)
                if Path(entry.name).suffix.casefold() == '.dll' and entry.name.casefold() != '7z.dll':
                    raise SevenZipRuntimeError(_ERROR)
                info = entry.stat(follow_symlinks=False)
                items.append((entry.name, info.st_dev, info.st_ino, info.st_mode))
        return sorted(items)

    def _system_directory(self, name):
        self._budget()
        buffer = ctypes.create_unicode_buffer(32768)
        size = getattr(self._kernel, name)(buffer, len(buffer))
        if not 0 < size < len(buffer):
            raise SevenZipRuntimeError(_ERROR)
        return _path(buffer.value)

    def __enter__(self):
        with self._lock:
            # 非法重入不能触发 cleanup，误关仍在使用的 owner。
            if self._started or self._closed:
                raise SevenZipRuntimeError(_ERROR)
            self._started = True
        try:
            with self._lock:
                self._budget()
                self.path = _candidate(self.bundled)
                app = (Path(sys.executable).absolute().parent if getattr(sys, 'frozen', False)
                       else Path(__file__).absolute().parents[2])
                known = _bundled_directory()
                roots = (_path(self.bundled), known, app/'bin', app/'7zip', app/'7-Zip')
                parts = [part.casefold() for part in self.path.parts]
                managed = (any(self.path.is_relative_to(root) for root in roots)
                           or any(parts[index:index+2] in
                                  (['fengmingtoolbox', '7zip'], ['fengmingtoolbox', '7-zip'])
                                  for index in range(len(parts)-1)))
                pins = None
                if managed:
                    if _path(self.bundled) != known or self.path != known/'7z.exe':
                        raise SevenZipRuntimeError(_MANAGED)
                    pins = _member_pins()
                self._kernel = self._api()
                self._open()
                if self._kernel.GetDriveTypeW(self.path.anchor) != 3:
                    raise SevenZipRuntimeError(_ERROR)
                self._directories(self.path.parent)
                inventory = self._inventory()
                members = ((self.path, False), (self.path.with_name('7z.dll'), True))
                # 先同时持有双文件，再使用同一组 handle 验证 PE 与完整摘要。
                for path, _ in members:
                    self._pin(path, False)
                if pins is not None:
                    for path, _ in members:
                        expected = self._paths[path][1]
                        if ((expected[3] << 32) | expected[4]) != pins[path.name][0]:
                            raise SevenZipRuntimeError(_MANAGED)
                for path, dll in members:
                    self._pe(path, dll)
                    value = self._sha256(path)
                    if pins is not None and value != pins[path.name]:
                        raise SevenZipRuntimeError(_MANAGED)
                    self._hashes[path] = value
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
                self._ready = True
                self.check()
                return self
        except BaseException as exc:
            # 已离开实例锁；close 按全局门锁→实例锁的唯一顺序收尾。
            if self.close() is not True:
                raise SevenZipRuntimeError(_CLEANUP) from exc
            if isinstance(exc, SevenZipRuntimeError) or not isinstance(exc, Exception):
                raise
            raise SevenZipRuntimeError(_ERROR) from None

    def check(self):
        with self._lock:
            self._open(ready=True)
            if _candidate(self.bundled) != self.path or self._inventory() != self._inventory_before:
                raise SevenZipRuntimeError(_ERROR)
            for path, (handle, expected, identity) in self._paths.items():
                self._budget()
                info = _Info()
                current = path.lstat()
                if not self._kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
                    raise SevenZipRuntimeError(_ERROR)
                actual = _identity(info)
                directory = bool(expected[7] & 0x10)
                # 可写 cwd 及其祖先的目录元数据会合法变化；固定身份、属性和类型即可。
                # 文件仍完整核对大小、写入时间及链接数，不放宽已持有文件的校验。
                if (actual[:3] != expected[:3] or actual[7] != expected[7]
                        or (not directory and actual != expected)
                        or (current.st_dev, current.st_ino) != identity
                        or getattr(current, 'st_file_attributes', 0) & 0x400
                        or (directory and not stat.S_ISDIR(current.st_mode))
                        or (not directory and (not stat.S_ISREG(current.st_mode)
                                               or current.st_nlink != 1))):
                    raise SevenZipRuntimeError(_ERROR)
            self._budget()

    @contextmanager
    def admission(self):
        # 调用者必须先持有 execution gate；本模块从不反向获取调用层门锁。
        with _GATE:
            with self._lock:
                self.check()
                yield self
                self.check()

    def close(self):
        with _GATE:
            with self._lock:
                if self._closed:
                    return True if self._cleanup_ok else False
                self._closed, self._ready = True, False
                try:
                    if self._pending_handle is not None:
                        # append 已成功而尚未来得及清空 pending 时也只有一份所有权。
                        if (self._pending_handle not in self._handles
                                and not self._kernel.CloseHandle(self._pending_handle)):
                            raise SevenZipRuntimeError(_CLEANUP)
                        self._pending_handle = None
                    while self._handles:
                        handle = self._handles[-1]
                        if not self._kernel.CloseHandle(handle):
                            raise SevenZipRuntimeError(_CLEANUP)
                        # 成功项立刻出栈；首次失败停止，仍持有其余文件与祖先。
                        self._handles.pop()
                        for path, owned in self._paths.items():
                            if owned[0] == handle:
                                del self._paths[path]
                                break
                    return True
                except BaseException:
                    self._cleanup_ok = False
            _retain(self)
            return False

    def __exit__(self, kind, value, traceback):
        if self.close() is not True:
            raise SevenZipRuntimeError(_CLEANUP) from value


class JobLease:
    """立即归属一个 Job；只允许一次有证据的终止、归零与关闭。"""
    def __init__(self, job):
        self.handle = job
        self._kernel = None
        self._finished = False
        self._cleanup_ok = True
        self._lock = threading.RLock()

    def _api(self):
        return _kernel_api()

    @classmethod
    def create(cls):
        with _GATE:
            ensure_available()
            # 所有 Python 状态与 ABI 都先准备好，避免创建原生句柄后才寻找 owner。
            lease = cls(None)
            lease._kernel = lease._api()
            try:
                lease.handle = lease._kernel.CreateJobObjectW(None, None)
                if not _valid_handle(lease.handle):
                    lease.handle = None
                    raise SevenZipRuntimeError(_ERROR)
                return lease
            except BaseException as exc:
                if lease.finish() is not True:
                    raise SevenZipRuntimeError(_CLEANUP) from exc
                if isinstance(exc, SevenZipRuntimeError) or not isinstance(exc, Exception):
                    raise
                raise SevenZipRuntimeError(_ERROR) from None

    def finish(self):
        with self._lock:
            if self._finished:
                return True if self._cleanup_ok else False
            self._finished = True
            if self.handle is None:
                return True
            try:
                if not _valid_handle(self.handle):
                    raise SevenZipRuntimeError(_CLEANUP)
                if ctypes.sizeof(_Accounting) != 48 or _Accounting.ActiveProcesses.offset != 40:
                    raise SevenZipRuntimeError(_CLEANUP)
                if self._kernel is None:
                    self._kernel = self._api()
                deadline = time.monotonic() + _JOB_GRACE
                if not self._kernel.TerminateJobObject(self.handle, 1):
                    raise SevenZipRuntimeError(_CLEANUP)
                for _ in range(_JOB_POLLS):
                    if time.monotonic() >= deadline:
                        raise SevenZipRuntimeError(_CLEANUP)
                    accounting = _Accounting()
                    returned = wintypes.DWORD()
                    if (not self._kernel.QueryInformationJobObject(
                            self.handle, 1, ctypes.byref(accounting), ctypes.sizeof(accounting),
                            ctypes.byref(returned)) or returned.value != ctypes.sizeof(accounting)):
                        raise SevenZipRuntimeError(_CLEANUP)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise SevenZipRuntimeError(_CLEANUP)
                    if accounting.ActiveProcesses == 0:
                        if not self._kernel.CloseHandle(self.handle):
                            raise SevenZipRuntimeError(_CLEANUP)
                        self.handle = None
                        return True
                    time.sleep(min(0.01, remaining))
                raise SevenZipRuntimeError(_CLEANUP)
            except BaseException:
                self._cleanup_ok = False
        _retain(self)
        return False


class ResumeLease:
    """仅恢复本次挂起子进程的唯一线程，并保留所有辅助句柄的归属。"""
    def __init__(self, proc, *, deadline, stop_event=None):
        now = time.monotonic()
        if (not isinstance(deadline, (int, float)) or isinstance(deadline, bool)
                or deadline <= 0 or deadline > now + 1800.0 or not math.isfinite(deadline)):
            raise SevenZipRuntimeError(_ERROR)
        if stop_event is not None and not callable(getattr(stop_event, 'is_set', None)):
            raise SevenZipRuntimeError(_ERROR)
        pid = getattr(proc, 'pid', None)
        if type(pid) is not int or not 0 < pid <= 0xffffffff:
            raise SevenZipRuntimeError(_ERROR)
        self.proc, self.pid = proc, pid
        self.deadline, self.stop_event = float(deadline), stop_event
        self._lock = threading.RLock()
        self._kernel = None
        self._handles = []
        self._pending_handle = None
        self._used = False
        self._resumed = False
        self._closed = False
        self._cleanup_ok = True

    def _api(self):
        return _kernel_api()

    def _budget(self):
        if _BLOCKED.is_set():
            raise SevenZipRuntimeError(_CLEANUP)
        if time.monotonic() >= self.deadline:
            raise SevenZipRuntimeError(_ERROR)
        if self.stop_event is not None and self.stop_event.is_set() is not False:
            raise SevenZipRuntimeError(_ERROR)

    def _own_pending(self):
        if not _valid_handle(self._pending_handle):
            self._pending_handle = None
            raise SevenZipRuntimeError(_ERROR)
        self._handles.append(self._pending_handle)
        self._pending_handle = None

    def resume(self):
        with self._lock:
            if self._used or self._closed:
                raise SevenZipRuntimeError(_ERROR)
            self._used = True
        try:
            with self._lock:
                if self._closed:
                    raise SevenZipRuntimeError(_ERROR)
                self._budget()
                self._kernel = self._api()
                if ctypes.sizeof(_ThreadEntry) != 28:
                    raise SevenZipRuntimeError(_ERROR)
                self._budget()
                self._pending_handle = self._kernel.CreateToolhelp32Snapshot(4, 0)
                self._own_pending()
                snapshot = self._handles[-1]
                entry = _ThreadEntry()
                entry.dwSize = ctypes.sizeof(entry)
                found = None
                count = 0
                ctypes.set_last_error(0)
                valid = self._kernel.Thread32First(snapshot, ctypes.byref(entry))
                while valid:
                    self._budget()
                    count += 1
                    if count > _MAX_THREADS or entry.dwSize != ctypes.sizeof(entry):
                        raise SevenZipRuntimeError(_ERROR)
                    if entry.th32OwnerProcessID == self.pid:
                        if found is not None or not entry.th32ThreadID:
                            raise SevenZipRuntimeError(_ERROR)
                        found = entry.th32ThreadID
                    entry.dwSize = ctypes.sizeof(entry)
                    self._budget()
                    ctypes.set_last_error(0)
                    valid = self._kernel.Thread32Next(snapshot, ctypes.byref(entry))
                if ctypes.get_last_error() != 18 or found is None:
                    raise SevenZipRuntimeError(_ERROR)
                self._budget()
                self._pending_handle = self._kernel.OpenThread(0x802, False, found)
                self._own_pending()
                thread = self._handles[-1]
                if (self._kernel.GetProcessIdOfThread(thread) != self.pid
                        or self._kernel.GetThreadId(thread) != found):
                    raise SevenZipRuntimeError(_ERROR)
                self._budget()
                if self._kernel.ResumeThread(thread) != 1:
                    raise SevenZipRuntimeError(_ERROR)
                self._resumed = True
                self._budget()
        except BaseException as exc:
            if self.close() is not True:
                raise SevenZipRuntimeError(_CLEANUP) from exc
            if isinstance(exc, SevenZipRuntimeError) or not isinstance(exc, Exception):
                raise
            raise SevenZipRuntimeError(_ERROR) from None
        if self.close() is not True:
            raise SevenZipRuntimeError(_CLEANUP)

    def close(self):
        with self._lock:
            if self._closed:
                return True if self._cleanup_ok else False
            self._closed = True
            try:
                if self._pending_handle is not None:
                    if (self._pending_handle not in self._handles
                            and not self._kernel.CloseHandle(self._pending_handle)):
                        raise SevenZipRuntimeError(_CLEANUP)
                    self._pending_handle = None
                while self._handles:
                    if not self._kernel.CloseHandle(self._handles[-1]):
                        raise SevenZipRuntimeError(_CLEANUP)
                    self._handles.pop()
                return True
            except BaseException:
                self._cleanup_ok = False
        _retain(self)
        return False


def select(bundled):
    with Program(bundled) as program:
        return str(program.path)
