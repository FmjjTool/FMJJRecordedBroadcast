"""歌单创建 WebUI 适配（L3，Qt-free）。

对齐桌面「歌单」页：选线下活动 → 选目标平台与歌单名 → 预览匹配 → 确认写入平台。

预览结果缓存在进程内（30 分钟），写入时按 preview_id 取回，避免重复匹配。
同时保留只读的报告列表与报告内容读取。
"""

from __future__ import annotations

import json
import math
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from music import playlist_service as service
from toolbox.output_privacy import clean_text, json_bytes, public_payload as _public

_MAX_TEXT = 512 * 1024

_PLANS: dict[str, dict] = {}
_LOCK = threading.Lock()
_PLAN_TTL = 30 * 60
_MAX_PREVIEW_ROWS = 1200

_STATE_LABELS = {
    "matched": "已匹配",
    "uncertain": "待确认",
    "missing": "未找到",
    "duplicate": "重复",
}


_EXACT = object()
_CAPABILITY_CONTROLS = [{
    "platform": (str,), "supports_create": (bool,),
    "available": (bool,), "experimental": (bool,),
}]
_EVENT_CONTROLS = [{
    "row_no": (int,), "name": (str,), "song_count": (int,),
    "default_playlist_name": (str,),
}]
_PREVIEW_CONTROLS = {
    "preview_id": (str,), "name": (str,), "source_count": (int,),
    "plans": [{"platform": (str,), "playlist_name": (str,),
               "counts": _EXACT, "selected": (int,)}],
    "rows": [{"platform": (str,), "index": (int,), "status": (str,),
              "score": (int, float, type(None)),
              "selectable": (bool,), "selected": (bool,)}],
    "total": (int,), "matched": (int,), "truncated": (bool,), "chosen": (int,),
}


def _output_controls(value, schema):
    """Read only bounded materialized JSON controls, with exact scalar types."""
    nodes = 0
    def project(item, rule, depth=0):
        nonlocal nodes
        nodes += 1
        if nodes > 100000 or depth > 32:
            raise ValueError
        kind = type(item)
        if rule is _EXACT:
            if kind is dict:
                if len(item) * 2 > 100000 - nodes or any(type(key) is not str for key in item):
                    raise ValueError
                return ("dict", [(key, project(child, _EXACT, depth + 1))
                                 for key, child in item.items()])
            if kind is list:
                if len(item) > 100000 - nodes:
                    raise ValueError
                return ("list", [project(child, _EXACT, depth + 1) for child in item])
            rule = (str, int, float, bool, type(None))
        if type(rule) is dict:
            if (kind is not dict or len(item) * 2 > 100000 - nodes
                    or any(type(key) is not str for key in item)):
                raise ValueError
            return {key: project(item[key], child, depth + 1) for key, child in rule.items()}
        if type(rule) is list:
            if kind is not list or len(item) > 100000 - nodes:
                raise ValueError
            return [project(child, rule[0], depth + 1) for child in item]
        if kind not in rule or kind is float and not math.isfinite(item):
            raise ValueError
        return (kind.__name__, item.hex() if kind is float else item)
    return project(value, schema)


def _output_success(value, controls):
    try:
        expected = _output_controls(value, controls)
        cleaned = _public(value)
        result = json.loads(json_bytes(cleaned))
        if type(result) is not type(value) or result != cleaned:
            raise ValueError
        if _output_controls(result, controls) != expected:
            raise ValueError
        return result
    except Exception:
        raise ValueError() from None


def _output_log(consumer):
    def emit(message):
        try:
            text = clean_text(message)
            if type(text) is not str or len(text.encode("utf-8")) > 16 * 1024:
                return
            output = _output_success({"message": text}, {"message": (str,)})
            text = output["message"]
        except Exception:
            return
        consumer(text)
    return emit


def _ts(value) -> str:
    try:
        return datetime.fromtimestamp(float(value)).strftime(
            "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


def _report_dir() -> Path:
    return Path(service.report_dir())


def overview() -> dict:
    root = _report_dir()
    reports = []
    if root.is_dir():
        for path in root.iterdir():
            if not path.is_file() or path.suffix.lower() != ".json":
                continue
            name = path.name
            if not (name.startswith("preview_")
                    or name.startswith("journal_")
                    or name.startswith("result_")):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if name.startswith("preview_"):
                kind = "预览"
            elif name.startswith("journal_"):
                kind = "执行日志"
            else:
                kind = "执行结果"
            reports.append({
                "name": name,
                "kind": kind,
                "size": int(stat.st_size),
                "mtime": _ts(stat.st_mtime),
            })
    reports.sort(key=lambda item: item["mtime"], reverse=True)
    return _output_success({
        "report_dir": str(root),
        "reports": reports,
        "total": len(reports),
        "note": "可生成预览并创建歌单；写入需要对应平台登录态。",
    }, {"reports": [{"name": (str,), "size": (int,)}], "total": (int,)})


def report_text(name: str) -> dict:
    name = str(name or "").strip()
    if not name:
        raise ValueError("缺少报告文件名")
    root = _report_dir().resolve()
    target = (root / name).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError("文件不在报告目录内") from exc
    if not target.is_file() or target.suffix.lower() != ".json":
        raise ValueError("报告文件不存在")
    try:
        if target.stat().st_size > _MAX_TEXT:
            raise ValueError("报告超过 512KB，请到桌面端查看")
        data = json.loads(target.read_text(encoding="utf-8"))
        text = json.dumps(data, ensure_ascii=False, indent=2)
    except (OSError, ValueError) as exc:
        raise ValueError("报告文件读取失败") from exc
    _output_success(data, _EXACT)
    return _output_success({"name": target.name, "text": text},
                           {"name": (str,), "text": (str,)})


def _prune() -> None:
    now = time.time()
    with _LOCK:
        for key in [k for k, v in _PLANS.items()
                    if now - v["created"] > _PLAN_TTL]:
            _PLANS.pop(key, None)


def _capabilities_raw() -> list[dict]:
    rows = []
    for row in service.capabilities():
        rows.append({
            "platform": row["platform"],
            "name": row["name"],
            "supports_create": bool(row["supports_create"]),
            "available": bool(row.get("available", True)),
            "experimental": bool(row.get("experimental")),
            "note": row.get("note") or "",
        })
    return rows


def capabilities() -> list[dict]:
    return _output_success(_capabilities_raw(), _CAPABILITY_CONTROLS)


def events() -> list[dict]:
    out = []
    for event in service.load_offline_events():
        out.append({
            "row_no": event.get("row_no"),
            "name": event.get("name") or "",
            "date": event.get("date") or "",
            "city": event.get("city") or "",
            "song_count": int(event.get("song_count") or 0),
            "default_playlist_name": service.default_playlist_name(
                event.get("name")),
        })
    return _output_success(out, _EVENT_CONTROLS)


def prepare_preview_payload(payload: dict) -> dict:
    """只接受线下活动曲目，校验用户填写的完整歌单名。"""
    normalized = dict(payload) if isinstance(payload, dict) else {}
    source = normalized.get("source")
    source = dict(source) if isinstance(source, dict) else {}
    if str(source.get("kind") or "") != "event":
        raise ValueError("歌单来源仅支持线下活动曲目")
    raw_row_no = source.get("row_no")
    if isinstance(raw_row_no, bool) or (
            isinstance(raw_row_no, float) and not raw_row_no.is_integer()):
        raise ValueError("请先选择一场线下活动")
    try:
        row_no = int(raw_row_no)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("请先选择一场线下活动") from None
    if row_no <= 0:
        raise ValueError("请先选择一场线下活动")
    source["row_no"] = row_no
    normalized["source"] = source
    normalized["name"] = service.validate_playlist_name(normalized.get("name"))
    return normalized


def _load_sources(payload: dict):
    source = payload.get("source") if isinstance(payload.get("source"), dict) else {}
    if str(source.get("kind") or "") != "event":
        raise ValueError("歌单来源仅支持线下活动曲目")
    row_no = source.get("row_no")
    if row_no is None:
        raise ValueError("请先选择一场线下活动")
    return service.read_source_event(int(row_no))


def _rows(plans) -> list[dict]:
    rows = []
    for plan in plans:
        for index, item in enumerate(plan.items, 1):
            target = item.target
            rows.append({
                "platform": plan.platform,
                "platform_name": plan.platform_name,
                "index": index,
                "source_title": item.source.title,
                "source_artist": item.source.artist or "",
                "state": _STATE_LABELS.get(item.status, item.status),
                "status": item.status,
                "target_name": (target.song_name or target.title) if target else "",
                "target_artist": (target.singer or "") if target else "",
                "score": round(item.score, 2) if target else None,
                "note": item.note or "",
                "selectable": item.selectable,
                "selected": item.is_selected(False),
            })
    return rows


def _join_selection(plans, selection) -> None:
    """把前端表格的逐首勾选（平台 → 1 起的序号列表）落到计划条目上。"""
    for plan in plans:
        indexes = selection.get(plan.platform)
        if indexes is None:
            continue
        keep = set()
        for value in indexes:
            try:
                keep.add(int(value))
            except (TypeError, ValueError):
                continue
        for index, item in enumerate(plan.items, 1):
            item.selected = bool(item.selectable and index in keep)


def _event_of(payload: dict) -> dict | None:
    """来源是线下活动时取回该活动（含 record_id），供写入后回填歌单链接。"""
    source = payload.get("source") if isinstance(payload.get("source"), dict) else {}
    if str(source.get("kind") or "") != "event":
        return None
    row_no = source.get("row_no")
    if row_no is None:
        return None
    try:
        for event in service.load_offline_events():
            if int(event.get("row_no")) == int(row_no):
                return event
    except (TypeError, ValueError, OSError):
        return None
    return None


def has_preview(preview_id: str) -> bool:
    _prune()
    with _LOCK:
        return bool(preview_id) and preview_id in _PLANS


def preview(payload: dict, on_log=None, is_cancelled=None) -> dict:
    log = _output_log(on_log or (lambda _msg: None))
    _prune()
    payload = prepare_preview_payload(payload)
    name = payload["name"]
    targets = [str(p) for p in (payload.get("platforms") or [])]
    if not targets:
        raise ValueError("请至少选择一个目标平台")
    available = {row["platform"]: row for row in _capabilities_raw()}
    for platform in targets:
        row = available.get(platform)
        if row is None or not row["supports_create"] or not row["available"]:
            raise ValueError(f"{platform} 暂不支持创建歌单")

    log("开始读取来源…")
    sources, label = _load_sources(payload)
    if not sources:
        raise ValueError("来源里没有歌曲")
    log(f"来源：{label} · {len(sources)} 首")

    cancel = is_cancelled or (lambda: False)
    plans = []
    for platform in targets:
        if cancel():
            break
        log(f"正在匹配 {available[platform]['name']}…")
        plan = service.build_plan(
            platform, sources, name,
            progress=lambda index, total, source, item, p=platform:
                log(f"{available[p]['name']} {index}/{total}：{source.title}"
                    f"（{_STATE_LABELS.get(item.status, item.status)}）"),
            cancel=_CancelFlag(cancel))
        plan.source_label = label
        plans.append(plan)

    counts = {plan.platform: plan.counts() for plan in plans}
    matched = sum(item["matched"] for item in counts.values())
    total = sum(len(plan.items) for plan in plans)
    chosen = sum(plan.selected_count() for plan in plans)
    rows = _rows(plans)
    truncated = len(rows) > _MAX_PREVIEW_ROWS
    if truncated:
        rows = rows[:_MAX_PREVIEW_ROWS]

    preview_id = uuid.uuid4().hex
    with _LOCK:
        _PLANS[preview_id] = {"created": time.time(), "plans": plans,
                              "source": label, "name": name,
                              "event": _event_of(payload)}
    report = _write_report({
        "mode": "preview",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": label,
        "plans": [plan.to_dict() for plan in plans],
    })
    log(f"预览完成：{len(plans)} 个平台，已匹配 {matched}/{total} 首")
    return _output_success({
        "preview_id": preview_id,
        "name": name,
        "source": label,
        "source_count": len(sources),
        "plans": [{
            "platform": plan.platform,
            "platform_name": plan.platform_name,
            "playlist_name": plan.playlist_name,
            "counts": counts[plan.platform],
            "selected": plan.selected_count(),
        } for plan in plans],
        "rows": rows,
        "total": total,
        "matched": matched,
        "truncated": truncated,
        "report": report,
        "chosen": chosen,
        "summary": f"{label} · {matched}/{total} 首可写入",
    }, _PREVIEW_CONTROLS)


def _journal_identity(platform: str, cookie: dict) -> dict:
    """Read-only proof for a new journal; never refresh App credentials."""
    try:
        if platform == "kugou":
            from music.kugou_app_auth import recovery_identity
            return recovery_identity()
        if platform == "kuwo":
            from music.kuwo_app_auth import recovery_identity
            return recovery_identity()
        if platform == "5sing":
            from tracker.whoami import fivesing_identity as verify
        elif platform == "qq":
            from tracker.whoami import qq_identity as verify
        elif platform == "netease":
            from tracker.whoami import netease_identity as verify
        else:
            return {}
        identity = verify("; ".join(f"{key}={value}" for key, value in cookie.items()))
        return identity if isinstance(identity, dict) else {}
    except Exception:
        # No raw response, account material or exception text enters UI/logs.
        return {}


def apply(payload: dict, on_log=None, is_cancelled=None) -> dict:
    log = _output_log(on_log or (lambda _msg: None))
    _prune()
    preview_id = str(payload.get("preview_id") or "")
    with _LOCK:
        cached = _PLANS.get(preview_id)
    if not cached:
        raise ValueError("预览结果已过期，请重新预览")
    targets = [str(p) for p in (payload.get("platforms") or [])]
    plans = [plan for plan in cached["plans"]
             if not targets or plan.platform in targets]
    if not plans:
        raise ValueError("所选平台没有预览结果")
    selection = payload.get("selection")
    if isinstance(selection, dict) and selection:
        # 前端表格逐首勾选优先：没勾到任何歌的平台整条跳过
        _join_selection(plans, selection)
        plans = [plan for plan in plans if plan.selected()]
        if not plans:
            raise ValueError("没有勾选任何要写入的歌曲")
        include_uncertain = False
    else:
        include_uncertain = bool(payload.get("include_uncertain"))
    cancel = is_cancelled or (lambda: False)

    results = []
    report_dir = service.report_dir()
    for plan in plans:
        if cancel():
            break
        log(f"写入 {plan.platform_name}：{plan.playlist_name}")
        try:
            cookie = service.get_login_jar(plan.platform)
        except Exception as exc:  # noqa: BLE001 - 未登录等按跳过记录
            results.append({
                "platform": plan.platform,
                "platform_name": plan.platform_name,
                "playlist_name": plan.playlist_name,
                "stopped": str(exc),
            })
            log(f"{plan.platform_name} 跳过：{exc}")
            continue
        slot_note = service.login_slot_label(plan.platform)
        if slot_note:
            log(f"{plan.platform_name} 建单账号：{slot_note}")
        journal = report_dir / f"journal_{plan.platform}.json"
        binding = None
        execution = {}
        if plan.platform in ("netease", "qq", "kugou", "kuwo", "5sing"):
            if plan.platform == "5sing":
                try:
                    normalized = [(item, plan.writer.normalize_native_song(item.target))
                                  for item in plan.selected(include_uncertain)]
                    for item, song in normalized:
                        item.target = song
                except Exception:
                    results.append({"platform": plan.platform, "platform_name": plan.platform_name,
                                    "playlist_name": plan.playlist_name,
                                    "stopped": "5sing 曲目标识无法核对，未开始创建或添加；请重新预览"})
                    continue
            # Capture the effective selection after manual checkboxes and the
            # include-uncertain option, preserving the earlier matching preview.
            effective = plan.to_dict()
            for row, item in zip(effective["items"], plan.items):
                row["selected"] = item.is_selected(include_uncertain)
            execution_report = _write_report({
                "mode": "preview", "resume_schema": 1,
                "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source": cached.get("source") or "", "plans": [effective],
            }, unique=True)
            if not execution_report:
                results.append({"platform": plan.platform, "platform_name": plan.platform_name,
                                "playlist_name": plan.playlist_name,
                                "stopped": "实际执行计划报告保存失败，未开始创建或添加；请检查导出目录后重试"})
                log(f"{plan.platform_name}实际执行计划报告保存失败，已跳过本平台")
                continue
            execution["execution_preview_report"] = Path(execution_report).name
            identity = _journal_identity(plan.platform, cookie)
            encrypted_id = identity.get("encrypted_account_id")
            qq_verified = (plan.platform != "qq" or
                           (isinstance(encrypted_id, str) and 0 < len(encrypted_id) <= 256
                            and all(33 <= ord(char) <= 126 for char in encrypted_id)))
            if identity.get("ok") is True and identity.get("account_id") and qq_verified:
                binding = {"account_id": identity["account_id"],
                           "preview_report": execution["execution_preview_report"]}
            else:
                log(f"{plan.platform_name}原账号标识未能验证，本次执行日志将无法自动恢复")
            execution["resume_bound"] = binding is not None
            if plan.platform not in ("netease", "qq"):
                execution["resume_block_reason"] = plan.writer.recovery_block_reason
                log(f"{plan.platform_name}日志恢复执行受阻：{plan.writer.recovery_block_reason}")
        try:
            result = service.apply_plan(
                plan, cookie,
                include_uncertain=include_uncertain,
                journal_path=journal,
                on_progress=lambda done, total, message, p=plan.platform_name:
                    log(f"{p} {done}/{total}：{message}"),
                cancel=_CancelFlag(cancel),
                **({"journal_metadata": binding} if binding is not None else {}))
        except Exception as exc:  # noqa: BLE001
            results.append({
                "platform": plan.platform,
                "platform_name": plan.platform_name,
                "playlist_name": plan.playlist_name,
                "stopped": str(exc),
                **execution,
            })
            log(f"{plan.platform_name} 失败：{exc}")
            continue
        data = result.to_dict()
        data["platform_name"] = plan.platform_name
        data.update(execution)
        results.append(data)
        log(f"{plan.platform_name}：已添加 {len(data.get('added') or [])} 首，"
            f"失败 {len(data.get('failed') or [])} 首，"
            f"跳过 {len(data.get('skipped') or [])} 首"
            + ("（复用同名歌单，未新建）" if data.get("reused") else ""))

    writeback = None
    event = cached.get("event")
    if event and results:
        log("正在回写活动歌单链接…")
        try:
            from toolbox.tcdoc import event_playlist

            writeback = event_playlist.write_results(event, results)
            log(event_playlist.summary_text(writeback))
        except Exception as exc:  # noqa: BLE001 - 回写失败不影响歌单已创建
            writeback = {"ok": False, "items": [],
                         "message": f"回写失败：{exc}"}
            log(f"活动歌单回写失败：{exc}")

    report = _write_report({
        "mode": "apply",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": cached.get("source") or "",
        "results": results,
        "writeback": writeback,
    })
    added = sum(len(item.get("added") or []) for item in results)
    stopped = sum(1 for item in results if item.get("stopped"))
    with _LOCK:
        _PLANS.pop(preview_id, None)
    summary = f"已添加 {added} 首"
    if stopped:
        summary += f"，{stopped} 个平台未写入"
    return _output_success({"results": results, "report": report, "summary": summary,
            "writeback": writeback}, {"results": _EXACT, "writeback": _EXACT})


class _CancelFlag:
    """把 is_cancelled 回调包装成 apply_plan 需要的 is_set() 接口。"""

    def __init__(self, check):
        self._check = check

    def is_set(self) -> bool:
        return bool(self._check())


def _write_report(data: dict, *, unique: bool = False) -> str:
    try:
        suffix = "_" + uuid.uuid4().hex if unique else ""
        target = service.report_dir() / (
            f"{data['mode']}_{datetime.now().strftime('%Y%m%d_%H%M%S')}{suffix}.json")
        service.write_report(target, data)
        return str(target)
    except OSError:
        return ""
