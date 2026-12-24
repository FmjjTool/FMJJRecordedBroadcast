"""Bound journal recovery for an existing, owned playlist (L3).

Original reports remain read-only. A short-lived, one-use preview binds both
reports, the original plan, the effective account and a complete live snapshot.
Only missing tracks may be appended; creation, sorting, authentication writes
and Tencent Docs writeback are deliberately outside this use case.
"""

from __future__ import annotations

from toolbox.public_json import checked_public

import hashlib
import hmac
import json
import os
import re
import stat
import secrets
import threading
import time
import uuid
from pathlib import Path, PureWindowsPath


def _is_reserved(name):
    # PureWindowsPath.is_reserved 在 3.15 已移除；3.13+ 使用 os.path.isreserved。
    check = getattr(os.path, "isreserved", None)
    return check(name) if check is not None else PureWindowsPath(name).is_reserved()


_MAX_BYTES = 512 * 1024
_MAX_ITEMS = 1200
_TTL = 10 * 60
_MAX_PREVIEWS = 64
_LOCK = threading.Lock()
_WRITE_LOCK = threading.Lock()
_SESSION_SECRET = secrets.token_bytes(32)
_PREVIEWS: dict[str, dict] = {}
_BLOCKERS = {
    "netease": "",
    "qq": "",
    "kugou": "酷狗服务端账号核验契约未确认，恢复写入已阻断",
    "kuwo": "酷我账号核验、归属及安全写入契约未确认，恢复写入已阻断",
    "5sing": "5sing 安全写入及回执契约未确认，恢复写入已阻断",
}


def _platform_block_reason(platform: str) -> str:
    if platform in ("netease", "qq"):
        return ""
    # Adapter contracts are the single source for current platform gaps.
    # A class flag alone never enables a new remote-writing implementation.
    reason = getattr(_writer(platform), "recovery_block_reason", "")
    return reason or _BLOCKERS[platform]


def capabilities() -> list[dict]:
    return [{"platform": platform, "supported": not bool(reason),
             "can_apply": not bool(reason),
             "reason": reason or "须有原计划指纹及原账号标识，并通过实时归属与完整曲目核对"}
            for platform in _BLOCKERS for reason in [_platform_block_reason(platform)]]


@checked_public
def options() -> dict:
    """List bounded report basenames without reading report bodies or creating folders."""
    result = {"preview_reports": [], "journal_reports": [],
              "platforms": capabilities(), "truncated": False,
              "note": "网易云和QQ音乐支持核验后恢复；QQ音乐仅恢复缺失的计划前缀。5sing新绑定日志可只读核对账号和归属，恢复写入仍受阻；旧日志不补绑定。"}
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
    from toolbox.config_manager import export_category_path, get_export_dir_readonly

    try:
        raw_export = Path(get_export_dir_readonly())
        category = export_category_path("music_info", raw_export)
        export = raw_export.resolve(strict=True)
        target = export
        for part in (*category.relative_to(raw_export.absolute()).parts, "歌曲合集"):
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
            or _is_reserved(name)):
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
    from music.playlist_service import plan_fingerprint
    plan_hash = plan_fingerprint(platform, name, selected)
    saved_hash = journal.get("plan_sha256")
    if saved_hash is not None and saved_hash != plan_hash:
        raise ValueError("日志原计划指纹与所选预览不一致")
    platform_reason = _platform_block_reason(platform)
    reasons = [platform_reason] if platform_reason else []
    if saved_hash is None:
        reasons.append("历史日志未保存原计划指纹，无法证明原始执行计划绑定")
    if platform == "netease":
        if not _numeric_id(playlist_id) or any(not _numeric_id(value) for value in selected_ids):
            raise ValueError("网易云歌单或歌曲 ID 格式无效")
    elif platform == "qq":
        if not _numeric_id(playlist_id) or any(not _qq_song_id(value) for value in selected_ids):
            raise ValueError("QQ音乐歌单或歌曲 ID 格式无效")
    elif platform == "5sing":
        if (re.fullmatch(r"[0-9a-f]{24}", playlist_id) is None
                or any(not _fivesing_song_id(value) for value in selected_ids)):
            raise ValueError("5sing 歌单或原生歌曲 ID 格式无效，请重新预览")
    if platform in ("netease", "qq", "5sing"):
        if not _numeric_id(journal.get("account_id")):
            reasons.append("日志未保存有效原账号标识，无法证明原执行账号绑定")
    return {"platform": platform, "playlist_name": name, "playlist_id": playlist_id,
            "rows": [{**row, "status": "already_added" if row["song_id"] in added
                      else "remaining"} for row in selected],
            "selected_count": len(selected), "already_added": len(added),
            "remaining": len(selected) - len(added), "plan_sha256": plan_hash,
            "plan_binding_verified": saved_hash is not None,
            "supported": platform in ("netease", "qq"), "can_apply": False,
            "account_verified": False, "ownership_verified": False,
            "block_reasons": reasons, "block_reason": "；".join(reasons)}


def _numeric_id(value) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 20 and value.isascii()
            and value.isdecimal() and value[0] != "0")


def _qq_song_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9]{1,64}", value) is not None


def _fivesing_song_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"(?:yc|fc|bz)\$[1-9][0-9]{0,19}", value) is not None


def _encrypted_id(value) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 256
            and all(33 <= ord(character) <= 126 for character in value))


def _get_session(platform: str = "netease") -> tuple[dict, dict]:
    from music.playlist.base import parse_cookie_string

    if platform == "netease":
        from auth import get_netease_playlist_cookie
        from tracker.whoami import netease_identity

        raw, verify = get_netease_playlist_cookie(), netease_identity
    elif platform == "qq":
        from auth import get_cookie
        from tracker.whoami import qq_identity

        raw, verify = get_cookie("qq"), qq_identity
    elif platform == "5sing":
        from auth import get_cookie
        from tracker.whoami import fivesing_identity

        raw, verify = get_cookie("5sing"), fivesing_identity
    else:
        raise ValueError("此平台暂不支持日志恢复")
    jar = parse_cookie_string(raw)
    if not jar:
        raise ValueError("需要登录，恢复已停止；请检查登录状态后重新核对")
    identity = verify(raw)
    if (identity.get("ok") is not True or not _numeric_id(identity.get("account_id"))
            or (platform == "qq" and not _encrypted_id(identity.get("encrypted_account_id")))):
        raise ValueError("无法验证当前账号，恢复已停止；请检查登录状态后重新核对")
    return jar, identity


def _session_key(jar: dict) -> str:
    # An ephemeral keyed digest only; never expose or persist session material.
    raw = json.dumps(jar, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(_SESSION_SECRET, raw, hashlib.sha256).hexdigest()


def _writer(platform: str = "netease"):
    if platform == "netease":
        from music.playlist.netease import NeteasePlaylistWriter
        return NeteasePlaylistWriter()
    if platform == "qq":
        from music.playlist.qq import QQPlaylistWriter
        return QQPlaylistWriter()
    if platform == "kugou":
        from music.playlist.kugou import KugouPlaylistWriter
        return KugouPlaylistWriter()
    if platform == "kuwo":
        from music.playlist.kuwo import KuwoPlaylistWriter
        return KuwoPlaylistWriter()
    if platform == "5sing":
        from music.playlist.fivesing import FiveSingPlaylistWriter
        return FiveSingPlaylistWriter()
    raise ValueError("此平台暂不支持日志恢复")


def _snapshot(writer, details: dict, jar: dict, identity: dict, *, check_logged: bool = True) -> dict:
    snapshot = writer.playlist_snapshot(
        details["playlist_id"], jar, **({"account_id": identity["account_id"]}
                                       if details["platform"] == "5sing" else {}))
    ids = snapshot.get("song_ids")
    valid_song_id = (_qq_song_id if details["platform"] == "qq" else
                     _fivesing_song_id if details["platform"] == "5sing" else _numeric_id)
    if (snapshot.get("complete") is not True or not isinstance(ids, list)
            or any(not valid_song_id(value) for value in ids) or len(ids) != len(set(ids))):
        raise ValueError("无法核对完整歌单，恢复已停止；请重新核对")
    if (snapshot.get("playlist_id") != details["playlist_id"]
            or snapshot.get("name") != details["playlist_name"]):
        raise ValueError("目标歌单 ID 或名称已变化，恢复已停止；请重新核对")
    if details["platform"] == "qq":
        owner_matches = (_encrypted_id(identity.get("encrypted_account_id"))
                         and snapshot.get("owner_encrypted_account_id") == identity["encrypted_account_id"])
    else:
        owner_matches = snapshot.get("owner_account_id") == identity["account_id"]
    if not owner_matches:
        raise ValueError("目标歌单不属于原执行账号，恢复已停止；请核对账号及歌单")
    logged = {row["song_id"] for row in details["rows"] if row["status"] == "already_added"}
    if check_logged and not logged.issubset(ids):
        raise ValueError("日志已添加曲目在歌单中缺失，可能已被移除；请人工核对后重新制定计划")
    return snapshot


def _qq_missing_prefix(details: dict, song_ids: list[str]) -> None:
    # A prepend-only writer can safely fill a missing prefix, never a gap.
    # Unselected existing songs retain their order and are not rewritten.
    selected = [row["song_id"] for row in details["rows"]]
    selected_set = set(selected)
    existing = [value for value in song_ids if value in selected_set]
    if existing != selected[len(selected) - len(existing):]:
        raise ValueError("QQ音乐现有已选曲目不是原计划的完整后缀，不能安全前插恢复；请人工核对后重新制定计划")


def _safe_error(exc) -> str:
    from music.playlist.base import AuthRequiredError, RateLimitedError
    if isinstance(exc, AuthRequiredError):
        return "需要登录，恢复已停止；请检查登录状态后重新核对"
    if isinstance(exc, RateLimitedError):
        return "请求过于频繁，恢复已停止；请稍后重新核对"
    # Platform exceptions can contain raw response snippets. Never relay them.
    return "平台响应、网络或歌单状态无法确认，恢复已停止；请重新核对，不会自动重试"


def _same_account(identity: dict, expected: str, encrypted_expected: str | None = None) -> None:
    if (identity.get("ok") is not True or identity.get("account_id") != expected
            or (encrypted_expected is not None
                and identity.get("encrypted_account_id") != encrypted_expected)):
        raise ValueError("当前账号与原执行账号不一致，恢复已停止；请核对账号后重新预览")


def _bound_reports(cached: dict) -> tuple[dict, dict]:
    if time.monotonic() - cached["created"] > _TTL:
        raise ValueError("恢复预览已过期，请重新核对")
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
    return details, journal


def _prune() -> None:
    now = time.monotonic()
    for key in list(_PREVIEWS):
        if now - _PREVIEWS[key]["created"] > _TTL:
            del _PREVIEWS[key]


@checked_public
def preview_resume(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """Bind reports and, only for a provable plan, inspect live account/ownership."""
    if not isinstance(payload, dict) or set(payload) != {"preview_report", "journal_report"}:
        raise ValueError("请选择预览报告和执行日志")
    cancelled = is_cancelled or (lambda: False)
    if cancelled():
        raise InterruptedError("已取消日志恢复预览")
    root = _report_root()
    preview, preview_hash = _read_report(root, payload["preview_report"], "preview")
    journal, journal_hash = _read_report(root, payload["journal_report"], "journal")
    details = _validate(preview, journal)
    binding = {}
    readonly_fivesing = (details["platform"] == "5sing"
                         and details["plan_binding_verified"]
                         and _numeric_id(journal.get("account_id"))
                         and details["block_reasons"] == [_platform_block_reason("5sing")])
    if (details["supported"] and not details["block_reasons"]) or readonly_fivesing:
        try:
            jar, identity = _get_session(details["platform"])
            _same_account(identity, journal["account_id"])
            snapshot = _snapshot(_writer(details["platform"]), details, jar, identity)
            if details["platform"] == "qq":
                _qq_missing_prefix(details, snapshot["song_ids"])
            details.update(account_verified=True, ownership_verified=True,
                           can_apply=details["supported"])
            present = set(snapshot["song_ids"])
            for row in details["rows"]:
                row["live_status"] = "present" if row["song_id"] in present else "missing"
            details["live_present"] = sum(row["song_id"] in present for row in details["rows"])
            details["remaining"] = details["selected_count"] - details["live_present"]
            binding = {"account_id": identity["account_id"],
                       "session_key": _session_key(jar), "present": sorted(present)}
            if details["platform"] == "qq":
                binding.update(encrypted_account_id=identity["encrypted_account_id"],
                               present_order=list(snapshot["song_ids"]))
        except ValueError as exc:
            details["block_reasons"].append(str(exc))
        except Exception as exc:
            details["block_reasons"].append(_safe_error(exc))
        details["block_reason"] = "；".join(details["block_reasons"])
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
                                "plan_sha256": details["plan_sha256"],
                                "block_reason": details["block_reason"], **binding}
    if on_log:
        on_log("已核对报告及恢复门禁；本次预览未写入平台")
    return {"ok": True, "status": "ready" if details["can_apply"] else "unsupported",
            "resume_id": resume_id, **details,
            "preview_report": payload["preview_report"],
            "journal_report": payload["journal_report"],
            "preview_sha256": preview_hash, "journal_sha256": journal_hash,
            "summary": (f"日志已记录 {details['already_added']} 首，待添加 {details['remaining']} 首；"
                        + ("实时核对已通过" if details["can_apply"] else "恢复执行受阻"))}


@checked_public
def apply_resume(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """Consume a preview, append missing tracks once, and verify each batch."""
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
    details, _journal = _bound_reports(cached)
    if details["block_reasons"] or not cached.get("account_id"):
        reason = details["block_reason"] or cached.get("block_reason") or "原预览未通过恢复门禁，请重新核对"
        return {**details, "ok": False, "status": "unsupported", "applied": False,
                "receipts": [], "added": [], "summary": "恢复执行受阻：" + reason}
    if not _WRITE_LOCK.acquire(blocking=False):
        raise ValueError("已有歌单恢复任务进行中，请等待结束后重新核对")
    try:
        return _execute(cached, details, on_log or (lambda _message: None),
                        is_cancelled or (lambda: False))
    finally:
        _WRITE_LOCK.release()


def _execute(cached: dict, details: dict, log, cancelled) -> dict:
    from music.models import SongInfo

    platform = details["platform"]
    if platform not in ("netease", "qq"):
        # Defence at the actual execution boundary, independent of UI, cached
        # capability fields and future adapter metadata changes.
        raise ValueError("此平台的恢复写入契约尚未核实，执行已阻断")
    writer = _writer(platform)
    prepend = platform == "qq"
    present = set(cached["present"])
    present_order = list(cached.get("present_order", []))
    selected = {row["song_id"] for row in details["rows"]}
    already_present = [row["song_id"] for row in details["rows"] if row["song_id"] in present]
    pending = [row for row in details["rows"] if row["song_id"] not in present]
    if prepend:
        pending.reverse()
    batch_size = 1 if prepend else 100
    added, receipts = [], []
    status, stopped = "done", ""

    def gate():
        _bound_reports(cached)
        jar, identity = _get_session(platform)
        _same_account(identity, cached["account_id"],
                      cached["encrypted_account_id"] if prepend else None)
        if not hmac.compare_digest(_session_key(jar), cached["session_key"]):
            raise ValueError("登录状态已变化，恢复已停止；请重新核对")
        snapshot = _snapshot(writer, details, jar, identity)
        if (set(snapshot["song_ids"]) != present
                or (prepend and snapshot["song_ids"] != present_order)):
            raise ValueError("歌单曲目已变化，恢复已停止；请重新核对")
        if prepend:
            _qq_missing_prefix(details, snapshot["song_ids"])
        return jar

    # Even an already-complete plan must be revalidated before success.
    try:
        if cancelled():
            status = "cancelled"
        else:
            gate()
        for start in range(0, len(pending), batch_size):
            if status != "done":
                break
            if cancelled():
                status = "cancelled"
                break
            jar = gate()
            batch = pending[start:start + batch_size]
            ids = [row["song_id"] for row in batch]
            if cancelled():
                status = "cancelled"
                break
            log(f"正在添加第 {start + 1}–{start + len(batch)} 首，写后将核对完整歌单")
            error = None
            receipt_matches = True
            try:
                outcome = writer.add_songs(
                    details["playlist_id"],
                    [SongInfo(song_id=row["song_id"], song_name=row["title"]) for row in batch], jar,
                )
                if prepend:
                    receipt_matches = (getattr(outcome, "added", None) == ids
                                       and getattr(outcome, "failed", None) == [])
            except Exception as exc:
                error = exc
            receipt = {"song_ids": ids, "added": [], "status": "unknown"}
            receipts.append(receipt)
            # Never retry a write, including timeouts. A single read can establish
            # what actually landed, but cannot turn an unknown response into success.
            try:
                current, identity = _get_session(platform)
                _same_account(identity, cached["account_id"],
                              cached["encrypted_account_id"] if prepend else None)
                if not hmac.compare_digest(_session_key(current), cached["session_key"]):
                    raise ValueError("登录状态已变化，请重新核对")
                snapshot = _snapshot(writer, details, current, identity, check_logged=not prepend)
                after = set(snapshot["song_ids"])
            except Exception:
                status, stopped = "stopped", "写入后无法核对完整歌单，结果待确认；请重新预览，禁止直接重试"
                break
            verified = [value for value in ids if value in after]
            receipt.update(added=verified, status=("unknown" if error is not None or not receipt_matches else
                           "verified" if len(verified) == len(ids) else "partial"))
            added.extend(verified)
            expected = present | set(ids)
            changed = (after != expected
                       or (prepend and snapshot["song_ids"] != ids + present_order))
            present = after
            if prepend:
                present_order = list(snapshot["song_ids"])
            # Report changes prohibit another write, but must not discard a
            # completed batch whose effect has already been read back safely.
            _bound_reports(cached)
            if error is not None or changed or not receipt_matches:
                status = "stopped"
                stopped = (_safe_error(error) if error is not None or not receipt_matches else
                           "写后曲目与预期不一致，恢复已停止；已保留核对回执，请重新预览")
                break
            log(f"已回读确认本轮添加 {len(added)} / {len(pending)} 首")
            if cancelled():
                status = "cancelled"
                break
    except ValueError as exc:
        status, stopped = "stopped", str(exc)
    except Exception as exc:
        status, stopped = "stopped", _safe_error(exc)
    return {"ok": status == "done", "status": status, "applied": bool(added),
            "write_attempted": bool(receipts),
            "platform": details["platform"], "playlist_id": details["playlist_id"],
            "playlist_name": details["playlist_name"], "added": added,
            "already_present": already_present, "remaining_count": len(selected - present),
            "receipts": receipts, "stopped": stopped, "can_apply": False,
            "summary": (("已完成" if status == "done" else "已取消" if status == "cancelled" else "已停止")
                        + f" · 本轮回读确认添加 {len(added)} 首 · 原已存在 {len(already_present)} 首"
                        + ("；" + stopped if stopped else ""))}
