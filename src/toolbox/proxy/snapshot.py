"""Windows-owned immutable snapshots and bounded future-owned crash recovery.

Owner: this module; schema-1 derived namespace/receipts via snapshot_ledger.
Only current-process registered snapshots are readable for launch/control.
Recovery deletes only future-owned, identity-proven objects with no live owner
or reader. Historical root runtimes remain untouched and block new admission.
Incomplete bootstrap/identity records fail closed. No same-user isolation or
power-loss durability claim. Free, exclusively leased slots can reuse a bounded
inactive metadata bank; unknown/torn banks never fall back to an older state.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes as w
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import secrets
import sys
import threading

from . import launch_guard, settings, snapshot_ledger, snapshot_native, storage

_LIMIT = 8 * 1024 * 1024
_MAX_DIRECTORY_ENTRIES = 4096
_MESSAGE = "代理运行快照保护或校验失败，已停止操作"
_CLEANUP = "代理运行快照清理状态未确认，已阻止新的启动，请检查本次操作状态"
_owned = {}
_lock = threading.RLock()
_blocked = False
_uncertain_leases = []
_uncertain_native = []


class SnapshotError(RuntimeError):
    def __init__(self, message=_MESSAGE, *, cleanup_incomplete=False):
        super().__init__(message)
        self.cleanup_incomplete = cleanup_incomplete


class _Info(ctypes.Structure):
    _fields_ = [("attributes", w.DWORD), ("created", w.FILETIME),
                ("accessed", w.FILETIME), ("written", w.FILETIME),
                ("volume", w.DWORD), ("size_high", w.DWORD), ("size_low", w.DWORD),
                ("links", w.DWORD), ("index_high", w.DWORD), ("index_low", w.DWORD)]


class _Security(ctypes.Structure):
    _fields_ = [("length", w.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", w.BOOL)]


class _Native:
    def __init__(self):
        self._close_receipts = {}
        self._free_receipts = {}
        self._live_handles = set()
        if sys.platform != "win32":
            raise SnapshotError()
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.a = ctypes.WinDLL("advapi32", use_last_error=True)
        pointer = ctypes.c_void_p
        pp = ctypes.POINTER(pointer)
        self._bind(self.k, "CreateFileW", [w.LPCWSTR, w.DWORD, w.DWORD, pointer, w.DWORD, w.DWORD, w.HANDLE], w.HANDLE)
        self._bind(self.k, "CreateMutexW", [pointer, w.BOOL, w.LPCWSTR], w.HANDLE)
        self._bind(self.k, "WaitForSingleObject", [w.HANDLE, w.DWORD], w.DWORD)
        self._bind(self.k, "ReleaseMutex", [w.HANDLE], w.BOOL)
        self._bind(self.k, "CloseHandle", [w.HANDLE], w.BOOL)
        self._bind(self.k, "LocalFree", [pointer], pointer)
        self._bind(self.k, "GetCurrentProcess", [], w.HANDLE)
        self._bind(self.k, "GetDriveTypeW", [w.LPCWSTR], w.UINT)
        self._bind(self.k, "GetFileType", [w.HANDLE], w.DWORD)
        self._bind(self.k, "GetFileInformationByHandle", [w.HANDLE, ctypes.POINTER(_Info)], w.BOOL)
        self._bind(self.k, "GetFinalPathNameByHandleW", [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD], w.DWORD)
        self._bind(self.k, "WriteFile", [w.HANDLE, pointer, w.DWORD, ctypes.POINTER(w.DWORD), pointer], w.BOOL)
        self._bind(self.k, "ReadFile", [w.HANDLE, pointer, w.DWORD, ctypes.POINTER(w.DWORD), pointer], w.BOOL)
        self._bind(self.k, "FlushFileBuffers", [w.HANDLE], w.BOOL)
        self._bind(self.k, "SetFilePointerEx", [w.HANDLE, ctypes.c_longlong, pointer, w.DWORD], w.BOOL)
        self._bind(self.k, "SetFileInformationByHandle", [w.HANDLE, ctypes.c_int, pointer, w.DWORD], w.BOOL)
        self._bind(self.a, "OpenProcessToken", [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)], w.BOOL)
        self._bind(self.a, "GetTokenInformation", [w.HANDLE, ctypes.c_int, pointer, w.DWORD, ctypes.POINTER(w.DWORD)], w.BOOL)
        self._bind(self.a, "ConvertSidToStringSidW", [pointer, pp], w.BOOL)
        self._bind(self.a, "ConvertStringSecurityDescriptorToSecurityDescriptorW", [w.LPCWSTR, w.DWORD, pp, pointer], w.BOOL)
        self._bind(self.a, "GetSecurityInfo", [w.HANDLE, ctypes.c_int, w.DWORD, pp, pp, pp, pp, pp], w.DWORD)
        self._bind(self.a, "GetSecurityDescriptorControl", [pointer, ctypes.POINTER(w.WORD), ctypes.POINTER(w.DWORD)], w.BOOL)
        self._bind(self.a, "GetAclInformation", [pointer, pointer, w.DWORD, ctypes.c_int], w.BOOL)
        self._bind(self.a, "GetAce", [pointer, w.DWORD, pp], w.BOOL)
        self.sid = self._user()

    @staticmethod
    def _bind(dll, name, args, result):
        function = getattr(dll, name)
        function.argtypes, function.restype = args, result

    def free(self, pointer):
        if not pointer:
            return
        value = ctypes.cast(pointer, ctypes.c_void_p).value
        receipts = self.__dict__.setdefault("_free_receipts", {})
        if value in receipts:
            raise SnapshotError(_CLEANUP, cleanup_incomplete=True)
        receipts[value] = "unknown"
        try:
            if self.k.LocalFree(pointer) is not None:
                raise SnapshotError(_CLEANUP, cleanup_incomplete=True)
            receipts.pop(value, None)
        except BaseException as exc:
            self._quarantine(exc)
            raise

    def close(self, handle):
        if handle is None:
            return
        value = handle.value if hasattr(handle, "value") else handle
        receipts = self.__dict__.setdefault("_close_receipts", {})
        if receipts.get(value) == "closed":
            return
        if value in receipts:
            raise SnapshotError(_CLEANUP, cleanup_incomplete=True)
        receipts[value] = "unknown"
        self.__dict__.setdefault("_live_handles", set()).discard(value)
        try:
            if not self.k.CloseHandle(handle):
                raise SnapshotError(_CLEANUP, cleanup_incomplete=True)
            receipts[value] = "closed"
        except BaseException as exc:
            self._quarantine(exc)
            raise

    def _quarantine(self, exc):
        global _blocked
        _blocked = True
        if self not in _uncertain_native:
            _uncertain_native.append(self)
        exc.cleanup_incomplete = True

    def adopt(self, handle):
        value = handle.value if hasattr(handle, "value") else handle
        receipts = self.__dict__.setdefault("_close_receipts", {})
        if receipts.get(value) == "unknown":
            raise SnapshotError(_CLEANUP, cleanup_incomplete=True)
        receipts.pop(value, None)
        self.__dict__.setdefault("_live_handles", set()).add(value)
        return handle

    def _sid(self, pointer):
        value = ctypes.c_void_p()
        try:
            if not pointer or not self.a.ConvertSidToStringSidW(pointer, ctypes.byref(value)):
                raise SnapshotError()
            return ctypes.wstring_at(value)
        finally:
            self.free(value)

    def _user(self):
        token, needed = w.HANDLE(), w.DWORD()
        if not self.a.OpenProcessToken(self.k.GetCurrentProcess(), 8, ctypes.byref(token)):
            raise SnapshotError()
        try:
            self.a.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
            if not 0 < needed.value <= 65536:
                raise SnapshotError()
            buffer = ctypes.create_string_buffer(needed.value)
            if not self.a.GetTokenInformation(token, 1, buffer, len(buffer), ctypes.byref(needed)):
                raise SnapshotError()
            return self._sid(ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0])
        finally:
            self.close(token)

    def security(self, handle, object_type=1):
        owner, acl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
        try:
            if self.a.GetSecurityInfo(handle, object_type, 5, ctypes.byref(owner), None,
                                      ctypes.byref(acl), None, ctypes.byref(descriptor)):
                raise SnapshotError()
            control, revision = w.WORD(), w.DWORD()
            sizes = (w.DWORD * 3)()
            if (not acl or self._sid(owner) != self.sid
                    or not self.a.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision))
                    or not control.value & 0x1000
                    or not self.a.GetAclInformation(acl, sizes, ctypes.sizeof(sizes), 2)
                    or sizes[0] != 2 or not 8 <= sizes[1] <= 4096):
                raise SnapshotError()
            principals = set()
            for index in range(2):
                ace = ctypes.c_void_p()
                if not self.a.GetAce(acl, index, ctypes.byref(ace)) or not ace:
                    raise SnapshotError()
                header = (ctypes.c_ubyte * 4).from_address(ace.value)
                length = int.from_bytes(bytes(header[2:4]), "little")
                access = 0x1f0001 if object_type == 6 else 0x1f01ff
                if (header[0] or header[1] or not 16 <= length <= 1024
                        or ctypes.c_uint32.from_address(ace.value + 4).value != access):
                    raise SnapshotError()
                principals.add(self._sid(ace.value + 8))
            if principals != {self.sid, "S-1-5-18"}:
                raise SnapshotError()
        finally:
            self.free(descriptor)

    def create_gate(self, root):
        descriptor, handle = ctypes.c_void_p(), None
        try:
            sddl = f"O:{self.sid}D:P(A;;FA;;;{self.sid})(A;;FA;;;SY)"
            if not self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    sddl, 1, ctypes.byref(descriptor), None):
                raise SnapshotError()
            name = "Global\\FMJJ.ProxySnapshot." + hashlib.sha256(
                os.path.normcase(str(root)).encode("utf-8")).hexdigest()
            attributes = _Security(ctypes.sizeof(_Security), descriptor.value, False)
            handle = self.k.CreateMutexW(ctypes.byref(attributes), False, name)
            if handle is not None:
                self.adopt(handle)
        finally:
            pending = sys.exception()
            try:
                self.free(descriptor)
            except BaseException as failure:
                failures = [failure]
                if handle is not None:
                    try:
                        self.close(handle)
                    except BaseException as cleanup:
                        failures.append(cleanup)
                selected = next((error for error in (pending, *failures)
                                 if error is not None and not isinstance(error, Exception)), failure)
                self._quarantine(selected)
                raise selected from None
        if handle is None:
            raise SnapshotError()
        try:
            # CreateMutexW ignores the supplied ACL when the named object exists.
            self.security(handle, object_type=6)
            if self.k.WaitForSingleObject(handle, 0) not in (0, 0x80):
                raise SnapshotError()
            return handle
        except BaseException as primary:
            try:
                self.close(handle)
            except BaseException as cleanup:
                selected = primary if not isinstance(primary, Exception) else cleanup
                self._quarantine(selected)
                raise selected from None
            raise

    def open(self, path, access, share, *, new=False, attributes=None):
        handle = self.k.CreateFileW(str(path), access, share, attributes,
                                    1 if new else 3, 0x02200000, None)
        if handle in (None, ctypes.c_void_p(-1).value):
            raise SnapshotError()
        return self.adopt(handle)

    def info(self, handle, path, *, directory=False):
        info = _Info()
        if (not self.k.GetFileInformationByHandle(handle, ctypes.byref(info))
                or self.k.GetFileType(handle) != 1 or info.attributes & 0x400
                or bool(info.attributes & 0x10) != directory
                or not (info.index_high or info.index_low)
                or not directory and info.links != 1):
            raise SnapshotError()
        buffer = ctypes.create_unicode_buffer(4097)
        length = self.k.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        actual = buffer.value
        if actual.startswith("\\\\?\\"):
            actual = actual[4:]
        if (not 0 < length < len(buffer)
                or os.path.normcase(os.path.normpath(actual)) != os.path.normcase(str(path))):
            raise SnapshotError()
        return (info.volume, info.index_high, info.index_low), (info.size_high << 32) | info.size_low

    def delete(self, handle):
        value = w.BOOL(True)
        if not self.k.SetFileInformationByHandle(handle, 4, ctypes.byref(value), ctypes.sizeof(value)):
            raise SnapshotError(_CLEANUP, cleanup_incomplete=True)


class _Snapshot:
    def __init__(self, path, data, *, receipt=None, slot=None, lease=None):
        self.native = _Native()
        self.path, self.size = path, len(data)
        self.digest = hashlib.sha256(data).digest()
        self.handle, self.identity = None, None
        self.directories = []
        self.writer = False
        self.created = False
        self.failed = False
        self.receipt, self.slot, self.lease = receipt, slot, lease

    def write(self, data, identify=None):
        n = self.native
        if n.k.GetDriveTypeW(self.path.anchor) != 3:
            raise SnapshotError()
        for parent in reversed(self.path.parents):
            handle = n.open(parent, 0x81, 3)
            self.directories.append(handle)
            n.info(handle, parent, directory=True)
        descriptor = ctypes.c_void_p()
        try:
            sddl = f"O:{n.sid}D:P(A;;FA;;;{n.sid})(A;;FA;;;SY)"
            if not n.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
                raise SnapshotError()
            attributes = _Security(ctypes.sizeof(_Security), descriptor.value, False)
            # Retain this same handle from CREATE_NEW through the full session.
            # No close/reopen gap in which a writable mapping could be planted.
            # Go's normal reader shares READ|WRITE; DELETE access is not held.
            if self.receipt is None:
                raise SnapshotError()
            self.handle = snapshot_native.create(n, self.path, self.receipt)
            self.created = True
            self.writer = True
        finally:
            n.free(descriptor)
        self.identity, _ = n.info(self.handle, self.path)
        n.security(self.handle)  # No plaintext until the actual file ACL is verified.
        if identify is None:
            raise SnapshotError()
        identify(self.identity)  # Durable identity precedes the first payload byte.
        buffer = ctypes.create_string_buffer(data, len(data))
        try:
            offset = 0
            while offset < len(data):
                done = w.DWORD()
                count = min(262144, len(data) - offset)
                if (not n.k.WriteFile(self.handle, ctypes.byref(buffer, offset), count, ctypes.byref(done), None)
                        or not 0 < done.value <= count):
                    raise SnapshotError()
                offset += done.value
            if not n.k.FlushFileBuffers(self.handle):
                raise SnapshotError()
        finally:
            ctypes.memset(buffer, 0, len(buffer))
        self.writer = False
        self.verify()

    def verify(self, *, handle=None):
        handle = self.handle if handle is None else handle
        if self.failed or self.writer or handle is None:
            raise SnapshotError()
        n = self.native
        identity, size = n.info(handle, self.path)
        if identity != self.identity or size != self.size:
            raise SnapshotError()
        n.security(handle)
        if snapshot_native.encode(snapshot_native.receipt(n, handle)) != snapshot_native.encode(self.receipt):
            raise SnapshotError()
        if not n.k.SetFilePointerEx(handle, 0, None, 0):
            raise SnapshotError()
        buffer = ctypes.create_string_buffer(262144)
        digest, total = hashlib.sha256(), 0
        try:
            while True:
                done = w.DWORD()
                if not n.k.ReadFile(handle, buffer, len(buffer), ctypes.byref(done), None):
                    raise SnapshotError()
                if done.value > len(buffer) or total + done.value > self.size:
                    raise SnapshotError()
                if not done.value:
                    break
                digest.update(memoryview(buffer).cast("B")[:done.value])
                total += done.value
        finally:
            ctypes.memset(buffer, 0, len(buffer))
        if total != self.size or digest.digest() != self.digest:
            raise SnapshotError()

    def close(self):
        if self.failed:
            raise SnapshotError(_CLEANUP, cleanup_incomplete=True)
        n = self.native
        try:
            handle, self.handle = self.handle, None
            n.close(handle)
            if self.created:
                if self.identity is None:
                    raise SnapshotError()
                else:
                    # Never unlink a name after unlocking it. Reopen without
                    # following reparse points, check the original file ID and
                    # exact private ACL, then mark that handle for deletion.
                    deletion = n.open(self.path, 0x80030000, 0)
                    try:
                        identity, _ = n.info(deletion, self.path)
                        if identity != self.identity:
                            raise SnapshotError()
                        n.security(deletion)
                        self.verify(handle=deletion)
                        n.delete(deletion)
                    finally:
                        n.close(deletion)
        except BaseException as exc:
            self.failed = True
            if not isinstance(exc, Exception):
                exc.cleanup_incomplete = True
                raise
            raise SnapshotError(_CLEANUP, cleanup_incomplete=True) from None
        finally:
            pending = sys.exception()
            release_failed = False
            failure = None
            while self.directories:
                handle = self.directories.pop()
                try:
                    n.close(handle)
                except BaseException as exc:
                    release_failed = True
                    if failure is None or not isinstance(exc, Exception):
                        failure = exc
            if release_failed:
                self.failed = True
                if pending is not None and not isinstance(pending, Exception):
                    pending.cleanup_incomplete = True
                    raise pending
                if failure is not None and not isinstance(failure, Exception):
                    failure.cleanup_incomplete = True
                    raise failure
                raise SnapshotError(_CLEANUP, cleanup_incomplete=True) from None


@contextmanager
def _directory_gate(root):
    native = _Native()
    handle = native.create_gate(root)
    try:
        yield
    finally:
        try:
            if not native.k.ReleaseMutex(handle):
                raise SnapshotError(_CLEANUP, cleanup_incomplete=True)
        finally:
            native.close(handle)


def _path_key(path):
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _check_runtime_inventory(root):
    registered = {}
    total_bytes = 0
    for raw_path, item in list(_owned.items()):
        try:
            if type(item.size) is not int or not 0 < item.size <= _LIMIT:
                raise SnapshotError(_CLEANUP, cleanup_incomplete=True)
            item.verify()
            total_bytes += item.size
            if os.path.normcase(str(Path(raw_path).parent)) == os.path.normcase(str(root)):
                key = _path_key(raw_path)
                if key in registered:
                    raise SnapshotError(_CLEANUP, cleanup_incomplete=True)
                registered[key] = item
        except Exception:
            raise SnapshotError(_CLEANUP, cleanup_incomplete=True) from None
    if len(registered) > 4 or total_bytes > 4 * _LIMIT:
        raise SnapshotError(_CLEANUP, cleanup_incomplete=True)

    seen = set()
    try:
        with os.scandir(root) as entries:
            for index, entry in enumerate(entries, 1):
                if index > _MAX_DIRECTORY_ENTRIES:
                    raise SnapshotError(_CLEANUP, cleanup_incomplete=True)
                name = entry.name.casefold()
                if not name.startswith("runtime") or not name.endswith(".yaml"):
                    continue
                key = _path_key(Path(root) / entry.name)
                item = registered.get(key)
                if item is None:
                    raise SnapshotError(_CLEANUP, cleanup_incomplete=True)
                item.verify()
                seen.add(key)
    except SnapshotError:
        raise
    except Exception:
        raise SnapshotError(_CLEANUP, cleanup_incomplete=True) from None
    if seen != set(registered):
        raise SnapshotError(_CLEANUP, cleanup_incomplete=True)


def create(data: bytes) -> Path:
    """Create and retain a bounded private snapshot. Caller must release it."""
    global _blocked
    with _lock:
        if _blocked:
            raise SnapshotError(_CLEANUP, cleanup_incomplete=True) from None
        if (sys.platform != "win32" or type(data) is not bytes
                or not 0 < len(data) <= _LIMIT or len(_owned) >= 4):
            raise SnapshotError() from None
        item, lease = None, None
        try:
            root = storage.checked(settings.proxy_dir(), directory=True)
            root.mkdir(parents=True, exist_ok=True)
            with _directory_gate(root):
                _check_runtime_inventory(root)
                with snapshot_ledger.Store(root, _Native(), create=True) as ledger:
                    ledger.recover()
                    slot, state, lease = ledger.claim(len(data), hashlib.sha256(data).hexdigest())
                    path = launch_guard.local_path(str(ledger.path / (state["generation"] + ".yaml")))
                    item = _Snapshot(path, data, receipt=ledger.tag("payload", slot, state["generation"]), slot=slot, lease=lease)
                    lease = None

                    def identify(identity):
                        ledger.append(slot, {**state, "phase": "identified", "identity": list(identity)})

                    item.write(data, identify)
                    identified = ledger.current(slot, state["generation"], item.identity)
                    ledger.append(slot, {**identified, "phase": "ready"})
                    _owned[str(path)] = item
                    return path
        except BaseException as exc:
            if item is not None or lease is not None:
                # Preserve every uncertain reservation and native ownership
                # handle. A fresh process may reconcile only proven new IDs.
                _blocked = True
                if item is not None:
                    _owned[str(item.path)] = item
                if lease is not None:
                    _uncertain_leases.append(lease)
                raise SnapshotError(_CLEANUP, cleanup_incomplete=True) from None
            if not isinstance(exc, Exception):
                raise
            if getattr(exc, "cleanup_incomplete", False):
                _blocked = True
                raise SnapshotError(_CLEANUP, cleanup_incomplete=True) from None
            if isinstance(exc, snapshot_ledger.AdmissionError):
                # Full slots/journals are a verified refusal before claim;
                # existing owners must still be able to verify and release.
                raise SnapshotError() from None
            if isinstance(exc, (snapshot_ledger.LedgerError, snapshot_native.ReceiptError)):
                _blocked = True
                raise SnapshotError(_CLEANUP, cleanup_incomplete=True) from None
            raise SnapshotError() from None


def require(path) -> Path:
    """Reject unknown/stale paths; reverify the retained native file handle."""
    with _lock:
        try:
            path = launch_guard.local_path(os.fspath(path))
            item = _owned.get(str(path))
            if _blocked or item is None:
                raise SnapshotError()
            item.verify()
            return path
        except Exception:
            raise SnapshotError() from None


def release(path) -> None:
    """Delete only an explicitly registered snapshot after its readers stop."""
    global _blocked
    with _lock:
        try:
            path = launch_guard.local_path(os.fspath(path))
            item = _owned.get(str(path))
            if item is None:
                raise SnapshotError()
            if _blocked:
                raise SnapshotError()
            root = storage.checked(settings.proxy_dir(), directory=True)
            with _directory_gate(root):
                _check_runtime_inventory(root)
                with snapshot_ledger.Store(root, _Native()) as ledger:
                    if not ledger.present or item.lease is None:
                        raise SnapshotError()
                    state = ledger.current(item.slot, item.receipt["generation"], item.identity)
                    if state["phase"] != "ready":
                        raise SnapshotError()
                    item.verify()
                    ledger.append(item.slot, {**state, "phase": "retiring", "complete": True})
                    item.close()
                    try:
                        path.lstat()
                    except FileNotFoundError:
                        pass
                    else:
                        raise SnapshotError()
                    ledger.append(item.slot, {"phase": "free"})
                    lease, item.lease = item.lease, None
                    item.native.close(lease)
                    del _owned[str(path)]
        except BaseException as exc:
            _blocked = True
            if not isinstance(exc, Exception):
                exc.cleanup_incomplete = True
                raise
            raise SnapshotError(_CLEANUP, cleanup_incomplete=True) from None


def recover_owned() -> int:
    """Reconcile only complete, identity-proven future-owned generations."""
    global _blocked
    with _lock:
        try:
            if _blocked:
                raise SnapshotError()
            root = storage.checked(settings.proxy_dir(), directory=True)
            try:
                root.lstat()
            except FileNotFoundError:
                return 0
            with _directory_gate(root):
                _check_runtime_inventory(root)
                with snapshot_ledger.Store(root, _Native()) as ledger:
                    return ledger.recover() if ledger.present else 0
        except BaseException as exc:
            _blocked = True
            if not isinstance(exc, Exception):
                exc.cleanup_incomplete = True
                raise
            raise SnapshotError(_CLEANUP, cleanup_incomplete=True) from None
