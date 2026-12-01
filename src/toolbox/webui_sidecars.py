"""L3 sidecar merge use cases shared by thin Web adapters.

The client selects sibling leaf names. Only server-held, expiring plans may
publish outputs; configuration, identities, sidecar hashes and media probe
results are verified again before the first write. Media are never modified.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
from pathlib import Path, PureWindowsPath
import secrets
import threading
import time

from .config_manager import (load_organize_context_readonly,
                             organize_context_readonly_session)
from .date_folders import date_folder_value, folder_date_label
from .media_file_guard import valid_name
from .organize_engine import VIDEO_EXTS
from .recording_file_store import (recording_directory, RecordingStoreError,
                                   RecordingPartialError)
from . import sidecar_merge as merge

_PLAN_TTL = 300
_MAX_PLANS = 128
_ROOT_ENTRIES = 4096
_MAX_FOLDERS = 500
_DAY_ENTRIES = 10000
_MAX_CANDIDATES = 1000
_MAX_MEDIA = 200
_SCAN_SECONDS = 3.0
_OPERATION_SECONDS = 60.0
_DURATION_TOLERANCE = 0.001  # Seconds: at most one millisecond of probe drift.
_PLANS = {}
_PLAN_LOCK = threading.Lock()


class SidecarCancelled(merge.SidecarAbort):
    """No output was published before the request was cancelled."""


class SidecarPartialError(RuntimeError):
    """Some outputs/recovery objects exist; callers must report a failed job."""
    def __init__(self, result):
        self.result = copy.deepcopy(result)
        details = []
        for output in result["outputs"]:
            text = output["name"]
            if output.get("backup"):
                text += "（恢复备份：" + output["backup"] + "）"
            details.append(text)
        recovery = result.get("recovery") or {}
        if recovery.get("name") and recovery.get("published"):
            details.append("已发布但核对未完成：" + recovery["name"])
        if recovery.get("backup"):
            details.append("未完成输出的恢复备份：" + recovery["backup"])
        super().__init__("附属文件合并未全部完成；请核对：" + "；".join(details))


def _context(raw=None):
    if raw is None:
        raw = load_organize_context_readonly()
    if (type(raw) is not dict or type(raw.get("work_dir")) is not str
            or type(raw.get("skip_subfolders")) is not list
            or any(type(name) is not str for name in raw["skip_subfolders"])):
        raise ValueError("工作目录配置无效")
    root = raw["work_dir"]
    if not root:
        raise ValueError("请先配置工作目录")
    return {"work_dir": os.path.normcase(os.path.abspath(root)),
            "skip_subfolders": sorted(set(raw["skip_subfolders"]))}


def _folder(value, context):
    if (not valid_name(value) or not date_folder_value(value)
            or value.casefold() in {name.casefold() for name in context["skip_subfolders"]}):
        raise ValueError("请选择工作目录内的日期文件夹")
    return value


def _deadline(seconds, is_cancelled=None):
    end = time.monotonic() + seconds
    def check():
        if is_cancelled is not None and is_cancelled():
            raise SidecarCancelled("附属文件合并已取消")
        if time.monotonic() > end:
            raise merge.SidecarAbort("附属文件处理超过时间预算，请缩小选择范围")
    return check


def _names(owner, limit, check):
    check()
    names = owner.names(max_entries=limit)
    check()
    return names


def _names_digest(names):
    return hashlib.sha256(json.dumps(names, ensure_ascii=False,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def sidecar_overview():
    context = _context()
    check = _deadline(_SCAN_SECONDS)
    folders = []
    skipped = 0
    with recording_directory(context["work_dir"]) as owner:
        names = _names(owner, _ROOT_ENTRIES, check)
        root_identity = owner.root_identity
        for name in names:
            check()
            if not date_folder_value(name) or name.casefold() in {
                    part.casefold() for part in context["skip_subfolders"]}:
                continue
            try:
                with recording_directory(context["work_dir"], name) as child:
                    if child.root_identity != root_identity:
                        raise ValueError("工作目录已变化，请刷新")
                    child.directory_snapshot()
            except RecordingStoreError:
                skipped += 1
                continue
            folders.append({"name": name, "label": folder_date_label(date_folder_value(name))})
            if len(folders) > _MAX_FOLDERS:
                raise ValueError("日期目录超过扫描预算，请缩小工作目录")
    check()
    return {"folders": folders, "complete": True, "skipped": skipped,
            "plan_ttl": _PLAN_TTL, "max_sources": merge.MAX_SOURCE_FILES}


def _kind(name):
    path = Path(name)
    if path.suffix.lower() in VIDEO_EXTS:
        return "videos"
    if name.endswith(merge.DANMAKU_SUFFIX):
        return "danmaku"
    if name.endswith(merge.TIMELINE_SUFFIX):
        return "timelines"
    if path.stem.endswith("_封面") and path.suffix.lower() in merge.COVER_SUFFIXES:
        return "covers"
    return ""


def _scan(owner, check):
    names = _names(owner, _DAY_ENTRIES, check)
    groups = {"videos": [], "danmaku": [], "timelines": [], "covers": []}
    snapshots = {}
    rejected = 0
    for name in names:
        check()
        kind = _kind(name)
        if not kind:
            continue
        try:
            snapshot = owner.snapshot(name, for_external=kind == "videos")
        except RecordingStoreError:
            rejected += 1
            continue
        snapshots[name] = snapshot
        groups[kind].append({"name": name, "size": snapshot["size"],
                             "mtime_ns": snapshot["mtime_ns"]})
        if len(snapshots) > _MAX_CANDIDATES:
            raise ValueError("附属文件候选超过扫描预算，请缩小日期目录")
    return names, groups, snapshots, rejected


def sidecar_candidates(folder):
    context = _context()
    folder = _folder(folder, context)
    check = _deadline(_SCAN_SECONDS)
    with recording_directory(context["work_dir"], folder) as owner:
        _names_, groups, _snapshots, rejected = _scan(owner, check)
    check()
    latest = max(groups["covers"], key=lambda item: (item["mtime_ns"], item["name"]), default=None)
    return {"folder": folder, **groups, "latest_cover": latest["name"] if latest else "",
            "complete": True, "rejected": rejected,
            "max_sources": merge.MAX_SOURCE_FILES,
            "max_total_bytes": merge.MAX_TOTAL_BYTES}


def _selection(payload, context):
    fields = {"folder", "target", "danmaku", "timelines", "include_cover"}
    if type(payload) is not dict or set(payload) != fields:
        raise ValueError("附属文件合并参数无效")
    folder = _folder(payload["folder"], context)
    target = payload["target"]
    if not valid_name(target) or Path(target).suffix.lower() not in VIDEO_EXTS:
        raise ValueError("请选择同日期目录内的目标视频")
    if type(payload["include_cover"]) is not bool:
        raise ValueError("封面选项必须为布尔值")
    result = {"folder": folder, "target": target, "include_cover": payload["include_cover"]}
    seen = set()
    for key, suffix in (("danmaku", merge.DANMAKU_SUFFIX), ("timelines", merge.TIMELINE_SUFFIX)):
        values = payload[key]
        if type(values) is not list or len(values) > merge.MAX_SOURCE_FILES:
            raise ValueError("附属文件列表无效")
        for name in values:
            if not valid_name(name) or not name.endswith(suffix) or name.casefold() in seen:
                raise ValueError("附属文件列表包含无效项或重复项")
            seen.add(name.casefold())
        result[key] = list(values)
    if len(seen) > merge.MAX_SOURCE_FILES:
        raise ValueError("最多选择 200 个附属文件")
    if not seen and not result["include_cover"]:
        raise ValueError("请选择需要合并的弹幕、时间轴或封面")
    return result


def _read(owner, name, limit, expected=None, *, verify=False):
    data = owner.read(name, max_bytes=limit, **({"expected": expected} if verify else {}))
    return data, owner.snapshot(name)


def _outputs(selection, cover):
    stem = Path(selection["target"]).stem
    outputs = []
    for key, kind, suffix in (("danmaku", "danmaku", merge.DANMAKU_SUFFIX),
                               ("timelines", "timelines", merge.TIMELINE_SUFFIX)):
        if selection[key]:
            outputs.append({"kind": kind, "name": stem + suffix})
    if cover and stem + "_封面" + Path(cover).suffix.lower() != cover:
        outputs.append({"kind": "cover",
                        "name": stem + "_封面" + Path(cover).suffix.lower()})
    if any(not valid_name(item["name"]) for item in outputs):
        raise ValueError("目标视频名称过长，无法生成附属文件名")
    if not outputs:
        raise ValueError("封面已匹配目标视频，无需复制")
    return outputs


def _prepare(owner, selection, check, *, expected=None):
    """Read/validate all inputs and prepare every byte before publishing any file."""
    names, groups, _snapshots, rejected = _scan(owner, check)
    if rejected:
        raise ValueError("日期目录含不可安全读取的候选，请处理后重新预览")
    digest = _names_digest(names)
    if expected is not None and digest != expected["names_digest"]:
        raise ValueError("日期目录内容已变化，请重新预览")
    for key in ("danmaku", "timelines"):
        choices = {item["name"] for item in groups[key]}
        if any(name not in choices for name in selection[key]):
            raise ValueError("所选附属文件不存在，请刷新")
    if selection["target"] not in {item["name"] for item in groups["videos"]}:
        raise ValueError("所选目标视频不存在，请刷新")
    cover = ""
    if selection["include_cover"]:
        latest = max(groups["covers"], key=lambda item: (item["mtime_ns"], item["name"]), default=None)
        if latest is None:
            raise ValueError("当前日期目录没有可用封面")
        cover = latest["name"]
    if expected is not None and cover != expected["cover"]:
        raise ValueError("最新封面已变化，请重新预览")
    outputs = _outputs(selection, cover)
    source_snapshots, output_snapshots, sources = {}, {}, {}
    total = 0
    for key in ("danmaku", "timelines"):
        sources[key] = []
        for name in selection[key]:
            check()
            data, snapshot = _read(owner, name, merge.MAX_SOURCE_BYTES,
                (expected["sources"].get(name) if expected is not None else None), verify=expected is not None)
            total += len(data)
            if total > merge.MAX_TOTAL_BYTES:
                raise merge.SidecarBudgetError("所选 JSON 附属文件合计超过 64 MiB")
            source_snapshots[name] = snapshot
            sources[key].append((name, data))
    cover_data = None
    if cover:
        check()
        cover_data, source_snapshots[cover] = _read(owner, cover, merge.MAX_COVER_BYTES,
            (expected["sources"].get(cover) if expected is not None else None), verify=expected is not None)
        merge.validate_cover_bytes(cover_data, Path(cover).suffix.lower())
    for output in outputs:
        check()
        name = output["name"]
        previous = owner.snapshot(name, missing_ok=True,
            **({"expected": expected["outputs"][name]} if expected is not None else {}))
        if previous is not None:
            if not valid_name(name + ".fmjj-recovery-" + "0" * 32 + ".bak"):
                raise ValueError("目标名称过长，无法保留恢复备份")
            _old, previous = _read(owner, name, merge.MAX_TOTAL_BYTES, previous, verify=True)
        output_snapshots[name] = previous
    media, durations, authorized = {}, {}, {}
    expected_media = expected["media"] if expected is not None else None
    expected_durations = expected["durations"] if expected is not None else None

    def pin_media(name, *, required=False):
        check()
        if name not in media:
            if len(media) >= _MAX_MEDIA:
                raise merge.SidecarAbort("时间轴引用媒体超过安全预算")
            if expected_media is not None and name not in expected_media:
                raise merge.SidecarAbort("时间轴媒体引用已变化，请重新预览")
            # Video candidates receive READ-only external pins from their first
            # open; they remain immutable through every probe and publication.
            snapshot = owner.snapshot(name, missing_ok=not required, for_external=True,
                **({"expected": expected_media[name]} if expected_media is not None else {}))
            media[name] = snapshot
        if required and media[name] is None:
            raise merge.SidecarAbort("目标视频已变化，请重新预览")
        return media[name] is not None

    def exists(raw):
        name = PureWindowsPath(raw).name
        if not valid_name(name) or Path(name).suffix.lower() not in VIDEO_EXTS:
            return False
        if pin_media(name):
            authorized[raw] = name
            return True
        return False

    target = selection["target"]
    target_path = str(owner.path / target)
    pin_media(target, required=True)
    authorized[target_path] = target

    def duration(raw):
        check()
        name = authorized[raw]
        if name in durations:
            return durations[name]
        try:
            value = float(merge._probe_duration(str(owner.path / name)) or 0)
            if not math.isfinite(value) or not 0 <= value <= 366 * 86400:
                value = 0.0
        except Exception:
            value = 0.0
        check()
        try:
            owner.snapshot(name, expected=media[name], for_external=True)
        except RecordingStoreError as exc:
            raise merge.SidecarAbort(str(exc)) from None
        if expected_durations is not None:
            planned = expected_durations.get(name)
            if planned is None or abs(value - planned) > _DURATION_TOLERANCE:
                raise merge.SidecarAbort("媒体时长与预览不一致，请重新预览")
            value = planned
        durations[name] = value
        return value

    created = expected["created_at_ms"] if expected is not None else int(time.time() * 1000)
    payloads, counts, warnings = {}, {}, []
    if sources["danmaku"]:
        payloads["danmaku"], counts["danmaku"] = merge.build_danmaku_payload(sources["danmaku"], check=check)
    if sources["timelines"]:
        payloads["timelines"], counts["timelines"] = merge.build_timeline_payload(
            sources["timelines"], target_path, duration_of=duration, source_exists=exists,
            check=check, created_at_ms=created)
    if cover_data is not None:
        payloads["cover"] = cover_data
        counts["cover"] = 1 if any(item["kind"] == "cover" for item in outputs) else 0
        if counts["cover"] == 0:
            warnings.append("最新封面已匹配目标视频，将保留原文件")
    for key in ("danmaku", "timelines"):
        if counts.get(key, {}).get("invalid"):
            warnings.append("部分" + ("弹幕行" if key == "danmaku" else "时间轴文件") + "无有效数据，合并时跳过")
    if counts.get("timelines", {}).get("estimated"):
        warnings.append("部分源视频缺失或时长不可读，将按墙钟间隔或目标剩余时长估算偏移")
    if expected_media is not None and set(media) != set(expected_media):
        raise ValueError("时间轴媒体引用已变化，请重新预览")
    if expected_durations is not None and set(durations) != set(expected_durations):
        raise ValueError("媒体探测结果已变化，请重新预览")
    prepared = []
    for output in outputs:
        data = payloads[output["kind"]]
        sha = hashlib.sha256(data).hexdigest()
        if expected is not None and sha != expected["prepared_sha"][output["name"]]:
            raise ValueError("附属文件合并结果与预览不一致，请重新预览")
        prepared.append({**output, "data": data, "sha256": sha})
    check()
    return {"names_digest": digest, "sources": source_snapshots, "outputs": output_snapshots,
            "cover": cover, "media": media, "durations": durations,
            "created_at_ms": created, "counts": counts, "warnings": warnings,
            "prepared_sha": {item["name"]: item["sha256"] for item in prepared}}, prepared


def _purge(now):
    for key, plan in list(_PLANS.items()):
        if plan["expires"] <= now:
            del _PLANS[key]


def preview_sidecar_merge(payload):
    # A native no-write/no-delete config pin closes the check-to-probe race;
    # merely re-reading the context after preparation cannot do so.
    with organize_context_readonly_session() as raw:
        context = _context(raw)
        selection = _selection(payload, context)
        check = _deadline(_OPERATION_SECONDS)
        with recording_directory(context["work_dir"], selection["folder"]) as owner:
            binding, prepared = _prepare(owner, selection, check)
            root_identity, identity = list(owner.root_identity), list(owner.identity)
    plan_id = secrets.token_urlsafe(32)
    now = time.monotonic()
    with _PLAN_LOCK:
        _purge(now)
        if len(_PLANS) >= _MAX_PLANS:
            raise ValueError("待确认预览过多，请稍后重试")
        _PLANS[plan_id] = {"context": context, "selection": selection, "binding": binding,
                           "root_identity": root_identity, "identity": identity, "expires": now + _PLAN_TTL}
    return {"plan_id": plan_id, "expires_in": _PLAN_TTL,
            "folder": selection["folder"], "target": selection["target"],
            "outputs": [{"kind": item["kind"], "name": item["name"], "bytes": len(item["data"]),
                         "will_backup": binding["outputs"][item["name"]] is not None} for item in prepared],
            "counts": copy.deepcopy(binding["counts"]), "warnings": list(binding["warnings"])}


def _progress(callback, done, total, text):
    if callback is not None:
        try:
            callback(done, total, text)
        except Exception:
            pass  # A status subscriber cannot interrupt a native publication.


def run_sidecar_merge(payload, on_progress=None, is_cancelled=None):
    if (type(payload) is not dict or set(payload) != {"plan_id", "confirmed"}
            or payload["confirmed"] is not True or type(payload["plan_id"]) is not str
            or len(payload["plan_id"]) != 43):
        raise ValueError("缺少有效的附属文件合并确认")
    with _PLAN_LOCK:
        _purge(time.monotonic())
        plan = _PLANS.pop(payload["plan_id"], None)
    if plan is None:
        raise ValueError("预览已失效或已使用，请重新预览")
    selection, binding = plan["selection"], plan["binding"]
    check = _deadline(_OPERATION_SECONDS, is_cancelled)
    result = {"folder": selection["folder"], "target": selection["target"],
              "outputs": [], "counts": copy.deepcopy(binding["counts"]),
              "warnings": list(binding["warnings"]), "partial": False, "cancelled": False}
    try:
        check()
        with organize_context_readonly_session() as raw:
            if _context(raw) != plan["context"]:
                raise ValueError("工作目录配置已变化，请重新预览")
            with recording_directory(plan["context"]["work_dir"], selection["folder"], write=True) as owner:
                if owner.root_identity != plan["root_identity"] or owner.identity != plan["identity"]:
                    raise ValueError("工作目录或日期目录已变化，请重新预览")
                _progress(on_progress, 0, 1, "正在核对附属文件预览")
                _current, prepared = _prepare(owner, selection, check, expected=binding)
                for index, output in enumerate(prepared):
                    check()
                    receipt = owner.backup_replace(output["name"], output["data"], binding["outputs"][output["name"]])
                    result["outputs"].append({"kind": output["kind"], **receipt})
                    written = owner.read(output["name"], max_bytes=merge.MAX_TOTAL_BYTES)
                    if hashlib.sha256(written).hexdigest() != output["sha256"]:
                        raise ValueError("输出内容核对失败")
                    _progress(on_progress, index + 1, len(prepared), "已完成 " + output["name"])
        return result
    except Exception as exc:
        if isinstance(exc, RecordingPartialError):
            result["recovery"] = dict(exc.receipt)
        if result["outputs"] or isinstance(exc, RecordingPartialError):
            result["partial"] = True
            result["cancelled"] = isinstance(exc, SidecarCancelled)
            raise SidecarPartialError(result) from None
        raise
