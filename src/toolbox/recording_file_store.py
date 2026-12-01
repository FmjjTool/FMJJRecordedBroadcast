"""L5: identity-bound recording files, recoverable moves and backup publication.

Only a local NTFS work root and validated relative components are accepted.
All mutations use held native handles with no replacement. A replacement first
moves the old object to a unique recovery name, then publishes the staged object;
this is deliberately not described as an atomic swap. Recovery files are never
automatically deleted. Read-only sessions create no files or directories.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import ctypes
import hashlib
import os
from pathlib import Path
import secrets
import threading
import time
import tempfile

from .media_file_guard import Directory, locked_directory, valid_name, validate_relative_paths

_MAX_BYTES = 64 * 1024 * 1024
_MAX_HASH_BYTES = 64 * 1024**3
_HASH_SECONDS = 60
_MAX_ENTRIES = 10000
_MAX_PINS = 2000
_UNSET = object()
_ACTIVE = set()
_ACTIVE_LOCK = threading.Lock()


class RecordingStoreError(ValueError):
    def __init__(self, message="文件状态变化或安全校验未通过，操作已拒绝"):
        super().__init__(message)


class RecordingBusyError(RecordingStoreError):
    def __init__(self):
        super().__init__("此目录正在处理，请稍后重试")


class RecordingPartialError(RecordingStoreError):
    def __init__(self, receipt):
        super().__init__("部分文件状态已变化；恢复备份已保留，请刷新后核对")
        self.receipt = dict(receipt)


def _identity(info):
    return [int(info.volume), int(info.index_high), int(info.index_low)]


def _metadata(info):
    ticks = (int(info.modified.dwHighDateTime) << 32) | int(info.modified.dwLowDateTime)
    return {"identity": _identity(info),
            "size": (int(info.size_high) << 32) | int(info.size_low),
            "mtime_ns": (ticks - 116444736000000000) * 100}


def _leaf(name):
    if not valid_name(name) or any(ord(char) == 127 for char in name):
        raise RecordingStoreError("文件名格式无效")
    return name


class _Pin:
    def __init__(self, name, manager, handle, info, delete):
        self.name, self.manager, self.handle = name, manager, handle
        self.snapshot, self.delete = _metadata(info), delete
        self.sha256 = None


class RecordingDirectory:
    def __init__(self, native, root, path, root_handle, handle, parent_handle,
                 info, root_info, *, write, rename_folder):
        self.native, self.root, self.path = native, root, path
        self.root_handle, self.handle, self.parent_handle = root_handle, handle, parent_handle
        self.identity, self.root_identity = _identity(info), _identity(root_info)
        self._directory_meta = _metadata(info)
        self.write, self.can_rename_folder = write, rename_folder
        self._pins = {}
        self._closed = False
        self._temporary_directory = False

    def _ready(self, write=False):
        if self._closed or (write and not self.write):
            raise RecordingStoreError("当前文件会话不允许写入")

    def directory_snapshot(self):
        self._ready()
        info, _ = self.native.info(self.handle)
        return _metadata(info)

    def names(self, max_entries=2000):
        self._ready()
        if type(max_entries) is not int or not 1 <= max_entries <= _MAX_ENTRIES:
            raise RecordingStoreError("目录扫描预算无效")
        names = []
        try:
            with os.scandir(self.path) as entries:
                for entry in entries:
                    # Our cross-process lifetime locks are not business inputs.
                    if (entry.name.startswith(".fmjj-recording-lock-")
                            and entry.name.endswith(".lock")):
                        continue
                    _leaf(entry.name)
                    names.append(entry.name)
                    if len(names) > max_entries:
                        raise RecordingStoreError("目录条目超过扫描预算，请缩小处理范围")
        except RecordingStoreError:
            raise
        except Exception:
            raise RecordingStoreError("无法安全读取目录") from None
        return sorted(names, key=lambda item: (item.casefold(), item))

    def _open(self, name, for_external=False):
        self._ready()
        name = _leaf(name)
        if name in self._pins:
            pin = self._pins[name]
            if for_external and pin.delete:
                raise RecordingStoreError("文件已进入修改会话，不能交给外部读取程序")
            return pin
        if len(self._pins) >= _MAX_PINS:
            raise RecordingStoreError("文件数量超过安全处理预算")
        delete = self.write and not for_external
        manager = self.native.opened(name, self.handle, directory=False, delete=delete)
        try:
            handle, info, _ = manager.__enter__()
        except FileNotFoundError:
            raise
        except Exception:
            raise RecordingStoreError() from None
        pin = _Pin(name, manager, handle, info, delete)
        self._pins[name] = pin
        return pin

    @contextmanager
    def _stream(self, pin):
        import msvcrt
        k, w = self.native.k, self.native.w
        k.GetCurrentProcess.restype = w.HANDLE
        k.DuplicateHandle.argtypes = [w.HANDLE, w.HANDLE, w.HANDLE, ctypes.POINTER(w.HANDLE),
                                     w.DWORD, w.BOOL, w.DWORD]
        k.DuplicateHandle.restype = w.BOOL
        process, duplicate = k.GetCurrentProcess(), w.HANDLE()
        if not k.DuplicateHandle(process, pin.handle, process, ctypes.byref(duplicate), 0, False, 2):
            raise RecordingStoreError("文件无法安全读取")
        try:
            fd = msvcrt.open_osfhandle(duplicate.value, os.O_RDONLY | os.O_BINARY)
        except Exception:
            k.CloseHandle(duplicate)
            raise RecordingStoreError("文件无法安全读取") from None
        with os.fdopen(fd, "rb") as stream:
            stream.seek(0)
            yield stream

    def _bytes(self, pin, limit):
        if type(limit) is not int or not 0 < limit <= _MAX_BYTES:
            raise RecordingStoreError("文件读取预算无效")
        info, _ = self.native.info(pin.handle)
        if _metadata(info)["size"] > limit:
            raise RecordingStoreError("文件超过大小限制")
        with self._stream(pin) as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise RecordingStoreError("文件超过大小限制")
        return data

    def _hash_pin(self, pin, limit=_MAX_HASH_BYTES, check=None):
        if (type(limit) is not int or not 0 < limit <= _MAX_HASH_BYTES
                or (check is not None and not callable(check))):
            raise RecordingStoreError("文件校验预算无效")
        info, _ = self.native.info(pin.handle)
        before = _metadata(info)
        if before["size"] > limit:
            raise RecordingStoreError("文件超过校验大小限制")
        deadline, total = time.monotonic() + _HASH_SECONDS, 0
        digest = hashlib.sha256()
        with self._stream(pin) as stream:
            while True:
                if check is not None:
                    check()
                if time.monotonic() >= deadline:
                    raise RecordingStoreError("文件校验超过时间预算")
                chunk = stream.read(min(1024 * 1024, limit - total + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise RecordingStoreError("文件超过校验大小限制")
                digest.update(chunk)
        info, _ = self.native.info(pin.handle)
        if total != before["size"] or _metadata(info) != before:
            raise RecordingStoreError("文件在校验时变化，请重新预览")
        return digest.hexdigest()

    def _verify(self, pin, expected):
        info, _ = self.native.info(pin.handle)
        current = _metadata(info)
        if expected is not _UNSET:
            if (type(expected) is not dict or expected.get("identity") != current["identity"]
                    or type(expected.get("size")) is not int
                    or expected.get("size") != current["size"]
                    or type(expected.get("mtime_ns")) is not int
                    or expected.get("mtime_ns") != current["mtime_ns"]):
                raise RecordingStoreError("文件已变化，请重新预览")
            digest = expected.get("sha256")
            if digest is not None:
                if (type(digest) is not str or len(digest) != 64
                        or self._hash_pin(pin) != digest):
                    raise RecordingStoreError("文件内容已变化，请重新预览")
                pin.sha256 = digest
        pin.snapshot = current
        if pin.sha256 is not None:
            current["sha256"] = pin.sha256
        return dict(current)

    def snapshot(self, name, missing_ok=False, expected=_UNSET, for_external=False):
        try:
            pin = self._open(name, for_external=for_external)
        except FileNotFoundError:
            if missing_ok or expected is None:
                if expected not in (_UNSET, None):
                    raise RecordingStoreError("文件已变化，请重新预览") from None
                return None
            raise RecordingStoreError("文件不存在或不可安全读取") from None
        return self._verify(pin, expected)

    pin = snapshot

    def read(self, name, max_bytes=16 * 1024 * 1024, expected=_UNSET):
        pin = self._open(name)
        self._verify(pin, expected)
        data = self._bytes(pin, max_bytes)
        pin.sha256 = hashlib.sha256(data).hexdigest()
        return data

    read_bytes = read

    def hash(self, name, max_bytes=8 * 1024**3, expected=_UNSET, check=None):
        """Hash a pinned file in bounded chunks without loading media in memory."""
        if (type(max_bytes) is not int or not 0 < max_bytes <= _MAX_HASH_BYTES
                or (check is not None and not callable(check))):
            raise RecordingStoreError("文件校验预算无效")
        reference, digest = expected, None
        if type(expected) is dict:
            reference = dict(expected)
            digest = reference.pop("sha256", None)
            if digest is not None and (type(digest) is not str or len(digest) != 64):
                raise RecordingStoreError("文件内容快照无效")
        pin = self._open(name)
        self._verify(pin, reference)
        current = self._hash_pin(pin, max_bytes, check)
        if digest is not None and current != digest:
            raise RecordingStoreError("文件内容已变化，请重新预览")
        pin.sha256 = current
        return current

    def rebind(self, name, expected):
        """Finish an external read, then reacquire mutation rights fail-closed."""
        self._ready(write=True)
        pin = self._pins.pop(_leaf(name), None)
        if pin is not None:
            pin.manager.__exit__(None, None, None)
        return self.snapshot(name, expected=expected)

    def _move(self, pin, name, parent=None):
        name = _leaf(name)
        if not pin.delete:
            raise RecordingStoreError("文件仍在外部读取会话，已拒绝修改")
        encoded, w = name.encode("utf-16-le"), self.native.w
        class Rename(ctypes.Structure):
            _fields_ = [("replace", w.BOOLEAN), ("root", w.HANDLE),
                        ("size", w.DWORD),
                        ("name", ctypes.c_wchar * (len(encoded) // 2 + 1))]
        info = Rename(False, parent or self.handle, len(encoded), name)
        io = self.native.IO()
        status = int(self.native.n.NtSetInformationFile(pin.handle, ctypes.byref(io),
            ctypes.byref(info), ctypes.sizeof(info), 10)) & 0xFFFFFFFF
        if status or io.status.code:
            raise RecordingStoreError("目标已存在、文件被占用或无法安全改名")
        old_name = pin.name
        self._pins.pop(old_name, None)
        pin.name = name
        self._pins[name] = pin
        return self._verify(pin, _UNSET)

    def rename(self, name, target, expected):
        self._ready(write=True)
        pin = self._open(name)
        self._verify(pin, expected)
        target = _leaf(target)
        if target == name:
            return self._verify(pin, _UNSET)
        try:
            return self._move(pin, target)
        except Exception:
            if pin.name == target:
                raise RecordingPartialError({"name": name, "target": target,
                    "renamed": True, "verified": False}) from None
            raise

    def _recovery_name(self, name):
        suffix = ".fmjj-recovery-" + secrets.token_hex(16) + ".bak"
        value = name + suffix
        if not valid_name(value):
            raise RecordingStoreError("原文件名过长，无法保留可识别的恢复备份；未修改源文件")
        return value

    def _write_stage(self, data):
        name = ".fmjj-recording-stage-" + secrets.token_hex(16) + ".tmp"
        manager = self.native.opened(name, self.handle, directory=False, temp=True,
                                     delete=True, write=True)
        handle, info, _ = manager.__enter__()
        pin = _Pin(name, manager, handle, info, True)
        self._pins[name] = pin
        k, w = self.native.k, self.native.w
        k.WriteFile.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
        k.WriteFile.restype = w.BOOL
        k.FlushFileBuffers.argtypes, k.FlushFileBuffers.restype = [w.HANDLE], w.BOOL
        try:
            for start in range(0, len(data), 1024 * 1024):
                chunk, written = data[start:start + 1024 * 1024], w.DWORD()
                buffer = ctypes.create_string_buffer(chunk)
                if (not k.WriteFile(handle, buffer, len(chunk), ctypes.byref(written), None)
                        or written.value != len(chunk)):
                    raise RecordingStoreError("临时输出写入失败，原文件保留")
            if not k.FlushFileBuffers(handle) or self._bytes(pin, _MAX_BYTES) != data:
                raise RecordingStoreError("临时输出校验失败，原文件保留")
            pin.sha256 = hashlib.sha256(data).hexdigest()
            return pin
        except Exception:
            try:
                self._discard_stage(pin)
            except Exception:
                raise RecordingPartialError({"temporary": pin.name, "published": False,
                                             "original_unchanged": True}) from None
            raise

    def _discard_stage(self, pin):
        delete = ctypes.c_ubyte(1)
        if not self.native.k.SetFileInformationByHandle(pin.handle, 4, ctypes.byref(delete),
                                                       ctypes.sizeof(delete)):
            raise RecordingStoreError("临时输出未能安全清理，请核对目录")

    def backup_replace(self, name, data, expected):
        self._ready(write=True)
        name = _leaf(name)
        if type(data) is not bytes or len(data) > _MAX_BYTES:
            raise RecordingStoreError("输出超过文件大小预算")
        before = self.snapshot(name, missing_ok=True, expected=expected)
        old = self._pins.get(name) if before is not None else None
        if old is not None and not old.delete:
            raise RecordingStoreError("文件仍在外部读取会话，已拒绝修改")
        stage, backup = None, ""
        try:
            stage = self._write_stage(data)
            if old is not None:
                backup = self._recovery_name(name)
                try:
                    self._move(old, backup)
                except Exception:
                    if old.name == backup:
                        raise RecordingPartialError({"name": name, "backup": backup,
                            "published": False, "restored": False, "verified": False}) from None
                    raise
            try:
                self._move(stage, name)
            except Exception:
                if stage.name == name:
                    raise RecordingPartialError({"name": name, "backup": backup,
                        "published": True, "verified": False}) from None
                if old is not None:
                    try:
                        self._move(old, name)
                        backup = ""
                    except Exception:
                        if old.name == name:
                            raise RecordingPartialError({"name": name, "backup": "",
                                "published": False, "restored": True, "verified": False}) from None
                        raise RecordingPartialError({"name": name, "backup": backup,
                            "published": False, "restored": False}) from None
                raise
            return {"name": name, "backup": backup, "bytes": len(data),
                    "sha256": stage.sha256, "published": True}
        except RecordingPartialError:
            raise
        except RecordingStoreError:
            raise
        except Exception:
            raise RecordingStoreError("文件输出未能安全完成，请刷新后核对") from None
        finally:
            if stage is not None and stage.name.startswith(".fmjj-recording-stage-"):
                self._discard_stage(stage)

    def backup_remove(self, name, expected):
        self._ready(write=True)
        if expected is None or expected is _UNSET:
            raise RecordingStoreError("缺少文件快照，已拒绝移除")
        pin = self._open(name)
        current = self._verify(pin, expected)
        digest = pin.sha256 or self._hash_pin(pin)
        pin.sha256 = digest
        backup = self._recovery_name(name)
        receipt = {"name": name, "backup": backup, "sha256": digest,
                   "bytes": current["size"], "removed": True, "mode": "backup_move"}
        try:
            self._move(pin, backup)
        except Exception:
            if pin.name == backup:
                raise RecordingPartialError(dict(receipt, verified=False)) from None
            raise
        return receipt

    @contextmanager
    def external_output(self, suffix=".tmp"):
        """Owned writer-compatible stage, sealed by the shared media adapter."""
        self._ready(write=True)
        with Directory(self.native, self.path, self.handle).temporary(suffix) as temporary:
            yield temporary

    @contextmanager
    def seal_external(self, temporary, max_bytes):
        """Exclude further writers while checking and publishing an owned stage."""
        self._ready(write=True)
        if (type(max_bytes) is not int or not 0 < max_bytes <= _MAX_HASH_BYTES
                or getattr(temporary, "guard", None) is None
                or temporary.guard.handle != self.handle
                or temporary.guard.native is not self.native
                or getattr(temporary, "published", True)):
            raise RecordingStoreError("临时输出不属于当前文件会话或校验预算无效")
        with self.native.opened(temporary.name, self.handle, directory=False) as (_, info, _):
            snapshot = _metadata(info)
            if (tuple(snapshot["identity"]) != tuple(temporary.identity)
                    or not 0 < snapshot["size"] <= max_bytes):
                raise RecordingStoreError("临时输出为空、超过大小预算或身份已变化")
            yield snapshot

    def publish_external(self, temporary, name, expected):
        """Back up a pinned source, then publish one owned/sealed media stage.

        The temporary adapter opens a second no-write handle before creating the
        no-clobber output link. The caller must finish and reap its own writer
        process before invoking this method. Its context removes only the unique
        staging name by the verified identity; the published output remains.
        """
        self._ready(write=True)
        name = _leaf(name)
        if (getattr(temporary, "guard", None) is None
                or temporary.guard.handle != self.handle
                or temporary.guard.native is not self.native
                or getattr(temporary, "published", True)):
            raise RecordingStoreError("临时输出不属于当前文件会话")
        before = self.snapshot(name, missing_ok=True, expected=expected)
        old = self._pins.get(name) if before is not None else None
        if old is not None and not old.delete:
            raise RecordingStoreError("源文件仍在外部读取会话，已拒绝发布")
        backup = ""
        if old is not None:
            backup = self._recovery_name(name)
            try:
                self._move(old, backup)
            except Exception:
                if old.name == backup:
                    raise RecordingPartialError({"name": name, "backup": backup,
                        "published": False, "restored": False, "verified": False}) from None
                raise
        try:
            temporary.publish(name)
        except Exception:
            if old is not None:
                try:
                    self._move(old, name)
                except Exception:
                    if old.name == name:
                        raise RecordingPartialError({"name": name, "backup": "",
                            "published": False, "restored": True, "verified": False}) from None
                    raise RecordingPartialError({"name": name, "backup": backup,
                        "published": False, "restored": False}) from None
            raise RecordingStoreError("媒体输出未能安全发布，原文件已保留") from None
        return {"name": name, "backup": backup, "published": True,
                "identity": list(temporary.identity)}

    def rename_folder(self, name):
        self._ready(write=True)
        if not self.can_rename_folder or self.parent_handle is None:
            raise RecordingStoreError("当前会话不允许目录改名")
        if self._pins:
            raise RecordingStoreError("请先结束文件读取，再修改目录名")
        pin = _Pin(self.path.name, None, self.handle,
                   self.native.info(self.handle)[0], True)
        old_name = self.path.name
        try:
            self._move(pin, _leaf(name), parent=self.parent_handle)
        except Exception:
            if pin.name == name:
                self._pins.pop(name, None)
                self.path = self.path.with_name(name)
                raise RecordingPartialError({"name": old_name, "target": name,
                    "folder_renamed": True, "verified": False}) from None
            raise
        self._pins.pop(name, None)
        self.path = self.path.with_name(name)

    def release_files(self):
        failures = False
        for pin in reversed(list(self._pins.values())):
            try:
                pin.manager.__exit__(None, None, None)
            except Exception:
                failures = True
        self._pins.clear()
        if failures:
            raise RecordingStoreError("文件会话未能正常结束，请核对目录")

    def discard_created(self, name, expected):
        """Remove an exact generated file only inside our newly owned workspace."""
        self._ready(write=True)
        if not self._temporary_directory or expected is None or expected is _UNSET:
            raise RecordingStoreError("仅允许清理本次生成的临时文件")
        pin = self._open(name)
        self._verify(pin, expected)
        self._discard_stage(pin)
        self._pins.pop(pin.name, None)
        pin.manager.__exit__(None, None, None)

    def close(self):
        if not self._closed:
            self.release_files()
            self._closed = True


@contextmanager
def _lifetime_lock(native, root_handle, identity):
    key = tuple(identity)
    with _ACTIVE_LOCK:
        if key in _ACTIVE:
            raise RecordingBusyError()
        _ACTIVE.add(key)
    handle = None
    try:
        name = ".fmjj-recording-lock-" + hashlib.sha256(repr(key).encode("ascii")).hexdigest() + ".lock"
        encoded = name.encode("utf-16-le")
        buffer = ctypes.create_unicode_buffer(name)
        unicode = native.Unicode(len(encoded), len(encoded) + 2, ctypes.cast(buffer, native.w.LPWSTR))
        attrs = native.Attributes(ctypes.sizeof(native.Attributes), root_handle, ctypes.pointer(unicode),
                                  0x1040, None, None)
        io, out = native.IO(), native.w.HANDLE()
        status = int(native.n.NtCreateFile(ctypes.byref(out), 0x110081, ctypes.byref(attrs),
            ctypes.byref(io), None, 0, 0, 2, 0x20 | 0x40 | 0x1000, None, 0)) & 0xFFFFFFFF
        handle = out.value
        if status or handle in (None, 0, ctypes.c_void_p(-1).value):
            if handle not in (None, 0, ctypes.c_void_p(-1).value):
                native.k.CloseHandle(handle)
                handle = None
            raise RecordingBusyError()
        native.info(handle)
        yield
    finally:
        if handle not in (None, 0, ctypes.c_void_p(-1).value):
            native.k.CloseHandle(handle)
        with _ACTIVE_LOCK:
            _ACTIVE.discard(key)


@contextmanager
def recording_directory(root, folder="", *, write=False, rename_folder=False):
    if type(write) is not bool or type(rename_folder) is not bool or (rename_folder and not write):
        raise RecordingStoreError("文件会话模式无效")
    try:
        if type(folder) is not str:
            raise ValueError
        relative = validate_relative_paths([folder])[0] if folder else ""
        components = relative.split("/") if relative else []
        for component in components:
            _leaf(component)
        if rename_folder and not components:
            raise ValueError
    except Exception:
        raise RecordingStoreError("目录路径格式无效") from None
    owner = None
    with ExitStack() as stack:
        try:
            guard = stack.enter_context(locked_directory(root))
            native, root_handle = guard.native, guard.handle
            root_info, _ = native.info(root_handle)
            handle, info, parent = root_handle, root_info, None
            path = Path(root)
            for index, component in enumerate(components):
                parent = handle
                handle, info, _ = stack.enter_context(native.opened(component, handle,
                    directory=True, delete=rename_folder and index == len(components) - 1))
                path = path / component
            if write:
                stack.enter_context(_lifetime_lock(native, root_handle, _identity(info)))
            owner = RecordingDirectory(native, Path(root), path, root_handle, handle, parent,
                                        info, root_info, write=write, rename_folder=rename_folder)
        except RecordingStoreError:
            raise
        except Exception:
            raise RecordingStoreError("无法安全打开工作目录") from None
        try:
            yield owner
        finally:
            if owner is not None:
                owner.close()


# A descriptive alias for callers that explicitly emphasize lifetime pinning.
locked_recording_directory = recording_directory


@contextmanager
def recording_temporary_directory():
    """Own one new NTFS workspace; delete its empty directory by pinned handle.

    Only known generated files may be removed through discard_created. Unknown
    leftovers stop cleanup; no recursive walk, unlink or path-based rmtree runs.
    """
    name = ".fmjj-asr-" + secrets.token_hex(16)
    with locked_directory(tempfile.gettempdir()) as parent:
        native, parent_handle = parent.native, parent.handle
        parent_info, _ = native.info(parent_handle)
        with native.opened(name, parent_handle, directory=True, temp=True,
                           delete=True) as (handle, info, _):
            owner = RecordingDirectory(native, parent.path, parent.path / name,
                parent_handle, handle, parent_handle, info, parent_info,
                write=True, rename_folder=False)
            owner._temporary_directory = True
            try:
                yield owner
            finally:
                owner.close()
                delete = ctypes.c_ubyte(1)
                if not native.k.SetFileInformationByHandle(handle, 4, ctypes.byref(delete),
                                                           ctypes.sizeof(delete)):
                    raise RecordingStoreError("临时工作目录含未核实文件，已保留并停止清理") from None
