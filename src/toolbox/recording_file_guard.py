"""Pinned local Windows recording inputs and no-clobber package outputs.

Only this adapter owns its random temporary files. It never deletes an input
or an existing destination. FFmpeg may write the pinned temporary by pathname;
publication reacquires that exact file identity and renames it by handle.
Unsupported filesystems or ambiguous cleanup fail closed.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import errno
import os
from pathlib import Path
import uuid

from .recording_cover_storage import (
    WindowsDirectoryGuard, _WindowsApi, _UnicodeString, _ObjectAttributes,
    _IoStatusBlock, _INVALID_HANDLE, _valid_component,
)


class _StandardInfo(ctypes.Structure):
    _fields_ = [("allocated", ctypes.c_int64), ("size", ctypes.c_int64),
                ("links", ctypes.c_uint32), ("delete_pending", ctypes.c_ubyte),
                ("directory", ctypes.c_ubyte)]


class _RecordingApi(_WindowsApi):
    def __init__(self):
        super().__init__()
        self.files = set()

    def close(self, handle):
        super().close(handle)
        self.files.discard(handle)

    def open_file(self, parent, leaf, *, create=False, delete=False):
        if not _valid_component(leaf):
            raise ValueError("invalid recording filename")
        encoded = leaf.encode("utf-16-le")
        buffer = ctypes.create_unicode_buffer(leaf)
        name = _UnicodeString(len(encoded), len(encoded) + 2,
                              ctypes.cast(buffer, ctypes.c_void_p))
        attrs = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent,
                                  ctypes.pointer(name), 0x1040, None, None)
        io, handle = _IoStatusBlock(), ctypes.c_void_p()
        access = 0x100081 | (0x10002 if delete else 0)
        # The initial pin allows FFmpeg writes, but blocks replacing the name.
        # A publication handle excludes writers and is checked against that pin.
        share = 3 if create else 1
        status = self._nt_create(ctypes.byref(handle), access, ctypes.byref(attrs),
                                 ctypes.byref(io), None, 0x80, share,
                                 2 if create else 1, 0x200060, None, 0)
        if status < 0:
            raise ctypes.WinError(self._dos_error(status))
        if handle.value in (None, _INVALID_HANDLE):
            raise OSError(errno.EIO, "invalid recording file handle")
        self.files.add(handle.value)
        return handle.value

    def file_info(self, handle):
        info = _StandardInfo()
        if (not self._get_info(handle, 1, ctypes.byref(info), ctypes.sizeof(info))
                or self.attributes(handle) & 0x410 or info.directory
                or info.delete_pending or info.links != 1 or info.size < 0):
            raise OSError(errno.EPERM, "unsafe recording file")
        return self.identity(handle), info.size


class _PinnedFile:
    def __init__(self, path, identity, size):
        self.path, self.identity, self.size = path, identity, size


class _Temporary:
    def __init__(self, directory, leaf, handle):
        self.directory, self.leaf, self.handle = directory, leaf, handle
        self.path = Path(directory.path) / leaf
        self.identity, _ = directory._api.file_info(handle)
        self.published = False

    @property
    def size(self):
        if self.handle is None:
            raise OSError(errno.EBADF, "closed recording temporary")
        identity, size = self.directory._api.file_info(self.handle)
        if identity != self.identity:
            raise OSError(errno.EPERM, "changed recording temporary")
        return size

    def _release(self):
        if self.handle is not None:
            self.directory._api.close(self.handle)
            self.handle = None

    def _owned(self):
        handle = self.directory._api.open_file(
            self.directory._handles[-1], self.leaf, delete=True)
        try:
            identity, _ = self.directory._api.file_info(handle)
            if identity != self.identity:
                raise OSError(errno.EPERM, "unowned recording temporary")
            return handle
        except BaseException:
            self.directory._api.close(handle)
            raise

    def publish(self, name):
        if self.published or not _valid_component(name):
            raise ValueError("invalid recording destination")
        api = self.directory._api
        self._release()
        handle = self._owned()
        try:
            if api.file_info(handle)[1] <= 0:
                raise ValueError("empty recording package")
            api.flush(handle)
            api.rename(handle, self.directory._handles[-1], name)
            self.published = True
        finally:
            api.close(handle)
        return Path(self.directory.path) / name

    def discard(self):
        self._release()
        if self.published:
            return
        handle = self._owned()
        try:
            self.directory._api.delete(handle)
        finally:
            self.directory._api.close(handle)


class RecordingDirectory(WindowsDirectoryGuard):
    def close(self):
        for handle in list(getattr(self._api, "files", ())):
            try:
                self._api.close(handle)
            except Exception:
                self.cleanup_ok = False
        return super().close()

    def open(self):
        if not super().open():
            return False
        try:
            self._api = _RecordingApi()
            if self._api._drive_type(self.path[:2] + "\\") != 3:
                raise OSError(errno.EPERM, "nonfixed recording directory")
            return True
        except Exception:
            self.close()
            return False

    @contextmanager
    def file(self, name):
        if not self._opened or self._closed:
            raise OSError(errno.EBADF, "closed recording directory")
        handle = self._api.open_file(self._handles[-1], name)
        try:
            identity, size = self._api.file_info(handle)
            yield _PinnedFile(Path(self.path) / name, identity, size)
        finally:
            self._api.close(handle)

    @contextmanager
    def temporary(self, suffix=".mp4"):
        if (not self._opened or self._closed
                or suffix.lower() not in {".mp4", ".mkv", ".mov", ".flv", ".ts",
                                           ".m4a", ".aac", ".mp3", ".wav", ".txt"}):
            raise ValueError("invalid recording package format")
        leaf = ".recording-package-" + uuid.uuid4().hex + suffix.lower()
        handle = self._api.open_file(self._handles[-1], leaf, create=True)
        temporary = None
        try:
            temporary = _Temporary(self, leaf, handle)
            yield temporary
        finally:
            try:
                if temporary is None:
                    self._api.close(handle)
                else:
                    temporary.discard()
            except Exception:
                self.cleanup_ok = False
                raise OSError(errno.EIO, "recording temporary cleanup failed") from None


@contextmanager
def locked_directory(path):
    directory = RecordingDirectory(os.fspath(path))
    if not directory.open():
        raise OSError(errno.EPERM, "unsafe recording directory")
    try:
        yield directory
    finally:
        if not directory.close():
            raise OSError(errno.EIO, "recording directory cleanup failed")
