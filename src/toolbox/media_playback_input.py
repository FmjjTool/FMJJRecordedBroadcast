"""L5 bounded random reads over the existing no-follow Windows input owner.

Only a trusted use case supplies the path and immutable receipt. No handles or
path-based fallback are exposed. Synchronous native IO is not hard-preemptible.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
import threading

from archive_safety import _ArchiveInput

CHUNK_BYTES = 65536
MAX_BYTES = 8 * 1024**3
_RETAINED = []
_RETAIN_LOCK = threading.Lock()


class PlaybackInputError(ValueError):
    def __init__(self):
        super().__init__('媒体播放源校验或收尾失败')


@dataclass(frozen=True)
class PlaybackReceipt:
    identity: tuple[int, int, int]
    size: int
    mtime_ns: int
    sha256: str

    def __post_init__(self):
        if (type(self.identity) is not tuple or len(self.identity) != 3
                or any(type(n) is not int or not 0 <= n <= 0xffffffff for n in self.identity)
                or type(self.size) is not int or not 0 < self.size <= MAX_BYTES
                or type(self.mtime_ns) is not int or self.mtime_ns < 0
                or type(self.sha256) is not str or len(self.sha256) != 64
                or any(c not in '0123456789abcdef' for c in self.sha256)):
            raise PlaybackInputError()


class MediaPlaybackInput:
    """One pinned source, serialized seek/read and strict, single close attempt.

    Offsets belong to the caller's leases, never to a shared sequential cursor.
    ``check`` is trusted lifecycle code and must return literal None. Callers
    must not hold a manager lock while calling these IO methods.
    """
    def __init__(self, path, receipt):
        if type(receipt) is not PlaybackReceipt:
            raise PlaybackInputError()
        self._path, self._receipt = path, receipt
        self._owner = self._stream = None
        self._lock = threading.RLock()
        self._used = self._opened = self._close_attempted = False
        self._close_ok = True

    @property
    def size(self):
        return self._receipt.size

    def _check(self, check):
        if self._close_attempted or not callable(check) or check() is not None:
            raise PlaybackInputError()
        if self._owner is not None:
            self._owner.check()
            info = os.fstat(self._stream.fileno())
            volume, high, low = self._receipt.identity
            # BY_HANDLE_FILE_INFORMATION's legacy NTFS file index and volume
            # serial are the same values used by W18's scan snapshots.
            if (info.st_dev & 0xffffffff != volume
                    or info.st_ino != (high << 32 | low)
                    or info.st_size != self.size
                    or info.st_mtime_ns != self._receipt.mtime_ns
                    or info.st_nlink != 1):
                raise PlaybackInputError()
        if check() is not None:
            raise PlaybackInputError()

    def open(self, check):
        with self._lock:
            if self._used or self._close_attempted:
                raise PlaybackInputError()
            self._used = True
            try:
                self._check(check)
                self._owner = _ArchiveInput(self._path, self.size)
                self._stream = self._owner.open()
                self._check(check)
                digest, count = hashlib.sha256(), 0
                while count < self.size:
                    self._check(check)
                    expected = min(CHUNK_BYTES, self.size - count)
                    data = self._stream.read(expected)
                    self._check(check)
                    if type(data) is not bytes or len(data) != expected:
                        raise PlaybackInputError()
                    digest.update(data)
                    count += len(data)
                if self._stream.read(1) != b'' or digest.hexdigest() != self._receipt.sha256:
                    raise PlaybackInputError()
                self._check(check)
                self._opened = True
                return self
            except BaseException as error:
                self.close()
                if not isinstance(error, Exception):
                    raise
                raise PlaybackInputError() from None

    def check(self, check):
        with self._lock:
            try:
                if not self._opened:
                    raise PlaybackInputError()
                self._check(check)
            except Exception:
                raise PlaybackInputError() from None

    def read_at(self, offset, count, check):
        with self._lock:
            try:
                if (not self._opened or type(offset) is not int or offset < 0
                        or type(count) is not int or not 0 < count <= CHUNK_BYTES
                        or offset + count > self.size):
                    raise PlaybackInputError()
                self._check(check)
                if self._stream.seek(offset) != offset:
                    raise PlaybackInputError()
                self._check(check)
                data = self._stream.read(count)
                self._check(check)
                if type(data) is not bytes or len(data) != count:
                    raise PlaybackInputError()
                return data
            except Exception:
                raise PlaybackInputError() from None

    def close(self):
        with self._lock:
            if self._close_attempted:
                return self._close_ok
            self._close_attempted, self._opened = True, False
            if self._owner is not None:
                if self._owner.cleanup_ok is not True:
                    self._close_ok = False
                else:
                    try:
                        self._close_ok = self._owner.close() is True
                    except BaseException:
                        self._close_ok = False
            if self._close_ok:
                self._owner = self._stream = None
            else:
                with _RETAIN_LOCK:
                    _RETAINED.append(self)
            return self._close_ok
