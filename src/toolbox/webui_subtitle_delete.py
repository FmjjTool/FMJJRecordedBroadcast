"""L3 subtitle removal with one-use, identity-bound recovery plans.

The sole recording-file owner moves selected objects to recognizable recovery
names in the same directory. This is not the system recycle bin. Backups are
never automatically deleted and there is no permanent-delete fallback. Plans
exist only in memory for five minutes; configuration is held read-only while a
plan is built or executed. No native file implementation is duplicated here.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import json
from pathlib import PureWindowsPath
import re
import secrets
import threading
import time

from .config_manager import convert_config_readonly_session
from .media_file_guard import validate_relative_paths
from .recording_file_store import (RecordingPartialError, RecordingStoreError,
                                   recording_directory)

_FORMATS = {".bcc", ".json", ".ass", ".srt", ".txt"}
_MAX_FILE_BYTES = 16 * 1024 * 1024
_MAX_TOTAL_BYTES = 64 * 1024 * 1024
_PLAN_TTL = 300
_MAX_PLANS = 32
_RECOVERY_SUFFIX_LENGTH = len(".fmjj-recovery-") + 32 + len(".bak")
_PROTECTED_EXACT = {
    ".git", ".codex", "appdata", "programdata", "windows", "system32",
    "syswow64", "config", "configs", "configuration", "settings", "auth",
    "log", "logs", "cache", "caches",
}
_PROTECTED_STATE = re.compile(
    r"cookie|credential|password|secret|token|storage[\W_]*state|tcdoc[\W_]*state"
    r"|profile|browser|session|login|oauth|accounts?|(?:^|[\W_])config(?:[\W_]|$)"
    r"|(?:^|[\W_])settings(?:[\W_]|$)|账号|账户|凭据|登录|会话|配置", re.I)
_PLAN_LOCK = threading.Lock()
_PLANS = {}
_NOTE = ("所选文件将移入原目录内的可恢复备份（.fmjj-recovery-随机标识.bak），"
         "不会进入系统回收站。备份保留全部内容，不自动清理；请记录每项恢复路径。")


class _DeleteError(ValueError):
    pass


@dataclass(frozen=True)
class _Plan:
    created: float
    root: str
    config_digest: str
    root_identity: tuple
    parents: dict
    files: tuple
    total_bytes: int


def _protected(component):
    return (component.casefold() in _PROTECTED_EXACT
            or bool(_PROTECTED_STATE.search(component)))


def validate_recording_targets(paths, root, formats):
    """Pure business allowlist, shared by conversion/removal before file I/O.

    Check the absolute root as well as the relative selection, so a protected
    root cannot bypass checks with a short leaf. Native containment, reparse
    points, hardlinks and identity remain the recording-file owner's concern.
    """
    if (type(formats) not in (set, frozenset, tuple, list) or not formats
            or len(formats) > 32
            or any(type(value) is not str or re.fullmatch(r"\.[a-z0-9]{1,8}", value) is None
                   for value in formats)):
        raise _DeleteError("文件格式白名单无效")
    if (type(root) is not str or not root or len(root) > 16000
            or not PureWindowsPath(root).is_absolute()
            or not re.fullmatch(r"[A-Za-z]:", PureWindowsPath(root).drive)):
        raise _DeleteError("工作目录格式无效")
    if any(_protected(part) for part in PureWindowsPath(root).parts[1:]):
        raise _DeleteError("工作目录属于受保护的配置或账户状态区域")
    try:
        values = validate_relative_paths(paths, max_files=200)
    except ValueError as exc:
        raise _DeleteError(str(exc)) from None
    for value in values:
        parts = value.split("/")
        if any(_protected(part) or any(ord(ch) == 127 for ch in part)
               for part in parts):
            raise _DeleteError("所选路径属于受保护的配置或账户状态区域")
        if PureWindowsPath(parts[-1]).suffix.casefold() not in formats:
            raise _DeleteError("所选文件包含不支持的文件格式")
    return values


def validate_subtitle_targets(paths, root):
    """Keep conversion and removal on the same recording-path policy."""
    return validate_recording_targets(paths, root, _FORMATS)


def _configuration(config):
    if type(config) is not dict:
        raise _DeleteError("字幕配置不可用")
    try:
        payload = json.dumps(config, ensure_ascii=True, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise _DeleteError("字幕配置不可用") from None
    return config.get("work_dir"), hashlib.sha256(payload).hexdigest()


def _parent(value):
    parent, separator, leaf = value.rpartition("/")
    return (parent, leaf) if separator else ("", value)


def _prune(now):
    for token, plan in list(_PLANS.items()):
        if now - plan.created >= _PLAN_TTL:
            del _PLANS[token]


def _public_error(exc):
    if isinstance(exc, (_DeleteError, RecordingStoreError)):
        return str(exc)
    return "操作未能安全完成，请刷新后核对"


def preview(paths):
    """Read the complete selection, then issue a five-minute one-use plan."""
    try:
        with convert_config_readonly_session() as config:
            root, config_digest = _configuration(config)
            values = validate_subtitle_targets(paths, root)
            parents, files, total, root_identity = {}, [], 0, None
            with ExitStack() as stack:
                owners = {}
                for parent in sorted({_parent(value)[0] for value in values}, key=str.casefold):
                    owner = stack.enter_context(recording_directory(root, parent))
                    owners[parent] = owner
                    parents[parent] = tuple(owner.identity)
                    current_root = tuple(owner.root_identity)
                    if root_identity is not None and current_root != root_identity:
                        raise _DeleteError("工作目录已变化，请重新预览")
                    root_identity = current_root
                for value in values:
                    parent, name = _parent(value)
                    if len(name.encode("utf-16-le")) // 2 + _RECOVERY_SUFFIX_LENGTH > 255:
                        raise _DeleteError("文件名过长，无法保留可识别的恢复备份；未修改源文件")
                    owner = owners[parent]
                    snapshot = owner.snapshot(name)
                    if snapshot["size"] > _MAX_FILE_BYTES:
                        raise _DeleteError("单个字幕文件超过 16 MiB，未生成移除计划")
                    total += snapshot["size"]
                    if total > _MAX_TOTAL_BYTES:
                        raise _DeleteError("所选字幕总大小超过 64 MiB，未生成移除计划")
                    owner.read(name, max_bytes=_MAX_FILE_BYTES, expected=snapshot)
                    snapshot = owner.snapshot(name, expected=snapshot)
                    files.append({"path": value, "snapshot": snapshot})
            plan = _Plan(time.monotonic(), root, config_digest, root_identity,
                         parents, tuple(files), total)
    except Exception as exc:
        raise ValueError(_public_error(exc)) from None
    with _PLAN_LOCK:
        _prune(time.monotonic())
        if len(_PLANS) >= _MAX_PLANS:
            raise ValueError("待确认计划过多，请稍后重试")
        token = secrets.token_hex(32)
        while token in _PLANS:
            token = secrets.token_hex(32)
        _PLANS[token] = plan
    return {"plan_token": token, "count": len(files), "total_bytes": total,
            "expires_in": _PLAN_TTL, "mode": "backup_move", "note": _NOTE,
            "items": [{"path": item["path"], "bytes": item["snapshot"]["size"]}
                      for item in files]}


def _consume(token, confirmed):
    if confirmed is not True:
        raise ValueError("请先确认移入可恢复备份")
    if type(token) is not str or re.fullmatch(r"[0-9a-f]{64}", token) is None:
        raise ValueError("移除计划无效，请重新预览")
    with _PLAN_LOCK:
        _prune(time.monotonic())
        plan = _PLANS.pop(token, None)
    if plan is None:
        raise ValueError("移除计划已失效或已使用，请重新预览")
    return plan


def _result(receipt, item):
    """Only emit a recognized owner receipt, never arbitrary exception data."""
    parent, name = _parent(item["path"])
    snapshot = item["snapshot"]
    if (type(receipt) is not dict or receipt.get("name") != name
            or receipt.get("removed") is not True
            or receipt.get("mode") != "backup_move"
            or receipt.get("bytes") != snapshot["size"]
            or receipt.get("sha256") != snapshot["sha256"]
            or type(receipt.get("backup")) is not str
            or re.fullmatch(re.escape(name) + r"\.fmjj-recovery-[0-9a-f]{32}\.bak",
                            receipt["backup"]) is None):
        raise _DeleteError("文件状态回执异常，请停止操作并核对原目录")
    backup = parent + "/" + receipt["backup"] if parent else receipt["backup"]
    return {"file": item["path"], "backup": backup, "removed": True,
            "bytes": snapshot["size"], "sha256": snapshot["sha256"],
            "verified": receipt.get("verified", True) is True, "ok": True}


def _failed_result(receipt, item, error, uncertain):
    """Retain a structurally trusted recovery path even on bad postchecks.

    A receipt mismatch is never promoted to success. The selected recovery
    basename is still useful if its shape and original leaf match; only that
    validated relative path is copied, never arbitrary exception metadata.
    """
    result = {"file": item["path"], "ok": False,
              "removed": None if uncertain else False, "error": error}
    parent, name = _parent(item["path"])
    if (type(receipt) is dict and receipt.get("name") == name
            and type(receipt.get("backup")) is str
            and re.fullmatch(re.escape(name) + r"\.fmjj-recovery-[0-9a-f]{32}\.bak",
                             receipt["backup"]) is not None):
        result["backup"] = parent + "/" + receipt["backup"] if parent else receipt["backup"]
    return result


def execute(plan_token, confirmed=False, on_progress=None, is_cancelled=None):
    """Preflight all pinned objects before moving the first selected file.

    Cancellation is honored before each mutation. After a completed move its
    receipt survives cancellation, later failure and context-close failure.
    Automatic rollback cannot overwrite a newly created source name.
    """
    if ((on_progress is not None and not callable(on_progress))
            or (is_cancelled is not None and not callable(is_cancelled))):
        raise ValueError("任务回调格式无效")
    plan = _consume(plan_token, confirmed)
    results, cancelled, failure, uncertain = [], False, "", False
    current, returned, receipt = None, False, None
    try:
        with convert_config_readonly_session() as config:
            root, digest = _configuration(config)
            if root != plan.root or digest != plan.config_digest:
                raise _DeleteError("配置已变化，请重新预览")
            validate_subtitle_targets([item["path"] for item in plan.files], root)
            with ExitStack() as stack:
                owners = {}
                for parent in sorted(plan.parents, key=str.casefold):
                    owner = stack.enter_context(recording_directory(root, parent, write=True))
                    if (tuple(owner.root_identity) != plan.root_identity
                            or tuple(owner.identity) != plan.parents[parent]):
                        raise _DeleteError("工作目录或文件目录已变化，请重新预览")
                    owners[parent] = owner
                for item in plan.files:
                    parent, name = _parent(item["path"])
                    owners[parent].pin(name, expected=item["snapshot"])
                for index, item in enumerate(plan.files):
                    if is_cancelled is not None and is_cancelled():
                        cancelled = True
                        break
                    current, returned, receipt = item, False, None
                    parent, name = _parent(item["path"])
                    try:
                        receipt = owners[parent].backup_remove(name, item["snapshot"])
                        returned = True
                    except RecordingPartialError as exc:
                        failure = "文件移动后的校验未完成；恢复备份保留，请核对原目录"
                        try:
                            results.append(_result(exc.receipt, item))
                        except ValueError:
                            uncertain = True
                            results.append(_failed_result(exc.receipt, item, failure, True))
                        current = None
                        break
                    results.append(_result(receipt, item))
                    current = None
                    if on_progress is not None:
                        on_progress(index + 1, len(plan.files), item["path"])
    except Exception as exc:
        failure = _public_error(exc)
        if current is not None:
            uncertain = uncertain or returned
            results.append(_failed_result(receipt, current, failure, uncertain))
    ok = sum(row.get("ok") is True for row in results)
    failed = sum(row.get("ok") is False for row in results)
    unprocessed = max(0, len(plan.files) - ok - failed)
    partial = bool((ok and (failure or cancelled or ok < len(plan.files))) or uncertain)
    if failure:
        summary = f"已移入可恢复备份 {ok}/{len(plan.files)} 个；{failure}"
    elif cancelled:
        summary = f"已取消；已移入可恢复备份 {ok}/{len(plan.files)} 个，其余文件未处理"
    else:
        summary = f"已将 {ok} 个字幕文件移入原目录的可恢复备份"
    return {"ok": ok, "failed": failed, "unprocessed": unprocessed,
            "total": len(plan.files), "results": results, "summary": summary,
            "partial": partial, "cancelled": cancelled, "mode": "backup_move",
            "error": failure, "uncertain": uncertain, "note": _NOTE}
