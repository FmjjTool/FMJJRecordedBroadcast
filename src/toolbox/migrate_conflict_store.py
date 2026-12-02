"""L5 streaming adapter for the sole recording-file owner's replacement API.

No application data store is introduced. Primary recording files and permanent
recovery names remain owned by recording_file_store. This adapter writes only a
new owner-created stage, using native relative handles, then delegates backup
and publication to that same owner. No path-based overwrite/delete fallback.
"""
from __future__ import annotations

import ctypes
import hashlib

from .media_file_guard import Directory
from .recording_file_store import (RecordingDirectory, RecordingPartialError,
                                   RecordingStoreError)

_CHUNK = 1024 * 1024
_MAX_BYTES = 64 * 1024**3


class MigrationPartialError(RecordingPartialError):
    """A native mutation has a retained receipt but did not finish verification."""

    def __init__(self, receipt, *, cancelled=False):
        super().__init__(receipt)
        self.cancelled = cancelled is True


def _check(callback):
    if callback is not None:
        callback()


def _write_stage(source, source_name, expected, target, temporary, maximum, check):
    """Copy a pinned source to a pinned, exclusively writable native stage."""
    source_pin = source._open(source_name)
    source._verify(source_pin, expected)
    native, k, w = target.native, target.native.k, target.native.w
    digest, total = hashlib.sha256(), 0
    k.WriteFile.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD,
                           ctypes.POINTER(w.DWORD), ctypes.c_void_p]
    k.WriteFile.restype = w.BOOL
    k.FlushFileBuffers.argtypes, k.FlushFileBuffers.restype = [w.HANDLE], w.BOOL
    with native.opened(temporary.name, target.handle, directory=False,
                       write=True) as (handle, info, _):
        if (info.volume, info.index_high, info.index_low) != temporary.identity or info.links != 1:
            raise RecordingStoreError("迁移暂存文件身份异常")
        with source._stream(source_pin) as stream:
            while True:
                _check(check)
                chunk = stream.read(_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > maximum or total > expected["size"]:
                    raise RecordingStoreError("迁移文件超过预览大小或处理预算")
                written = w.DWORD()
                if (not k.WriteFile(handle, chunk, len(chunk), ctypes.byref(written), None)
                        or written.value != len(chunk)):
                    raise RecordingStoreError("迁移暂存写入未完成，原文件保留")
                digest.update(chunk)
        if not k.FlushFileBuffers(handle):
            raise RecordingStoreError("迁移暂存刷新失败，原文件保留")
    if total != expected["size"] or digest.hexdigest() != expected["sha256"]:
        raise RecordingStoreError("迁移源文件内容与预览不一致")
    source.hash(source_name, max_bytes=maximum, expected=expected, check=check)
    return total, digest.hexdigest()


def _hash_stage(target, temporary, maximum, check):
    digest, total = hashlib.sha256(), 0
    with Directory(target.native, target.path, target.handle).file(temporary.name) as stream:
        while True:
            _check(check)
            chunk = stream.read(_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > maximum:
                raise RecordingStoreError("迁移暂存超过文件大小预算")
            digest.update(chunk)
    return total, digest.hexdigest()


def copy_replace(source, source_name, source_snapshot, target, target_name,
                 target_snapshot, *, max_bytes=_MAX_BYTES, check=None):
    """Stage, verify, back up and publish one exact file conflict.

    Success requires both the old destination's retained backup and the new
    destination to pass full hash verification. A post-publication exception
    carries a receipt; callers must retain it and must not report completion.
    """
    if (not isinstance(source, RecordingDirectory) or not isinstance(target, RecordingDirectory)
            or type(max_bytes) is not int or not 0 < max_bytes <= _MAX_BYTES
            or (check is not None and not callable(check))
            or type(source_snapshot) is not dict or type(target_snapshot) is not dict
            or type(source_snapshot.get("size")) is not int
            or not 0 <= source_snapshot["size"] <= max_bytes
            or type(source_snapshot.get("sha256")) is not str
            or len(source_snapshot["sha256"]) != 64):
        raise RecordingStoreError("迁移文件会话或内容快照无效")
    source._ready()
    target._ready(write=True)
    source.snapshot(source_name, expected=source_snapshot)
    target.snapshot(target_name, expected=target_snapshot)
    source.hash(source_name, max_bytes=max_bytes, expected=source_snapshot, check=check)
    target.hash(target_name, max_bytes=max_bytes, expected=target_snapshot, check=check)
    receipt, stage_snapshot = None, None
    try:
        _check(check)
        if source_snapshot["size"] == 0:
            receipt = target.backup_replace(target_name, b"", target_snapshot)
        else:
            with target.external_output() as temporary:
                total, digest = _write_stage(source, source_name, source_snapshot,
                                             target, temporary, max_bytes, check)
                with target.seal_external(temporary, max_bytes) as sealed:
                    if _hash_stage(target, temporary, max_bytes, check) != (total, digest):
                        raise RecordingStoreError("迁移暂存校验失败，原目标保留")
                    _check(check)
                    stage_snapshot = sealed
                    receipt = target.publish_external(temporary, target_name, target_snapshot)
        if type(receipt) is not dict or not receipt.get("backup"):
            raise RecordingStoreError("迁移覆盖回执不完整，请核对目录")
        receipt = dict(receipt, bytes=source_snapshot["size"], sha256=source_snapshot["sha256"],
                       backup_bytes=target_snapshot["size"], backup_sha256=target_snapshot["sha256"])
        target.hash(receipt["backup"], max_bytes=max_bytes, expected=target_snapshot, check=check)
        current = target.snapshot(target_name, expected=stage_snapshot) if stage_snapshot else target.snapshot(target_name)
        if current["size"] != source_snapshot["size"]:
            raise RecordingStoreError("迁移输出大小与预览不一致")
        if target.hash(target_name, max_bytes=max_bytes, expected=current, check=check) != source_snapshot["sha256"]:
            raise RecordingStoreError("迁移输出内容校验失败")
        source.snapshot(source_name, expected=source_snapshot)
        return dict(receipt, verified=True)
    except RecordingPartialError as exc:
        raise MigrationPartialError(dict(exc.receipt, verified=False)) from None
    except BaseException as exc:
        if receipt is not None:
            raise MigrationPartialError(dict(receipt, verified=False),
                                        cancelled=getattr(exc, "cancelled", False)) from None
        raise
