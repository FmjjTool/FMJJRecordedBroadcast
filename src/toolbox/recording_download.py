"""L5 read-only recording receipts and bounded, pinned download streams.

Only the original writer's immutable identity, size and successful-write digest
authorize a download. Hashing and transmission consume the same native-pinned
stream. Deadlines are checked around synchronous local reads, not a claim that
Windows I/O can be forcibly interrupted. Uncertain closes retain their owner.
"""
from __future__ import annotations

from dataclasses import dataclass
import errno
import hashlib
import math
import threading
import time

from archive_safety import _ArchiveInput

_CHUNK_BYTES = 65536
_RETAINED = []
_RETAIN_LOCK = threading.Lock()


class DownloadError(OSError):
    def __init__(self):
        super().__init__(errno.EPERM, "任务下载身份、期限或收尾校验失败")


@dataclass(frozen=True)
class RecordingReceipt:
    identity: tuple[int, int]
    size: int
    sha256: bytes

    def __post_init__(self):
        if (type(self.identity) is not tuple or len(self.identity) != 2
                or any(type(value) is not int or not 0 <= value < 2 ** bits
                       for value, bits in zip(self.identity, (64, 128)))
                or type(self.size) is not int or not 0 <= self.size < 2 ** 63
                or type(self.sha256) is not bytes or len(self.sha256) != 32):
            raise DownloadError()


class RecordingDownload:
    """One-use input owner; callers must strictly close after every outcome.

    ``check`` is an optional trusted lifecycle callback returning literal None.
    It is called without a manager/disk lock held by this module. The caller
    must not hold either lock while opening, hashing, reading or closing.
    """
    def __init__(self, path, receipt, *, deadline, check=None):
        if (type(receipt) is not RecordingReceipt
                or isinstance(deadline, bool) or not isinstance(deadline, (int, float))
                or not math.isfinite(deadline) or deadline <= time.monotonic()
                or check is not None and not callable(check)):
            raise DownloadError()
        self._path, self._receipt = path, receipt
        self._deadline, self._callback = float(deadline), check
        self._lock = threading.RLock()
        self._owner = self._stream = None
        self._used = self._opened = self._close_attempted = False
        self._close_ok = True
        self._read = 0

    @property
    def size(self):
        return self._receipt.size

    @property
    def deadline(self):
        return self._deadline

    def _lifecycle(self):
        if self._close_attempted or time.monotonic() >= self.deadline:
            raise DownloadError()
        if self._callback is not None and self._callback() is not None:
            raise DownloadError()

    def _check(self):
        self._lifecycle()
        if self._owner is None or self._stream is None:
            raise DownloadError()
        self._owner.check()
        self._lifecycle()

    def open(self):
        with self._lock:
            if self._used or self._close_attempted:
                raise DownloadError()
            self._used = True
            try:
                self._lifecycle()
                self._owner = _ArchiveInput(
                    self._path, max(1, self.size), allow_empty=True)
                self._stream = self._owner.open()
                self._check()
                if (self._owner.identity != self._receipt.identity
                        or self._owner.size != self.size):
                    raise DownloadError()
                digest, done = hashlib.sha256(), 0
                while done < self.size:
                    self._check()
                    expected = min(_CHUNK_BYTES, self.size - done)
                    chunk = self._stream.read(expected)
                    self._check()
                    if type(chunk) is not bytes or len(chunk) != expected:
                        raise DownloadError()
                    digest.update(chunk)
                    done += len(chunk)
                self._check()
                if self._stream.read(1) != b"" or digest.digest() != self._receipt.sha256:
                    raise DownloadError()
                self._check()
                if self._stream.seek(0) != 0:
                    raise DownloadError()
                self._check()
                self._opened = True
                return self
            except BaseException as exc:
                self.close()
                if not isinstance(exc, Exception):
                    raise
                raise DownloadError() from None

    def check(self):
        with self._lock:
            try:
                if not self._opened:
                    raise DownloadError()
                self._check()
            except Exception:
                raise DownloadError() from None

    def read(self, count):
        with self._lock:
            try:
                if (not self._opened or type(count) is not int
                        or not 0 < count <= _CHUNK_BYTES):
                    raise DownloadError()
                self._check()
                expected = min(count, self.size - self._read)
                chunk = self._stream.read(expected)
                self._check()
                if type(chunk) is not bytes or len(chunk) != expected:
                    raise DownloadError()
                self._read += len(chunk)
                return chunk
            except Exception:
                raise DownloadError() from None

    def verify_end(self):
        with self._lock:
            try:
                if not self._opened or self._read != self.size:
                    raise DownloadError()
                self._check()
                if self._stream.read(1) != b"":
                    raise DownloadError()
                self._check()
            except Exception:
                raise DownloadError() from None

    def close(self):
        with self._lock:
            if self._close_attempted:
                return self._close_ok
            self._close_attempted = True
            self._opened = False
            if self._owner is not None:
                # _ArchiveInput.open already attempts cleanup on its own
                # failure. Never retry an owner whose first close was unsure.
                if self._owner.cleanup_ok is not True:
                    self._close_ok = False
                else:
                    try:
                        self._close_ok = self._owner.close() is True
                    except BaseException:
                        self._close_ok = False
            if self._close_ok:
                self._stream = self._owner = None
            else:
                # A failed close never releases admission accounting upstream,
                # even if the OS object happens to become free later.
                with _RETAIN_LOCK:
                    _RETAINED.append(self)
            return self._close_ok
