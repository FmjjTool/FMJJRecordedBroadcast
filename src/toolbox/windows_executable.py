"""Hold a selected local Windows executable through an owned process lifetime.

The held file and ancestor handles prevent replacement and write races. They do
not authenticate a publisher, the program's behavior or its DLL dependency set.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import stat
import threading
from contextlib import contextmanager

from .recording_cover_storage import (_UnicodeString,
    _ObjectAttributes, _IoStatusBlock, _local_path)
from .subprocess_guard import ProcessError
from .windows_input_pin import WindowsReadDirectoryGuard as WindowsDirectoryGuard

_BLOCKED = threading.Event()
_RETAINED = []


def _retain(owner):
    _BLOCKED.set()
    if not any(item is owner for item in _RETAINED):
        _RETAINED.append(owner)


class WindowsExecutablePin:
    """Pin a local .exe without following directory or file reparse points."""
    def __init__(self, executable, *, allow_com=False, allow_hardlinks=False):
        if _BLOCKED.is_set():
            raise ProcessError('cleanup')
        parsed = _local_path(executable)
        suffixes = {'.exe', '.com'} if allow_com is True else {'.exe'}
        if (type(allow_com) is not bool or type(allow_hardlinks) is not bool
                or os.name != 'nt' or parsed is None
                or Path(parsed[0]).suffix.lower() not in suffixes):
            raise ProcessError('start')
        self.executable = parsed[0]
        self.directory = WindowsDirectoryGuard(str(Path(self.executable).parent))
        self.handle = None
        self._pending_handle = None
        self._close_attempted = False
        self._close_ok = False
        try:
            if not self.directory.open():
                if not self.directory.cleanup_ok or self.directory._handles:
                    raise ProcessError('cleanup')
                self._close_attempted = self._close_ok = True
                raise ProcessError('start')
            name = Path(self.executable).name
            encoded = name.encode('utf-16-le')
            buffer = ctypes.create_unicode_buffer(name)
            string = _UnicodeString(len(encoded), len(encoded) + 2,
                                    ctypes.cast(buffer, ctypes.c_void_p))
            attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes),
                self.directory._handles[-1], ctypes.pointer(string), 0x40, None, None)
            status_block, handle = _IoStatusBlock(), ctypes.c_void_p()
            api = self.directory._api
            # FILE_OPEN, read-only sharing: no write, delete or reparse traversal.
            # Keep native out-parameter storage reachable before calling.
            self._pending_handle = handle
            status = api._nt_create(ctypes.byref(handle), 0x80000000 | 0x100080,
                ctypes.byref(attributes), ctypes.byref(status_block), None, 0x80,
                1, 1, 0x40 | 0x20 | 0x200000, None, 0)
            if status < 0 or not handle.value:
                raise ProcessError('start')
            self.handle = handle.value
            self._pending_handle = None
            if api.attributes(self.handle) & (0x400 | 0x10):
                raise ProcessError('start')
            info = os.lstat(self.executable)
            if (not stat.S_ISREG(info.st_mode)
                    or (not allow_hardlinks and info.st_nlink != 1)
                    or getattr(info, 'st_file_attributes', 0) & 0x400):
                raise ProcessError('start')
        except BaseException as failure:
            pending = self._pending_handle
            if self.handle is None and pending is not None and pending.value:
                # No successful native return: do not guess whether this
                # value is eligible for close or release its ancestors.
                self._close_attempted = True
                self._retain()
                raise ProcessError('cleanup') from None
            if isinstance(failure, ProcessError) and failure.reason == 'cleanup':
                self._close_attempted = True
                self._retain()
                raise ProcessError('cleanup') from None
            try:
                closed = self.close()
            except BaseException:
                closed = False
            if not closed:
                self._retain()
                raise ProcessError('cleanup') from None
            if not isinstance(failure, Exception):
                raise
            raise ProcessError('start') from None

    def _retain(self):
        _retain(self)

    def close(self):
        if getattr(self, '_close_attempted', False):
            return getattr(self, '_close_ok', False)
        self._close_attempted = True
        self._close_ok = False
        if self.handle is not None:
            try:
                self.directory._api.close(self.handle)
                self.handle = None
            except BaseException:
                # The executable may still be held: preserve every ancestor
                # handle as well until the owner can establish cleanup.
                self._retain()
                return False
        try:
            self._close_ok = bool(self.directory.close())
        except BaseException:
            self._close_ok = False
        if not self._close_ok:
            self._retain()
        return self._close_ok


@contextmanager
def pinned_executable(executable, *, allow_com=False, allow_hardlinks=False):
    """Keep the pin if the guarded child could not prove tree cleanup."""
    if _BLOCKED.is_set():
        raise ProcessError('cleanup')
    pin = WindowsExecutablePin(executable, allow_com=allow_com,
                               allow_hardlinks=allow_hardlinks)
    retain = False
    try:
        yield pin.executable
    except ProcessError as error:
        if error.reason == 'cleanup':
            retain = True
            _retain(pin)
        raise
    finally:
        if not retain:
            try:
                closed = pin.close()
            except BaseException:
                closed = False
            if not closed:
                _retain(pin)
                raise ProcessError('cleanup') from None
