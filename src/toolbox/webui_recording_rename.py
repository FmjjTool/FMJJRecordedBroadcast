"""L3: confirmed, identity-bound recording rename and recoverable metadata.

Plans are process-local capabilities, valid once for five minutes. The shared
recording_file_store owns all file mutations; config_manager owns settings.
Multi-file changes are recoverable steps, never described as one transaction.
No account, history database or external publication is changed here.
"""
from __future__ import annotations

from contextlib import ExitStack
import copy
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import threading
import time

from . import config_manager, video_meta
from .date_folders import date_folder_range, format_date_range, split_date_range
from .media_file_guard import valid_name, validate_relative_paths
from .media_process import run_media
from .organize_engine import VIDEO_EXTS
from .recording_file_store import recording_directory, RecordingPartialError
from .rename_engine import (companion_name_plan, extract_file_title, extract_time_str,
                            is_standard_recording_name)
from .sidecar_merge import _decode_bounded
from .timecode import probe
from .utils import (clean_special_chars, extract_date_range_from_filename,
                    extract_start_datetime, video_end_date)
from .webui_rename_settings import FIELDS, validate_settings

_TTL = 300
_MAX_PLANS = 32
_MAX_PLAN_BYTES = 32 * 1024 * 1024
_MAX_FILES = 200
_MAX_NAMES = 10000
_MAX_BYTES = 8 * 1024 * 1024
_MAX_MEDIA_BYTES = 64 * 1024**3
_OPERATION_SECONDS = 240
_PLANS = {}
_LOCK = threading.Lock()
_STATE_DIRS = {"config", "configs", "settings", "auth", "credentials",
               "profile", "profiles", "login", "session", "sessions",
               "cookie", "cookies", "token", "tokens", "account", "accounts"}
_STATE_FILES = {"cookie.txt", "cookies.txt", "cookies.json", "cookie.json",
                "config.json", "storage_state.json", "tcdoc_state.json",
                "accounts.json", "accounts.txt", "credentials.json", "token.json"}


class RenameCancelled(RuntimeError):
    pass


class RenamePartialError(RuntimeError):
    def __init__(self, result):
        self.result = copy.deepcopy(result)
        super().__init__("命名未全部完成；已完成的改名和恢复备份保留，请核对回执")


def _check(deadline, cancelled=None):
    if cancelled is not None and cancelled():
        raise RenameCancelled("命名已取消")
    if time.monotonic() >= deadline:
        raise ValueError("命名超过时间预算，请重新预览")


def _context(raw):
    values = validate_settings({key: getattr(raw["rename"], key) for key in FIELDS})
    root = raw.get("work_dir")
    skip = raw.get("skip_subfolders")
    if (type(root) is not str or not re.match(r"^[A-Za-z]:[\\/]", root) or type(skip) is not list
            or any(type(part) is not str for part in skip)
            or any(part.casefold() in _STATE_DIRS for part in PureWindowsPath(root).parts[1:])):
        raise ValueError("工作目录配置无效")
    return {"work_dir": os.path.normcase(os.path.abspath(root)),
            "skip_subfolders": sorted(set(skip)), "values": values}


def _completion(owner, folder):
    """A complete bounded folder observation, never an upload authorization."""
    names = owner.names(_MAX_NAMES)
    videos = [name for name in names if Path(name).suffix.lower() in VIDEO_EXTS]
    if len(videos) > _MAX_FILES:
        return {"complete": False, "ready": False, "reason": "video_budget",
                "folder": folder, "total": len(videos), "remaining": None, "paths": []}
    snapshots = []
    remaining = 0
    for name in videos:
        snapshot = owner.snapshot(name)
        standard = is_standard_recording_name(name)
        remaining += int(not standard)
        snapshots.append({"path": (folder + "/" if folder else "") + name,
                          "size": snapshot["size"], "mtime_ns": snapshot["mtime_ns"],
                          "standard": standard})
    return {"complete": True, "ready": bool(videos) and remaining == 0,
            "folder": folder, "total": len(videos), "remaining": remaining,
            "paths": [row["path"] for row in snapshots] if remaining == 0 else [],
            "files": snapshots, "requires_upload_inspection": True}


def completion(folder):
    """Read-only exact completion/handoff check for one configured directory."""
    if type(folder) is not str:
        raise ValueError("目录格式无效")
    normalized = validate_relative_paths([folder])[0] if folder else ""
    with config_manager.rename_context_readonly_session() as raw:
        context = _context(raw)
        if any(part.casefold() in _STATE_DIRS or part.casefold() in {value.casefold() for value in context["skip_subfolders"]}
               for part in normalized.split("/") if part):
            raise ValueError("当前目录不允许用于投稿交接")
        with recording_directory(context["work_dir"], normalized) as owner:
            return _completion(owner, normalized)


def _selection(payload, context):
    allowed = {"path", "account", "types", "danmu", "platform", "title",
               "copyright", "title_mode", "end_date"}
    if type(payload) is not dict or set(payload) - allowed:
        raise ValueError("命名参数包含不支持的字段")
    path = validate_relative_paths([payload.get("path")])[0]
    parts = path.split("/")
    if (any(part.casefold() in _STATE_DIRS for part in parts[:-1])
            or any(part.casefold() in {v.casefold() for v in context["skip_subfolders"]}
                   for part in parts[:-1])
            or Path(parts[-1]).suffix.lower() not in VIDEO_EXTS):
        raise ValueError("请选择工作目录内允许处理的视频")
    values = context["values"]
    account, platform, types = payload.get("account"), payload.get("platform"), payload.get("types")
    if type(account) is not str or account not in values["account_list"]:
        raise ValueError("请选择当前配置中的直播账户")
    if type(platform) is not str or (platform and platform not in values["platform_list"]):
        raise ValueError("请选择当前配置中的直播平台")
    if (type(types) is not list or not 1 <= len(types) <= 128
            or any(type(item) is not str or item not in values["live_types"] for item in types)
            or len({item.casefold() for item in types}) != len(types)):
        raise ValueError("请按顺序选择当前配置中不重复的直播类型")
    danmu, copyright = payload.get("danmu"), payload.get("copyright", False)
    if type(danmu) is not bool or type(copyright) is not bool:
        raise ValueError("命名开关格式无效")
    title, mode = payload.get("title", ""), payload.get("title_mode", "manual")
    if (type(title) is not str or len(title) > 1024 or "\0" in title
            or any(0xD800 <= ord(char) <= 0xDFFF for char in title)
            or type(mode) is not str or mode not in {"auto", "manual", "none"}):
        raise ValueError("标题格式无效")
    end_date = payload.get("end_date", "")
    if type(end_date) is not str or (end_date and not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", end_date)):
        raise ValueError("结束日期格式无效")
    if copyright and not values["extra_info"].strip():
        raise ValueError("写入版权属性需要先填写附加信息")
    return {"path": path, "folder": "/".join(parts[:-1]), "name": parts[-1],
            "account": account, "types": list(types), "danmu": danmu,
            "platform": platform, "title": title.strip(), "title_mode": mode,
            "copyright": copyright, "end_date": end_date}


def _duration(owner, name):
    try:
        value = float(probe(str(owner.path / name))["duration"])
    except Exception:
        raise ValueError("无法可靠读取视频时长，命名未执行") from None
    if not math.isfinite(value) or not 0 < value <= 366 * 86400:
        raise ValueError("视频时长无效或超过允许范围")
    return value


def _names_digest(names):
    return hashlib.sha256(json.dumps(names, ensure_ascii=False).encode("utf-8")).hexdigest()


def _date_and_name(selection, duration):
    name, folder = selection["name"], selection["folder"]
    start, last = extract_date_range_from_filename(name)
    folder_start, folder_end = date_folder_range(Path(folder).name) if folder else ("", "")
    start = start or folder_start
    first, _ = split_date_range(start)
    if not first:
        raise ValueError("文件名和所在目录都没有有效录制日期")
    last = max(first, last or first, folder_end or first)
    computed = video_end_date(name, duration=duration, fallback_date=first)
    if not computed:
        raise ValueError("无法计算录制结束日期")
    last = max(last, computed)
    if selection["end_date"]:
        explicit, explicit_end = split_date_range(selection["end_date"])
        if not explicit or explicit != explicit_end or explicit < last:
            raise ValueError("结束日期不得早于视频推算日期或既有日期范围")
        last = explicit
    if (datetime.strptime(last, "%Y%m%d") - datetime.strptime(first, "%Y%m%d")).days > 366:
        raise ValueError("录制日期范围超过一年")
    title = (extract_file_title(name) if selection["title_mode"] == "auto"
             else selection["title"] if selection["title_mode"] == "manual" else "")
    parts = [format_date_range(first, last, dashed=True), extract_time_str(name),
             selection["account"], "+".join(selection["types"]),
             "有弹幕" if selection["danmu"] else "无弹幕"]
    if selection["platform"]:
        parts.append(selection["platform"])
    if title:
        cleaned = clean_special_chars(title)
        if cleaned:
            parts.append(cleaned)
    target = "_".join(parts) + Path(name).suffix.lower()
    if not valid_name(target):
        raise ValueError("新文件名无效或过长，请缩短账户、类型或标题")
    new_folder = folder
    if folder and folder_start and folder_end and last > folder_end:
        if not split_date_range(folder_start)[0] or not split_date_range(folder_end)[0]:
            raise ValueError("日期目录范围无效")
        leaf = Path(folder).name
        suffix = re.sub(r"^~20\d{6}", "", leaf[8:])
        new_leaf = format_date_range(folder_start, last) + suffix
        if not valid_name(new_leaf):
            raise ValueError("扩展后的日期目录名无效")
        new_folder = str(Path(folder).with_name(new_leaf)).replace("\\", "/")
    return target, new_folder, first, last


def _timeline(data, old_path, new_path, rename_map, folder_changed, check):
    value = _decode_bounded(data, check)
    if type(value) is not dict or type(value.get("files", [])) is not list:
        raise ValueError("时间轴结构无效，未执行命名")
    changed = False
    old_key = os.path.normcase(os.path.abspath(old_path))
    for item in value.get("files", []):
        check()
        if type(item) is not dict:
            raise ValueError("时间轴记录结构无效")
        raw = item.get("file")
        if not raw:
            continue
        if type(raw) is not str or len(raw) > 16000:
            raise ValueError("时间轴文件引用无效")
        win = PureWindowsPath(raw)
        # References are interpreted, never opened. Only this bound directory
        # or a plain sibling leaf may be rebased; unrelated paths stay intact.
        parent = os.path.normcase(os.path.abspath(str(win.parent))) if win.is_absolute() else ""
        if (win.name == raw or (win.is_absolute() and parent == old_key)):
            leaf = win.name
            mapped = rename_map.get(leaf, leaf)
            if mapped != leaf or folder_changed:
                item["file"] = str(new_path / mapped)
                changed = True
    base = value.get("base")
    for before, after in rename_map.items():
        if base == Path(before).stem:
            value["base"] = Path(after).stem
            changed = True
            break
    raw_target = value.get("target")
    if type(raw_target) is str:
        win = PureWindowsPath(raw_target)
        parent = os.path.normcase(os.path.abspath(str(win.parent))) if win.is_absolute() else ""
        if win.name == raw_target or (win.is_absolute() and parent == old_key):
            mapped = rename_map.get(win.name, win.name)
            if mapped != win.name or folder_changed:
                value["target"] = str(new_path / mapped)
                changed = True
    result = json.dumps(value, ensure_ascii=False, indent=1, allow_nan=False).encode("utf-8") if changed else None
    if result is not None and len(result) > _MAX_BYTES:
        raise ValueError("时间轴输出超过大小预算")
    return result


def _prepare(owner, selection, context, deadline, cancelled=None, expected=None):
    check = lambda: _check(deadline, cancelled)
    check()
    names = owner.names(_MAX_NAMES)
    digest = _names_digest(names)
    if expected is not None:
        if (owner.root_identity != expected["root_identity"] or owner.identity != expected["directory_identity"]
                or digest != expected["names_digest"]):
            raise ValueError("目录或文件列表已变化，请重新预览")
    name = selection["name"]
    media = owner.snapshot(name, for_external=True, **({"expected": expected["media"]} if expected else {}))
    if not 0 < media["size"] <= _MAX_MEDIA_BYTES:
        raise ValueError("视频为空或超过文件大小上限")
    duration = _duration(owner, name)
    if expected is not None and abs(duration - expected["duration"]) > 0.001:
        raise ValueError("视频时长已变化，请重新预览")
    target, folder, first, last = _date_and_name(selection, duration)
    pairs = ([(name, target)] if target != name else []) + companion_name_plan(name, target, names)
    if len(pairs) > _MAX_FILES:
        raise ValueError("附属文件超过处理数量预算")
    sources, destinations = set(), set()
    name_keys = {part.casefold() for part in names}
    for before, after in pairs:
        if before.casefold() in _STATE_FILES or after.casefold() in _STATE_FILES:
            raise ValueError("拒绝处理账户或配置状态文件")
        if (not valid_name(after) or before.casefold() == after.casefold()
                or after.casefold() in name_keys or after.casefold() in destinations):
            raise ValueError("目标文件已存在或名称冲突，请调整命名参数")
        sources.add(before)
        destinations.add(after.casefold())
    snapshots = {}
    for before, _ in pairs:
        if before != name:
            check()
            snapshots[before] = owner.snapshot(before, **({"expected": expected["snapshots"][before]} if expected else {}))
    timeline_names = [part for part in names if part.endswith("_时间轴.json")
                      and (folder != selection["folder"] or part in sources)]
    if len(timeline_names) > _MAX_FILES:
        raise ValueError("时间轴超过处理数量预算")
    timelines, total = {}, 0
    for timeline_name in timeline_names:
        check()
        raw = owner.read(timeline_name, _MAX_BYTES, **({"expected": expected["snapshots"][timeline_name]} if expected else {}))
        total += len(raw)
        if total > _MAX_BYTES:
            raise ValueError("时间轴总大小超过预算")
        snapshots[timeline_name] = owner.snapshot(timeline_name)
        output = _timeline(raw, owner.path, Path(context["work_dir"]) / folder,
                           dict(pairs), folder != selection["folder"], check)
        if output is not None:
            timelines[timeline_name] = output
    # Small companion files bind their bytes as well as metadata. Large media
    # and companions remain pinned and bind identity/size/mtime, without a full
    # read of multi-gigabyte recordings.
    for before in snapshots:
        if snapshots[before]["size"] <= _MAX_BYTES and "sha256" not in snapshots[before]:
            check()
            owner.read(before, _MAX_BYTES)
            snapshots[before] = owner.snapshot(before)
    if folder != selection["folder"]:
        parent = str(Path(folder).parent).replace("\\", "/")
        if parent == ".":
            parent = ""
        with recording_directory(context["work_dir"], parent) as parent_owner:
            if parent_owner.root_identity != owner.root_identity:
                raise ValueError("工作目录已变化")
            if Path(folder).name.casefold() in {part.casefold() for part in parent_owner.names(_MAX_NAMES)}:
                raise ValueError("跨天日期目录已存在，未执行命名")
    check()
    return {"target": target, "new_folder": folder, "start_date": first, "end_date": last,
            "pairs": pairs, "snapshots": snapshots, "timelines": timelines,
            "root_identity": owner.root_identity, "directory_identity": owner.identity,
            "media": media, "duration": duration, "names_digest": digest,
            "bytes": sum(len(data) for data in timelines.values())}


def preview(payload):
    deadline = time.monotonic() + _OPERATION_SECONDS
    with config_manager.rename_context_readonly_session() as raw:
        context = _context(raw)
        selection = _selection(payload, context)
        with recording_directory(context["work_dir"], selection["folder"]) as owner:
            plan = _prepare(owner, selection, context, deadline)
    now = time.monotonic()
    token = secrets.token_urlsafe(32)
    with _LOCK:
        for key in [key for key, value in _PLANS.items() if value["expires"] <= now]:
            del _PLANS[key]
        if len(_PLANS) >= _MAX_PLANS or sum(item["bytes"] for item in _PLANS.values()) + plan["bytes"] > _MAX_PLAN_BYTES:
            raise ValueError("命名预览已达到预算，请稍后重试")
        _PLANS[token] = dict(plan, context=context, selection=selection, expires=now + _TTL)
    warnings = ["逐项改名；遇到失败会保留实际回执，不会自动重试或覆盖同名文件"]
    if plan["new_folder"] != selection["folder"]:
        warnings.append("将扩展日期目录，并更新该目录内时间轴引用")
    if selection["copyright"]:
        warnings.append("版权重封装校验后才发布；原视频保留为同目录恢复备份")
    return {"plan_id": token, "expires_in": _TTL, "file": selection["path"],
            "new_name": plan["target"], "folder": selection["folder"],
            "new_folder": plan["new_folder"], "start_date": plan["start_date"],
            "end_date": plan["end_date"], "duration": plan["duration"],
            "companions": [{"from": a, "to": b} for a, b in plan["pairs"] if a != selection["name"]],
            "timeline_updates": len(plan["timelines"]),
            "copyright": selection["copyright"], "warnings": warnings,
            "post_upload": {"automatic": False, "requires_confirmation": True}}


def _copyright_stage(owner, selection, context, plan, stack, deadline, cancelled):
    name = selection["name"]
    suffix = Path(name).suffix.lower()
    muxers = {".mp4": "mp4", ".mov": "mov", ".m4v": "mp4",
              ".mkv": "matroska", ".webm": "webm", ".flv": "flv",
              ".ts": "mpegts", ".mts": "mpegts", ".m2ts": "mpegts",
              ".avi": "avi", ".wmv": "asf", ".mpg": "mpeg", ".mpeg": "mpeg",
              ".ogv": "ogg"}
    if suffix not in muxers:
        raise ValueError("当前视频容器暂不支持受保护的版权写入")
    temporary = stack.enter_context(owner.external_output(suffix if suffix in {".mp4", ".mov", ".mkv"} else ".tmp"))
    text = context["values"]["extra_info"].strip()
    try:
        command = video_meta.build_command(video_meta._load_ffmpeg(), owner.path / name, temporary.path, text)
        maximum = min(_MAX_MEDIA_BYTES, plan["media"]["size"] * 2 + 64 * 1024 * 1024)
        command[-1:-1] = ["-fs", str(maximum), "-f", muxers[suffix]]
        _check(deadline, cancelled)
        result = run_media(command, timeout=min(180, max(1, deadline - time.monotonic())),
                           capture_output=True, max_output_bytes=1024 * 1024, check=True,
                           cancel=cancelled)
        _check(deadline, cancelled)
        if result.returncode:
            raise ValueError
        stack.enter_context(owner.seal_external(temporary, maximum))
        checked = probe(str(temporary.path))
        duration = float(checked["duration"])
        if not math.isfinite(duration) or abs(duration - plan["duration"]) > 0.2:
            raise ValueError
        from .utils import find_ffprobe_exe
        tags = run_media([find_ffprobe_exe(), "-v", "error", "-show_entries",
                          "format_tags=copyright", "-of", "json", str(temporary.path)],
                         probe=True, timeout=min(20, max(1, deadline - time.monotonic())),
                         capture_output=True, max_output_bytes=65536, check=True, cancel=cancelled)
        _check(deadline, cancelled)
        document = _decode_bounded(tags.stdout)
        values = document.get("format", {}).get("tags", {})
        if (type(values) is not dict or not any(str(key).casefold() == "copyright" and value == text
                                               for key, value in values.items())):
            raise ValueError
    except RenameCancelled:
        raise
    except Exception:
        _check(deadline, cancelled)
        raise ValueError("版权输出或标签读回校验失败，视频原字节已保留") from None
    return temporary


def execute(payload, on_progress=None, is_cancelled=None):
    if (type(payload) is not dict or set(payload) != {"plan_id", "confirmed"}
            or payload.get("confirmed") is not True
            or type(payload.get("plan_id")) is not str
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", payload["plan_id"])):
        raise ValueError("请重新预览并明确确认命名计划")
    with _LOCK:
        plan = _PLANS.pop(payload["plan_id"], None)
    if plan is None or plan["expires"] <= time.monotonic():
        raise ValueError("命名计划已失效，请重新预览")
    deadline = time.monotonic() + _OPERATION_SECONDS
    result = {"ok": False, "renamed": False, "folder": plan["selection"]["folder"],
              "new_folder": plan["selection"]["folder"], "new_name": plan["selection"]["name"],
              "changes": [], "outputs": [], "partial": False, "cancelled": False,
              "copyright": {"requested": plan["selection"]["copyright"], "ok": False},
              "post_upload": {"automatic": False, "requires_confirmation": True}}
    try:
        with config_manager.rename_context_readonly_session() as raw:
            context = _context(raw)
            if context != plan["context"]:
                raise ValueError("命名配置已变化，请重新预览")
            selection = plan["selection"]
            folder_changed = plan["new_folder"] != selection["folder"]
            with recording_directory(context["work_dir"], selection["folder"], write=True,
                                     rename_folder=folder_changed) as owner:
                current = _prepare(owner, selection, context, deadline, is_cancelled, expected=plan)
                if (current["pairs"] != plan["pairs"] or current["timelines"] != plan["timelines"]
                        or current["new_folder"] != plan["new_folder"]):
                    raise ValueError("命名输出已变化，请重新预览")
                with ExitStack() as stages:
                    _check(deadline, is_cancelled)
                    if folder_changed:
                        # Directory renaming requires releasing child handles.
                        # Reacquire and verify every planned object afterwards;
                        # report this directory step if a later check fails.
                        owner.release_files()
                        owner.rename_folder(Path(plan["new_folder"]).name)
                        result["new_folder"] = plan["new_folder"]
                        result["changes"].append({"kind": "folder", "from": selection["folder"],
                                                  "to": plan["new_folder"]})
                        owner.snapshot(selection["name"], expected=plan["media"], for_external=True)
                    for name, expected in plan["snapshots"].items():
                        owner.snapshot(name, expected=expected)
                    # Windows refuses moving a directory that contains a pinned
                    # writer stage. Generate it after the explicit directory
                    # step; a later failure therefore reports that exact step.
                    temporary = (_copyright_stage(owner, selection, context, plan, stages, deadline, is_cancelled)
                                 if selection["copyright"] else None)
                    owner.rebind(selection["name"], plan["media"])
                    names = owner.names(_MAX_NAMES)
                    filtered = [name for name in names if temporary is None or name != temporary.name]
                    if _names_digest(filtered) != plan["names_digest"]:
                        raise ValueError("目录内容在确认后变化，已停止命名")
                    for index, (before, after) in enumerate(plan["pairs"]):
                        _check(deadline, is_cancelled)
                        expected = plan["media"] if before == selection["name"] else plan["snapshots"][before]
                        owner.rename(before, after, expected)
                        result["changes"].append({"kind": "video" if before == selection["name"] else "companion",
                                                  "from": before, "to": after})
                        if before == selection["name"]:
                            result["new_name"], result["renamed"] = after, True
                        if on_progress:
                            on_progress(index + 1, len(plan["pairs"]) + len(plan["timelines"]) + int(temporary is not None), "已改名：" + after)
                    mapping = dict(plan["pairs"])
                    for name, data in plan["timelines"].items():
                        _check(deadline, is_cancelled)
                        destination = mapping.get(name, name)
                        receipt = owner.backup_replace(destination, data, plan["snapshots"][name])
                        result["outputs"].append(dict(receipt, kind="timeline"))
                    if temporary is not None:
                        _check(deadline, is_cancelled)
                        receipt = owner.publish_external(temporary, plan["target"], plan["media"])
                        result["outputs"].append(dict(receipt, kind="copyright"))
                        result["copyright"]["ok"] = True
                result["ok"] = True
                result["new_folder"] = plan["new_folder"]
                result["new_name"] = plan["target"]
                result["copyright"]["ok"] = True
                result["message"] = "命名及所选处理已完成"
                result["sidecars"] = sum(row["kind"] == "companion" for row in result["changes"])
                result["skipped"] = 0
                try:
                    result["completion"] = _completion(owner, plan["new_folder"])
                except Exception:
                    result["completion"] = {"complete": False, "ready": False,
                        "reason": "folder_changed_or_unreadable", "paths": []}
    except Exception as error:
        if isinstance(error, RecordingPartialError):
            result["recovery"] = dict(error.receipt)
        if result["changes"] or result["outputs"] or result.get("recovery"):
            result["ok"], result["partial"] = False, True
            result["cancelled"] = isinstance(error, RenameCancelled)
            raise RenamePartialError(result) from None
        if isinstance(error, RenameCancelled):
            raise
        raise ValueError(str(error) if isinstance(error, ValueError) else "命名未完成，文件状态需重新核对") from None
    return result
