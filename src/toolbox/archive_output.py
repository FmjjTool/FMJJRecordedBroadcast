"""L5 owner for disposable archive outputs on Windows local fixed disks.

Staging, cache comparisons, no-clobber publication and deletion use relative
handles. Only registered files are deleted; directories are never traversed
for cleanup. First cleanup failures remain sticky. Returned permanent paths
are not pinned after the operation unless publish_pinned transfers the output
directory and verified reader to a consumer owner. Disposable videos retain
read pins until their owner closes. Cooperative limits do not interrupt IO.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import hashlib
import os
from pathlib import Path
import uuid

from archive_safety import ArchiveSafetyError
from .recording_cover_storage import (WindowsDirectoryGuard, _UnicodeString,
    _ObjectAttributes, _IoStatusBlock, _INVALID_HANDLE, _valid_component)
from .recording_sidecar_output import ReadOnlyRecordingDirectory, _SidecarApi

_RETAINED = []


def _handle_digest(api, handle, stamp, check):
    digest, offset = hashlib.sha256(), 0
    while offset < stamp[1]:
        check()
        if api.file_info(handle) != stamp:
            raise ArchiveSafetyError()
        block = api.read(handle, offset, min(65536, stamp[1] - offset))
        if not block:
            raise ArchiveSafetyError()
        digest.update(block)
        offset += len(block)
    check()
    if api.file_info(handle) != stamp or api.read(handle, offset, 1):
        raise ArchiveSafetyError()
    return digest.digest()


class _ArchiveApi(_SidecarApi):
    def relative(self, parent, leaf, *, create=False, directory=False, delete=False):
        if not _valid_component(leaf):
            raise ArchiveSafetyError()
        encoded = leaf.encode('utf-16-le')
        buffer = ctypes.create_unicode_buffer(leaf)
        name = _UnicodeString(len(encoded), len(encoded) + 2, ctypes.cast(buffer, ctypes.c_void_p))
        attrs = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(name), 0x1040, None, None)
        status_block, handle = _IoStatusBlock(), ctypes.c_void_p()
        access = 0x100080 | (0x20 if directory else 1)
        if create and not directory:
            access |= 2
        if delete or (create and not directory):
            access |= 0x10000
        status = self._nt_create(ctypes.byref(handle), access, ctypes.byref(attrs),
            ctypes.byref(status_block), None, 0x10 if directory else 0x80,
            0 if create and not directory else 1, 2 if create else 1,
            0x200020 | (1 if directory else 0x40), None, 0)
        if status < 0:
            raise ctypes.WinError(self._dos_error(status))
        if handle.value in (None, _INVALID_HANDLE):
            raise ArchiveSafetyError()
        return handle.value


class _Stage:
    def __init__(self, directory, leaf, max_bytes, check):
        if type(max_bytes) is not int or not 0 < max_bytes <= 16 * 1024**3 or not callable(check):
            raise ArchiveSafetyError()
        self.directory, self.leaf = directory, leaf
        self.path = Path(directory.path) / leaf
        self.limit, self.check = max_bytes, check
        self.position = 0
        self.written_digest = hashlib.sha256()
        self.key = directory._leaf(str(self.path))[1]
        check()
        handle = directory._api.relative(directory._handles[-1], leaf, create=True)
        self.entry = {'handle': handle, 'published': False, 'delete_marked': False}
        directory._files[self.key] = self.entry
        self.identity, size = directory._api.file_info(handle)
        if size:
            raise ArchiveSafetyError()

    def tell(self):
        return self.position

    def seek(self, *args):
        raise OSError('forward-only archive output')

    def _check(self):
        self.check()
        self.directory._check_directory(self.directory._handles[-1])
        if self.key not in self.directory._files or self.entry['published']:
            raise ArchiveSafetyError()
        if self.directory._api.file_info(self.entry['handle']) != (self.identity, self.position):
            raise ArchiveSafetyError()

    def write(self, data):
        self._check()
        view = memoryview(data).cast('B')
        size = len(view)
        if self.position + size > self.limit:
            raise ArchiveSafetyError()
        while view:
            self._check()
            self.directory._api.seek(self.entry['handle'], self.position)
            block = bytes(view[:65536])
            written = self.directory._api.write(self.entry['handle'], block)
            if not 0 < written <= len(block):
                raise ArchiveSafetyError()
            self.written_digest.update(block[:written])
            self.position += written
            view = view[written:]
        return size

    def flush(self):
        self._check()
        self.directory._api.flush(self.entry['handle'])
        self._check()

    def _digest(self, handle, stamp):
        return _handle_digest(self.directory._api, handle, stamp, self._check)

    def publish(self, name, *, reuse=False):
        if not _valid_component(name) or name.casefold() == self.leaf.casefold():
            raise ArchiveSafetyError()
        self.flush()
        if not self.position:
            raise ArchiveSafetyError()
        directory, api = self.directory, self.directory._api
        if reuse:
            existing = None
            try:
                existing = api.relative(directory._handles[-1], name)
            except OSError as error:
                if getattr(error, 'winerror', None) not in {2, 3}:
                    raise
            if existing is not None:
                directory._readers.append(existing)
                try:
                    stamp = api.file_info(existing)
                    if (stamp[1] != self.position or
                            self._digest(existing, stamp) != self._digest(self.entry['handle'], (self.identity, self.position))):
                        raise ArchiveSafetyError()
                finally:
                    directory._close_reader(existing)
                return Path(directory.path) / name
        self._check()
        api.rename(self.entry['handle'], directory._handles[-1], name)
        self.entry['published'] = True
        # Retain a publication on any close failure; never roll it back by path.
        if not directory._dispose(self.key, self.entry):
            raise ArchiveSafetyError()
        return Path(directory.path) / name


    def publish_pinned(self, name, *, reuse=False):
        """Transfer this directory and a sealed publication to one consumer."""
        directory, api = self.directory, self.directory._api
        if (directory._lease is not None or not _valid_component(name) or
                name.casefold() == self.leaf.casefold()):
            raise ArchiveSafetyError()
        self.flush()
        if not self.position:
            raise ArchiveSafetyError()
        reader = None
        if reuse:
            try:
                reader = api.relative(directory._handles[-1], name)
            except OSError as error:
                if getattr(error, 'winerror', None) not in {2, 3}:
                    raise
        if reader is not None:
            directory._readers.append(reader)
            stamp = api.file_info(reader)
            if (stamp[1] != self.position or
                    self._digest(reader, stamp) != self.written_digest.digest()):
                raise ArchiveSafetyError()
        else:
            self._check()
            api.rename(self.entry['handle'], directory._handles[-1], name)
            self.entry['published'] = True
            if not directory._dispose(self.key, self.entry):
                raise ArchiveSafetyError()
            # The exclusive writer cannot share a Qt reader. Reopen relative
            # to the still-pinned directory, then verify the exact written
            # identity and digest before any consumer receives the capability.
            reader = api.relative(directory._handles[-1], name)
            directory._readers.append(reader)
            stamp = (self.identity, self.position)
            if (api.file_info(reader) != stamp or
                    _handle_digest(api, reader, stamp, self.check) != self.written_digest.digest()):
                raise ArchiveSafetyError()
        self.check()
        owner = ArchivePublishedFile(directory, Path(directory.path) / name, reader, stamp)
        directory._lease = owner
        return owner


class ArchivePublishedFile:
    """Permanent derived output; retains all pins until its consumer closes."""
    def __init__(self, directory, path, reader, stamp):
        self.directory, self.path = directory, path
        self._reader, self._stamp = reader, stamp
        self._closed = False

    def check(self):
        directory = self.directory
        if (self._closed or not directory._opened or directory._closed or
                not directory.cleanup_ok or self._reader not in directory._readers or
                directory._api.file_info(self._reader) != self._stamp):
            raise ArchiveSafetyError()
        directory._check_directory(directory._handles[-1])

    def close(self):
        self._closed = True
        ok = self.directory.close() is True
        if not ok and not any(item is self for item in _RETAINED):
            _RETAINED.append(self)
        return ok


class ArchiveOutputDirectory(WindowsDirectoryGuard):
    def __init__(self, path, *, create=False):
        super().__init__(os.fspath(path))
        self.create = create
        self._readers = []
        self._lease = None

    def open(self):
        if self._opened or self._closed:
            return False
        expected = None
        # Creation's narrower pin conflicts with an existing output owner.
        # This is only a creation hint: the same relative no-reparse walk below
        # remains mandatory for every existing directory and race outcome.
        if self.create and not os.path.isdir(self.path):
            creator = ReadOnlyRecordingDirectory(self.path, create=True)
            if not creator.open():
                raise ArchiveSafetyError()
            expected = creator.identity
            if not creator.close():
                raise ArchiveSafetyError()
        if not super().open():
            return False
        try:
            self._api = _ArchiveApi()
            if self._api._drive_type(self.path[:2] + chr(92)) != 3 or (expected is not None and self.identity != expected):
                raise ArchiveSafetyError()
            return True
        except BaseException:
            self.close()
            raise

    def _close_reader(self, handle):
        try:
            self._api.close(handle)
            self._readers.remove(handle)
        except BaseException:
            self.cleanup_ok = False
            raise

    @contextmanager
    def stage(self, max_bytes, *, check):
        if not self._opened or self._closed or self._lease is not None:
            raise ArchiveSafetyError()
        staged = _Stage(self, '.archive-' + uuid.uuid4().hex + '.part', max_bytes, check)
        try:
            yield staged
        finally:
            entry = self._files.get(staged.key)
            if entry is not None and not self._dispose(staged.key, entry):
                raise ArchiveSafetyError()

    def close(self):
        self._closed, self._opened = True, False
        for handle in list(self._readers):
            try:
                self._close_reader(handle)
            except BaseException:
                self.cleanup_ok = False
        for key, entry in list(self._files.items()):
            self._dispose(key, entry)
        # A failed child close retains its ancestor capabilities for retry.
        ok = False if self._readers or self._files else super().close()
        if not ok and not any(item is self for item in _RETAINED):
            _RETAINED.append(self)
        return ok


@contextmanager
def archive_output_directory(path, *, create=False):
    directory = ArchiveOutputDirectory(path, create=create)
    try:
        if not directory.open():
            raise ArchiveSafetyError()
        yield directory
    finally:
        if not directory.close():
            raise ArchiveSafetyError()


class ArchiveTemporaryDirectory(WindowsDirectoryGuard):
    """One disposable file, pinned for reading; close never recursively deletes."""
    def __init__(self, parent):
        self.parent = ReadOnlyRecordingDirectory(os.fspath(parent))
        self.leaf = 'replay_' + uuid.uuid4().hex
        super().__init__(str(Path(parent) / self.leaf))
        self._reader = self._owned = None
        self._cleanup_handles = []

    def _close_cleanup_handle(self, handle):
        try:
            self._api.close(handle)
            self._cleanup_handles.remove(handle)
        except BaseException:
            self.cleanup_ok = False

    def open(self):
        if self._opened or self._closed:
            return False
        try:
            if not self.parent.open():
                raise ArchiveSafetyError()
            self._api = _ArchiveApi()
            handle = self._api.relative(self.parent._handles[-1], self.leaf, create=True, directory=True)
            self._handles.append(handle)
            self._check_directory(handle)
            self.identity = self._api.identity(handle)
            self._opened = True
            return True
        except BaseException:
            self.close()
            raise

    @contextmanager
    def writer(self, name, max_bytes, *, check):
        if not self._opened or self._closed or self._owned is not None:
            raise ArchiveSafetyError()
        staged = _Stage(self, name, max_bytes, check)
        self._owned = (name, staged.identity, 0)
        yield staged
        staged.flush()
        self._owned = (name, staged.identity, staged.position)
        try:
            self._api.close(staged.entry['handle'])
        except BaseException:
            self.cleanup_ok = False
            raise
        del self._files[staged.key]
        self._reader = self._api.relative(self._handles[-1], name)
        stamp = (staged.identity, staged.position)
        if (self._api.file_info(self._reader) != stamp or
                _handle_digest(self._api, self._reader, stamp, check) != staged.written_digest.digest()):
            raise ArchiveSafetyError()
        check()

    def close(self):
        self._closed, self._opened = True, False
        for handle in list(self._cleanup_handles):
            self._close_cleanup_handle(handle)
        for key, entry in list(self._files.items()):
            if self._dispose(key, entry):
                self._owned = None
        if self._reader is not None:
            try:
                self._api.close(self._reader)
                self._reader = None
            except BaseException:
                self.cleanup_ok = False
        if self._owned is not None and self._reader is None and self._handles and not self._files:
            handle = None
            try:
                name, identity, size = self._owned
                handle = self._api.relative(self._handles[-1], name, delete=True)
                self._cleanup_handles.append(handle)
                if self._api.file_info(handle) != (identity, size):
                    raise ArchiveSafetyError()
                self._api.delete(handle)
                self._owned = None
            except BaseException:
                self.cleanup_ok = False
            finally:
                if handle is not None:
                    self._close_cleanup_handle(handle)
        for handle in list(self._cleanup_handles):
            self._close_cleanup_handle(handle)
        # A failed child close must retain the ancestor capabilities needed
        # to finish that child's cleanup on a later call. Failure stays sticky.
        while (self._handles and not self._files and self._reader is None and
               self._owned is None and not self._cleanup_handles):
            try:
                self._api.close(self._handles[-1])
                self._handles.pop()
            except BaseException:
                self.cleanup_ok = False
                break
        if self.identity is not None and not self._handles and self.parent._handles:
            handle = None
            try:
                handle = self._api.relative(self.parent._handles[-1], self.leaf, directory=True, delete=True)
                self._cleanup_handles.append(handle)
                self._check_directory(handle)
                if self._api.identity(handle) != self.identity:
                    raise ArchiveSafetyError()
                self._api.delete(handle)
                self.identity = None
            except BaseException:
                self.cleanup_ok = False
            finally:
                if handle is not None:
                    self._close_cleanup_handle(handle)
        for handle in list(self._cleanup_handles):
            self._close_cleanup_handle(handle)
        if (self.identity is None and not self._handles and not self._files and
                self._reader is None and not self._cleanup_handles):
            if not self.parent.close():
                self.cleanup_ok = False
        ok = (self.cleanup_ok and not self._files and not self._handles and
              not self._cleanup_handles and self._reader is None and self.identity is None)
        if not ok and not any(item is self for item in _RETAINED):
            _RETAINED.append(self)
        return ok
