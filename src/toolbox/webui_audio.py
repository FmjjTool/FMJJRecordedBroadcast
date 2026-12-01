"""L3 audio workbench with bounded scans and identity-bound one-use plans.

The configuration owner is the sole settings writer. The recording-file owner
holds all configuration/directory/source identities and publishes outputs without
clobbering unrelated files. Audio removal is always a recoverable same-directory
move; an original audio input never enters the automatic removal set.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import PureWindowsPath
import re
import secrets
import threading
import time

from .config_manager import (convert_config_readonly_session,
                             save_audio_config_settings)
from .recording_file_store import (RecordingPartialError, RecordingStoreError,
                                   recording_directory)
from .utils import AUDIO_EXTS, VIDEO_EXTS

FIELDS = ("asr_enabled", "asr_engine", "asr_local_model", "asr_skip_existing",
          "asr_output_txt", "asr_delete_audio", "audio_extract_mode",
          "asr_language", "asr_chunk_minutes", "asr_concurrency")
FIELD_SPECS = {
    "asr_enabled": {"label": "提取后自动转字幕", "type": "bool", "default": False},
    "asr_engine": {"label": "识别引擎", "type": "select", "default": "bijian",
                   "choices": [["bijian", "B 接口"], ["jianying", "J 接口"],
                               ["local", "本地 Whisper"], ["whisper_api", "Whisper API"]]},
    "asr_local_model": {"label": "本地模型", "type": "select", "default": "base",
                        "choices": [[key, key] for key in ("tiny", "base", "small", "medium", "large-v3")]},
    "asr_skip_existing": {"label": "跳过已有非空 SRT", "type": "bool", "default": True},
    "asr_output_txt": {"label": "同时输出 TXT", "type": "bool", "default": True},
    "asr_delete_audio": {"label": "转录后移入恢复备份（仅本次新提取音频）", "type": "bool", "default": False},
    "audio_extract_mode": {"label": "提取音轨", "type": "select", "default": "first",
                           "choices": [["first", "第一条音轨"], ["all", "全部音轨"]]},
    "asr_language": {"label": "识别语言", "type": "str", "default": "zh",
                     "max_length": 16, "pattern": r"auto|[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?"},
    "asr_chunk_minutes": {"label": "每块分钟数", "type": "float", "default": 10,
                          "min": 0.5, "max": 60, "step": 0.5},
    "asr_concurrency": {"label": "识别并发数", "type": "int", "default": 3,
                        "min": 1, "max": 5, "step": 1},
}
_BOOL_FIELDS = {"asr_enabled", "asr_skip_existing", "asr_output_txt", "asr_delete_audio"}
_ENUM_FIELDS = {"asr_engine": {"bijian", "jianying", "local", "whisper_api"},
                "asr_local_model": {"tiny", "base", "small", "medium", "large-v3"},
                "audio_extract_mode": {"first", "all"}}
_MAX_FILE_BYTES = 8 * 1024**3
_MAX_TOTAL_BYTES = 32 * 1024**3
_MAX_SUBTITLE_BYTES = 16 * 1024**2
_MAX_SUBTITLE_TOTAL_BYTES = 64 * 1024**2
_MAX_AUDIO_OUTPUTS = 400
_MAX_SCAN_ENTRIES, _MAX_SCAN_DIRS, _MAX_SCAN_DEPTH = 4000, 400, 8
_MAX_SCAN_SECONDS, _PLAN_SECONDS = 3.0, 120.0
_PLAN_TTL, _MAX_PLANS = 300, 32
_DATE_FOLDER = re.compile(r"^20\d{6}(?:~20\d{6})?$")
_BEIJING = timezone(timedelta(hours=8))
_RECOVERY_SUFFIX_LENGTH = len(".fmjj-recovery-") + 32 + len(".bak")
_LOCK, _PLANS = threading.Lock(), {}
_NOTE = ("已有非空音频将复用；需替换的旧字幕、空音频以及转录后移除的提取音频，"
         "保留在原目录的 .fmjj-recovery-随机标识.bak 恢复备份中，不进入系统回收站，"
         "不自动清理。自动移除仅限本次新提取音频，复用音频与用户原始音频始终保留。")


class AudioCancelled(ValueError):
    pass


class _AudioError(ValueError):
    pass


@dataclass(frozen=True)
class _Plan:
    created: float
    kind: str
    root: str
    digest: str
    root_identity: tuple
    parents: dict
    items: tuple
    total_bytes: int
    options: dict


def _targets(paths, root, formats):
    from .webui_subtitle_delete import validate_recording_targets
    try:
        return validate_recording_targets(paths, root, formats)
    except ValueError as exc:
        raise _AudioError(str(exc)) from None


def validate_settings(patch, *, complete=False):
    """Public non-secret settings only; reject coercion and unknown keys."""
    if (type(patch) is not dict or not patch or set(patch) - set(FIELDS)
            or (complete and set(patch) != set(FIELDS))):
        raise ValueError("音频设置字段无效")
    for key, value in patch.items():
        if key in _BOOL_FIELDS:
            valid = type(value) is bool
        elif key in _ENUM_FIELDS:
            valid = type(value) is str and value in _ENUM_FIELDS[key]
        elif key == "asr_language":
            valid = (type(value) is str and len(value) <= 16
                     and (value == "auto" or re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?", value) is not None))
        elif key == "asr_chunk_minutes":
            valid = type(value) in (int, float) and math.isfinite(value) and 0.5 <= value <= 60
        else:
            valid = type(value) is int and 1 <= value <= 5
        if not valid:
            raise ValueError("音频设置值无效")
    return dict(patch)


def _values(config):
    return validate_settings({key: config.get(key) for key in FIELDS}, complete=True)


def _extract_adapter():
    from . import audio_engine
    return getattr(audio_engine, "extract_audio_track_to", None)


def _transcribe_adapter():
    from . import asr_engine
    return getattr(asr_engine, "transcribe_audio_safe", None)


def capabilities():
    return {"settings": True, "sources": True, "cleanup": True,
            "extract": callable(_extract_adapter()),
            "transcribe": callable(_transcribe_adapter())}


def settings():
    try:
        with convert_config_readonly_session() as config:
            values = _values(config)
        return {"fields": json.loads(json.dumps(FIELD_SPECS)),
                "values": values, "capabilities": capabilities()}
    except Exception as exc:
        raise ValueError(_public_error(exc)) from None


def save_settings(patch):
    values = validate_settings(patch)
    try:
        save_audio_config_settings(values)
        result = settings()
        if any(result["values"].get(key) != value for key, value in values.items()):
            raise _AudioError("音频设置保存后核对失败，请刷新后检查")
        return result
    except Exception as exc:
        raise ValueError(_public_error(exc)) from None


def _configuration(config):
    if type(config) is not dict:
        raise _AudioError("音频配置不可用")
    try:
        raw = json.dumps(config, ensure_ascii=True, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeError):
        raise _AudioError("音频配置不可用") from None
    root = config.get("work_dir")
    _targets(["audio-boundary.mp4"], root, VIDEO_EXTS | AUDIO_EXTS)
    return root, hashlib.sha256(raw).hexdigest()


def _public_error(exc):
    if isinstance(exc, (_AudioError, AudioCancelled, RecordingStoreError)):
        return str(exc)
    return "音频操作未能安全完成，请刷新后核对"


def _parent(value):
    folder, separator, leaf = value.rpartition("/")
    return (folder, leaf) if separator else ("", value)


def _join(folder, leaf):
    return folder + "/" + leaf if folder else leaf


def _kind(value):
    suffix = PureWindowsPath(value).suffix.casefold()
    return "video" if suffix in VIDEO_EXTS else "audio"


def _scan(root, limit, *, cleanup=False):
    files, scanned, directories, excluded = [], 0, 0, 0
    truncated, pending = False, [("", 0)]
    deadline = time.monotonic() + _MAX_SCAN_SECONDS
    today = datetime.now(_BEIJING).date().isoformat()
    while pending:
        if directories >= _MAX_SCAN_DIRS or time.monotonic() >= deadline:
            truncated = True
            break
        folder, depth = pending.pop()
        directories += 1
        try:
            with recording_directory(root, folder) as owner:
                remaining = _MAX_SCAN_ENTRIES - scanned
                if remaining < 1:
                    truncated = True
                    break
                names = owner.names(max_entries=remaining)
                for name in names:
                    if time.monotonic() >= deadline:
                        truncated = True
                        break
                    scanned += 1
                    relative = _join(folder, name)
                    suffix = PureWindowsPath(name).suffix.casefold()
                    try:
                        if suffix:
                            _targets([relative], root, {suffix})
                        else:
                            _targets([_join(relative, "scan-boundary.mp4")], root, VIDEO_EXTS)
                    except ValueError:
                        excluded += 1
                        continue
                    wanted = suffix in AUDIO_EXTS if cleanup else suffix in (VIDEO_EXTS | AUDIO_EXTS)
                    if wanted:
                        try:
                            snap = owner.snapshot(name)
                        except RecordingStoreError:
                            excluded += 1
                            continue
                        if len(files) >= limit:
                            truncated = True
                            break
                        stamp = snap["mtime_ns"] / 1_000_000_000
                        modified = datetime.fromtimestamp(stamp, _BEIJING).date().isoformat()
                        files.append({"path": relative, "name": name, "dir": folder,
                                      "size": snap["size"], "mtime": stamp,
                                      "kind": _kind(relative), "today": modified == today,
                                      "group": folder.split("/")[0] if folder else "根目录"})
                        continue
                    # Native directory opens reject files/reparse points without following them.
                    if name.startswith(".") or (cleanup and not folder and not _DATE_FOLDER.fullmatch(name)):
                        continue
                    try:
                        _targets([_join(relative, "scan-boundary.mp4")], root, VIDEO_EXTS)
                        with recording_directory(root, relative):
                            pass
                    except ValueError:
                        excluded += 1
                        continue
                    if depth >= _MAX_SCAN_DEPTH:
                        truncated = True
                    else:
                        pending.append((relative, depth + 1))
        except RecordingStoreError:
            if not folder:
                raise
            excluded += 1
        if truncated:
            break
    files.sort(key=lambda item: (-item["mtime"], item["path"].casefold(), item["path"]))
    return {"files": files, "total": len(files), "truncated": truncated,
            "scanned": scanned, "directories": directories, "excluded": excluded,
            "today": today}


def sources(limit=300):
    if type(limit) is not int or not 1 <= limit <= 2000:
        raise ValueError("扫描数量须为 1–2000 的整数")
    try:
        with convert_config_readonly_session() as config:
            root, _ = _configuration(config)
            return _scan(root, limit)
    except Exception as exc:
        raise ValueError(_public_error(exc)) from None


def overview():
    result = sources()
    return {"total": result["total"], "videos": sum(item["kind"] == "video" for item in result["files"]),
            "audios": sum(item["kind"] == "audio" for item in result["files"]),
            "today": sum(item["today"] for item in result["files"]),
            "truncated": result["truncated"], "capabilities": capabilities()}


def cleanup_candidates():
    try:
        with convert_config_readonly_session() as config:
            root, _ = _configuration(config)
            result = _scan(root, 2000, cleanup=True)
        groups = {}
        for item in result["files"]:
            groups.setdefault(item["group"], []).append(item)
        result["groups"] = [{"name": key, "files": groups[key]} for key in sorted(groups)]
        result["note"] = _NOTE
        return result
    except Exception as exc:
        raise ValueError(_public_error(exc)) from None


def _check(cancel, deadline=None):
    if cancel is not None and cancel():
        raise AudioCancelled("音频任务已取消")
    if deadline is not None and time.monotonic() >= deadline:
        raise _AudioError("音频计划校验超过时间预算，请缩小选择范围")


def _open_owners(stack, root, paths, *, write=False, plan=None):
    owners, parents, root_identity = {}, {}, None
    for folder in sorted({_parent(path)[0] for path in paths}, key=str.casefold):
        owner = stack.enter_context(recording_directory(root, folder, write=write))
        identity, current_root = tuple(owner.identity), tuple(owner.root_identity)
        if root_identity is not None and current_root != root_identity:
            raise _AudioError("工作目录已变化，请重新预览")
        if plan is not None and (current_root != plan.root_identity or identity != plan.parents.get(folder)):
            raise _AudioError("工作目录或文件目录已变化，请重新预览")
        owners[folder], parents[folder], root_identity = owner, identity, current_root
    return owners, parents, root_identity


def _snapshot(owner, name, *, missing=False, external=False, limit=_MAX_FILE_BYTES, check=None):
    value = owner.snapshot(name, missing_ok=missing, for_external=external)
    if value is not None:
        if value["size"] > limit:
            raise _AudioError("所选文件超过允许的大小预算")
        owner.hash(name, max_bytes=limit, expected=value, check=check)
        value = owner.snapshot(name, expected=value, for_external=external)
    return value


def _metadata_only(snapshot):
    reference = dict(snapshot)
    reference.pop("sha256", None)
    return reference


def _store(plan):
    with _LOCK:
        now = time.monotonic()
        for token, old in list(_PLANS.items()):
            if now - old.created >= _PLAN_TTL:
                del _PLANS[token]
        if len(_PLANS) >= _MAX_PLANS:
            raise ValueError("待确认音频计划过多，请稍后重试")
        token = secrets.token_hex(32)
        while token in _PLANS:
            token = secrets.token_hex(32)
        _PLANS[token] = plan
    return token


def _consume(token, confirmed, kind):
    if confirmed is not True:
        raise ValueError("请先确认音频操作及恢复备份说明")
    if type(token) is not str or re.fullmatch(r"[0-9a-f]{64}", token) is None:
        raise ValueError("音频计划无效，请重新预览")
    with _LOCK:
        plan = _PLANS.pop(token, None)
    if plan is None or time.monotonic() - plan.created >= _PLAN_TTL or plan.kind != kind:
        raise ValueError("音频计划已失效或已使用，请重新预览")
    return plan


def preview_cleanup(paths):
    try:
        with convert_config_readonly_session() as config:
            root, digest = _configuration(config)
            values = _cleanup_targets(paths, root)
            items, total = [], 0
            deadline = time.monotonic() + _PLAN_SECONDS
            with ExitStack() as stack:
                owners, parents, root_identity = _open_owners(stack, root, values)
                for value in values:
                    _check(None, deadline)
                    folder, name = _parent(value)
                    if len(name.encode("utf-16-le")) // 2 + _RECOVERY_SUFFIX_LENGTH > 255:
                        raise _AudioError("音频文件名过长，无法保留可识别的恢复备份")
                    snap = _snapshot(owners[folder], name, check=lambda: _check(None, deadline))
                    total += snap["size"]
                    if total > _MAX_TOTAL_BYTES:
                        raise _AudioError("所选音频总大小超过 32 GiB，请缩小选择范围")
                    items.append({"path": value, "snapshot": snap})
            plan = _Plan(time.monotonic(), "cleanup", root, digest, root_identity, parents, tuple(items), total, {})
        return {"plan_token": _store(plan), "count": len(items), "total_bytes": total,
                "expires_in": _PLAN_TTL, "mode": "backup_move", "note": _NOTE,
                "items": [{"path": item["path"], "bytes": item["snapshot"]["size"]} for item in items]}
    except Exception as exc:
        raise ValueError(_public_error(exc)) from None


def _recovery(receipt, path, *, removed=False):
    folder, name = _parent(path)
    if type(receipt) is not dict or receipt.get("name") != name:
        raise _AudioError("文件操作回执异常，请核对原目录")
    backup = receipt.get("backup", "")
    if (type(backup) is not str or (backup and re.fullmatch(
            re.escape(name) + r"\.fmjj-recovery-[0-9a-f]{32}\.bak", backup) is None)):
        raise _AudioError("恢复备份回执异常，请核对原目录")
    if removed and (not backup or receipt.get("removed") is not True or receipt.get("mode") != "backup_move"):
        raise _AudioError("音频移除回执异常，请核对原目录")
    if not removed and receipt.get("published") is not True:
        raise _AudioError("音频输出回执异常，请核对原目录")
    return {"path": path, "backup": _join(folder, backup) if backup else "",
            "verified": receipt.get("verified", True) is True,
            "removed": removed, "published": receipt.get("published") is True}


def _cleanup_targets(paths, root):
    values = _targets(paths, root, AUDIO_EXTS)
    for value in values:
        folder, _ = _parent(value)
        if folder and _DATE_FOLDER.fullmatch(folder.split("/")[0]) is None:
            raise _AudioError("音频清理仅接受工作目录根下或日期目录中的文件")
    return values


def _retained_receipt(receipt, path, *, removed=False):
    try:
        result = _recovery(receipt, path, removed=removed)
        result["verified"] = False
        return result
    except ValueError:
        # Even a damaged receipt may contain the one structurally trusted backup.
        folder, name = _parent(path)
        result = {"path": path, "verified": False, "state_uncertain": True}
        if (type(receipt) is dict and receipt.get("name") == name
                and type(receipt.get("backup")) is str
                and re.fullmatch(re.escape(name) + r"\.fmjj-recovery-[0-9a-f]{32}\.bak", receipt["backup"])):
            result["backup"] = _join(folder, receipt["backup"])
        return result


def _append_receipt(receipts, receipt, path, *, removed=False):
    try:
        result = _recovery(receipt, path, removed=removed)
    except ValueError:
        receipts.append(_retained_receipt(receipt, path, removed=removed))
        raise
    receipts.append(result)
    return result


def _callbacks(on_progress, is_cancelled):
    if ((on_progress is not None and not callable(on_progress))
            or (is_cancelled is not None and not callable(is_cancelled))):
        raise ValueError("任务回调格式无效")


def execute_cleanup(plan_token, confirmed=False, on_progress=None, is_cancelled=None):
    _callbacks(on_progress, is_cancelled)
    plan = _consume(plan_token, confirmed, "cleanup")
    results, failure, cancelled = [], "", False
    current = None
    try:
        with convert_config_readonly_session() as config:
            root, digest = _configuration(config)
            if root != plan.root or digest != plan.digest:
                raise _AudioError("配置已变化，请重新预览")
            values = _cleanup_targets([item["path"] for item in plan.items], root)
            with ExitStack() as stack:
                owners, _, _ = _open_owners(stack, root, values, write=True, plan=plan)
                deadline = time.monotonic() + _PLAN_SECONDS
                for item in plan.items:
                    folder, name = _parent(item["path"])
                    _check(is_cancelled, deadline)
                    owners[folder].hash(name, expected=item["snapshot"], check=lambda: _check(is_cancelled, deadline))
                for index, item in enumerate(plan.items):
                    _check(is_cancelled)
                    current = item
                    folder, name = _parent(item["path"])
                    try:
                        # The entire batch was just hashed through held no-write
                        # pins; retain that digest instead of rehashing uncancellably.
                        receipt = owners[folder].backup_remove(name, _metadata_only(item["snapshot"]))
                    except RecordingPartialError as exc:
                        results.append(dict(_retained_receipt(exc.receipt, item["path"], removed=True), ok=False))
                        current = None
                        raise _AudioError("音频移动后的校验未完成，恢复备份保留，请核对原目录") from None
                    try:
                        result = _recovery(receipt, item["path"], removed=True)
                    except ValueError:
                        results.append(dict(_retained_receipt(receipt, item["path"], removed=True), ok=False))
                        current = None
                        raise
                    if receipt.get("sha256") != item["snapshot"]["sha256"] or receipt.get("bytes") != item["snapshot"]["size"]:
                        results.append(dict(_retained_receipt(receipt, item["path"], removed=True), ok=False))
                        current = None
                        raise _AudioError("音频移动回执与计划不一致，恢复备份保留，请核对原目录")
                    results.append(dict(result, ok=True))
                    current = None
                    if on_progress is not None:
                        on_progress(index + 1, len(plan.items), item["path"])
    except AudioCancelled:
        cancelled = True
    except Exception as exc:
        failure = _public_error(exc)
        if current is not None:
            results.append({"path": current["path"], "ok": False, "error": failure})
    ok = sum(item.get("ok") is True for item in results)
    failed = sum(item.get("ok") is False for item in results)
    return {"ok": ok, "failed": failed, "total": len(plan.items),
            "unprocessed": len(plan.items) - len(results), "results": results,
            "cancelled": cancelled, "partial": bool(results) and (bool(failure) or cancelled),
            "error": failure, "summary": f"音频移入恢复备份 {ok} 个，失败 {failed} 个"}


def _tracks(source):
    from .audio_engine import probe_audio_tracks
    from .edit_engine import track_extension
    tracks = probe_audio_tracks(source)
    if type(tracks) is not list or not 0 < len(tracks) <= 32:
        raise _AudioError("音轨数量无效或文件内没有可用音轨")
    result, seen = [], set()
    for stream in tracks:
        if (type(stream) is not dict or stream.get("codec_type") != "audio"
                or type(stream.get("index")) is not int or not 0 <= stream["index"] <= 1023
                or stream["index"] in seen):
            raise _AudioError("音轨信息无效")
        ext = track_extension(stream)
        if type(ext) is not str or re.fullmatch(r"\.[a-z0-9]{2,5}", ext) is None:
            raise _AudioError("音轨输出格式无效")
        result.append({"index": stream["index"], "ext": ext})
        seen.add(stream["index"])
    return result


def preview(paths, all_tracks=None, transcribe=None, summarize=True):
    for value in (all_tracks, transcribe):
        if value is not None and type(value) is not bool:
            raise ValueError("音频任务选项须为布尔值")
    if type(summarize) is not bool:
        raise ValueError("总结选项须为布尔值")
    try:
        with convert_config_readonly_session() as config:
            root, digest = _configuration(config)
            opts = _values(config)
            opts.update(all_tracks=opts["audio_extract_mode"] == "all" if all_tracks is None else all_tracks,
                        transcribe=opts["asr_enabled"] if transcribe is None else transcribe, summarize=summarize)
            values = _targets(paths, root, VIDEO_EXTS | AUDIO_EXTS)
            if any(_kind(value) == "video" for value in values) and not callable(_extract_adapter()):
                raise _AudioError("受保护的音轨提取接口尚未就绪")
            if opts["transcribe"] and not callable(_transcribe_adapter()):
                raise _AudioError("受保护的语音识别接口尚未就绪")
            items, total, targets, output_count = [], 0, {value.casefold() for value in values}, 0
            deadline = time.monotonic() + _PLAN_SECONDS
            with ExitStack() as stack:
                owners, parents, root_identity = _open_owners(stack, root, values)
                for value in values:
                    _check(None, deadline)
                    folder, name = _parent(value)
                    owner = owners[folder]
                    snap = _snapshot(owner, name, external=True, check=lambda: _check(None, deadline))
                    if not snap["size"]:
                        raise _AudioError("所选源文件为空，请重新扫描")
                    total += snap["size"]
                    item = {"path": value, "snapshot": snap, "kind": _kind(value), "tracks": []}
                    if item["kind"] == "video":
                        tracks = _tracks(owner.path / name)
                        for stream in tracks if opts["all_tracks"] else tracks[:1]:
                            suffix = "_音轨" + str(stream["index"]) if opts["all_tracks"] else ""
                            output = PureWindowsPath(name).stem + suffix + stream["ext"]
                            relative = _join(folder, output)
                            _targets([relative], root, {stream["ext"]})
                            if relative.casefold() in targets:
                                raise _AudioError("所选文件的音频输出互相冲突，请分别处理")
                            targets.add(relative.casefold())
                            existing = _snapshot(owner, output, missing=True, check=lambda: _check(None, deadline))
                            output_count += 1
                            if output_count > _MAX_AUDIO_OUTPUTS:
                                raise _AudioError("本批音轨输出超过 400 个，请缩小选择范围")
                            if ((existing is not None and not existing["size"]
                                 or opts["transcribe"] and opts["asr_delete_audio"] and not existing)
                                    and len(output.encode("utf-16-le")) // 2 + _RECOVERY_SUFFIX_LENGTH > 255):
                                raise _AudioError("音频输出名过长，无法保留可识别的恢复备份")
                            if existing is not None:
                                total += existing["size"]
                            item["tracks"].append(dict(stream, path=relative, snapshot=existing, reuse=bool(existing and existing["size"])))
                    audio_path = item["tracks"][0]["path"] if item["tracks"] else value
                    item["audio"] = audio_path
                    item["subtitles"] = []
                    if opts["transcribe"]:
                        item["skip_subtitle"] = False
                        for ext in ([".srt", ".txt"] if opts["asr_output_txt"] else [".srt"]):
                            subtitle = str(PureWindowsPath(audio_path).with_suffix(ext)).replace("\\", "/")
                            _targets([subtitle], root, {ext})
                            if subtitle.casefold() in targets:
                                raise _AudioError("字幕输出与其它所选文件冲突，请分别处理")
                            targets.add(subtitle.casefold())
                            _, leaf = _parent(subtitle)
                            existing = _snapshot(owner, leaf, missing=True, limit=_MAX_SUBTITLE_BYTES, check=lambda: _check(None, deadline))
                            if (existing is not None
                                    and not (ext == ".srt" and opts["asr_skip_existing"] and existing["size"])
                                    and len(leaf.encode("utf-16-le")) // 2 + _RECOVERY_SUFFIX_LENGTH > 255):
                                raise _AudioError("字幕文件名过长，无法保留可识别的恢复备份")
                            item["subtitles"].append({"path": subtitle, "snapshot": existing})
                            if ext == ".srt" and opts["asr_skip_existing"] and existing and existing["size"]:
                                item["skip_subtitle"] = True
                                break
                    if total > _MAX_TOTAL_BYTES:
                        raise _AudioError("本批源文件和复用音频超过 32 GiB，请缩小选择范围")
                    items.append(item)
            plan = _Plan(time.monotonic(), "extract", root, digest, root_identity, parents, tuple(items), total, opts)
        return {"plan_token": _store(plan), "count": len(items), "total_bytes": total,
                "expires_in": _PLAN_TTL, "note": _NOTE,
                "options": {key: opts[key] for key in ("all_tracks", "transcribe", "summarize", "asr_delete_audio")},
                "items": [{"path": item["path"], "kind": item["kind"],
                           "outputs": [{"path": track["path"], "reuse": track["reuse"]} for track in item["tracks"]],
                           "skip_subtitle": item.get("skip_subtitle", False)} for item in items]}
    except Exception as exc:
        raise ValueError(_public_error(exc)) from None


def _validate_segments(segments):
    if type(segments) is not list or not 0 < len(segments) <= 100000:
        raise _AudioError("识别结果为空或超过字幕条目预算")
    previous, text_bytes, meaningful = -1, 0, False
    for segment in segments:
        if (type(getattr(segment, "start_ms", None)) is not int
                or type(getattr(segment, "end_ms", None)) is not int
                or not 0 <= segment.start_ms <= segment.end_ms <= 7 * 24 * 3600 * 1000
                or segment.start_ms < previous
                or type(getattr(segment, "text", None)) is not str
                or len(segment.text) > 100000 or "\x00" in segment.text):
            raise _AudioError("识别结果字段无效")
        text_bytes += len(segment.text.encode("utf-8"))
        meaningful = meaningful or bool(segment.text.strip())
        if text_bytes > _MAX_SUBTITLE_BYTES // 2:
            raise _AudioError("识别结果文本超过字幕预算")
        previous = segment.start_ms
    if not meaningful:
        raise _AudioError("识别结果不包含有效文本")
    return segments


def _preflight(owner, name, snapshot, cancel, deadline, *, external=False, limit=_MAX_FILE_BYTES):
    _check(cancel, deadline)
    reference = dict(snapshot) if snapshot is not None else None
    if reference is not None:
        reference.pop("sha256", None)
    owner.snapshot(name, missing_ok=True, expected=reference, for_external=external)
    if snapshot is not None:
        owner.hash(name, max_bytes=limit, expected=snapshot, check=lambda: _check(cancel, deadline))


def execute(plan_token, confirmed=False, on_progress=None, is_cancelled=None):
    """Execute a consumed plan; retain every published output/recovery receipt."""
    _callbacks(on_progress, is_cancelled)
    plan = _consume(plan_token, confirmed, "extract")
    rows, transcripts, receipts, output_snapshots = [], [], [], {}
    produced_bytes, subtitle_bytes = 0, 0
    cancelled, failure, current = False, "", None
    try:
        with convert_config_readonly_session() as config:
            root, digest = _configuration(config)
            if root != plan.root or digest != plan.digest:
                raise _AudioError("配置已变化，请重新预览")
            opts = plan.options
            extract, transcribe = _extract_adapter(), _transcribe_adapter()
            if any(item["kind"] == "video" for item in plan.items) and not callable(extract):
                raise _AudioError("受保护的音轨提取接口尚未就绪")
            if opts["transcribe"] and not callable(transcribe):
                raise _AudioError("受保护的语音识别接口尚未就绪")
            paths = _targets([item["path"] for item in plan.items], root, VIDEO_EXTS | AUDIO_EXTS)
            with ExitStack() as stack:
                owners, _, _ = _open_owners(stack, root, paths, write=True, plan=plan)
                deadline = time.monotonic() + _PLAN_SECONDS
                # Complete batch preflight before the first new output or replacement.
                for item in plan.items:
                    folder, name = _parent(item["path"])
                    owner = owners[folder]
                    _check(is_cancelled, deadline)
                    _preflight(owner, name, item["snapshot"], is_cancelled, deadline, external=True)
                    for target in item["tracks"] + item["subtitles"]:
                        _, leaf = _parent(target["path"])
                        _preflight(owner, leaf, target["snapshot"], is_cancelled, deadline,
                                   external=bool(target.get("reuse")),
                                   limit=_MAX_SUBTITLE_BYTES if target in item["subtitles"] else _MAX_FILE_BYTES)
                for index, item in enumerate(plan.items):
                    _check(is_cancelled)
                    current = item
                    folder, name = _parent(item["path"])
                    owner = owners[folder]
                    row = {"file": item["path"], "kind": item["kind"], "outputs": [], "ok": False}
                    rows.append(row)
                    for target in item["tracks"]:
                        _check(is_cancelled)
                        _, leaf = _parent(target["path"])
                        if target["reuse"]:
                            output_snapshots[target["path"]] = target["snapshot"]
                            row["outputs"].append({"path": target["path"], "reused": True})
                            continue
                        with owner.external_output() as temporary:
                            result = extract(owner.path / name, target["index"], temporary.path, target["ext"], cancel=is_cancelled)
                            if type(result) is not dict or result.get("cancelled") is True:
                                if type(result) is dict and result.get("cancelled") is True:
                                    raise AudioCancelled("音频任务已取消")
                                raise _AudioError("音轨提取接口回执无效")
                            if result.get("ok") is not True:
                                raise _AudioError("音轨提取失败，源文件保留")
                            _check(is_cancelled)
                            with owner.seal_external(temporary, _MAX_FILE_BYTES) as stage_snapshot:
                                if produced_bytes + stage_snapshot["size"] > _MAX_TOTAL_BYTES:
                                    raise _AudioError("本批新提取音频超过 32 GiB，已停止发布")
                                produced = _tracks(temporary.path)
                                if len(produced) != 1 or produced[0]["ext"] != target["ext"]:
                                    raise _AudioError("音轨输出格式与计划不一致，已拒绝发布")
                                try:
                                    receipt = owner.publish_external(temporary, leaf, target["snapshot"])
                                except RecordingPartialError as exc:
                                    receipts.append(_retained_receipt(exc.receipt, target["path"]))
                                    raise
                                _append_receipt(receipts, receipt, target["path"])
                                produced_bytes += stage_snapshot["size"]
                        pinned = owner.snapshot(leaf, expected=stage_snapshot, for_external=True)
                        owner.hash(leaf, expected=pinned, check=lambda: _check(is_cancelled))
                        output_snapshots[target["path"]] = owner.snapshot(leaf, expected=pinned, for_external=True)
                        row["outputs"].append({"path": target["path"], "reused": False})
                    _, audio_name = _parent(item["audio"])
                    if opts["transcribe"]:
                        if item["skip_subtitle"]:
                            subtitle = item["subtitles"][0]["path"]
                            row["subtitle_skipped"] = True
                        else:
                            audio_snapshot = owner.snapshot(audio_name, for_external=True)
                            try:
                                segments = transcribe(owner.path / audio_name, opts["asr_engine"],
                                    local_model=opts["asr_local_model"], language=opts["asr_language"],
                                    chunk_sec=int(opts["asr_chunk_minutes"] * 60),
                                    concurrency=opts["asr_concurrency"], cancel=is_cancelled,
                                    whisper_api={"base_url": config.get("asr_whisper_base", ""),
                                                 "api_key": config.get("asr_whisper_key", ""),
                                                 "model": config.get("asr_whisper_model", "whisper-1")})
                            except Exception as exc:
                                from . import asr_engine
                                cancelled_type = getattr(asr_engine, "AsrCancelled", None)
                                if isinstance(cancelled_type, type) and isinstance(exc, cancelled_type):
                                    raise AudioCancelled("音频任务已取消") from None
                                raise
                            _check(is_cancelled)
                            owner.hash(audio_name, expected=audio_snapshot, check=lambda: _check(is_cancelled))
                            from .asr_engine import build_plain_text, build_srt
                            segments = _validate_segments(segments)
                            payloads = [build_srt(segments)]
                            if opts["asr_output_txt"]:
                                payloads.append(build_plain_text(segments))
                            encoded = [value.encode("utf-8") for value in payloads]
                            if any(not value.strip() or len(value) > _MAX_SUBTITLE_BYTES for value in encoded):
                                raise _AudioError("字幕输出为空或超过 16 MiB 预算")
                            if subtitle_bytes + sum(map(len, encoded)) > _MAX_SUBTITLE_TOTAL_BYTES:
                                raise _AudioError("本批字幕输出超过 64 MiB，已停止发布")
                            for target, data in zip(item["subtitles"], encoded):
                                _check(is_cancelled)
                                _, leaf = _parent(target["path"])
                                try:
                                    receipt = owner.backup_replace(leaf, data, target["snapshot"])
                                except RecordingPartialError as exc:
                                    receipts.append(_retained_receipt(exc.receipt, target["path"]))
                                    raise
                                _append_receipt(receipts, receipt, target["path"])
                                subtitle_bytes += len(data)
                            subtitle = item["subtitles"][-1]["path"]
                            row["subtitle_generated"] = True
                            # Only extracted tracks qualify; original audio inputs never do.
                            if opts["asr_delete_audio"] and item["tracks"]:
                                for target in item["tracks"]:
                                    if target["reuse"]:
                                        continue
                                    _check(is_cancelled)
                                    _, leaf = _parent(target["path"])
                                    reference = output_snapshots[target["path"]]
                                    snap = owner.rebind(leaf, _metadata_only(reference))
                                    # Rebind has a necessary handle handoff. Recheck
                                    # content after it before the first mutation.
                                    owner.hash(leaf, expected=reference, check=lambda: _check(is_cancelled))
                                    try:
                                        receipt = owner.backup_remove(leaf, _metadata_only(snap))
                                    except RecordingPartialError as exc:
                                        receipts.append(_retained_receipt(exc.receipt, target["path"], removed=True))
                                        raise
                                    _append_receipt(receipts, receipt, target["path"], removed=True)
                        if opts["summarize"]:
                            transcripts.append({"name": PureWindowsPath(subtitle).name, "rel": subtitle})
                    row["ok"] = True
                    current = None
                    if on_progress is not None:
                        on_progress(index + 1, len(plan.items), item["path"])
    except AudioCancelled:
        cancelled = True
    except Exception as exc:
        failure = _public_error(exc)
        if current is not None and rows:
            rows[-1]["error"] = failure
    ok = sum(row["ok"] is True for row in rows)
    failed = sum(row["ok"] is False for row in rows)
    if cancelled or failure:
        transcripts = []
    return {"ok": ok, "failed": failed, "total": len(plan.items),
            "unprocessed": len(plan.items) - len(rows), "results": rows,
            "transcripts": transcripts, "receipts": receipts, "cancelled": cancelled,
            "partial": bool(receipts or any(row["ok"] for row in rows)) and bool(cancelled or failure),
            "error": failure, "summary": f"音频任务完成 {ok} 个，失败 {failed} 个"}
