"""Read-only playlist-journal validation with a fail-closed resume boundary.

The existing platform adapters do not expose an authenticated stable account ID
and verified target ownership together. Consequently this use case can inspect
and bind reports, but it cannot authorize a remote write on any current platform.
It never calls the legacy Web apply flow, refreshes authentication, or writes back
to Tencent Docs. A preview handle is short-lived and may be consumed only once.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
import time
import uuid
from pathlib import Path, PureWindowsPath

_MAX_BYTES = 512 * 1024
_MAX_ITEMS = 1200
_TTL = 10 * 60
_MAX_PREVIEWS = 64
_LOCK = threading.Lock()
_PREVIEWS: dict[str, dict] = {}
_BLOCKERS = {
    "netease": "现有账号校验只返回昵称，无法证明稳定账号标识与目标歌单归属",
    "qq": "现有接口缺少稳定账号与归属证明，且加歌遇未知响应会自动重试",
    "kugou": "现有适配器可能刷新认证并保存会话缓存，恢复写入已阻断",
    "kuwo": "现有接口无法证明当前已认证账号与目标歌单归属",
    "5sing": "现有接口未提供可核对的稳定账号标识与目标歌单归属",
}


def capabilities() -> list[dict]:
    return [{"platform": platform, "supported": False, "can_apply": False,
             "reason": reason} for platform, reason in _BLOCKERS.items()]


def options() -> dict:
    """List bounded report basenames without reading report bodies or creating folders."""
    result = {"preview_reports": [], "journal_reports": [],
              "platforms": capabilities(), "truncated": False,
              "note": "可核对日志；现有平台接口无法证明账号及歌单归属，恢复执行受阻。"}
    try:
        root = _report_root()
    except ValueError:
        return result
    try:
        with os.scandir(root) as entries:
            for index, entry in enumerate(entries):
                if index >= 2000:
                    result["truncated"] = True
                    break
                name = entry.name
                if not name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                    continue
                info = entry.stat(follow_symlinks=False)
                if getattr(info, "st_file_attributes", 0) & 0x400:
                    continue
                kind = ("preview_reports" if name.startswith("preview_") else
                        "journal_reports" if name.startswith("journal_") else "")
                if kind:
                    if len(result[kind]) >= 200:
                        result["truncated"] = True
                        continue
                    result[kind].append(name)
    except OSError:
        raise ValueError("报告目录暂不可读，请稍后重试") from None
    result["preview_reports"].sort(reverse=True)
    result["journal_reports"].sort(reverse=True)
    return result


def _report_root() -> Path:
    from toolbox.config_manager import EXPORT_CATEGORIES, get_export_dir_readonly

    try:
        export = Path(get_export_dir_readonly()).resolve(strict=True)
        target = export
        for part in (EXPORT_CATEGORIES["music_info"], "歌曲合集"):
            target = target / part
            info = target.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("报告目录不能包含链接或重解析点")
        if not target.is_dir():
            raise ValueError("报告目录不是文件夹")
        target.resolve(strict=True).relative_to(export)
        return target
    except (OSError, TypeError, ValueError):
        raise ValueError("歌曲合集报告目录不存在或路径无效，请先检查目录和报告") from None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("报告包含重复字段")
        result[key] = value
    return result


def _read_report(root: Path, name, prefix: str) -> tuple[dict, str]:
    if (not isinstance(name, str) or not name.startswith(prefix + "_")
            or not name.endswith(".json") or len(name) > 160
            or any(character in name for character in ("/", "\\", ":", "\x00"))
            or PureWindowsPath(name).is_reserved()):
        raise ValueError("请选择报告目录内对应类型的 JSON 文件名")
    target = root / name
    try:
        before = target.lstat()
        if (not stat.S_ISREG(before.st_mode)
                or getattr(before, "st_file_attributes", 0) & 0x400
                or not 0 < before.st_size <= _MAX_BYTES
                or target.resolve(strict=True).parent != root):
            raise ValueError("报告不是受支持的普通文件")
        with target.open("rb") as stream:
            opened = _stat_key(os.fstat(stream.fileno()))
            if opened != _stat_key(before):
                raise ValueError("报告已变化")
            raw = stream.read(_MAX_BYTES + 1)
            after = _stat_key(os.fstat(stream.fileno()))
        if (len(raw) > _MAX_BYTES or opened != after
                or after != _stat_key(target.lstat())):
            raise ValueError("报告已变化或过大")
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object,
                          parse_constant=_reject_constant)
        if not isinstance(data, dict):
            raise ValueError("报告不是 JSON 对象")
    except (OSError, UnicodeError, ValueError, RecursionError):
        raise ValueError("报告读取失败、格式无效或已变化，请重新选择报告") from None
    return data, hashlib.sha256(raw).hexdigest()


def _stat_key(info) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _reject_constant(_value):
    raise ValueError("报告包含非有限数值")


def _text(value, label: str, limit: int = 160) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(character) < 32 for character in value)):
        raise ValueError(label + "缺失或格式无效")
    return value


def _validate(preview: dict, journal: dict) -> dict:
    if preview.get("mode") != "preview":
        raise ValueError("所选文件不是歌曲合集预览报告")
    platform = _text(journal.get("platform"), "日志平台", 20)
    if platform not in _BLOCKERS:
        raise ValueError("日志平台不受支持")
    name = _text(journal.get("playlist_name"), "日志歌单名称", 60)
    playlist_id = _text(journal.get("playlist_id"), "日志目标歌单 ID", 100)
    plans = preview.get("plans")
    if not isinstance(plans, list) or not 0 < len(plans) <= len(_BLOCKERS):
        raise ValueError("预览计划列表无效")
    matches = [plan for plan in plans if isinstance(plan, dict)
               and plan.get("platform") == platform
               and plan.get("playlist_name") == name]
    if len(matches) != 1:
        raise ValueError("预览与日志的平台、歌单名称不唯一或不匹配")
    plan = matches[0]
    items = plan.get("items")
    if not isinstance(items, list) or not 0 < len(items) <= _MAX_ITEMS:
        raise ValueError("预览曲目列表为空或超过 1200 首")
    selected = []
    for item in items:
        if not isinstance(item, dict) or type(item.get("selected")) is not bool:
            raise ValueError("预览曲目选择状态无效")
        if not item["selected"]:
            continue
        if item.get("status") not in ("matched", "uncertain") or item.get("selectable") is not True:
            raise ValueError("预览包含不可写入的已选曲目")
        target = item.get("target")
        if not isinstance(target, dict):
            raise ValueError("预览曲目缺少目标歌曲")
        song_id = _text(target.get("song_id"), "目标歌曲 ID", 100)
        title = _text(target.get("song_name"), "目标歌曲名称", 500)
        selected.append({"song_id": song_id, "title": title})
    selected_ids = [row["song_id"] for row in selected]
    if not selected_ids or len(selected_ids) != len(set(selected_ids)):
        raise ValueError("已选歌曲为空或存在重复 ID")
    added = journal.get("added")
    if (not isinstance(added, list) or len(added) > _MAX_ITEMS
            or any(not isinstance(value, str) or not value for value in added)
            or len(added) != len(set(added)) or not set(added).issubset(selected_ids)):
        raise ValueError("日志已添加曲目与预览计划不一致")
    plan_hash = hashlib.sha256(json.dumps(
        {"platform": platform, "playlist_name": name, "selected": selected},
        ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    saved_hash = journal.get("plan_sha256")
    if saved_hash is not None and saved_hash != plan_hash:
        raise ValueError("日志原计划指纹与所选预览不一致")
    reasons = [_BLOCKERS[platform]]
    if saved_hash is None:
        reasons.append("历史日志未保存原计划指纹，无法证明原始执行计划绑定")
    return {"platform": platform, "playlist_name": name, "playlist_id": playlist_id,
            "rows": [{**row, "status": "already_added" if row["song_id"] in added
                      else "remaining"} for row in selected],
            "selected_count": len(selected), "already_added": len(added),
            "remaining": len(selected) - len(added), "plan_sha256": plan_hash,
            "plan_binding_verified": saved_hash is not None,
            "supported": False, "can_apply": False,
            "account_verified": False, "ownership_verified": False,
            "block_reasons": reasons, "block_reason": "；".join(reasons)}


def _prune() -> None:
    now = time.monotonic()
    for key in list(_PREVIEWS):
        if now - _PREVIEWS[key]["created"] > _TTL:
            del _PREVIEWS[key]


def preview_resume(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """Bind two report snapshots and explain why remote execution stays blocked."""
    if not isinstance(payload, dict) or set(payload) != {"preview_report", "journal_report"}:
        raise ValueError("请选择预览报告和执行日志")
    cancelled = is_cancelled or (lambda: False)
    if cancelled():
        raise InterruptedError("已取消日志恢复预览")
    root = _report_root()
    preview, preview_hash = _read_report(root, payload["preview_report"], "preview")
    journal, journal_hash = _read_report(root, payload["journal_report"], "journal")
    details = _validate(preview, journal)
    if cancelled():
        raise InterruptedError("已取消日志恢复预览")
    resume_id = uuid.uuid4().hex
    with _LOCK:
        _prune()
        while len(_PREVIEWS) >= _MAX_PREVIEWS:
            del _PREVIEWS[next(iter(_PREVIEWS))]
        _PREVIEWS[resume_id] = {"root": str(root), "created": time.monotonic(),
                                **payload, "preview_sha256": preview_hash,
                                "journal_sha256": journal_hash,
                                "plan_sha256": details["plan_sha256"]}
    if on_log:
        on_log("已核对预览与日志；当前平台缺少安全恢复接口，未访问账号或写入平台")
    return {"ok": True, "status": "unsupported", "resume_id": resume_id, **details,
            "preview_report": payload["preview_report"],
            "journal_report": payload["journal_report"],
            "preview_sha256": preview_hash, "journal_sha256": journal_hash,
            "summary": f"日志已添加 {details['already_added']} 首，待核对 {details['remaining']} 首；恢复执行受阻"}


def apply_resume(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """Consume the preview, recheck report hashes, and refuse unprovable writes."""
    if not isinstance(payload, dict) or set(payload) != {"resume_id", "confirmed"}:
        raise ValueError("恢复参数无效，请重新生成恢复预览")
    if payload.get("confirmed") is not True:
        raise ValueError("请先确认日志恢复操作")
    resume_id = payload.get("resume_id")
    if not isinstance(resume_id, str):
        raise ValueError("恢复预览标识无效")
    with _LOCK:
        _prune()
        cached = _PREVIEWS.pop(resume_id, None)
    if cached is None:
        raise ValueError("恢复预览已过期或已使用，请重新生成预览")
    if is_cancelled and is_cancelled():
        raise InterruptedError("已取消日志恢复；未写入平台")
    root = _report_root()
    if str(root) != cached["root"]:
        raise ValueError("报告目录已变化，请重新生成恢复预览")
    preview, preview_hash = _read_report(root, cached["preview_report"], "preview")
    journal, journal_hash = _read_report(root, cached["journal_report"], "journal")
    if preview_hash != cached["preview_sha256"] or journal_hash != cached["journal_sha256"]:
        raise ValueError("预览或日志已变化，原恢复预览已失效")
    details = _validate(preview, journal)
    if details["plan_sha256"] != cached["plan_sha256"]:
        raise ValueError("恢复计划已变化，原恢复预览已失效")
    if on_log:
        on_log("安全门禁已拒绝恢复执行；未读取认证、未刷新会话、未写入平台或腾讯文档")
    return {"ok": False, "status": "unsupported", "applied": False,
            "receipts": [], **details,
            "summary": "恢复执行受阻：" + details["block_reason"]}
