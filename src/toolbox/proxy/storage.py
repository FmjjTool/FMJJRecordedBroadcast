"""Bounded no-link IO for proxy-owned files; never accesses account stores."""
from __future__ import annotations

import os
from dataclasses import dataclass
from contextlib import contextmanager
import hashlib
from pathlib import Path
import secrets
import stat
import sys
import threading

from toolbox.component_trust import _checked_path, _identity

_unknown_lock = threading.RLock()
_unknown = []
_write_blocked = False


def _admit(*, write=False):
    with _unknown_lock:
        if len(_unknown) >= 4 or write and _write_blocked:
            error = StorageError("代理文件资源状态未确认，已停止后续操作")
            error.cleanup_incomplete = True
            raise error


def _unknown_resource(owner, *errors):
    global _write_blocked
    with _unknown_lock:
        _write_blocked = True
        if len(_unknown) < 4:
            _unknown.append(owner)
    error = StorageError("代理文件资源清理状态未确认，已停止后续操作")
    error.cleanup_incomplete = True
    for exc in errors:
        if exc is not None and not isinstance(exc, Exception):
            exc.cleanup_incomplete = True
            return exc
    return error


def _close_fd(fd):
    if fd is not None:
        try:
            os.close(fd)
        except BaseException as exc:
            raise _unknown_resource(("fd", fd), exc) from None


def _close_pending(fd, pending):
    try:
        _close_fd(fd)
    except BaseException as exc:
        if pending is not None and not isinstance(pending, Exception):
            pending.cleanup_incomplete = True
            raise pending from None
        raise


class StorageError(RuntimeError):
    def __init__(self, message):
        super().__init__(message)
        self.__suppress_context__ = True


@dataclass(frozen=True)
class Member:
    path: Path
    identity: tuple
    size: int
    digest: str


def member_budget(root, addition: int, *, max_entries=32, max_bytes=64 * 1024 * 1024):
    """Bound retained encrypted members, including unreferenced crash remnants."""
    root = checked(root, directory=True)
    count = total = 0
    try:
        entries = os.scandir(root)
    except FileNotFoundError:
        if root.exists():
            raise StorageError("代理配置成员目录身份发生变化，已停止保存") from None
        entries = None
    try:
        if entries is not None:
            with entries:
                for entry in entries:
                    count += 1
                    if count >= max_entries:
                        raise StorageError("代理配置保留成员数量已达上限，请保留原文件并检查后重试")
                    info = checked(root / entry.name).lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise StorageError("代理配置成员路径不安全，已停止保存")
                    total += info.st_size
                    if total + addition > max_bytes:
                        raise StorageError("代理配置保留成员大小已达上限，已停止保存")
    except OSError:
        raise StorageError("代理配置成员目录读取期间发生变化，已停止保存") from None
    if not 0 < addition <= max_bytes or total + addition > max_bytes:
        raise StorageError("代理配置保留成员大小已达上限，已停止保存")


def _temporary_budget(root, addition):
    """Count crash-left commit stages without opening or deleting them."""
    total = count = 0
    with os.scandir(root) as entries:
        for index, entry in enumerate(entries, 1):
            if index > 4096:
                raise StorageError("代理配置目录数量超过上限，已停止保存")
            if not entry.name.startswith(".proxy-") or not entry.name.endswith(".tmp"):
                continue
            info = checked(Path(root) / entry.name).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise StorageError("代理配置临时成员不安全，已停止保存")
            count += 1
            total += info.st_size
            if count >= 32 or total + addition > 2 * 1024 * 1024:
                raise StorageError("代理配置临时成员保留量已达上限，请保留原文件并检查后重试")


def create_member(path, data: bytes, limit: int) -> Member:
    """Exclusive encrypted-member create; never replaces an existing member."""
    with _unknown_lock:
        _admit(write=True)
        if type(data) is not bytes or not 0 < len(data) <= limit:
            raise StorageError("代理配置超过大小上限，已停止保存")
        path = checked(path)
        checked(path.parent, directory=True).mkdir(parents=True, exist_ok=True)
        owned = None
        raw_fd = None
        created = False
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            raw_fd = os.open(path, flags, 0o600)
            created = True
            # Capture the file identity before handing the descriptor to a buffered
            # wrapper.  If fstat itself fails, the path cannot be safely deleted by
            # name, so the caller must fail closed with cleanup state unknown.
            info = os.fstat(raw_fd)
            owned = Member(path, (info.st_dev, info.st_ino), len(data), hashlib.sha256(data).hexdigest())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise StorageError("代理配置成员身份不合法，已停止保存")
            # Keep ownership of the raw descriptor explicit.  A fdopen failure
            # therefore cannot leak the O_EXCL-created file descriptor.
            with os.fdopen(raw_fd, "wb", closefd=False) as stream:
                if stream.write(data) != len(data):
                    raise StorageError("代理配置成员未完整保存，已停止提交")
                stream.flush()
                os.fsync(raw_fd)
            closing, raw_fd = raw_fd, None
            _close_fd(closing)
            verify_member(owned, limit)
            return owned
        except BaseException as exc:
            failures, unknown = [], []
            if raw_fd is not None:
                try:
                    closing, raw_fd = raw_fd, None
                    _close_fd(closing)
                except BaseException as cleanup:
                    failures.append(cleanup)
                    unknown.append(("fd", closing))
            if owned is not None:
                try:
                    discard_member(owned)
                except BaseException as cleanup:
                    failures.append(cleanup)
                    unknown.append(("member", owned))
            elif created:
                # The file exists but no trusted identity was captured.  Never
                # unlink by pathname; preserve the orphan and block future writes.
                unknown.append(("unidentified", path))
            if unknown:
                raise _unknown_resource({"operation": "create", "unknown": unknown}, exc, *failures) from None
            if not isinstance(exc, Exception):
                raise
            raise StorageError("代理配置成员无法安全保存，提交记录未发布") from None


def verify_member(member: Member, limit: int) -> bytes:
    if isinstance(member, _MemberLease):
        return member.verify(limit)
    data = read(member.path, limit)
    info = checked(member.path).lstat()
    if ((info.st_dev, info.st_ino) != member.identity or len(data) != member.size
            or hashlib.sha256(data).hexdigest() != member.digest):
        raise StorageError("代理配置成员校验失败，已停止操作")
    return data


def discard_member(member: Member):
    """Delete only this failed operation's file ID through the exclusive handle."""
    with _unknown_lock:
        if isinstance(member, _MemberLease):
            return member.discard()
        _admit(write=True)
        import ctypes
        from ctypes import wintypes as w
        import msvcrt
        from .configuration_gate import _Native
        path = checked(member.path)
        native = _Native()
        handle = native.k.CreateFileW(str(path), 0x10080, 0, None, 3, 0x02200000, None)
        native.require(handle not in (None, ctypes.c_void_p(-1).value))
        fd = None
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
            handle = None  # Ownership passed to the CRT descriptor.
            info = os.fstat(fd)
            native.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                           and (info.st_dev, info.st_ino) == member.identity)
            delete = native.k.SetFileInformationByHandle
            delete.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
            delete.restype = w.BOOL
            value = w.BOOL(True)
            native.require(delete(msvcrt.get_osfhandle(fd), 4, ctypes.byref(value), ctypes.sizeof(value)))
        finally:
            if fd is not None:
                closing, fd = fd, None
                _close_fd(closing)
            elif handle is not None:
                closing, handle = handle, None
                try:
                    native.close(closing)
                except BaseException as exc:
                    raise _unknown_resource(("native", closing, native), exc) from None


def checked(path, *, directory=False) -> Path:
    try:
        path = Path(path)
        if directory:
            # The common verifier checks every ancestor, including this folder.
            _checked_path(path / ".proxy-boundary")
            return path.absolute()
        return _checked_path(path)
    except Exception:
        raise StorageError("代理文件路径不安全，已停止操作") from None


def read(path, limit: int) -> bytes:
    with _unknown_lock:
        _admit()
        descriptor = None
        try:
            path = checked(path)
            before = path.lstat()
            if before.st_size > limit:
                raise StorageError("代理配置超过大小上限，已停止操作")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags)
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                opened = os.fstat(stream.fileno())
                if (_identity(opened) != _identity(before) or not stat.S_ISREG(opened.st_mode)
                        or opened.st_nlink != 1):
                    raise StorageError("代理文件读取期间发生变化，已停止操作")
                data = stream.read(limit + 1)
                after = os.fstat(stream.fileno())
            closing, descriptor = descriptor, None
            _close_fd(closing)
            checked(path)
            if (len(data) > limit or _identity(before) != _identity(after)
                    or _identity(before) != _identity(path.lstat())):
                raise StorageError("代理文件读取期间发生变化，已停止操作")
            return data
        except FileNotFoundError:
            raise
        except StorageError:
            raise
        except Exception:
            raise StorageError("代理文件无法安全读取，已停止操作") from None
        finally:
            pending = sys.exception()
            if descriptor is not None:
                closing, descriptor = descriptor, None
                _close_pending(closing, pending)


def write(path, data: bytes, limit: int) -> Path:
    """Publish the verified stage through its retained handle, without a reopen gap."""
    with _unknown_lock:
        import ctypes
        from ctypes import wintypes as w
        import msvcrt
        from .configuration_gate import _Native, _Security
        temporary = owned = native = handle = fd = None
        published = False
        publish_attempted = False
        try:
            _admit(write=True)
            if not isinstance(data, bytes) or len(data) > limit:
                raise StorageError("代理配置超过大小上限，已停止操作")
            path = checked(path)
            checked(path.parent, directory=True).mkdir(parents=True, exist_ok=True)
            checked(path)
            _temporary_budget(path.parent, len(data))
            native = _Native()
            descriptor = ctypes.c_void_p()
            try:
                native.require(native.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    f"O:{native.sid}D:P(A;;FA;;;{native.sid})(A;;FA;;;SY)", 1, ctypes.byref(descriptor), None))
                security = _Security(ctypes.sizeof(_Security), descriptor.value, False)
                temporary = path.parent / (".proxy-" + secrets.token_hex(16) + ".tmp")
                handle = native.k.CreateFileW(str(temporary), 0xc0030000, 1, ctypes.byref(security), 1, 0x02200000, None)
                native.require(handle not in (None, ctypes.c_void_p(-1).value))
            finally:
                native.free(descriptor)
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
            handle = None
            info = os.fstat(fd)
            owned = Member(temporary, (info.st_dev, info.st_ino), len(data), hashlib.sha256(data).hexdigest())
            native.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            native.verify_acl(msvcrt.get_osfhandle(fd), object_type=1)
            offset = 0
            while offset < len(data):
                done = os.write(fd, data[offset:offset + 262144])
                native.require(0 < done <= min(262144, len(data) - offset))
                offset += done
            os.fsync(fd)
            os.lseek(fd, 0, os.SEEK_SET)
            native.require(os.read(fd, limit + 1) == data)
            checked(path)
            class Rename(ctypes.Structure):
                _fields_ = [("replace", w.BOOL), ("root", w.HANDLE), ("length", w.DWORD),
                            ("name", w.WCHAR * (len(str(path)) + 1))]
            rename = Rename(True, None, len(str(path).encode("utf-16-le")), str(path))
            publish = native.k.SetFileInformationByHandle
            publish.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
            publish.restype = w.BOOL
            publish_attempted = True
            native.require(publish(msvcrt.get_osfhandle(fd), 3, ctypes.byref(rename), ctypes.sizeof(rename)))
            published = True
            # Close failure after this point means published-but-unknown; the caller
            # verifies the one commit record and must never discard the new member.
            return path
        except StorageError:
            raise
        except Exception:
            raise StorageError("代理文件保存状态未确认，请检查后重试") from None
        finally:
            pending = sys.exception()
            failures, unknown = [], []
            if fd is not None:
                try:
                    if not published and not publish_attempted:
                        delete = native.k.SetFileInformationByHandle
                        delete.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
                        delete.restype = w.BOOL
                        value = w.BOOL(True)
                        native.require(delete(msvcrt.get_osfhandle(fd), 4, ctypes.byref(value), ctypes.sizeof(value)))
                except BaseException as cleanup:
                    failures.append(cleanup)
                    unknown.append(("stage-delete", temporary, fd, native))
                try:
                    closing, fd = fd, None
                    _close_fd(closing)
                except BaseException as cleanup:
                    failures.append(cleanup)
                    unknown.append(("fd", closing))
            elif handle is not None and native is not None:
                try:
                    closing, handle = handle, None
                    native.close(closing)
                    if temporary is not None:
                        unknown.append(("unidentified-stage", temporary))
                except BaseException as cleanup:
                    failures.append(cleanup)
                    unknown.append(("handle", closing, native))
            if unknown:
                raise _unknown_resource({"operation": "write", "unknown": unknown}, pending, *failures) from None


class _MemberLease:
    """One CREATE_NEW object, held fixed until its config commit exits."""
    def __init__(self, receipt, native, fd):
        self.receipt = receipt
        self.native = native
        self.fd = fd
        self.discarded = False

    @property
    def path(self):
        return self.receipt.path

    @property
    def identity(self):
        return self.receipt.identity

    @property
    def size(self):
        return self.receipt.size

    @property
    def digest(self):
        return self.receipt.digest

    def _identity(self):
        if self.fd is None or self.discarded:
            raise StorageError("代理配置成员租约已结束，已停止操作")
        info = os.fstat(self.fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (info.st_dev, info.st_ino) != self.identity):
            raise StorageError("代理配置成员身份校验失败，已停止操作")
        return info

    def verify(self, limit):
        import msvcrt
        before = self._identity()
        self.native.verify_acl(msvcrt.get_osfhandle(self.fd), object_type=1)
        if before.st_size != self.size or not 0 < self.size <= limit:
            raise StorageError("代理配置成员大小校验失败，已停止操作")
        os.lseek(self.fd, 0, os.SEEK_SET)
        chunks, total = [], 0
        while total <= limit:
            chunk = os.read(self.fd, min(262144, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
        after = self._identity()
        named = checked(self.path).lstat()
        if (_identity(before) != _identity(after) or _identity(after) != _identity(named)
                or len(data) != self.size or hashlib.sha256(data).hexdigest() != self.digest):
            raise StorageError("代理配置成员完整性校验失败，已停止操作")
        return data

    def discard(self):
        import ctypes
        from ctypes import wintypes as w
        import msvcrt
        self._identity()
        delete = self.native.k.SetFileInformationByHandle
        delete.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        delete.restype = w.BOOL
        value = w.BOOL(True)
        try:
            self.native.require(delete(msvcrt.get_osfhandle(self.fd), 4, ctypes.byref(value), ctypes.sizeof(value)))
        except BaseException as exc:
            raise _unknown_resource(("member-delete", self, self.fd), exc) from None
        self.discarded = True

    def close(self):
        fd, self.fd = self.fd, None
        if fd is not None:
            try:
                _close_fd(fd)
            except BaseException as exc:
                error = _unknown_resource(("member", self, fd), exc)
                raise error from None


@contextmanager
def lease_member(path, data: bytes, limit: int):
    """Private member create/verify, without releasing its write/delete exclusion.

    The configuration owner holds its directory gate around this context. The
    original Member receipt/create_member API stays available for closed files.
    """
    with _unknown_lock:
        import ctypes
        from .configuration_gate import _Native, _Security
        import msvcrt
        _admit(write=True)
        if type(data) is not bytes or not 0 < len(data) <= limit:
            raise StorageError("代理配置超过大小上限，已停止保存")
        path = checked(path)
        checked(path.parent, directory=True).mkdir(parents=True, exist_ok=True)
        native = handle = fd = held = None
        created = False
        try:
            native = _Native()
            descriptor = ctypes.c_void_p()
            try:
                native.require(native.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    f"O:{native.sid}D:P(A;;FA;;;{native.sid})(A;;FA;;;SY)", 1, ctypes.byref(descriptor), None))
                security = _Security(ctypes.sizeof(_Security), descriptor.value, False)
                handle = native.k.CreateFileW(str(path), 0xc0030000, 1, ctypes.byref(security), 1, 0x02200000, None)
                if handle in (None, ctypes.c_void_p(-1).value):
                    handle = None
                    native.require(False)
                created = True
            finally:
                native.free(descriptor)
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
            handle = None
            info = os.fstat(fd)
            receipt = Member(path, (info.st_dev, info.st_ino), len(data), hashlib.sha256(data).hexdigest())
            held = _MemberLease(receipt, native, fd)
            held._identity()
            native.verify_acl(msvcrt.get_osfhandle(fd), object_type=1)
            with os.fdopen(fd, "w+b", closefd=False) as stream:
                if stream.write(data) != len(data):
                    raise StorageError("代理配置成员未完整保存，已停止提交")
                stream.flush()
                os.fsync(fd)
            verify_member(held, limit)
        except BaseException as exc:
            failures, unknown = [], []
            if held is not None:
                try:
                    held.discard()
                except BaseException as cleanup:
                    failures.append(cleanup)
                    unknown.append(("member", held, held.fd))
            elif created:
                unknown.append(("unidentified", path))
            closing = None
            closing_kind = "fd"
            try:
                if held is not None:
                    closing = held.fd
                    held.close()
                elif fd is not None:
                    closing, fd = fd, None
                    _close_fd(closing)
                elif handle is not None and native is not None:
                    closing_kind = "handle"
                    closing, handle = handle, None
                    native.close(closing)
            except BaseException as cleanup:
                failures.append(cleanup)
                unknown.append((closing_kind, closing, native))
            if unknown:
                raise _unknown_resource({"operation": "lease", "unknown": unknown}, exc, *failures) from None
            if not isinstance(exc, Exception):
                raise
            raise StorageError("代理配置成员无法安全保存，提交记录未发布") from None
        try:
            yield held
        finally:
            pending = sys.exception()
            try:
                held.close()
            except BaseException:
                if pending is not None and not isinstance(pending, Exception):
                    pending.cleanup_incomplete = True
                    raise pending from None
                raise
