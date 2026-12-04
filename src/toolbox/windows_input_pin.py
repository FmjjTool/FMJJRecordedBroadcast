"""Hold selected local read-only inputs without following reparse points.

This fixes file identity through a consumer lifetime. It does not authenticate
the selected content, its publisher, or files the consumer may discover later.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import stat
import threading

from .recording_cover_storage import (WindowsDirectoryGuard, _WindowsApi, _UnicodeString,
    _ObjectAttributes, _IoStatusBlock, _local_path)
from .subprocess_guard import ProcessError

_BLOCKED = threading.Event()
_RETAINED = []


def _retain(owner):
    _BLOCKED.set()
    if not any(item is owner for item in _RETAINED):
        _RETAINED.append(owner)


class WindowsReadDirectoryGuard(WindowsDirectoryGuard):
    """Ancestor pin needing only read/traverse access, including the leaf.

    The storage guard's leaf also requests FILE_ADD_FILE for its staging job;
    consumers of installed read-only software must not require that write grant.
    """
    def __init__(self, path):
        super().__init__(path)
        self._close_attempted = False
        self._close_ok = False

    def open(self):
        if _BLOCKED.is_set():
            raise ProcessError('cleanup')
        if self._opened or self._closed or not self.path or os.name != 'nt':
            return False
        try:
            self._api = _WindowsApi()
            self._handles.append(self._api.open_root(self.path[:2], writable=False))
            self._check_directory(self._handles[-1])
            for component in self._components:
                self._handles.append(self._api.open_relative(self._handles[-1], component,
                                                            directory=True, writable=False))
                self._check_directory(self._handles[-1])
            self.identity = self._api.identity(self._handles[-1])
            self._opened = True
            return True
        except BaseException:
            self.close()
            return False

    def close(self):
        if self._close_attempted:
            return self._close_ok
        self._close_attempted = True
        self._closed = True
        self._opened = False
        # This guard is read-only. Never dispose unexpected storage entries.
        if self._files:
            self.cleanup_ok = False
            _retain(self)
            return False
        pending = list(self._handles)
        while pending:
            try:
                self._api.close(pending[-1])
            except BaseException:
                self.cleanup_ok = False
                self._handles = pending
                _retain(self)
                return False
            pending.pop()
        self._handles = []
        self._close_ok = bool(self.cleanup_ok)
        if not self._close_ok:
            _retain(self)
        return self._close_ok


class WindowsInputPin:
    """Pin one regular, single-link local file and its ancestor directories.

    A failed close is consumed once: retaining the owner is safer than retrying
    a raw numeric handle after the OS may have reused it.
    """
    def __init__(self, path):
        if _BLOCKED.is_set():
            raise ProcessError('cleanup')
        parsed = _local_path(path)
        if os.name != 'nt' or parsed is None:
            raise ProcessError('start')
        self.path = parsed[0]
        self.directory = WindowsReadDirectoryGuard(str(Path(self.path).parent))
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
            name = Path(self.path).name
            encoded = name.encode('utf-16-le')
            buffer = ctypes.create_unicode_buffer(name)
            string = _UnicodeString(len(encoded), len(encoded) + 2,
                                    ctypes.cast(buffer, ctypes.c_void_p))
            attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes),
                self.directory._handles[-1], ctypes.pointer(string), 0x40, None, None)
            status_block, handle = _IoStatusBlock(), ctypes.c_void_p()
            api = self.directory._api
            self._pending_handle = handle
            status = api._nt_create(ctypes.byref(handle), 0x80000000 | 0x100080,
                ctypes.byref(attributes), ctypes.byref(status_block), None, 0x80,
                1, 1, 0x40 | 0x20 | 0x200000, None, 0)
            if status < 0 or not handle.value or handle.value == ctypes.c_void_p(-1).value:
                raise ProcessError('start')
            self.handle = handle.value
            self._pending_handle = None
            if api.attributes(self.handle) & (0x400 | 0x10):
                raise ProcessError('start')
            info = os.lstat(self.path)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, 'st_file_attributes', 0) & 0x400):
                raise ProcessError('start')
        except BaseException as failure:
            pending = self._pending_handle
            if self.handle is None and pending is not None and pending.value:
                # No successful acquisition receipt: retain rather than guess
                # whether the native out-parameter may safely be closed.
                self._close_attempted = True
                self._retain()
                raise ProcessError('cleanup') from None
            if isinstance(failure, ProcessError) and failure.reason == 'cleanup':
                self._close_attempted = True
                self._retain()
                raise ProcessError('cleanup') from None
            if not self.close():
                raise ProcessError('cleanup') from None
            raise ProcessError('start') from None

    def _retain(self):
        _retain(self)

    def close(self):
        if self._close_attempted:
            return self._close_ok
        self._close_attempted = True
        if self.handle is not None:
            try:
                self.directory._api.close(self.handle)
                self.handle = None
            except BaseException:
                self._retain()
                return False
        try:
            self._close_ok = bool(self.directory.close())
        except BaseException:
            self._close_ok = False
        if not self._close_ok:
            self._retain()
        return self._close_ok
