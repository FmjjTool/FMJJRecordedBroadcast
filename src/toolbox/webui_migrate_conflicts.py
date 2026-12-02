"""L3 migration conflict plans for explicit file-only replacement/removal.

Configuration is held read-only; recording_file_store is the only primary and
recovery-file owner. The new streaming adapter only fills owned stages. Plans
are ephemeral, one-use and bound to both roots, parents, file identities and
full hashes. No directory deletion, permanent-delete fallback or state-file
input is accepted. Old destination/source recovery names are never auto-cleaned.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import json
import ntpath
from pathlib import PureWindowsPath
import re
import secrets
import threading
import time

from .config_manager import convert_config_readonly_session
from .date_folders import is_date_folder
from .media_file_guard import valid_name, validate_relative_paths
from .migrate_conflict_store import copy_replace
from .recording_file_store import (RecordingPartialError, RecordingStoreError,
                                   recording_directory)
from .webui_subtitle_delete import _protected

_MAX_ITEMS, _MAX_PLANS, _TTL = 100, 32, 300
_MAX_FILE_BYTES, _MAX_TOTAL_BYTES = 64 * 1024**3, 256 * 1024**3
_PREVIEW_SECONDS, _RUN_SECONDS = 120.0, 3600.0
_RECOVERY_LENGTH = len(".fmjj-recovery-") + 32 + len(".bak")
_LOCK, _PLANS = threading.Lock(), {}
_NOTE = ("只处理两端都已存在的普通文件，不处理目录。覆盖先完整校验暂存，再将旧目标移入"
         "同目录 .fmjj-recovery-随机标识.bak 后发布；这不是原子交换。剪切只在输出核对成功后"
         "将源文件移入同类恢复备份。删除源冲突也只移入恢复备份；同名不代表内容相同。"
         "恢复备份保留全部内容，不进入系统回收站，不自动清理。失败或取消时请核对每项回执。")


class MigrationCancelled(ValueError):
    cancelled = True


class _ConflictError(ValueError):
    pass


@dataclass(frozen=True)
class _Plan:
    created: float
    action: str
    mode: str
    source: str
    target: str
    config_digest: str
    root_identities: dict
    parents: dict
    items: tuple


def _check(cancel=None, deadline=None):
    if cancel is not None and cancel():
        raise MigrationCancelled("迁移冲突处理已取消")
    if deadline is not None and time.monotonic() >= deadline:
        raise _ConflictError("迁移冲突处理超过时间预算，已停止")


def _public_error(exc):
    if isinstance(exc, (_ConflictError, MigrationCancelled, RecordingStoreError)):
        return str(exc)
    return "迁移冲突未能安全处理，请刷新并核对源、目标与恢复备份"


def _configuration(config):
    if type(config) is not dict:
        raise _ConflictError("迁移目录配置不可用")
    roots = [config.get("work_dir"), config.get("migrate_target_dir")]
    for root in roots:
        if (type(root) is not str or not root or len(root) > 16000
                or not PureWindowsPath(root).is_absolute()
                or not re.fullmatch(r"[A-Za-z]:", PureWindowsPath(root).drive)
                or any(_protected(part) for part in PureWindowsPath(root).parts[1:])):
            raise _ConflictError("迁移目录无效或属于受保护的配置、账户状态区域")
    source, target = map(ntpath.normcase, map(ntpath.normpath, roots))
    if (ntpath.splitdrive(source)[0] == ntpath.splitdrive(target)[0]
            and ntpath.commonpath([source, target]) in (source, target)):
        raise _ConflictError("源与目标目录不能相同或互相包含")
    try:
        digest = hashlib.sha256(json.dumps(config, sort_keys=True, ensure_ascii=True,
            separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
    except (TypeError, ValueError, UnicodeError):
        raise _ConflictError("迁移目录配置不可用") from None
    return roots[0], roots[1], digest


def _selection(action, items, mode):
    if type(action) is not str or action not in {"overwrite", "delete_local"}:
        raise _ConflictError("迁移冲突操作无效")
    if type(mode) is not str or mode not in {"copy", "move"}:
        raise _ConflictError("迁移模式无效")
    if type(items) is not list or not 0 < len(items) <= _MAX_ITEMS:
        raise _ConflictError("请选择 1–100 个冲突文件")
    values = []
    for item in items:
        if (type(item) is not dict or set(item) != {"folder", "name"}
                or type(item["folder"]) is not str or not valid_name(item["folder"])
                or not is_date_folder(item["folder"]) or type(item["name"]) is not str):
            raise _ConflictError("迁移冲突选择格式无效")
        values.append(item["folder"] + "/" + item["name"])
    try:
        values = validate_relative_paths(values, max_files=_MAX_ITEMS)
    except ValueError:
        raise _ConflictError("迁移冲突路径无效或重复") from None
    for value in values:
        parts = value.split("/")
        if len(parts) > 32 or any(_protected(part) or ".fmjj-" in part.casefold() for part in parts):
            raise _ConflictError("迁移冲突路径属于受保护区域或恢复文件")
        if len(parts[-1].encode("utf-16-le")) // 2 + _RECOVERY_LENGTH > 255:
            raise _ConflictError("文件名过长，无法保留可识别的恢复备份")
    return values


def _parent(path):
    folder, _, name = path.rpartition("/")
    return folder, name


def _owners(stack, source, target, paths, *, write=False, plan=None, check=None):
    owners, parents, roots = {}, {}, {}
    specifications = [(side, root, parent) for side, root in (("source", source), ("target", target))
                      for parent in {_parent(path)[0] for path in paths}]
    for side, root, parent in sorted(specifications, key=lambda row: ntpath.normcase(ntpath.join(row[1], row[2]))):
        if check is not None:
            check()
        owner = stack.enter_context(recording_directory(root, parent, write=write))
        if check is not None:
            check()
        key = side + ":" + parent
        identity, root_identity = tuple(owner.identity), tuple(owner.root_identity)
        if side in roots and roots[side] != root_identity:
            raise _ConflictError("迁移根目录已变化，请重新预览")
        if plan is not None and (identity != plan.parents.get(key)
                or root_identity != plan.root_identities.get(side)):
            raise _ConflictError("迁移目录身份已变化，请重新预览")
        owners[key], parents[key], roots[side] = owner, identity, root_identity
    if roots["source"] == roots["target"]:
        raise _ConflictError("迁移源与目标实际为同一目录")
    return owners, parents, roots


def _snapshot(owner, name, check):
    value = owner.snapshot(name)
    if value["size"] > _MAX_FILE_BYTES:
        raise _ConflictError("单个冲突文件超过 64 GiB，未生成计划")
    owner.hash(name, max_bytes=_MAX_FILE_BYTES, expected=value, check=check)
    return owner.snapshot(name, expected=value)


def preview(action, items, mode="copy"):
    """Read both exact ordinary files and issue a bound, single-use plan_id."""
    paths = _selection(action, items, mode)
    deadline, rows, total = time.monotonic() + _PREVIEW_SECONDS, [], 0
    try:
        with convert_config_readonly_session() as config:
            source, target, digest = _configuration(config)
            with ExitStack() as stack:
                owners, parents, roots = _owners(stack, source, target, paths,
                                                check=lambda: _check(deadline=deadline))
                for path in paths:
                    _check(deadline=deadline)
                    parent, name = _parent(path)
                    snapshots = {side: _snapshot(owners[side + ":" + parent], name,
                        lambda: _check(deadline=deadline)) for side in ("source", "target")}
                    total += sum(snapshot["size"] for snapshot in snapshots.values())
                    if total > _MAX_TOTAL_BYTES:
                        raise _ConflictError("冲突文件两端合计超过 256 GiB，请缩小选择范围")
                    rows.append({"path": path, **snapshots})
            plan = _Plan(time.monotonic(), action, mode, source, target, digest, roots, parents, tuple(rows))
    except Exception as exc:
        raise ValueError(_public_error(exc)) from None
    with _LOCK:
        now = time.monotonic()
        for key, old in list(_PLANS.items()):
            if now - old.created >= _TTL:
                del _PLANS[key]
        if len(_PLANS) >= _MAX_PLANS:
            raise ValueError("待确认的迁移冲突计划过多，请稍后重试")
        handle = secrets.token_hex(32)
        while handle in _PLANS:
            handle = secrets.token_hex(32)
        _PLANS[handle] = plan
    return {"plan_id": handle, "action": action, "mode": mode, "count": len(rows),
            "source_label": PureWindowsPath(source).name or PureWindowsPath(source).drive,
            "target_label": PureWindowsPath(target).name or PureWindowsPath(target).drive,
            "total_bytes": total, "expires_in": _TTL, "note": _NOTE,
            "different": sum(row["source"]["sha256"] != row["target"]["sha256"] for row in rows),
            "items": [{"path": row["path"], "source_bytes": row["source"]["size"],
                       "target_bytes": row["target"]["size"],
                       "identical": row["source"]["sha256"] == row["target"]["sha256"]} for row in rows]}


def _consume(plan_id, confirmed):
    if confirmed is not True:
        raise ValueError("请先确认迁移冲突操作及恢复备份说明")
    if type(plan_id) is not str or re.fullmatch(r"[0-9a-f]{64}", plan_id) is None:
        raise ValueError("迁移冲突计划无效，请重新预览")
    with _LOCK:
        plan = _PLANS.pop(plan_id, None)
    if plan is None or time.monotonic() - plan.created >= _TTL:
        raise ValueError("迁移冲突计划已失效或已使用，请重新预览")
    return plan


def _receipt(raw, path, side, *, verified=True):
    parent, name = _parent(path)
    result = {"side": side, "path": path, "verified": verified}
    if type(raw) is not dict or raw.get("name") != name:
        return dict(result, verified=False, state_uncertain=True)
    backup = raw.get("backup")
    if (type(backup) is str and re.fullmatch(re.escape(name) +
            r"\.fmjj-recovery-[0-9a-f]{32}\.bak", backup)):
        result["backup"] = parent + "/" + backup
    else:
        result.update(verified=False, state_uncertain=True)
    for key in ("published", "removed", "restored"):
        if type(raw.get(key)) is bool:
            result[key] = raw[key]
    for key in ("sha256", "backup_sha256"):
        if type(raw.get(key)) is str and re.fullmatch("[0-9a-f]{64}", raw[key]):
            result[key] = raw[key]
    for key in ("bytes", "backup_bytes"):
        if type(raw.get(key)) is int and 0 <= raw[key] <= _MAX_FILE_BYTES:
            result[key] = raw[key]
    if raw.get("verified") is False:
        result["verified"] = False
    return result


def _recover_source(owner, name, snapshot, path, receipts, check):
    try:
        raw = owner.backup_remove(name, snapshot)
    except RecordingPartialError as exc:
        receipts.append(_receipt(exc.receipt, path, "source", verified=False))
        raise
    public = _receipt(raw, path, "source")
    receipts.append(public)
    if (public.get("removed") is not True or not public["verified"]
            or public.get("sha256") != snapshot["sha256"] or public.get("bytes") != snapshot["size"]):
        public["verified"] = False
        raise _ConflictError("源文件恢复备份回执异常，请核对原目录")
    try:
        check()
        owner.hash(raw["backup"], max_bytes=_MAX_FILE_BYTES, expected=snapshot, check=check)
        if owner.snapshot(name, missing_ok=True) is not None:
            raise _ConflictError("源路径又出现文件，已保留并停止，请核对恢复备份")
    except BaseException:
        public["verified"] = False
        raise


def execute(plan_id, confirmed=False, on_progress=None, is_cancelled=None):
    """Execute only the server-held action/selection; retain partial receipts."""
    if ((on_progress is not None and not callable(on_progress))
            or (is_cancelled is not None and not callable(is_cancelled))):
        raise ValueError("迁移冲突任务回调无效")
    plan = _consume(plan_id, confirmed)
    rows, receipts, failure, cancelled = [], [], "", False
    deadline = time.monotonic() + _RUN_SECONDS
    check = lambda: _check(is_cancelled, deadline)
    try:
        with convert_config_readonly_session() as config:
            source, target, digest = _configuration(config)
            if (source, target, digest) != (plan.source, plan.target, plan.config_digest):
                raise _ConflictError("迁移配置已变化，请重新预览")
            with ExitStack() as stack:
                owners, _, _ = _owners(stack, source, target, [row["path"] for row in plan.items],
                                       write=True, plan=plan, check=check)
                # Complete batch revalidation before the first mutation. All
                # source/target directory and file handles stay pinned to exit.
                for item in plan.items:
                    parent, name = _parent(item["path"])
                    for side in ("source", "target"):
                        check()
                        owner = owners[side + ":" + parent]
                        owner.snapshot(name, expected=item[side])
                        owner.hash(name, max_bytes=_MAX_FILE_BYTES, expected=item[side], check=check)
                for index, item in enumerate(plan.items):
                    check()
                    path = item["path"]
                    parent, name = _parent(path)
                    row = {"path": path, "ok": False, "action": plan.action}
                    rows.append(row)
                    left, right = owners["source:" + parent], owners["target:" + parent]
                    if plan.action == "overwrite":
                        try:
                            raw = copy_replace(left, name, item["source"], right, name,
                                               item["target"], max_bytes=_MAX_FILE_BYTES, check=check)
                        except RecordingPartialError as exc:
                            receipts.append(_receipt(exc.receipt, path, "target", verified=False))
                            if getattr(exc, "cancelled", False) is True:
                                raise MigrationCancelled("迁移冲突处理已取消，已发布结果与恢复备份保留") from None
                            raise
                        public = _receipt(raw, path, "target")
                        receipts.append(public)
                        if (not public["verified"] or public.get("published") is not True
                                or public.get("bytes") != item["source"]["size"]
                                or public.get("sha256") != item["source"]["sha256"]
                                or public.get("backup_bytes") != item["target"]["size"]
                                or public.get("backup_sha256") != item["target"]["sha256"]):
                            public["verified"] = False
                            raise _ConflictError("目标覆盖回执异常，请核对原目录")
                        if plan.mode == "move":
                            check()
                            _recover_source(left, name, item["source"], path, receipts, check)
                    else:
                        check()
                        _recover_source(left, name, item["source"], path, receipts, check)
                    row["ok"] = True
                    if on_progress is not None:
                        on_progress(index + 1, len(plan.items), path)
    except MigrationCancelled:
        cancelled = True
    except Exception as exc:
        failure = _public_error(exc)
        if rows and not rows[-1]["ok"]:
            rows[-1]["error"] = failure
    ok = sum(row["ok"] is True for row in rows)
    return {"action": plan.action, "mode": plan.mode, "ok": ok,
            "failed": len(rows) - ok, "total": len(plan.items),
            "unprocessed": len(plan.items) - len(rows), "results": rows,
            "receipts": receipts, "error": failure, "cancelled": cancelled,
            "partial": bool(receipts) and bool(failure or cancelled),
            "summary": f"迁移冲突完成 {ok}/{len(plan.items)} 项，恢复回执 {len(receipts)} 项"}
