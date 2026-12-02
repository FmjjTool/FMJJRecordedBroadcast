"""WebUI 账户追踪（音乐 / 网媒）：清单与历史缓存、批量采集、导出变化对比图片。

清单与历史只读本地（xlsx 缓存）；批量采集与导出复用桌面端 L4
（`music_account.accounts` / `tracker.accounts` 与各自 `export_png`）。
抖音账号采集顺带抓直播历史，失败不影响指标结果。本模块 Qt-free。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import json
import math
from pathlib import Path

from toolbox.platform_names import (MEDIA_PLATFORM_NAMES,
                                    MUSIC_PLATFORM_NAMES)
from toolbox.table_sort_keys import parse_datetime, sort_key, sort_records

_KINDS = {"music": "音乐账号", "media": "网媒账号"}

MUSIC_METRICS = [
    ("粉丝数", ("fans",)),
    ("关注数", ("following",)),
    ("播放/听众", ("listens",)),
    ("歌曲数", ("songs",)),
    ("专辑数", ("albums",)),
    ("MV数", ("mvs",)),
    ("作品数", ("works",)),
    ("简介", ("sign",)),
]
MEDIA_METRICS = [
    ("粉丝数", ("fans",)),
    ("关注数", ("following",)),
    ("获赞数", ("likes",)),
    ("内容数", ("video_count", "weibo_count")),
    ("等级", ("level",)),
    ("认证", ("official_title", "verified_reason", "verified")),
    ("简介", ("sign",)),
    ("昵称", ("name",)),
]
_NUM_KEYS = {"fans", "following", "listens", "songs", "albums", "mvs",
             "works", "likes", "video_count", "weibo_count", "level"}
LIVE_COLUMNS = [
    {"key": "start", "label": "开播时间"},
    {"key": "end", "label": "结束时间"},
    {"key": "dur", "label": "时长(分钟)"},
    {"key": "title", "label": "标题"},
    {"key": "room_id", "label": "房间号"},
]


class TrackerOutputError(ValueError):
    """A rejected public result, with no unsafe diagnostic text."""


def _public_bytes(value):
    try:
        from toolbox.output_privacy import public_payload, json_bytes
        return json_bytes(public_payload(value))
    except Exception:
        raise TrackerOutputError() from None


def public_result(value):
    """Freeze and check the final JSON, including rebuilt L2 results."""
    try:
        return json.loads(_public_bytes(value))
    except Exception:
        raise TrackerOutputError() from None


class _OutputBudget:
    """Bound accumulated public parts before adding another row or log."""
    def __init__(self):
        # Keep room for the fixed envelope, counters, commas and field names.
        self.remaining = 8 * 1024 * 1024 - 64 * 1024

    def take(self, value, *, preserve=False):
        try:
            data = _public_bytes(value)
            charge = len(data) + 2
            if charge > self.remaining:
                raise TrackerOutputError()
            if preserve:
                # Sorting and platform deduplication use the original scalar
                # values. The public check above rejects non-JSON objects;
                # this bounded snapshot also charges values hidden by it.
                raw = bytearray()
                encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False)
                for fragment in encoder.iterencode(value):
                    encoded = fragment.encode("utf-8")
                    if len(encoded) > self.remaining - 2 - len(raw):
                        raise TrackerOutputError()
                    raw.extend(encoded)
                snapshot = json.loads(raw)
                charge = max(charge, len(raw) + 2)
            else:
                snapshot = json.loads(data)
            self.remaining -= charge
            return snapshot
        except Exception:
            raise TrackerOutputError() from None


def _group_text(group_ids, groups):
    parts = []
    remaining = 2 * 1024 * 1024
    for gid in group_ids:
        key = _output_text(gid)
        if not key:
            continue
        part = (key + " " + _output_text(groups.get(key))).strip()
        charge = len(part.encode("utf-8")) + (3 if parts else 0)
        if charge > remaining:
            raise TrackerOutputError() from None
        remaining -= charge
        parts.append(part)
    return "、".join(parts)


def _output_count(value):
    value = _output_scalar(value)
    raw = _output_text(value)
    if _clean_output_text(raw) != raw:
        raise TrackerOutputError() from None
    return max(0, int(value or 0))


def _output_scalar(value):
    kind = type(value)
    if value is None or kind is bool:
        return value
    if kind is int and value.bit_length() <= 4096:
        return value
    if kind is float and math.isfinite(value):
        return value
    if kind is str and len(value) <= 2 * 1024 * 1024:
        try:
            if len(value.encode('utf-8')) <= 2 * 1024 * 1024:
                return value
        except UnicodeError:
            pass
    raise TrackerOutputError() from None


def _output_text(value, default="") -> str:
    # Validate before bool/str so provider objects cannot run formatting hooks.
    value = _output_scalar(value)
    return str(value or default)


def _output_mapping(value):
    if type(value) is not dict or len(value) > 100_000:
        raise TrackerOutputError() from None
    for key in value:
        if type(key) is not str:
            raise TrackerOutputError() from None
        _output_scalar(key)
    return value


def _output_rows(value):
    if value is None:
        return []
    if type(value) not in (list, tuple) or len(value) > 100_000:
        raise TrackerOutputError() from None
    return value


def _clean_output_text(value) -> str:
    try:
        from toolbox.output_privacy import clean_text
        return clean_text(_output_text(value))
    except Exception:
        raise TrackerOutputError() from None


def _output_line(value) -> str:
    try:
        text = _clean_output_text(value).replace("\r", "\\r").replace("\n", "\\n")
        text = _clean_output_text(text)
        if len(text.encode("utf-8")) > 16 * 1024:
            raise TrackerOutputError()
        return public_result(text)
    except Exception:
        raise TrackerOutputError() from None


def _music_module():
    from music_account import accounts
    return accounts


def _media_module():
    from tracker import accounts
    return accounts


def _media_platform(module, account: dict) -> str:
    platform = str(account.get("platform") or "").strip()
    if not platform:
        try:
            platform = str((module.parse_url(account.get("url", "")) or [""])[0] or "")
        except Exception:
            platform = ""
    return platform


def _cache_name(account: dict) -> str:
    # 与 tracker.accounts._xlsx_path 使用完全相同的规范化规则。
    from toolbox.utils import sanitize_filename
    return sanitize_filename(str(account.get("name") or ""), 120, "账号",
                             collapse_ws=False).casefold()


def _check_cache_names(targets, accounts=None) -> None:
    all_accounts = targets if accounts is None else accounts
    counts = {}
    for account in all_accounts:
        key = _cache_name(account)
        counts[key] = counts.get(key, 0) + 1
    if any(counts.get(_cache_name(account), 0) > 1 for account in targets):
        raise ValueError("账号名称重复或对应同一缓存文件，请先调整账号名称")


def _live_targets(payload: dict, *, single: bool = False) -> list[dict]:
    if not isinstance(payload, dict):
        raise ValueError("直播历史参数不正确")
    if payload.get("kind", "media") != "media" or payload.get("platform", "douyin") != "douyin":
        raise ValueError("直播历史仅支持抖音账号")
    has_name = "name" in payload
    name = payload.get("name")
    if single or has_name:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("请选择账号")
        name = name.strip()
    module = _media_module()
    try:
        accounts = list(module.load_accounts())
        if any(not isinstance(account, dict) for account in accounts):
            raise ValueError()
    except Exception:
        raise ValueError("读取账号清单失败，请稍后重试") from None
    if single or has_name:
        targets = [account for account in accounts
                   if str(account.get("name") or "").strip() == name]
        if not targets:
            raise ValueError("账号不存在或已改名，请刷新后重试")
        if len(targets) != 1:
            raise ValueError("账号名称重复，请先调整账号名称")
        if _media_platform(module, targets[0]) != "douyin":
            raise ValueError("直播历史仅支持抖音账号")
    else:
        targets = [account for account in accounts
                   if _media_platform(module, account) == "douyin"]
    if not targets:
        raise ValueError("没有已配置的抖音账号")
    _check_cache_names(targets, accounts)
    return [dict(account) for account in targets]


def prepare_media_live_collect(payload: dict) -> list[dict]:
    """提交前校验账号，返回本次任务的账号快照；不读取凭据。"""
    return _live_targets(payload)


def _live_number(value):
    if type(value) is float and not math.isfinite(value):
        return None
    value = _output_scalar(value)
    if value in (None, "") or isinstance(value, bool):
        return None
    raw = str(value)
    if _clean_output_text(raw) != raw:
        return None
    try:
        number = float(value)
        if math.isfinite(number):
            return int(number) if number.is_integer() else number
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _live_room_id(value) -> str:
    # 兼容既有读取器将 Excel 空单元格转成字符串 None 的情况。
    text = _output_text(value).strip()
    return "" if text.casefold() in ("none", "null") else text


def _live_sort_key(row: dict, key: str) -> tuple:
    value = row.get(key)
    if key in ("start", "end"):
        text = str(value or "").strip()
        date = parse_datetime(text)
        if date is None:
            try:
                date = datetime.fromisoformat(text)
            except (ValueError, TypeError):
                return (9, 0)
        return (1, (date.year, date.month, date.day, date.hour,
                    date.minute, date.second, date.microsecond))
    if key == "room_id" and value:
        text = str(value).strip()
        return (0, int(text)) if text.isdecimal() else (2, text.casefold())
    return sort_key(value)


def media_live_history(name: str, limit: int = 50, offset: int = 0,
                       sort: str = "", direction: str = "") -> dict:
    """直播历史整库排序后分页，复用桌面缓存，返回五列展示 DTO。"""
    account = _live_targets({"name": name}, single=True)[0]
    sort = str(sort or "start").strip()
    direction = str(direction or "desc").strip()
    if sort not in {column["key"] for column in LIVE_COLUMNS}:
        raise ValueError("直播历史排序列不正确")
    if direction not in ("asc", "desc"):
        raise ValueError("直播历史排序方向不正确")
    try:
        limit, offset = max(1, min(200, int(limit))), max(0, int(offset))
    except (TypeError, ValueError, OverflowError):
        raise ValueError("直播历史分页参数不正确") from None
    try:
        from tracker.douyin_live import load_live_history
        source = _output_rows(load_live_history(account.get("name", "")))
        budget = _OutputBudget()
        budget.take(_output_text(account.get("name")))
        rows = [budget.take({"start": _output_text(row.get("start")),
                 "end": _output_text(row.get("end")),
                 "dur": _live_number(row.get("dur")),
                 "title": _output_text(row.get("title")),
                 "room_id": _live_room_id(row.get("room_id"))}, preserve=True)
                for row in map(_output_mapping, source)]
    except TrackerOutputError:
        raise
    except Exception:
        raise ValueError("读取直播历史失败，请稍后重试") from None
    rows = sort_records(rows, lambda row: _live_sort_key(row, sort),
                        ascending=direction == "asc")
    return public_result({"kind": "media", "name": _output_text(account.get("name")),
            "columns": [dict(column) for column in LIVE_COLUMNS],
            "rows": rows[offset:offset + limit], "total": len(rows),
            "limit": limit, "offset": offset, "sort": sort,
            "direction": direction})


def collect_media_live_history(targets: list[dict], on_progress=None,
                               on_log=None, is_cancelled=None) -> dict:
    """逐账号复用规范采集/写入方；取消等待当前账号结束，保留已完成部分。"""
    from tracker.douyin_live import collect_and_save
    results, logs, failures = [], [], []
    budget = _OutputBudget()
    ok = failed = new = cached = 0
    for account in targets:
        if is_cancelled and is_cancelled():
            break
        name = _output_text(_output_mapping(account).get("name"), "未命名")
        try:
            result = _output_mapping(collect_and_save(dict(account)))
            if _output_scalar(result.get("error")):
                raise ValueError()
            item = {"name": name, "total": _output_count(result.get("total")),
                    "new": _output_count(result.get("new")),
                    "cached": _output_count(result.get("cached"))}
            results.append(budget.take(item))
            ok += 1
            new += item["new"]
            cached += item["cached"]
            message = f"{name}：直播历史已更新，新增 {item['new']} 场"
        except TrackerOutputError:
            raise
        except Exception:
            failed += 1
            failures.append(budget.take({"name": name, "error": "直播历史采集失败，请稍后重试"}))
            message = f"{name}：直播历史采集失败，请稍后重试"
        message = budget.take(_output_line(message))
        logs.append(message)
        if on_log:
            try:
                on_log(message)
            except Exception:
                raise TrackerOutputError() from None
        _progress(on_progress, ok + failed, len(targets),
                  f"已处理 {ok + failed}/{len(targets)} 个账号")
    cancelled = bool(is_cancelled and is_cancelled())
    return public_result({"ok": ok, "failed": failed, "new": new, "cached": cached,
            "processed": ok + failed, "total": len(targets),
            "cancelled": cancelled, "results": results,
            "failures": failures, "logs": logs[-200:],
            "summary": (f"直播历史{'采集已取消' if cancelled else '采集结束'}："
                        f"成功 {ok}，失败 {failed}，新增 {new} 场；已完成部分已保留"),
            "note": "只更新直播历史；不采集指标，取消不会回滚已完成账号。"})


def _fmt_value(key: str, value) -> str:
    value = _output_scalar(value)
    if value is None or value == "":
        return "-"
    raw = str(value)
    text = _clean_output_text(raw)
    # Check the complete value before numeric formatting or display truncation.
    if text != raw:
        return text if len(text) <= 32 else text[:32] + "…"
    if key == "verified":
        return "已认证" if value else "-"
    if key in _NUM_KEYS:
        try:
            return f"{int(float(value)):,}"
        except (TypeError, ValueError, OverflowError):
            return text
    return text if len(text) <= 32 else text[:32] + "…"


def _latest_metrics(record: dict, metrics) -> list[dict]:
    record = _output_mapping(record)
    cells = []
    budget = _OutputBudget()
    for label, keys in metrics:
        value = None
        for key in keys:
            candidate = _output_scalar(record.get(key))
            if candidate not in (None, ""):
                value = candidate
                break
        cells.append(budget.take({"label": label,
                                  "value": _fmt_value(keys[0], value)}))
    return cells


def _overview(kind: str) -> dict:
    if kind == "music":
        module = _music_module()
        metrics = MUSIC_METRICS
        names = MUSIC_PLATFORM_NAMES
    else:
        module = _media_module()
        metrics = MEDIA_METRICS
        names = MEDIA_PLATFORM_NAMES
    accounts = _output_rows(module.load_accounts())
    try:
        groups = module.get_groups()
    except Exception:
        groups = {}
    groups = _output_mapping({} if groups is None else groups)
    budget = _OutputBudget()
    public_groups = budget.take(groups)
    rows = []
    for acc in accounts:
        acc = _output_mapping(acc)
        platform = _output_text(acc.get("platform"))
        if kind == "media":
            platform = _media_platform(module, acc)
        if not platform and kind == "music":
            try:
                parsed = _output_rows(module.parse_url(acc.get("url", "")))
                platform = _output_text(parsed[0]) if parsed else ""
            except TrackerOutputError:
                raise
            except Exception:
                platform = ""
        platform = _output_text(platform)
        name = _output_text(acc.get("name"), "未命名")
        try:
            history = module.load_history(name)
        except Exception:
            history = []
        history = _output_rows(history)
        latest = _output_mapping(history[0]) if history else {}
        group_ids = acc.get("group_ids")
        if group_ids is None:
            group_id = _output_text(acc.get("group_id"))
            group_ids = [group_id] if group_id else []
        group_ids = _output_rows(group_ids)
        group_text = _group_text(group_ids, groups)
        rows.append(budget.take({
            "name": name,
            "platform": platform,
            "platform_name": names.get(platform, platform or "未知"),
            "group": group_text,
            "records": len(history),
            "last_time": _output_text(latest.get("_time")),
            "metrics": _latest_metrics(latest, metrics),
        }, preserve=True))
    platforms = []
    for row in rows:
        item = {"key": row["platform"], "name": row["platform_name"]}
        if item not in platforms:
            platforms.append(budget.take(item, preserve=True))
    return public_result({"kind": kind, "accounts": rows, "total": len(rows),
            "platforms": platforms, "groups": public_groups,
            "note": "只读：采集与导出仍在桌面端。"})


def music_overview() -> dict:
    return _overview("music")


def media_overview() -> dict:
    return _overview("media")


def _history(kind: str, name: str, limit: int = 50) -> dict:
    name = str(name or "").strip()
    if not name:
        raise ValueError("缺少账号名称")
    module = _music_module() if kind == "music" else _media_module()
    metrics = MUSIC_METRICS if kind == "music" else MEDIA_METRICS
    try:
        rows = module.load_history(name)
    except Exception:
        raise ValueError(public_result("读取历史失败，请稍后重试")) from None
    rows = _output_rows(rows)
    limit = max(1, min(200, int(limit)))
    rows = rows[:limit]
    columns = [{"key": "time", "label": "采集时间"}]
    for label, keys in metrics:
        columns.append({"key": keys[0], "label": label})
    budget = _OutputBudget()
    budget.take(name)
    budget.take(columns)
    table = []
    for row in rows:
        row = _output_mapping(row)
        cell_budget = _OutputBudget()
        cells = {"time": cell_budget.take(_output_scalar(row.get("_time")) or "-")}
        for label, keys in metrics:
            value = None
            for key in keys:
                candidate = _output_scalar(row.get(key))
                if candidate not in (None, ""):
                    value = candidate
                    break
            cells[keys[0]] = cell_budget.take(_fmt_value(keys[0], value))
        table.append(budget.take(cells))
    return public_result({"kind": kind, "name": name, "columns": columns,
            "rows": table, "total": len(rows)})


def music_history(name: str, limit: int = 50) -> dict:
    return _history("music", name, limit)


def media_history(name: str, limit: int = 50) -> dict:
    return _history("media", name, limit)


def _modules(kind: str):
    kind = str(kind or "").strip()
    if kind == "music":
        from music_account import accounts as acc_mod
        from music_account import export_png as export_mod
    elif kind == "media":
        from tracker import accounts as acc_mod
        from tracker import export_png as export_mod
    else:
        raise ValueError("未知账号类型")
    return kind, acc_mod, export_mod


def collect_all(payload: dict, on_progress=None, on_log=None,
                is_cancelled=None) -> dict:
    """按平台筛选批量采集（4 并发），逐账号写历史缓存。"""
    kind, acc_mod, _export_mod = _modules(payload.get("kind"))
    platform = str(payload.get("platform") or "").strip()
    try:
        accounts = list(acc_mod.load_accounts())
    except Exception:  # noqa: BLE001
        raise ValueError("读取账号清单失败，请稍后重试") from None
    targets = [account for account in accounts
               if not platform
               or (_media_platform(acc_mod, account) if kind == "media"
                   else str(account.get("platform") or "").strip()) == platform]
    if not targets:
        raise ValueError("没有符合条件的账号")
    if kind == "media":
        _check_cache_names(targets, accounts)
    total = len(targets)
    budget = _OutputBudget()
    logs = []
    counts = {"ok": 0, "failed": 0, "live": 0}
    failures = []
    done = 0

    def work(account):
        if is_cancelled and is_cancelled():
            return None, None, ""
        record = acc_mod.collect_account(account)
        acc_mod.save_history(account.get("name", "未命名"), record)
        live = None
        live_error = ""
        if (kind == "media" and _media_platform(acc_mod, account) == "douyin"
                and not (is_cancelled and is_cancelled())):
            try:
                from tracker.douyin_live import collect_and_save
                live = collect_and_save(account, record.get("uid"))
                live = _output_mapping({} if live is None else live)
                live_error = ("采集失败，请稍后重试"
                              if _output_scalar(live.get("error")) else "")
            except TrackerOutputError:
                raise
            except Exception:  # noqa: BLE001 - 直播历史是补充项
                live_error = "采集失败，请稍后重试"
        return record, live, live_error

    output_rejected = False
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            try:
                futures = {}
                for account in targets:
                    if is_cancelled and is_cancelled():
                        break
                    futures[pool.submit(work, account)] = account
                for future in as_completed(futures):
                    account = futures[future]
                    name = _output_text(_output_mapping(account).get("name"), "未命名")
                    try:
                        record, live, live_error = future.result()
                        if record is None and is_cancelled and is_cancelled():
                            continue
                        record = _output_mapping({} if record is None else record)
                        if live is not None:
                            live = _output_mapping(live)
                        live_error = _output_scalar(live_error)
                        done += 1
                        counts["ok"] += 1
                        if live and not live_error:
                            counts["live"] += 1
                        error = "采集失败，请稍后重试" if _output_scalar(record.get("error")) else ""
                        logs.append(budget.take(_output_line(f"{name}：{error or '采集完成'}"
                                    + ("（含直播历史）" if live and not live_error else ""))))
                        if live_error:
                            logs.append(budget.take(_output_line(f"{name}：直播历史失败（{live_error}）")))
                    except TrackerOutputError:
                        raise
                    except Exception:  # noqa: BLE001 - 单账号失败不影响其它
                        done += 1
                        counts["failed"] += 1
                        failures.append(budget.take({"name": name, "error": "采集失败，请稍后重试"}))
                        logs.append(budget.take(_output_line(f"{name}：采集失败，请稍后重试")))
                    _progress(on_progress, done, total, f"已处理 {done}/{total}：{name}")
            except TrackerOutputError:
                output_rejected = True
                raise
    except BaseException:
        if output_rejected:
            raise TrackerOutputError() from None
        raise
    cancelled = bool(is_cancelled and is_cancelled())
    return public_result({
        "ok": counts["ok"],
        "failed": counts["failed"],
        "live": counts["live"],
        "cancelled": cancelled,
        "logs": logs[-200:],
        "failures": failures[:50],
        "summary": (f"{_KINDS[kind]}批量采集{'已取消' if cancelled else '完成'}：成功 {counts['ok']}"
                    + (f"，失败 {counts['failed']}" if counts["failed"] else "")
                    + (f"，含直播历史 {counts['live']}" if counts["live"] else "")
                    + ("（已保存结果保留，剩余账号未处理）" if cancelled else "")),
        "note": "每个账号采完即写入历史缓存；结果会刷新到账号卡片。",
    })


def export_png(payload: dict) -> dict:
    """导出该账号最近两次采集的变化对比 PNG（返回图片字节）。"""
    kind, acc_mod, export_mod = _modules(payload.get("kind"))
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("缺少账号名称")
    platform = str(payload.get("platform") or "").strip()
    try:
        accounts = list(acc_mod.load_accounts())
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"读取账号清单失败：{exc}") from exc
    account = next((item for item in accounts
                    if str(item.get("name") or "") == name
                    and (not platform
                         or str(item.get("platform") or "") == platform)), None)
    if account is None:
        raise ValueError("账号不存在或已改名，请刷新后重试")
    try:
        history = list(acc_mod.load_history(name))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"读取历史失败：{exc}") from exc
    if len(history) < 2:
        raise ValueError("该账号至少需要两次采集数据才能导出变化对比")
    try:
        path = export_mod.export_diff_png(account, history, theme="dark")
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"导出图片失败：{exc}") from exc
    target = Path(path)
    try:
        data = target.read_bytes()
    except OSError as exc:
        raise ValueError(f"读取导出图片失败：{exc}") from exc
    return {"data": data, "filename": target.name, "size": len(data),
            "summary": f"已导出 {target.name}（{_KINDS[kind]}变化对比）"}


def _progress(on_progress, done, total, text) -> None:
    if on_progress:
        try:
            event = public_result({"done": done, "total": total,
                                   "text": _output_line(text)})
            on_progress(event["done"], event["total"], event["text"])
        except Exception:
            raise TrackerOutputError() from None


def groups(kind: str) -> dict:
    """账号分组列表（音乐 / 网媒各自的 groups 配置）。"""
    _kind, acc_mod, _export = _modules(kind)
    try:
        mapping = acc_mod.get_groups()
    except Exception:  # noqa: BLE001
        raise ValueError(public_result("读取分组失败，请稍后重试")) from None
    mapping = _output_mapping({} if mapping is None else mapping)
    items = [(_output_scalar(gid), _output_scalar(name))
             for gid, name in mapping.items()]
    budget = _OutputBudget()
    try:
        rows = [budget.take({"id": str(gid), "name": str(name)})
                for gid, name in sorted(items)]
    except TrackerOutputError:
        raise
    except Exception:
        raise TrackerOutputError() from None
    return public_result({"groups": rows, "total": len(rows)})


def group_png(payload: dict) -> dict:
    """导出某分组全部账号的变化对比合成 PNG（返回字节）。"""
    _kind, acc_mod, export_mod = _modules(payload.get("kind"))
    group_id = str(payload.get("group_id") or "").strip()
    if not group_id:
        raise ValueError("请选择分组")
    mapping = acc_mod.get_groups() or {}
    group_name = str(mapping.get(group_id) or "").strip()
    if not group_name:
        raise ValueError("分组不存在或已删除，请刷新后重试")
    try:
        path = export_mod.export_group_png(group_id, group_name)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"导出分组图片失败：{exc}") from exc
    target = Path(path)
    try:
        data = target.read_bytes()
    except OSError as exc:
        raise ValueError(f"读取导出图片失败：{exc}") from exc
    return {"data": data, "filename": target.name, "size": len(data),
            "summary": f"已导出分组「{group_name}」变化对比（{target.name}）"}
