# -*- coding: utf-8 -*-
"""资产库数据型目录的只读预览聚合（L3）。

只读取 download 下账号追踪、直播/录制、站点监控、腾讯文档数据以及
采集资料（作品弹幕、评论区）目录中的既有数据库、CSV、JSON、图片与 xlsx，
返回账号/场次/标签页数据与图表 DTO；不写文件、不连接网络、不依赖 Qt。
"""
from __future__ import annotations

import csv
import html as html_lib
import io
import json
import math
import os
import re
import sqlite3
import threading
from collections import OrderedDict
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CATEGORY_PROFILES = {
    "账号追踪/网媒账号": "web_accounts",
    "账号追踪/音乐账号": "music_accounts",
    "账号追踪/粉丝群": "fan_groups",
    "账号追踪/抖音指数": "douyin_index",
    "账号追踪/网易云乐迷团": "netease_fans",
    "账号追踪/微博超话": "weibo_super",
    "直播/录制": "live_record_stats",
    "站点监控数据": "site_monitor",
    "腾讯文档数据": "tcdoc_data",
    "采集资料/作品弹幕": "work_danmaku",
    "采集资料/评论区": "comments_data",
    "性能诊断": "performance_reports",
}

PREVIEW_TITLES = {
    "web_accounts": "网媒账号追踪",
    "music_accounts": "音乐账号追踪",
    "fan_groups": "粉丝群数据",
    "douyin_index": "抖音指数",
    "netease_fans": "网易云乐迷团",
    "weibo_super": "微博超话",
    "live_record_stats": "直播录制数据",
    "site_monitor": "站点监控数据",
    "tcdoc_data": "腾讯文档数据",
    "work_danmaku": "作品弹幕",
    "comments_data": "评论区",
    "performance_reports": "性能诊断",
}

PLATFORM_LABELS = {
    "douyin": "抖音",
    "bilibili": "B站",
    "weibo": "微博",
    "xiaohongshu": "小红书",
    "kuaishou": "快手",
    "fivesing": "5sing",
    "qq": "QQ音乐",
    "netease": "网易云音乐",
    "kuwo": "酷我音乐",
    "kugou": "酷狗音乐",
    "qqgroup": "QQ群",
}

_MAX_JSON_BYTES = 8 * 1024 * 1024
_MAX_XLSX_BYTES = 16 * 1024 * 1024
_MAX_DB_BYTES = 64 * 1024 * 1024
_MAX_TABLES_DB_BYTES = 128 * 1024 * 1024
_MAX_ROWS = 8000
_MAX_CHART_POINTS = 8000
_MAX_CSV_BYTES = 4 * 1024 * 1024
_PREVIEW_CACHE_MAX = 24
_PREVIEW_CACHE_LOCK = threading.Lock()
_PREVIEW_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_PREVIEW_SIGNATURE_SUFFIXES = (".db", ".db-wal", ".db-shm", ".json", ".xlsx")
_IMAGE_SIGNATURE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")
_PREVIEW_DATABASES = {
    "web_accounts": ("账号历史.db",),
    "music_accounts": ("账号历史.db",),
    "fan_groups": ("fan_groups.db",),
    "site_monitor": ("访问统计.db",),
    "tcdoc_data": ("tcdoc.db", "members.db", "pages.db", "revisions.db", "tables.db"),
}

_HISTORY_METRICS = {
    "web_accounts": [
        ("fans", "粉丝", "人"), ("video_count", "视频/作品", "个"),
        ("weibo_count", "微博", "条"), ("likes", "获赞", "次"),
        ("following", "关注", "个"), ("interactions", "互动", "次"),
        ("level", "等级", "级"),
    ],
    "music_accounts": [
        ("fans", "粉丝", "人"), ("listens", "收听/播放", "次"),
        ("songs", "歌曲", "首"), ("works", "作品", "首"),
        ("albums", "专辑", "张"), ("mvs", "MV", "支"),
        ("following", "关注", "个"), ("likes", "点赞", "次"),
    ],
}

_NETEASE_FIELDS = [
    ("total_members", "成员总数", "人"),
    ("active_members", "活跃成员", "人"),
    ("played_song_uv", "今日听歌", "人"),
    ("fans_note_uv", "今日笔记", "条"),
    ("new_members_week", "本周新增", "人"),
]

_DOUYIN_SERIES = [
    ("likelistday", "新增点赞", "次"),
    ("fanslistday", "净增粉丝", "人"),
    ("sharelistday", "新增分享", "次"),
    ("commentlistday", "新增评论", "条"),
    ("itemlistday", "新增作品", "个"),
]


def profile_for_category(cat: str) -> str:
    return CATEGORY_PROFILES.get(str(cat or "").strip(), "")


def is_database_preview(cat: str) -> bool:
    return profile_for_category(cat) in _PREVIEW_DATABASES


def _resolve_root(cat: str, root=None) -> Path:
    if root is not None:
        path = Path(root)
    else:
        from toolbox.asset_query import AssetQueryService
        path = Path(AssetQueryService().folder_root(cat))
    if not path.is_dir() or path.is_symlink():
        raise ValueError("数据预览目录不存在或不可读")
    return path




def _tree_signature(root: Path, suffixes=_PREVIEW_SIGNATURE_SUFFIXES) -> tuple:
    """用相关数据文件的路径/修改时间/大小生成轻量指纹，源数据变化时自动失效缓存。"""
    found = []
    stack = [root]
    while stack and len(found) < 400:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    name = entry.name
                    if name.startswith(".") or name == "_backups":
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                            continue
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            continue
                        if not name.lower().endswith(suffixes):
                            continue
                        stat = entry.stat(follow_symlinks=False)
                        found.append((entry.path, stat.st_mtime_ns, stat.st_size))
                    except OSError:
                        continue
        except OSError:
            continue
    found.sort()
    return tuple(found)


def _cached_preview(kind: str, cat: str, base: Path, account_id, builder,
                    session_id=None, *, include_images: bool = False) -> dict:
    # Dolt 提交不改变 .db 占位文件。只对实际映射的目录直接复核数据库，
    # 其它目录仍按文件指纹缓存。预览页可以先展示上次结果，再比较本轮数据。
    databases = _PREVIEW_DATABASES.get(profile_for_category(cat))
    if databases:
        from .dolt_runtime import get_entry_for_path
        if any(get_entry_for_path(base / name) is not None for name in databases):
            return builder()
    key = (kind, cat, str(base.resolve()))
    if account_id is not None:
        key = key + (str(account_id), str(session_id or ""))
    suffixes = _PREVIEW_SIGNATURE_SUFFIXES + (
        _IMAGE_SIGNATURE_SUFFIXES if include_images else ())
    signature = _tree_signature(base, suffixes)
    with _PREVIEW_CACHE_LOCK:
        cached = _PREVIEW_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            _PREVIEW_CACHE.move_to_end(key)
            return deepcopy(cached[1])
    payload = builder()
    with _PREVIEW_CACHE_LOCK:
        _PREVIEW_CACHE[key] = (signature, payload)
        _PREVIEW_CACHE.move_to_end(key)
        while len(_PREVIEW_CACHE) > _PREVIEW_CACHE_MAX:
            _PREVIEW_CACHE.popitem(last=False)
    return deepcopy(payload)


def _safe_file(root: Path, path: Path) -> Path | None:
    """只接受 root 内普通文件，拒绝链接与越界路径。"""
    try:
        path = Path(path)
        if path.is_symlink() or not path.is_file():
            return None
        resolved = path.resolve()
        resolved.relative_to(root.resolve())
        return resolved
    except (OSError, ValueError):
        return None


def _connect_ro(path: Path, *, max_bytes: int = _MAX_DB_BYTES) -> sqlite3.Connection:
    if path.is_symlink() or not path.is_file():
        raise ValueError("数据库文件不存在")
    if path.stat().st_size > max_bytes:
        raise ValueError("数据库文件超过预览上限")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)
    try:
        conn.execute("PRAGMA query_only=ON")
        return conn
    except Exception:
        conn.close()
        raise


def _read_json(path: Path) -> dict | None:
    if path is None or not path.is_file() or path.is_symlink():
        return None
    if path.stat().st_size > _MAX_JSON_BYTES:
        return None
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        return None
    return data if isinstance(data, dict) else None


def _read_json_list(path: Path) -> list | None:
    if path is None or not path.is_file() or path.is_symlink():
        return None
    try:
        if path.stat().st_size > _MAX_JSON_BYTES:
            return None
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        return None
    return data if isinstance(data, list) else None


def _number(raw: Any) -> float | None:
    """把原始单元格转为有限数值；空值/非数值返回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
        return value if math.isfinite(value) else None
    text = str(raw).strip().replace(",", "").replace("，", "").replace(" ", "")
    if not text:
        return None
    negative = text.startswith("↓") or text.startswith("-")
    match = re.search(r"-?\d+(?:\.\d+)?(万|亿)?", text)
    if not match:
        return None
    try:
        value = float(match.group(0).rstrip("万亿"))
    except ValueError:
        return None
    if match.group(1) == "万":
        value *= 1e4
    elif match.group(1) == "亿":
        value *= 1e8
    if negative and value > 0:
        value = -value
    return value if math.isfinite(value) else None


def _fmt_kpi(value: Any) -> str:
    num = _number(value)
    if num is None:
        return str(value or "-")
    if abs(num - round(num)) < 1e-9:
        return f"{int(round(num)):,}"
    return f"{num:,.2f}".rstrip("0").rstrip(".")


def _fmt_axis(value: float) -> str:
    v = float(value)
    if abs(v) >= 1e8:
        return f"{v / 1e8:.1f}亿".replace(".0亿", "亿")
    if abs(v) >= 1e6:
        return f"{v / 1e4:.1f}万".replace(".0万", "万")
    if abs(v - round(v)) < 1e-9:
        return f"{int(round(v)):,}"
    return f"{v:,.1f}"


def _time_label(raw: Any) -> str:
    text = str(raw or "").strip()
    text = text.replace("T", " ")
    return text[:16] if len(text) >= 16 else text


def _chart_time(raw: Any) -> str:
    """图表横轴标签：完整日期时间缩短为 MM-DD HH:MM，避免窄轴标签截断。"""
    text = _time_label(raw)
    if len(text) >= 16 and text[:4].isdigit() and text[4] == "-":
        return text[5:16]
    if len(text) == 10 and text[:4].isdigit() and text[4] == "-":
        return text[5:10]
    return text


def _build_single_spec(name: str, unit: str, times: list[str], values: list[Any],
                       *, count_unit: str = "条记录") -> dict | None:
    """把单指标时间序列整理为 _DanmakuStatsPreview 可用的 spec；无可变趋势返回 None。"""
    n = min(len(times), len(values), _MAX_CHART_POINTS)
    if n <= 0:
        return None
    times = [str(t or "") for t in times[:n]]
    parsed = [_number(v) for v in values[:n]]
    points = [(i, val) for i, val in enumerate(parsed) if val is not None]
    if not points:
        return None
    values_only = [val for _, val in points]
    if len({round(val, 6) for val in values_only}) <= 1:
        return None
    latest = _fmt_axis(values_only[-1])
    return {
        "title": name,
        "unit": count_unit,
        "total": n,
        "truncated": n >= _MAX_CHART_POINTS,
        "times": [t for t in times],
        "metrics": [{"name": name, "points": points, "latest": latest, "color": "link"}],
        "notes": [],
        "empty_text": "",
    }


def _chart_list(metrics: list[dict]) -> list[dict]:
    result = []
    for item in metrics:
        if item.get("spec"):
            result.append({"id": item["id"], "name": item["name"], "spec": item["spec"]})
    return result


def _empty_payload(account: dict, summary: list[dict], meta: str, empty_text: str) -> dict:
    return {"account": account, "summary": summary, "charts": [],
            "meta": meta, "empty_text": empty_text}


# ==================== 网媒账号 / 音乐账号 ====================

def _history_index(root: Path, profile: str) -> dict:
    db = _safe_file(root, root / "账号历史.db")
    title = PREVIEW_TITLES[profile]
    if db is None:
        raise ValueError("未找到账号历史数据库（账号历史.db）")
    accounts = []
    with closing(_connect_ro(db)) as conn:
        rows = conn.execute(
            "SELECT account, platform, COUNT(*), MIN(time), MAX(time) FROM records "
            "WHERE COALESCE(account, '') <> '' GROUP BY account, platform "
            "ORDER BY account, platform").fetchall()
    seen = {}
    for account, platform, count, tmin, tmax in rows:
        name = str(account)
        platform = str(platform or "").strip()
        label = PLATFORM_LABELS.get(platform, platform or "其他")
        unique = name if name not in seen else f"{name}@{platform}"
        seen[name] = True
        accounts.append({
            "id": name if unique == name else unique,
            "account": name,
            "platform": platform,
            "platform_label": label,
            "name": name,
            "meta": f"{label} · {int(count)} 条记录 · {_time_label(tmin)}～{_time_label(tmax)}",
        })
    if not accounts:
        raise ValueError("账号历史数据库暂无账号记录")
    return {
        "category": "账号追踪/网媒账号" if profile == "web_accounts" else "账号追踪/音乐账号",
        "profile": profile,
        "title": title,
        "subtitle": f"数据来源：账号历史.db（只读） · {len(accounts)} 个账号",
        "accounts": accounts,
        "default_account": accounts[0]["id"],
        "empty_text": "该账号暂无可绘制的数值趋势\n记录不足或指标全程无变化",
    }


def _history_account(cat: str, account_id: str, root: Path, profile: str) -> dict:
    db = _safe_file(root, root / "账号历史.db")
    if db is None:
        raise ValueError("未找到账号历史数据库（账号历史.db）")
    with closing(_connect_ro(db)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM records WHERE account = ? ORDER BY time DESC, id DESC LIMIT ?",
            (account_id, _MAX_ROWS)).fetchall()
        rows.reverse()  # 先截取最新记录，再按时间正序绘图。
        live_rows = conn.execute(
            "SELECT start FROM live_records WHERE account = ? AND COALESCE(start, '') <> '' "
            "ORDER BY start DESC LIMIT ?", (account_id, _MAX_ROWS)).fetchall()
    if not rows:
        raise ValueError("该账号暂无历史记录")
    times = [_time_label(row["time"] if "time" in row.keys() else "") for row in rows]
    chart_times = [_chart_time(row["time"] if "time" in row.keys() else "") for row in rows]
    charts = []
    for field, label, unit in _HISTORY_METRICS[profile]:
        if field not in rows[0].keys():
            continue
        values = [row[field] for row in rows]
        spec = _build_single_spec(label, unit, chart_times, values, count_unit="次采集")
        if spec:
            charts.append({"id": field, "name": label, "spec": spec})

    def _latest(field):
        if field not in rows[0].keys():
            return None
        for row in reversed(rows):
            value = row[field]
            if value not in (None, ""):
                return value
        return None

    summary = []
    if profile == "web_accounts":
        works = _latest("video_count")
        if works in (None, ""):
            works = _latest("weibo_count")
        if works in (None, ""):
            works = _latest("works")
        summary = [
            {"label": "最新粉丝", "value": _fmt_kpi(_latest("fans"))},
            {"label": "最新作品", "value": _fmt_kpi(works)},
            {"label": "最新获赞", "value": _fmt_kpi(_latest("likes"))},
            {"label": "采集次数", "value": f"{len(rows)} 次"},
            {"label": "最近采集", "value": times[-1] if times else "-"},
        ]
        if live_rows:
            summary.insert(3, {"label": "直播场次", "value": f"{len(live_rows)} 场"})
            months = {}
            for row in live_rows:
                month = str(row[0])[:7]
                if len(month) == 7:
                    months[month] = months.get(month, 0) + 1
            if months:
                keys = sorted(months)
                spec = _build_single_spec("直播场次（按月）", "场", keys,
                                          [months[k] for k in keys], count_unit="个月")
                if spec:
                    charts.append({"id": "live_months", "name": "直播场次", "spec": spec})
    else:
        summary = [
            {"label": "最新粉丝", "value": _fmt_kpi(_latest("fans"))},
            {"label": "最新收听/播放", "value": _fmt_kpi(_latest("listens"))},
            {"label": "最新歌曲", "value": _fmt_kpi(_latest("songs"))},
            {"label": "采集次数", "value": f"{len(rows)} 次"},
            {"label": "最近采集", "value": times[-1] if times else "-"},
        ]
    summary = [item for item in summary if item["value"] not in ("", None, "-") or item["label"] == "最近采集"]
    platform = str(rows[0]["platform"] or "") if "platform" in rows[0].keys() else ""
    account = {
        "id": account_id, "account": account_id, "name": account_id,
        "platform": platform, "platform_label": PLATFORM_LABELS.get(platform, platform or "其他"),
    }
    meta = f"数据来源：账号历史.db（只读） · 最近采集 {_time_label(rows[-1]['time'])}"
    payload = _empty_payload(account, summary, meta, "该账号暂无可绘制的数值趋势\n记录不足或指标全程无变化")
    payload["charts"] = _chart_list(charts)
    return payload


# ==================== 粉丝群 ====================

def _fan_group_json_index(root: Path) -> list[dict]:
    """fan_groups.db 缺失时的 JSON 快照兜底。"""
    buckets = {}
    for platform_dir in sorted(root.iterdir(), key=lambda p: p.name):
        if not platform_dir.is_dir() or platform_dir.is_symlink():
            continue
        for account_dir in sorted(platform_dir.iterdir(), key=lambda p: p.name):
            if not account_dir.is_dir() or account_dir.is_symlink() or account_dir.name == "all":
                continue
            snaps = []
            for json_file in sorted(account_dir.rglob("*.json")):
                safe = _safe_file(root, json_file)
                data = _read_json(safe) if safe else None
                if not data or not isinstance(data.get("groups"), list):
                    continue
                snaps.append(data)
            if not snaps:
                continue
            platform = str(snaps[-1].get("platform") or "").strip().lower()
            label = str(snaps[-1].get("platform_label") or PLATFORM_LABELS.get(platform, platform))
            owner = str(snaps[-1].get("owner_id") or account_dir.name)
            times = sorted(str(s.get("fetched_at") or "") for s in snaps if s.get("fetched_at"))
            buckets[(platform, owner)] = {
                "id": f"{platform}:{owner}", "account": owner, "name": owner,
                "platform": platform, "platform_label": label,
                "meta": f"{label} · {len(snaps)} 次快照 · "
                        f"{_time_label(times[0]) if times else '-'}～{_time_label(times[-1]) if times else '-'}",
                "_snaps": snaps,
            }
    return [{"key": key, **value} for key, value in buckets.items()]


def _fan_groups_index(root: Path) -> dict:
    db = _safe_file(root, root / "fan_groups.db")
    if db is not None:
        with closing(_connect_ro(db)) as conn:
            rows = conn.execute(
                "SELECT platform, owner_id, COUNT(*), MIN(fetched_at), MAX(fetched_at) "
                "FROM snapshots WHERE COALESCE(platform,'') <> '' AND COALESCE(owner_id,'') <> '' "
                "GROUP BY platform, owner_id ORDER BY platform, owner_id").fetchall()
        accounts = []
        for platform, owner, count, tmin, tmax in rows:
            platform, owner = str(platform), str(owner)
            label = PLATFORM_LABELS.get(platform, platform)
            accounts.append({
                "id": f"{platform}:{owner}", "account": owner, "name": owner,
                "platform": platform, "platform_label": label,
                "meta": f"{label} · {int(count)} 次快照 · {_time_label(tmin)}～{_time_label(tmax)}",
            })
        source = "fan_groups.db（只读）"
    else:
        fallback = _fan_group_json_index(root)
        accounts = [{k: v for k, v in item.items() if k not in ("key", "_snaps")} for item in fallback]
        source = "JSON 快照（只读）"
    if not accounts:
        raise ValueError("未找到粉丝群快照数据")
    order = {"douyin": 0, "bilibili": 1, "weibo": 2, "qqgroup": 3}
    accounts.sort(key=lambda a: (order.get(a["platform"], 9), a["name"]))
    return {
        "category": "账号追踪/粉丝群",
        "profile": "fan_groups",
        "title": PREVIEW_TITLES["fan_groups"],
        "subtitle": f"数据来源：{source} · {len(accounts)} 个账号",
        "accounts": accounts,
        "default_account": accounts[0]["id"],
        "empty_text": "该账号暂无可绘制的趋势\n快照不足或群成员数无变化",
    }


def _fan_groups_account(cat: str, account_id: str, root: Path) -> dict:
    if ":" not in account_id:
        raise ValueError("粉丝群账号标识无效")
    platform, owner = account_id.split(":", 1)
    series = []
    db = _safe_file(root, root / "fan_groups.db")
    if db is not None:
        with closing(_connect_ro(db)) as conn:
            rows = conn.execute(
                "SELECT s.id, s.fetched_at, s.recorded_ts, s.created_at, "
                "g.group_id, g.member_count "
                "FROM snapshots s LEFT JOIN groups g ON g.snapshot_id = s.id "
                "WHERE s.platform = ? AND s.owner_id = ? "
                "ORDER BY s.fetched_at DESC, s.id DESC LIMIT ?",
                (platform, owner, _MAX_ROWS * 8 + 1)).fetchall()
        # 不能把截断的半个快照当作完整的群人数。
        if len(rows) > _MAX_ROWS * 8:
            cutoff = rows[-1][0]
            rows = [row for row in rows if row[0] != cutoff]
        snapshots = {}
        for sid, fetched, recorded, created, group_id, members in rows:
            key = sid
            if key not in snapshots:
                when = str(fetched or recorded or created or "")
                snapshots[key] = {"time": _chart_time(when), "members": 0.0,
                                  "groups": set(), "has_member": False}
            snap = snapshots[key]
            if group_id is not None:
                snap["groups"].add(str(group_id))
            value = _number(members)
            if value is not None:
                snap["members"] += value
                snap["has_member"] = True
        series = list(reversed(snapshots.values()))
    else:
        fallback = _fan_group_json_index(root)
        match = next((item for item in fallback if item["key"] == (platform, owner)), None)
        if match:
            snaps = sorted(match["_snaps"], key=lambda s: str(s.get("fetched_at") or ""))
            for snap in snaps:
                groups = snap.get("groups") or []
                members = [_number(g.get("member_count")) for g in groups if isinstance(g, dict)]
                valid = [v for v in members if v is not None]
                ids = {str(g.get("group_id") or i) for i, g in enumerate(groups) if isinstance(g, dict)}
                series.append({"time": _chart_time(snap.get("fetched_at")),
                               "members": sum(valid), "groups": ids,
                               "has_member": bool(valid)})
    if not series:
        raise ValueError("该账号暂无粉丝群快照")
    times = [item["time"] for item in series]
    members_values = [item["members"] if item["has_member"] else None for item in series]
    count_values = [len(item["groups"]) for item in series]
    charts = []
    spec = _build_single_spec("群成员总数", "人", times, members_values, count_unit="次快照")
    if spec:
        charts.append({"id": "members", "name": "群成员总数", "spec": spec})
    spec = _build_single_spec("群数量", "个", times, count_values, count_unit="次快照")
    if spec:
        charts.append({"id": "groups", "name": "群数量", "spec": spec})
    latest = series[-1]
    label = PLATFORM_LABELS.get(platform, platform)
    summary = [
        {"label": "最新群成员", "value": _fmt_kpi(latest["members"] if latest["has_member"] else None)},
        {"label": "最新群数量", "value": f"{len(latest['groups'])} 个"},
        {"label": "快照次数", "value": f"{len(series)} 次"},
        {"label": "最近快照", "value": latest["time"] or "-"},
    ]
    account = {"id": account_id, "account": owner, "name": owner,
               "platform": platform, "platform_label": label}
    meta = f"数据来源：fan_groups.db（只读） · 最近快照 {latest['time']}"
    payload = _empty_payload(account, summary, meta, "该账号暂无可绘制的趋势\n快照不足或群成员数无变化")
    payload["charts"] = _chart_list(charts)
    return payload


# ==================== 抖音指数 ====================

def _douyin_json_files(account_dir: Path) -> list[Path]:
    files = []
    for path in sorted(account_dir.glob("*.json")):
        if path.name == "latest.json" or (path.name.startswith("抖音指数_") and path.name.endswith(".json")):
            files.append(path)
    files.sort(key=lambda p: (0 if p.name == "latest.json" else 1, p.name))
    return files


def _douyin_pick(files: list[Path]) -> Path | None:
    ordered = sorted(files, key=lambda p: (0 if p.name == "latest.json" else 1,
                                           "" if p.name == "latest.json" else p.name),
                     reverse=False)
    latest_first = [p for p in ordered if p.name == "latest.json"]
    named_desc = sorted((p for p in ordered if p.name != "latest.json"),
                        key=lambda p: p.name, reverse=True)
    for path in latest_first + named_desc:
        data = _read_json(path)
        if data and (data.get("meta") or {}).get("platform") == "douyin_index":
            return path
    return None


def _douyin_index(root: Path) -> dict:
    accounts = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.is_symlink():
            continue
        files = _douyin_json_files(child)
        picked = _douyin_pick(files)
        if picked is None:
            continue
        data = _read_json(_safe_file(root, picked)) or {}
        meta_info = data.get("meta") or {}
        author = data.get("author") or {}
        name = str(author.get("user_name") or child.name)
        accounts.append({
            "id": child.name, "name": name, "platform": "douyin_index",
            "platform_label": "抖音指数",
            "meta": f"抖音指数 · {len(files)} 份快照 · 更新 {_time_label(meta_info.get('fetched_at'))}",
        })
    if not accounts:
        raise ValueError("未找到抖音指数快照")
    return {
        "category": "账号追踪/抖音指数",
        "profile": "douyin_index",
        "title": PREVIEW_TITLES["douyin_index"],
        "subtitle": f"数据来源：抖音指数 JSON 快照（只读） · {len(accounts)} 个账号",
        "accounts": accounts,
        "default_account": accounts[0]["id"],
        "empty_text": "该快照暂无可绘制的每日趋势\n接口未返回每日点赞 / 粉丝 / 分享 / 评论 / 作品变化",
    }


def _douyin_account(cat: str, account_id: str, root: Path) -> dict:
    account_dir = _safe_file(root, root / account_id)
    if account_dir is None or not account_dir.is_dir():
        # _safe_file 只接受文件，这里重新验证账号目录
        candidate = root / account_id
        if candidate.is_symlink() or not candidate.is_dir():
            raise ValueError("抖音指数账号目录不存在")
        account_dir = candidate.resolve()
        account_dir.relative_to(root.resolve())
    files = _douyin_json_files(account_dir)
    picked = _douyin_pick(files)
    if picked is None:
        raise ValueError("该账号暂无可读的抖音指数快照")
    picked = _safe_file(root, picked)
    data = _read_json(picked) if picked else None
    if not data:
        raise ValueError("抖音指数快照内容不可读")
    meta_info = data.get("meta") or {}
    author = data.get("author") or {}
    core = data.get("core_metrics") or {}
    by_date: dict[str, dict] = {}
    for key, _label, _unit in _DOUYIN_SERIES:
        for item in core.get(key) or []:
            if not isinstance(item, dict):
                continue
            day = str(item.get("date") or "")
            if len(day) != 8 or not day.isdigit():
                continue
            label = f"{day[:4]}-{day[4:6]}-{day[6:]}"
            by_date.setdefault(label, {})[key] = item.get("count")
    dates = sorted(by_date)
    charts = []
    for key, label, unit in _DOUYIN_SERIES:
        values = [by_date[d].get(key) for d in dates]
        spec = _build_single_spec(label, unit, dates, values, count_unit="天")
        if spec:
            charts.append({"id": key, "name": label, "spec": spec})
    name = str(author.get("user_name") or account_dir.name)
    summary = [
        {"label": "最新粉丝", "value": _fmt_kpi(author.get("fans_count"))},
        {"label": "获赞", "value": _fmt_kpi(author.get("like_count"))},
        {"label": "作品", "value": _fmt_kpi(author.get("item_count"))},
        {"label": "统计天数", "value": f"{len(dates)} 天"},
        {"label": "最近采集", "value": _time_label(meta_info.get("fetched_at"))},
    ]
    account = {"id": account_id, "name": name, "platform": "douyin_index", "platform_label": "抖音指数"}
    meta = f"数据来源：抖音指数 JSON 快照（只读） · 更新 {_time_label(meta_info.get('fetched_at'))}"
    payload = _empty_payload(account, summary, meta, "该快照暂无可绘制的每日趋势\n接口未返回每日点赞 / 粉丝 / 分享 / 评论 / 作品变化")
    payload["charts"] = _chart_list(charts)
    return payload


# ==================== 网易云乐迷团 ====================

def _netease_snapshots(files: list[Path]) -> list[tuple[str, dict]]:
    snaps: dict[str, dict] = {}
    for path in sorted(files, key=lambda p: (0 if p.name == "latest.json" else 1, p.name)):
        if path.name != "latest.json" and not (path.name.startswith("乐迷团统计_") and path.name.endswith(".json")):
            continue
        data = _read_json(path)
        if not data:
            continue
        meta = data.get("meta") or {}
        stats = data.get("stats") or {}
        if meta.get("platform") != "netease_fans" or not isinstance(stats, dict):
            continue
        when = str(meta.get("fetched_at") or "")
        if len(when) < 16:
            continue
        snaps[when] = data
    return sorted(snaps.items())


def _netease_index(root: Path) -> dict:
    accounts = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.is_symlink():
            continue
        files = [p for p in child.glob("*.json") if p.is_file() and not p.is_symlink()]
        snaps = _netease_snapshots(files)
        if not snaps:
            continue
        latest = snaps[-1][1]
        artist = latest.get("artist") or {}
        name = str(artist.get("name") or child.name)
        accounts.append({
            "id": child.name, "name": name, "platform": "netease_fans",
            "platform_label": "网易云乐迷团",
            "meta": f"网易云乐迷团 · {len(snaps)} 次快照 · 更新 {_time_label(snaps[-1][0])}",
        })
    if not accounts:
        raise ValueError("未找到网易云乐迷团快照")
    return {
        "category": "账号追踪/网易云乐迷团",
        "profile": "netease_fans",
        "title": PREVIEW_TITLES["netease_fans"],
        "subtitle": f"数据来源：乐迷团 JSON 快照（只读） · {len(accounts)} 个账号",
        "accounts": accounts,
        "default_account": accounts[0]["id"],
        "empty_text": "暂无可用历史快照\n快照记录为空或所有指标全程无变化",
    }


def _netease_account(cat: str, account_id: str, root: Path) -> dict:
    candidate = root / account_id
    if candidate.is_symlink() or not candidate.is_dir():
        raise ValueError("乐迷团账号目录不存在")
    account_dir = candidate.resolve()
    account_dir.relative_to(root.resolve())
    files = [p for p in account_dir.glob("*.json") if p.is_file() and not p.is_symlink()]
    snaps = _netease_snapshots(files)
    if not snaps:
        raise ValueError("该账号暂无可用的乐迷团快照")
    times = [_time_label(when)[5:16] if len(when) >= 16 else _time_label(when) for when, _ in snaps]
    charts = []
    for key, label, unit in _NETEASE_FIELDS:
        values = [(data.get("stats") or {}).get(key) for _, data in snaps]
        spec = _build_single_spec(label, unit, times, values, count_unit="次快照")
        if spec:
            charts.append({"id": key, "name": label, "spec": spec})
    latest_when, latest_data = snaps[-1]
    latest_stats = latest_data.get("stats") or {}
    artist = latest_data.get("artist") or {}
    summary = [
        {"label": "成员总数", "value": _fmt_kpi(latest_stats.get("total_members"))},
        {"label": "活跃成员", "value": _fmt_kpi(latest_stats.get("active_members"))},
        {"label": "今日听歌", "value": _fmt_kpi(latest_stats.get("played_song_uv"))},
        {"label": "今日笔记", "value": _fmt_kpi(latest_stats.get("fans_note_uv"))},
        {"label": "最近采集", "value": _time_label(latest_when)},
    ]
    account = {"id": account_id, "name": str(artist.get("name") or account_id),
               "platform": "netease_fans", "platform_label": "网易云乐迷团"}
    meta = f"数据来源：乐迷团 JSON 快照（只读） · {len(snaps)} 次快照 · 更新 {_time_label(latest_when)}"
    payload = _empty_payload(account, summary, meta, "暂无可用历史快照\n快照记录为空或所有指标全程无变化")
    payload["charts"] = _chart_list(charts)
    return payload


# ==================== 微博超话 ====================

def _super_topic_workbook(path: Path) -> tuple[str, list[dict], dict] | None:
    if path.suffix.lower() != ".xlsx" or path.name.startswith("~$") or path.is_symlink():
        return None
    try:
        if path.stat().st_size > _MAX_XLSX_BYTES:
            return None
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True, keep_links=False)
    except Exception:
        return None
    try:
        summary = {}
        if "汇总" in wb.sheetnames:
            for row in wb["汇总"].iter_rows(values_only=True):
                if row and row[0] not in (None, ""):
                    summary[str(row[0]).strip()] = row[1] if len(row) > 1 else ""
        topic = str(summary.get("超话名称") or "").strip()
        rows_out = []
        if "运营趋势" in wb.sheetnames:
            ws = wb["运营趋势"]
            iterator = ws.iter_rows(values_only=True)
            headers = [str(cell or "").strip() for cell in (next(iterator, ()) or ())]
            index = {name: i for i, name in enumerate(headers) if name}
            time_idx = index.get("采集时间", 0)
            for row in iterator:
                if not row or time_idx >= len(row):
                    continue
                when = str(row[time_idx] or "").strip()
                if not when:
                    continue
                item = {"time": when}
                for name in ("分类排名", "今日签到", "帖子数", "粉丝数"):
                    idx = index.get(name)
                    item[name] = row[idx] if idx is not None and idx < len(row) else ""
                rows_out.append(item)
        if not topic:
            m = re.match(r"(.+?)[_＿]运营数据", path.stem)
            topic = m.group(1) if m else path.stem
        return topic, rows_out, summary
    finally:
        try:
            wb.close()
        except Exception:
            pass


def _weibo_topic_data(root: Path) -> dict[str, dict]:
    topics: dict[str, dict] = {}
    for path in sorted(root.glob("*.xlsx")):
        safe = _safe_file(root, path)
        if safe is None:
            continue
        parsed = _super_topic_workbook(safe)
        if not parsed:
            continue
        topic, rows, summary = parsed
        bucket = topics.setdefault(topic, {"rows": {}, "summary": {}})
        if summary:
            bucket["summary"].update({k: v for k, v in summary.items() if v not in (None, "")})
        for row in rows:
            bucket["rows"][row["time"]] = row
    return topics


def _weibo_index(root: Path) -> dict:
    topics = _weibo_topic_data(root)
    accounts = []
    for topic, bucket in sorted(topics.items()):
        rows = bucket["rows"]
        if not rows:
            continue
        times = sorted(rows)
        accounts.append({
            "id": topic,
            "name": topic if topic.endswith("超话") else f"{topic}超话",
            "platform": "weibo_super", "platform_label": "微博超话",
            "meta": f"微博超话 · {len(rows)} 条趋势 · 最新 {_time_label(times[-1])}",
        })
    if not accounts:
        raise ValueError("未找到微博超话运营数据 xlsx")
    return {
        "category": "账号追踪/微博超话",
        "profile": "weibo_super",
        "title": PREVIEW_TITLES["weibo_super"],
        "subtitle": f"数据来源：运营数据 xlsx（只读） · {len(accounts)} 个账号",
        "accounts": accounts,
        "default_account": accounts[0]["id"],
        "empty_text": "暂无可绘制的运营趋势\n表格记录不足或指标全程无变化",
    }


def _weibo_account(cat: str, account_id: str, root: Path) -> dict:
    topics = _weibo_topic_data(root)
    bucket = topics.get(account_id)
    if not bucket or not bucket["rows"]:
        raise ValueError("该超话暂无运营趋势数据")
    ordered = [bucket["rows"][key] for key in sorted(bucket["rows"])]
    times = [_chart_time(row["time"]) for row in ordered]
    charts = []
    for field, label, unit in (("分类排名", "分类排名", "名"), ("今日签到", "今日签到", "人"),
                               ("帖子数", "帖子数", "条"), ("粉丝数", "粉丝数", "人")):
        values = [row.get(field) for row in ordered]
        spec = _build_single_spec(label, unit, times, values, count_unit="条记录")
        if spec:
            charts.append({"id": field, "name": label, "spec": spec})
    latest = ordered[-1]

    def _compact(raw, prefixes=()):
        text = str(raw or "").strip()
        for prefix in prefixes:
            if text.startswith(prefix):
                text = text[len(prefix):].strip()
        return text or "-"

    rank_match = re.search(r"(No\.\s*\d+|第\s*\d+\s*名)", str(latest.get("分类排名") or ""))
    signin = _compact(latest.get("今日签到"), ("今日签到",))
    sign_num = re.search(r"\d[\d,]*(?:\.\d+)?(?:万|亿)?\+?", signin)
    fans_text = _compact(latest.get("粉丝数"))
    fans_nums = re.findall(r"\d[\d,]*(?:\.\d+)?(?:万|亿)?\+?", fans_text)
    summary = [
        {"label": "分类排名", "value": rank_match.group(1) if rank_match else _compact(latest.get("分类排名"))},
        {"label": "今日签到", "value": f"{sign_num.group(0)}人" if sign_num else signin},
        {"label": "帖子数", "value": _compact(latest.get("帖子数"))},
        {"label": "粉丝数", "value": (fans_nums[-1] if fans_nums else fans_text)},
        {"label": "最近采集", "value": times[-1]},
    ]
    name = account_id if account_id.endswith("超话") else f"{account_id}超话"
    account = {"id": account_id, "name": name, "platform": "weibo_super", "platform_label": "微博超话"}
    meta = f"数据来源：运营数据 xlsx（只读） · {len(ordered)} 条趋势 · 最新 {times[-1]}"
    payload = _empty_payload(account, summary, meta, "暂无可绘制的运营趋势\n表格记录不足或指标全程无变化")
    payload["charts"] = _chart_list(charts)
    return payload


# ==================== 直播录制（弹幕统计 + 录制事件） ====================

_LIVE_PLATFORM_ORDER = ("抖音直播", "B站直播", "快手直播", "微博直播", "小红书直播", "网易云直播")
_SITE_SCOPE_ORDER = ("all", "human", "qualified")
_SITE_SCOPE_LABELS = {"all": "全部访问", "human": "真人访问", "qualified": "合格访问"}


def _child_dir(root: Path, *parts: str) -> Path:
    current = root
    for part in parts:
        if (not part or part in (".", "..") or "/" in part or "\\" in part
                or ":" in part):
            raise ValueError("数据目录层级无效")
        current = current / part
        if current.is_symlink() or not current.is_dir():
            raise ValueError("数据目录不存在")
        try:
            current.resolve().relative_to(root.resolve())
        except ValueError as exc:
            raise ValueError("数据目录越界") from exc
    return current


def _read_csv_table(root: Path, path: Path) -> tuple[list[str], list[list[str]]]:
    safe = _safe_file(root, path)
    if safe is None:
        return [], []
    try:
        if safe.stat().st_size > _MAX_CSV_BYTES:
            return [], []
        text = safe.read_bytes().decode("utf-8-sig", errors="replace")
    except OSError:
        return [], []
    try:
        reader = csv.reader(io.StringIO(text))
        header = None
        rows = []
        for row in reader:
            if not row or not any(str(cell or "").strip() for cell in row):
                continue
            if header is None:
                header = [str(cell or "").strip() for cell in row]
                continue
            rows.append(row)
            if len(rows) >= _MAX_ROWS:
                break
        return header or [], rows
    except csv.Error:
        return [], []


def _clean_event_detail(raw: Any) -> str:
    """录制事件详情去机器路径，仅保留文件名与清晰度等说明。"""
    text = " ".join(str(raw or "").split())
    if not text:
        return ""
    parts = re.split(r"\s*\|\s*", text, maxsplit=1)
    head = parts[0].strip()
    if re.match(r"^[A-Za-z]:[\\/]", head) or head.startswith("\\\\"):
        head = os.path.basename(head.replace("\\", "/").rstrip("/"))
    detail = head
    if len(parts) > 1 and parts[1].strip():
        detail += " · " + parts[1].strip()
    return detail[:160]


def _live_stats_entries(account_dir: Path, root: Path) -> list[dict]:
    folder = account_dir / "弹幕"
    if folder.is_symlink() or not folder.is_dir():
        return []
    entries = []
    for path in sorted(folder.glob("*.csv"), key=lambda p: p.name):
        safe = _safe_file(root, path)
        if safe is None:
            continue
        stem = safe.stem
        room = ""
        day = ""
        match = re.match(r"^(\d+)_(\d{8})$", stem)
        if match:
            room, day = match.group(1), match.group(2)
        else:
            match = re.match(r"^(\d+)_", stem)
            room = match.group(1) if match else ""
            try:
                stat = safe.stat()
                import time as _time
                day = _time.strftime("%Y%m%d", _time.localtime(stat.st_mtime))
            except OSError:
                day = ""
        display = (f"{day[:4]}-{day[4:6]}-{day[6:]}" if len(day) == 8 and day.isdigit()
                   else stem)
        entries.append({"path": safe, "id": safe.name, "room": room,
                        "date": day, "display": display})
    entries.sort(key=lambda item: (item["date"], item["id"]))
    return entries


def _live_events(root: Path) -> list[dict]:
    folder = root / "记录数据"
    if folder.is_symlink() or not folder.is_dir():
        return []
    events = []
    for path in sorted(folder.glob("*.csv"), key=lambda p: p.name):
        header, rows = _read_csv_table(root, path)
        if not header:
            continue
        index = {name: i for i, name in enumerate(header) if name}

        def cell(row, name, fallback):
            i = index.get(name, fallback)
            return str(row[i]).strip() if 0 <= i < len(row) and row[i] is not None else ""

        for row in rows:
            when = cell(row, "时间", 0)
            action = cell(row, "动作", 4)
            if not when and not action:
                continue
            raw_time = when.replace("T", " ")
            events.append({
                "time": raw_time[:19],
                "platform": cell(row, "平台", 1),
                "account": cell(row, "主播名称", 2),
                "room": cell(row, "房间号", 3),
                "action": action or "事件",
                "detail": _clean_event_detail(cell(row, "详情", 5)),
            })
    events.sort(key=lambda item: item["time"])
    return events


def _event_timeline(events: list[dict], limit: int = 12, *,
                    title: str = "录制事件", total: int | None = None) -> dict:
    ordered = sorted(events, key=lambda item: item["time"], reverse=True)
    items = [{"time": item["time"], "action": item["action"],
              "account": item["account"], "detail": item["detail"]}
             for item in ordered[:limit]]
    return {"title": title, "total": len(ordered) if total is None else int(total),
            "items": items}


def _record_event_counts(events: list[dict]) -> tuple[list[str], list[int]]:
    counts: dict[str, int] = {}
    for event in events:
        day = event["time"][:10]
        if len(day) == 10:
            counts[day] = counts.get(day, 0) + 1
    days = sorted(counts)
    return days, [counts[day] for day in days]


def _live_record_index(root: Path) -> dict:
    accounts = []
    real_accounts = 0
    for platform_dir in sorted(root.iterdir(), key=lambda p: p.name):
        if (platform_dir.name.startswith(".") or platform_dir.is_symlink()
                or not platform_dir.is_dir() or platform_dir.name == "记录数据"):
            continue
        for account_dir in sorted(platform_dir.iterdir(), key=lambda p: p.name):
            if (account_dir.name.startswith(".") or account_dir.is_symlink()
                    or not account_dir.is_dir()):
                continue
            entries = _live_stats_entries(account_dir, root)
            if not entries:
                continue
            dates = [entry["display"] for entry in entries]
            accounts.append({
                "id": f"{platform_dir.name}/{account_dir.name}",
                "name": account_dir.name,
                "platform": platform_dir.name,
                "platform_label": platform_dir.name,
                "meta": f"{platform_dir.name} · {len(entries)} 场统计 · {dates[0]}～{dates[-1]}",
            })
            real_accounts += 1
    events = _live_events(root)
    if events:
        accounts.append({
            "id": "__events__", "name": "全部录制事件",
            "platform": "events", "platform_label": "直播录制",
            "meta": f"直播录制 · {len(events)} 条事件 · "
                    f"{events[0]['time'][:10]}～{events[-1]['time'][:10]}",
        })
    if not accounts:
        raise ValueError("未找到直播弹幕统计或录制事件数据")
    order = {name: i for i, name in enumerate(_LIVE_PLATFORM_ORDER)}
    accounts.sort(key=lambda a: (order.get(a.get("platform", ""), 50), a.get("name", "")))
    return {
        "category": "直播/录制",
        "profile": "live_record_stats",
        "title": PREVIEW_TITLES["live_record_stats"],
        "subtitle": f"数据来源：直播弹幕统计与录制事件 CSV（只读） · "
                    f"{real_accounts} 个主播 · {len(events)} 条事件",
        "accounts": accounts,
        "default_account": accounts[0]["id"],
        "empty_text": "该场次暂无可绘制的数值趋势\n在线人数 / 点赞数 / 粉丝数 / 累计观看为空或全程无变化",
    }


def _live_record_account(cat: str, account_id: str, root: Path, session_id=None) -> dict:
    if account_id == "__events__":
        events = _live_events(root)
        if not events:
            raise ValueError("暂无录制事件数据")
        charts = []
        days, counts = _record_event_counts(events)
        spec = _build_single_spec("每日事件数", "条", days, counts, count_unit="天")
        if spec:
            charts.append({"id": "event_days", "name": "每日事件", "spec": spec})
        action_counts = {}
        for event in events:
            action_counts[event["action"]] = action_counts.get(event["action"], 0) + 1
        summary = [{"label": "总事件数", "value": f"{len(events)} 条"}]
        for action, label in (("开播", "开播"), ("开始录制", "开始录制"),
                              ("停止录制", "停止录制"), ("关播", "关播")):
            if action_counts.get(action):
                summary.append({"label": label, "value": f"{action_counts[action]} 次"})
        summary.append({"label": "最近事件", "value": events[-1]["time"][5:16]})
        account = {"id": account_id, "name": "全部录制事件", "platform": "events",
                   "platform_label": "直播录制"}
        meta = (f"数据来源：记录数据 CSV（只读） · {len(events)} 条事件 · "
                f"{events[0]['time'][:10]}～{events[-1]['time'][:10]}")
        payload = _empty_payload(account, summary, meta, "暂无录制事件")
        payload["charts"] = _chart_list(charts)
        payload["timeline"] = _event_timeline(events)
        return payload
    parts = account_id.split("/")
    if len(parts) != 2:
        raise ValueError("直播录制账号标识无效")
    platform_name, account_name = parts
    account_dir = _child_dir(root, platform_name, account_name)
    entries = _live_stats_entries(account_dir, root)
    if not entries:
        raise ValueError("该账号暂无弹幕统计场次")
    sessions = [{
        "id": entry["id"],
        "name": entry["display"],
        "meta": f"{platform_name} · 房间 {entry['room'] or '-'} · {entry['id']}",
    } for entry in entries]
    selected = next((entry for entry in entries if entry["id"] == session_id), entries[-1])
    header, rows = _read_csv_table(root, selected["path"])
    if not header:
        raise ValueError("该场次弹幕统计文件不可读")
    index = {name: i for i, name in enumerate(header) if name}
    fields = [("在线人数", "在线人数", "人"), ("点赞数", "点赞数", "次"),
              ("粉丝数", "粉丝数", "人"), ("累计观看", "累计观看", "人")]
    times = []
    series = {field: [] for field, _label, _unit in fields}
    for row in rows:
        def cell(name, fallback=0):
            i = index.get(name, fallback)
            return row[i] if 0 <= i < len(row) and row[i] is not None else ""
        when = str(cell("时间", 0)).strip()
        if not when:
            continue
        times.append(when)
        for field, _label, _unit in fields:
            if field in index:
                idx = index[field]
                value = row[idx] if 0 <= idx < len(row) and row[idx] is not None else ""
            else:
                value = ""
            series[field].append(value)
    if not times:
        raise ValueError("该场次暂无弹幕统计数据")
    charts = []
    for field, label, unit in fields:
        spec = _build_single_spec(label, unit, times, series[field], count_unit="条记录")
        if spec:
            charts.append({"id": field, "name": label, "spec": spec})
    summary = []

    def _max_value(field):
        vals = [v for v in (_number(raw) for raw in series[field]) if v is not None]
        return max(vals) if vals else None

    def _last_value(field):
        for raw in reversed(series[field]):
            value = _number(raw)
            if value is not None:
                return value
        return None

    if _max_value("在线人数") is not None:
        summary.append({"label": "峰值在线", "value": _fmt_kpi(_max_value("在线人数"))})
    if _last_value("点赞数") is not None:
        summary.append({"label": "最新点赞", "value": _fmt_kpi(_last_value("点赞数"))})
    if _last_value("累计观看") is not None:
        summary.append({"label": "最新累计观看", "value": _fmt_kpi(_last_value("累计观看"))})
    summary.extend([
        {"label": "采样条数", "value": f"{len(times):,} 条"},
        {"label": "场次日期", "value": selected["display"]},
    ])
    events = _live_events(root)
    rooms = {entry["room"] for entry in entries if entry["room"]}
    matched = [event for event in events
               if (event["room"] and event["room"] in rooms)
               or event["account"] == account_name]
    timeline = None
    if matched:
        days, counts = _record_event_counts(matched)
        spec = _build_single_spec("录制事件（按日期）", "条", days, counts, count_unit="天")
        if spec:
            charts.append({"id": "record_events", "name": "录制事件", "spec": spec})
        timeline = _event_timeline(matched)
    account = {"id": account_id, "name": account_name, "platform": platform_name,
               "platform_label": platform_name}
    meta = (f"数据来源：弹幕统计 CSV（只读） · 选中场次 {selected['display']} · "
            f"{len(times):,} 条采样")
    payload = _empty_payload(
        account, summary, meta,
        "该场次暂无可绘制的数值趋势\n在线人数 / 点赞数 / 粉丝数 / 累计观看为空或全程无变化")
    payload["charts"] = _chart_list(charts)
    payload["sessions"] = sessions
    payload["selected_session"] = selected["id"]
    if timeline is not None:
        payload["timeline"] = timeline
    return payload


# ==================== 站点监控数据 ====================

def _site_monitor_index(root: Path) -> dict:
    db = _safe_file(root, root / "访问统计.db")
    if db is None:
        raise ValueError("未找到站点访问统计数据库（访问统计.db）")
    with closing(_connect_ro(db)) as conn:
        rows = conn.execute(
            "SELECT scope, COUNT(*), MIN(stat_date), MAX(stat_date) FROM snapshots "
            "WHERE COALESCE(scope, '') <> '' GROUP BY scope").fetchall()
    accounts = []
    for scope, count, dmin, dmax in rows:
        scope = str(scope)
        accounts.append({
            "id": scope,
            "name": _SITE_SCOPE_LABELS.get(scope, scope),
            "platform": "site_monitor", "platform_label": "",
            "meta": f"{int(count)} 天快照 · {dmin or '-'}～{dmax or '-'}",
        })
    if not accounts:
        raise ValueError("站点访问统计数据库暂无快照")
    order = {name: i for i, name in enumerate(_SITE_SCOPE_ORDER)}
    accounts.sort(key=lambda a: (order.get(a["id"], 20), a["id"]))
    return {
        "category": "站点监控数据",
        "profile": "site_monitor",
        "title": PREVIEW_TITLES["site_monitor"],
        "subtitle": f"数据来源：访问统计.db（只读） · {len(accounts)} 个统计范围",
        "selector_label": "统计范围",
        "accounts": accounts,
        "default_account": accounts[0]["id"],
        "empty_text": "该统计范围暂无可绘制的趋势\n快照不足或访客 / 浏览量 / 在线人数全程无变化",
    }


def _site_monitor_account(cat: str, scope: str, root: Path) -> dict:
    db = _safe_file(root, root / "访问统计.db")
    if db is None:
        raise ValueError("未找到站点访问统计数据库（访问统计.db）")
    with closing(_connect_ro(db)) as conn:
        rows = conn.execute(
            "SELECT stat_date, visitors, sessions, pageviews, online FROM snapshots "
            "WHERE scope = ? ORDER BY stat_date DESC LIMIT ?", (scope, _MAX_ROWS)).fetchall()
    if not rows:
        raise ValueError("该统计范围暂无快照")
    by_date = {}
    for day, visitors, sessions, pageviews, online in rows:
        key = str(day or "").strip()
        if key:
            by_date[key] = (visitors, sessions, pageviews, online)
    dates = sorted(by_date)
    if not dates:
        raise ValueError("该统计范围暂无有效统计日期")
    charts = []
    for field, label, unit in (("visitors", "访客数", "人"), ("sessions", "会话数", "次"),
                               ("pageviews", "浏览量", "次"), ("online", "在线人数", "人")):
        idx = {"visitors": 0, "sessions": 1, "pageviews": 2, "online": 3}[field]
        values = [by_date[day][idx] for day in dates]
        spec = _build_single_spec(label, unit, dates, values, count_unit="天")
        if spec:
            charts.append({"id": field, "name": label, "spec": spec})
    latest = by_date[dates[-1]]
    summary = [
        {"label": "最新访客", "value": _fmt_kpi(latest[0])},
        {"label": "最新浏览量", "value": _fmt_kpi(latest[2])},
        {"label": "最新在线", "value": _fmt_kpi(latest[3])},
        {"label": "快照天数", "value": f"{len(dates)} 天"},
        {"label": "最近统计", "value": dates[-1]},
    ]
    label = _SITE_SCOPE_LABELS.get(scope, scope)
    account = {"id": scope, "name": label, "platform": "site_monitor", "platform_label": ""}
    meta = f"数据来源：访问统计.db（只读） · {len(rows)} 条快照 · 最近 {dates[-1]}"
    payload = _empty_payload(account, summary, meta,
                             "该统计范围暂无可绘制的趋势\n快照不足或访客 / 浏览量 / 在线人数全程无变化")
    payload["charts"] = _chart_list(charts)
    return payload


# ==================== 腾讯文档数据 ====================

_TCDOC_DOC_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TCDOC_TABS = ("docs", "tables")


def _tcdoc_db_path(root: Path, name: str) -> Path | None:
    return _safe_file(root, root / name)


def _tcdoc_clip(raw: Any, limit: int = 120) -> str:
    text = " ".join(str(raw or "").split())
    if not text:
        return ""
    return text[:limit] + ("…" if len(text) > limit else "")


def _short_axis_label(raw: Any, limit: int = 10) -> str:
    text = " ".join(str(raw or "").split())
    if len(text) <= limit:
        return text
    return text[:max(1, limit - 1)] + "…"


def _tcdoc_docs(root: Path) -> dict[str, dict]:
    """汇总本地腾讯文档各库中出现的文档与计数（只读，不读取正文与成员信息）。"""
    docs: dict[str, dict] = {}

    def entry(key) -> dict | None:
        key = str(key or "").strip()
        if not key:
            return None
        return docs.setdefault(key, {
            "id": key, "title": "", "pages": 0, "chars": 0, "page_fetched": "",
            "page_changes": 0, "page_change_at": "",
            "member_unique": 0, "member_total": 0, "member_rows": 0, "member_fetched": "",
            "rev_total": 0, "rev_fetched": "",
            "daily_days": 0, "daily_latest": "",
            "sheets": 0, "table_rows": 0, "table_fetched": "",
        })

    db = _tcdoc_db_path(root, "members.db")
    if db is not None:
        try:
            with closing(_connect_ro(db)) as conn:
                for key, title, records, unique, fetched in conn.execute(
                        "SELECT doc_key, title, total_records, unique_users, fetched_at "
                        "FROM member_meta"):
                    item = entry(key)
                    if item is None:
                        continue
                    if title and not item["title"]:
                        item["title"] = str(title)
                    item["member_total"] = int(records or 0)
                    item["member_unique"] = int(unique or 0)
                    item["member_fetched"] = str(fetched or "")
                for key, active, total in conn.execute(
                        "SELECT doc_key, SUM(CASE WHEN active = 1 THEN 1 ELSE 0 END), "
                        "COUNT(*) FROM members GROUP BY doc_key"):
                    item = entry(key)
                    if item is None:
                        continue
                    if not item["member_unique"]:
                        item["member_unique"] = int(active or 0)
                    item["member_rows"] = int(total or 0)
        except sqlite3.Error:
            pass

    db = _tcdoc_db_path(root, "revisions.db")
    if db is not None:
        try:
            with closing(_connect_ro(db)) as conn:
                for key, title, total, fetched in conn.execute(
                        "SELECT doc_key, title, total, fetched_at FROM revision_meta"):
                    item = entry(key)
                    if item is None:
                        continue
                    if title and not item["title"]:
                        item["title"] = str(title)
                    item["rev_total"] = int(total or 0)
                    item["rev_fetched"] = str(fetched or "")
        except sqlite3.Error:
            pass

    db = _tcdoc_db_path(root, "pages.db")
    if db is not None:
        try:
            with closing(_connect_ro(db)) as conn:
                for key, count, chars, fetched in conn.execute(
                        "SELECT doc_key, COUNT(*), COALESCE(SUM(LENGTH(content)), 0), "
                        "MAX(fetched_at) FROM pages GROUP BY doc_key"):
                    item = entry(key)
                    if item is None:
                        continue
                    item["pages"] = int(count or 0)
                    item["chars"] = int(chars or 0)
                    item["page_fetched"] = str(fetched or "")
                for key, count, last in conn.execute(
                        "SELECT doc_key, COUNT(*), MAX(ts) FROM page_changes GROUP BY doc_key"):
                    item = entry(key)
                    if item is None:
                        continue
                    item["page_changes"] = int(count or 0)
                    item["page_change_at"] = str(last or "")
        except sqlite3.Error:
            pass

    db = _tcdoc_db_path(root, "tcdoc.db")
    if db is not None:
        try:
            with closing(_connect_ro(db)) as conn:
                for key, days, latest in conn.execute(
                        "SELECT doc_key, COUNT(DISTINCT date), MAX(date) FROM daily "
                        "WHERE COALESCE(date, '') <> '' GROUP BY doc_key"):
                    item = entry(key)
                    if item is None:
                        continue
                    item["daily_days"] = int(days or 0)
                    item["daily_latest"] = str(latest or "")
        except sqlite3.Error:
            pass

    db = _tcdoc_db_path(root, "tables.db")
    if db is not None:
        try:
            with closing(_connect_ro(db, max_bytes=_MAX_TABLES_DB_BYTES)) as conn:
                for key, count, rows, fetched in conn.execute(
                        "SELECT doc_key, COUNT(*), COALESCE(SUM(COALESCE(n_rows, 0)), 0), "
                        "MAX(fetched_at) FROM sheets GROUP BY doc_key"):
                    item = entry(key)
                    if item is None:
                        continue
                    item["sheets"] = int(count or 0)
                    item["table_rows"] = int(rows or 0)
                    item["table_fetched"] = str(fetched or "")
                for key, updated in conn.execute(
                        "SELECT doc_key, updated_at FROM doc_meta "
                        "WHERE COALESCE(updated_at, '') <> ''"):
                    item = entry(key)
                    if item is None:
                        continue
                    if str(updated) > item["table_fetched"]:
                        item["table_fetched"] = str(updated)
        except sqlite3.Error:
            pass
    return docs


def _tcdoc_index(root: Path) -> dict:
    docs = _tcdoc_docs(root)
    if not docs:
        raise ValueError("未找到腾讯文档存档数据库")
    accounts = []
    for key, info in docs.items():
        parts = []
        if info["pages"]:
            parts.append(f"正文 {info['pages']} 页")
        if info["sheets"]:
            parts.append(f"工作表 {info['sheets']} 张")
        if info["member_unique"]:
            parts.append(f"成员 {_fmt_kpi(info['member_unique'])} 人")
        if info["rev_total"]:
            parts.append(f"修订 {_fmt_kpi(info['rev_total'])} 条")
        if not parts and info["daily_days"]:
            parts.append(f"报表 {info['daily_days']} 天")
        latest = max((value for value in (
            info["page_fetched"], info["page_change_at"], info["member_fetched"],
            info["rev_fetched"], info["daily_latest"], info["table_fetched"],
        ) if value), default="")
        if latest:
            parts.append(f"最近 {_time_label(latest)}")
        weight = (info["table_rows"] * 2 + info["member_unique"] * 3
                  + info["pages"] * 5 + info["rev_total"])
        accounts.append({
            "id": key, "name": info["title"] or key,
            "platform": "tcdoc", "platform_label": "",
            "meta": " · ".join(parts) or "腾讯文档本地存档",
            "_weight": weight,
        })
    accounts.sort(key=lambda a: (-int(a.get("_weight") or 0), str(a.get("name") or "")))
    for item in accounts:
        item.pop("_weight", None)
    return {
        "category": "腾讯文档数据",
        "profile": "tcdoc_data",
        "title": PREVIEW_TITLES["tcdoc_data"],
        "subtitle": f"数据来源：本地腾讯文档存档数据库（只读） · {len(accounts)} 个文档",
        "selector_label": "文档",
        "tabs": [{"id": "docs", "name": "文档"}, {"id": "tables", "name": "表格"}],
        "default_tab": "docs",
        "accounts": accounts,
        "default_account": accounts[0]["id"],
        "empty_text": "该文档暂无可绘制的趋势\n本地尚未同步对应数据或指标全程无变化",
    }


def _tcdoc_docs_payload(doc_key: str, title: str, root: Path) -> dict:
    charts: list[dict] = []
    summary: list[dict] = []
    sources: list[str] = []
    latest_parts: list[str] = []
    timeline = None

    # 浏览量 / 成员报表（tcdoc.db daily，按日期取最后一条快照）
    db = _tcdoc_db_path(root, "tcdoc.db")
    if db is not None:
        try:
            with closing(_connect_ro(db)) as conn:
                rows = conn.execute(
                    "SELECT date, ts, views, members, views_delta, members_delta "
                    "FROM daily WHERE doc_key=? AND COALESCE(date, '') <> '' "
                    "ORDER BY date DESC, ts DESC, id DESC LIMIT ?", (doc_key, _MAX_ROWS)).fetchall()
        except sqlite3.Error:
            rows = []
        by_date = {}
        for day, _ts, views, members, views_delta, members_delta in reversed(rows):
            key = str(day or "").strip()
            if key:
                by_date[key] = (views, members, views_delta, members_delta)
        dates = sorted(by_date)
        if dates:
            sources.append("tcdoc.db")
            for idx, (field, label, unit) in enumerate((
                    (0, "浏览量趋势", "次"), (1, "成员数趋势", "人"),
                    (2, "每日浏览增量", "次"), (3, "每日成员增量", "人"))):
                values = [by_date[day][idx] for day in dates]
                spec = _build_single_spec(label, unit, dates, values, count_unit="天")
                if spec:
                    charts.append({"id": field, "name": label, "spec": spec})
            latest_row = by_date[dates[-1]]
            if latest_row[0] not in (None, ""):
                summary.append({"label": "最新浏览量", "value": _fmt_kpi(latest_row[0])})
            if latest_row[1] not in (None, ""):
                summary.append({"label": "最新成员数", "value": _fmt_kpi(latest_row[1])})
            latest_parts.append(dates[-1])

    # 正文存档与变更（pages.db）
    db = _tcdoc_db_path(root, "pages.db")
    if db is not None:
        page_stat = (0, 0, "")
        change_days: list[tuple] = []
        change_total, change_last, recent_changes = 0, "", []
        try:
            with closing(_connect_ro(db)) as conn:
                page_stat = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(LENGTH(content)), 0), MAX(fetched_at) "
                    "FROM pages WHERE doc_key=?", (doc_key,)).fetchone() or (0, 0, "")
                change_days = conn.execute(
                    "SELECT substr(ts, 1, 10) AS day, COUNT(*) FROM page_changes "
                    "WHERE doc_key=? AND COALESCE(ts, '') <> '' "
                    "GROUP BY day ORDER BY day LIMIT ?", (doc_key, _MAX_ROWS)).fetchall()
                change_total, change_last = conn.execute(
                    "SELECT COUNT(*), MAX(ts) FROM page_changes WHERE doc_key=?",
                    (doc_key,)).fetchone() or (0, "")
                recent_changes = conn.execute(
                    "SELECT ts, kind, page_title, summary FROM page_changes "
                    "WHERE doc_key=? ORDER BY id DESC LIMIT 12", (doc_key,)).fetchall()
        except sqlite3.Error:
            page_stat = (0, 0, "")
            recent_changes = []
        if int(page_stat[0] or 0) > 0:
            sources.append("pages.db")
            summary.append({"label": "正文页数", "value": f"{int(page_stat[0])} 篇"})
            summary.append({"label": "正文字数",
                            "value": f"{_fmt_kpi(int(page_stat[1] or 0))} 字"})
            days = [str(day) for day, _count in change_days if day]
            counts = [count for day, count in change_days if day]
            if days:
                spec = _build_single_spec("每日正文变更", "条", days, counts, count_unit="天")
                if spec:
                    charts.append({"id": "page_changes", "name": "每日正文变更", "spec": spec})
            for value in (page_stat[2], change_last):
                if value:
                    latest_parts.append(str(value))
            events = [{
                "time": str(ts or ""), "action": str(kind or "变更"),
                "account": str(page_title or ""),
                "detail": _tcdoc_clip(summary_text) or "—",
            } for ts, kind, page_title, summary_text in recent_changes]
            if events:
                timeline = _event_timeline(events, title="最近正文变更",
                                           total=int(change_total or len(events)))

    # 成员名单（members.db）
    db = _tcdoc_db_path(root, "members.db")
    if db is not None:
        try:
            with closing(_connect_ro(db)) as conn:
                meta = conn.execute(
                    "SELECT unique_users, total_records, fetched_at FROM member_meta "
                    "WHERE doc_key=?", (doc_key,)).fetchone()
                active = conn.execute(
                    "SELECT COUNT(*) FROM members WHERE doc_key=? AND active=1",
                    (doc_key,)).fetchone()[0]
        except sqlite3.Error:
            meta, active = None, 0
        if meta is not None:
            unique = int(meta[0] or 0) or int(active or 0)
            if unique:
                sources.append("members.db")
                summary.append({"label": "成员名单", "value": f"{_fmt_kpi(unique)} 人"})
            if meta[2]:
                latest_parts.append(str(meta[2]))

    # 修订记录（revisions.db）
    db = _tcdoc_db_path(root, "revisions.db")
    if db is not None:
        try:
            with closing(_connect_ro(db)) as conn:
                meta = conn.execute(
                    "SELECT total, fetched_at FROM revision_meta WHERE doc_key=?",
                    (doc_key,)).fetchone()
                day_rows = conn.execute(
                    "SELECT date(ts_ms / 1000, 'unixepoch', '+8 hours') AS day, COUNT(*) "
                    "FROM revision_rows WHERE doc_key=? AND COALESCE(ts_ms, 0) > 0 "
                    "GROUP BY day HAVING day IS NOT NULL ORDER BY day LIMIT ?",
                    (doc_key, _MAX_ROWS * 2)).fetchall()
        except sqlite3.Error:
            meta, day_rows = None, []
        if meta is not None and int(meta[0] or 0) > 0:
            sources.append("revisions.db")
            summary.append({"label": "修订记录", "value": f"{_fmt_kpi(int(meta[0]))} 条"})
            days = [str(day) for day, _count in day_rows if day]
            counts = [int(count or 0) for day, count in day_rows if day]
            if days:
                spec = _build_single_spec("每日修订数", "条", days, counts, count_unit="天")
                if spec:
                    charts.append({"id": "revisions", "name": "每日修订数", "spec": spec})
            if meta[1]:
                latest_parts.append(str(meta[1]))

    latest = max(latest_parts, default="")
    if latest:
        summary.append({"label": "最近更新", "value": _time_label(latest)})
    account = {"id": doc_key, "name": title, "platform": "tcdoc", "platform_label": ""}
    source_text = " / ".join(sources) + "（只读）" if sources else "本地腾讯文档存档（只读）"
    meta = f"数据来源：{source_text} · 文档 {title}"
    payload = _empty_payload(
        account, summary, meta,
        "该文档暂无可绘制的文档趋势\n本地尚未同步正文 / 报表 / 修订数据或指标无变化")
    payload["charts"] = _chart_list(charts)
    if timeline is not None:
        payload["timeline"] = timeline
    return payload


def _tcdoc_tables_payload(doc_key: str, title: str, root: Path) -> dict:
    sheets: list[tuple] = []
    change_rows: list[tuple] = []
    recent_changes: list[tuple] = []
    img_rows: list[tuple] = []
    doc_meta = None
    change_total = 0
    db = _tcdoc_db_path(root, "tables.db")
    if db is not None:
        try:
            with closing(_connect_ro(db, max_bytes=_MAX_TABLES_DB_BYTES)) as conn:
                sheets = conn.execute(
                    "SELECT tab_name, n_rows, fetched_at FROM sheets WHERE doc_key=? "
                    "ORDER BY tab_name", (doc_key,)).fetchall()
                change_rows = conn.execute(
                    "SELECT substr(ts, 1, 10) AS day, kind, COUNT(*) FROM changes "
                    "WHERE doc_key=? AND COALESCE(ts, '') <> '' "
                    "GROUP BY day, kind ORDER BY day LIMIT ?", (doc_key, _MAX_ROWS)).fetchall()
                change_total = conn.execute(
                    "SELECT COUNT(*) FROM changes WHERE doc_key=?", (doc_key,)).fetchone()[0]
                recent_changes = conn.execute(
                    "SELECT ts, kind, tab_name, summary FROM changes WHERE doc_key=? "
                    "ORDER BY id DESC LIMIT 12", (doc_key,)).fetchall()
                img_rows = conn.execute(
                    "SELECT status, COUNT(*) FROM images WHERE doc_key=? GROUP BY status",
                    (doc_key,)).fetchall()
                doc_meta = conn.execute(
                    "SELECT updated_at FROM doc_meta WHERE doc_key=?", (doc_key,)).fetchone()
        except sqlite3.Error:
            sheets, change_rows, recent_changes, img_rows, doc_meta = [], [], [], [], None
            change_total = 0

    account = {"id": doc_key, "name": title, "platform": "tcdoc", "platform_label": ""}
    sheet_total = len(sheets)
    if not sheet_total:
        return _empty_payload(
            account, [], f"数据来源：tables.db（只读） · 文档 {title} · 暂无表格数据",
            "该文档暂无表格同步数据\n本地尚未同步该文档的工作表或表格数据")

    row_total = sum(int(rows or 0) for _name, rows, _fetched in sheets)
    sync_candidates = [str(fetched) for _name, _rows, fetched in sheets if fetched]
    if doc_meta is not None and doc_meta[0]:
        sync_candidates.append(str(doc_meta[0]))
    latest_sync = max(sync_candidates, default="")

    charts: list[dict] = []
    by_day_kind: dict[str, dict[str, int]] = {}
    all_days = set()
    for day, kind, count in change_rows:
        day = str(day or "").strip()
        if not day:
            continue
        all_days.add(day)
        bucket = by_day_kind.setdefault(day, {})
        bucket[str(kind or "")] = bucket.get(str(kind or ""), 0) + int(count or 0)
    if all_days:
        days = sorted(all_days)
        totals = [sum(by_day_kind[day].values()) for day in days]
        spec = _build_single_spec("每日表格变更", "条", days, totals, count_unit="天")
        if spec:
            charts.append({"id": "table_changes", "name": "每日表格变更", "spec": spec})
        for kind, chart_id, label in (("新增", "changes_add", "每日新增"),
                                      ("修改", "changes_edit", "每日修改"),
                                      ("删除", "changes_delete", "每日删除")):
            if any(by_day_kind[day].get(kind) for day in days):
                values = [by_day_kind[day].get(kind, 0) for day in days]
                spec = _build_single_spec(label, "条", days, values, count_unit="天")
                if spec:
                    charts.append({"id": chart_id, "name": label, "spec": spec})
    row_sheets = [(str(name or ""), int(rows or 0))
                  for name, rows, _fetched in sheets if int(rows or 0) > 0]
    if len(row_sheets) >= 2:
        row_sheets.sort(key=lambda item: (item[1], item[0]))
        labels = [_short_axis_label(name) for name, _rows in row_sheets]
        values = [rows for _name, rows in row_sheets]
        spec = _build_single_spec("工作表行数", "行", labels, values, count_unit="张工作表")
        if spec:
            spec["metrics"][0]["latest"] = _fmt_kpi(max(values))
            spec["metrics"][0]["latest_label"] = "最大"
            charts.append({"id": "sheet_rows", "name": "工作表行数", "spec": spec})

    img_map = {str(status or ""): int(count or 0) for status, count in img_rows}
    img_done = img_map.get("done", 0)
    img_other = sum(count for status, count in img_map.items() if status != "done")
    summary = [
        {"label": "工作表", "value": f"{sheet_total} 张"},
        {"label": "数据行", "value": f"{_fmt_kpi(row_total)} 行"},
        {"label": "变更记录", "value": f"{_fmt_kpi(int(change_total or 0))} 条"},
    ]
    if img_done or img_other:
        summary.append({"label": "已同步图片", "value": f"{_fmt_kpi(img_done)} 张"})
        if img_other:
            summary.append({"label": "待处理图片", "value": f"{_fmt_kpi(img_other)} 张"})
    if latest_sync:
        summary.append({"label": "最近同步", "value": _time_label(latest_sync)})

    events = [{
        "time": str(ts or ""), "action": str(kind or "变更"),
        "account": str(tab_name or ""), "detail": _tcdoc_clip(text) or "—",
    } for ts, kind, tab_name, text in recent_changes]
    timeline = _event_timeline(events, title="最近表格变更",
                               total=int(change_total or len(events))) if events else None
    meta = f"数据来源：tables.db（只读） · 文档 {title} · {sheet_total} 张工作表 · {row_total:,} 行"
    if latest_sync:
        meta += f" · 最近同步 {_time_label(latest_sync)}"
    payload = _empty_payload(
        account, summary, meta,
        "该文档暂无可绘制的表格趋势\n表格变更记录不足或指标全程无变化")
    payload["charts"] = _chart_list(charts)
    if timeline is not None:
        payload["timeline"] = timeline
    return payload


def _tcdoc_account(cat: str, doc_key: str, root: Path, session_id=None) -> dict:
    doc_key = str(doc_key or "").strip()
    if not _TCDOC_DOC_KEY_RE.fullmatch(doc_key):
        raise ValueError("文档标识无效")
    docs = _tcdoc_docs(root)
    if doc_key not in docs:
        raise ValueError("该文档暂无本地存档")
    info = docs[doc_key]
    title = info["title"] or doc_key
    mode = str(session_id or "").strip().lower()
    if mode not in _TCDOC_TABS:
        mode = "docs"
    if mode == "tables":
        return _tcdoc_tables_payload(doc_key, title, root)
    return _tcdoc_docs_payload(doc_key, title, root)


# ==================== 采集资料：作品弹幕 / 评论区 ====================

_PLATFORM_ORDER = {"微博": 0, "抖音": 1, "B站": 2, "快手": 3, "小红书": 4, "AcFun": 5}
_DANMAKU_MODE_LABELS = {
    1: "滚动", 2: "滚动", 3: "滚动", 4: "底部", 5: "顶部",
    6: "逆向", 7: "高级", 8: "代码", 9: "BAS",
}
_WEIBO_MONTHS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}
_WEIBO_TIME_RE = re.compile(
    r"^[A-Za-z]{3}\s+([A-Za-z]{3})\s+(\d{1,2})\s+(\d{2}):(\d{2}):(\d{2})"
    r"\s+([+-]\d{4})\s+(\d{4})$")


def _format_clock(seconds: Any) -> str:
    num = _number(seconds)
    if num is None:
        return "-"
    sec = max(0, int(round(num)))
    hours, rem = divmod(sec, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _iter_work_dirs(root: Path):
    try:
        platform_dirs = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return
    for platform_dir in platform_dirs:
        if (platform_dir.name.startswith(".") or platform_dir.is_symlink()
                or not platform_dir.is_dir()):
            continue
        try:
            platform_dir.resolve().relative_to(root.resolve())
            work_dirs = sorted(platform_dir.iterdir(), key=lambda p: p.name)
        except (OSError, ValueError):
            continue
        for work_dir in work_dirs:
            if (work_dir.name.startswith(".") or work_dir.is_symlink()
                    or not work_dir.is_dir()):
                continue
            try:
                work_dir.resolve().relative_to(root.resolve())
            except (OSError, ValueError):
                continue
            yield platform_dir.name, work_dir


def _load_danmaku_file(root: Path, work_dir: Path) -> tuple[Path | None, dict | None]:
    candidates: list[Path] = []
    preferred = work_dir / f"弹幕_{work_dir.name}.json"
    try:
        for path in sorted(work_dir.glob("*.json"), key=lambda p: p.name):
            if path == preferred:
                continue
            if path.is_file() and not path.is_symlink():
                candidates.append(path)
    except OSError:
        pass
    if preferred.is_file() and not preferred.is_symlink():
        candidates.insert(0, preferred)
    for path in candidates:
        safe = _safe_file(root, path)
        if safe is None:
            continue
        data = _read_json(safe)
        if data is not None and isinstance(data.get("records"), list):
            return safe, data
    return None, None


def _danmaku_records(data: dict) -> list[dict]:
    records = []
    for raw in (data.get("records") or [])[:_MAX_ROWS]:
        if not isinstance(raw, dict):
            continue
        text = " ".join(str(raw.get("text") or "").split())
        if not text:
            continue
        time_value = _number(raw.get("time"))
        try:
            mode_num = int(raw.get("mode") or 0)
        except (TypeError, ValueError):
            mode_num = 0
        records.append({
            "time": max(0.0, float(time_value)) if time_value is not None else 0.0,
            "text": text,
            "mode": _DANMAKU_MODE_LABELS.get(mode_num, "弹幕"),
        })
    records.sort(key=lambda item: item["time"])
    return records


def _work_danmaku_index(root: Path) -> dict:
    accounts = []
    for platform, work_dir in _iter_work_dirs(root):
        _path, data = _load_danmaku_file(root, work_dir)
        if data is None:
            continue
        records = _danmaku_records(data)
        platform_name = str(data.get("platform") or platform).strip() or platform
        video_id = str(data.get("video_id") or work_dir.name).strip() or work_dir.name
        if records:
            meta = (f"{platform_name} · {len(records)} 条弹幕 · "
                    f"最晚 {_format_clock(records[-1]['time'])}")
        else:
            meta = f"{platform_name} · 0 条弹幕 · 暂无记录"
        accounts.append({
            "id": f"{platform}/{work_dir.name}",
            "name": video_id,
            "platform": platform,
            "platform_label": platform_name,
            "meta": meta,
            "_count": len(records),
        })
    if not accounts:
        raise ValueError("未找到作品弹幕数据")
    accounts.sort(key=lambda a: (_PLATFORM_ORDER.get(str(a.get("platform") or ""), 50),
                                 -int(a.get("_count") or 0), a["name"]))
    platforms, seen_platforms = [], set()
    for item in accounts:
        platform_id = str(item.get("platform") or "")
        if platform_id and platform_id not in seen_platforms:
            seen_platforms.add(platform_id)
            platforms.append({"id": platform_id,
                              "name": str(item.get("platform_label") or platform_id)})
    for item in accounts:
        item.pop("_count", None)
    return {
        "category": "采集资料/作品弹幕",
        "profile": "work_danmaku",
        "title": PREVIEW_TITLES["work_danmaku"],
        "subtitle": f"数据来源：弹幕 JSON（只读） · {len(accounts)} 个作品",
        "selector_label": "作品",
        "platforms": platforms,
        "accounts": accounts,
        "default_account": accounts[0]["id"],
        "empty_text": "该作品暂无弹幕记录\n可先在采集工具中采集作品弹幕后刷新",
    }


def _work_danmaku_account(cat: str, account_id: str, root: Path) -> dict:
    parts = account_id.split("/")
    if len(parts) != 2 or any(not part or part in (".", "..") for part in parts):
        raise ValueError("作品弹幕标识无效")
    work_dir = _child_dir(root, parts[0], parts[1])
    _path, data = _load_danmaku_file(root, work_dir)
    if data is None:
        raise ValueError("该作品暂无可读的弹幕数据")
    platform_name = str(data.get("platform") or parts[0]).strip() or parts[0]
    video_id = str(data.get("video_id") or parts[1]).strip() or parts[1]
    records = _danmaku_records(data)
    summary = [{"label": "弹幕条数", "value": f"{len(records):,} 条"}]
    charts = []
    timeline = None
    if records:
        first_t = records[0]["time"]
        last_t = records[-1]["time"]
        summary.extend([
            {"label": "覆盖时长", "value": _format_clock(last_t - first_t)},
            {"label": "最后位置", "value": _format_clock(last_t)},
            {"label": "平均密度",
             "value": f"{len(records) / (last_t / 60):.1f} 条/分" if last_t > 0 else "-"},
        ])
        bucket = 60.0 if last_t >= 180 else 15.0
        if last_t > 60 * 60 * 24:
            bucket = max(60.0, last_t / 60.0)
        bucket_count = int(last_t // bucket) + 1
        if bucket_count > 60:
            bucket = last_t / 60.0
            bucket_count = int(last_t // bucket) + 1
        counts = [0] * max(1, bucket_count)
        for item in records:
            index = min(len(counts) - 1, max(0, int(item["time"] // bucket)))
            counts[index] += 1
        labels = [_format_clock(index * bucket) for index in range(len(counts))]
        spec = _build_single_spec("弹幕时间分布", "条", labels, counts,
                                  count_unit="个时间段")
        if spec:
            charts.append({"id": "time_dist", "name": "弹幕时间分布", "spec": spec})
        latest = list(reversed(records[-12:]))
        timeline = {
            "title": "最近弹幕",
            "total": len(records),
            "items": [{
                "time": _format_clock(item["time"]),
                "action": item["mode"],
                "account": platform_name,
                "detail": item["text"][:160] + ("…" if len(item["text"]) > 160 else ""),
            } for item in latest],
        }
    account = {"id": account_id, "name": video_id,
               "platform": platform_name, "platform_label": platform_name}
    meta = f"数据来源：弹幕 JSON（只读） · {platform_name} · {video_id}"
    empty_text = ("该作品暂无弹幕记录\n可先在采集工具中采集作品弹幕后刷新" if not records
                  else "暂无可绘制的弹幕时间分布\n弹幕数量过少或各时段分布均匀")
    payload = _empty_payload(account, summary, meta, empty_text)
    payload["charts"] = _chart_list(charts)
    if timeline is not None:
        payload["timeline"] = timeline
    return payload


def _weibo_time_text(raw: Any) -> str:
    text = " ".join(str(raw or "").split())
    if not text:
        return ""
    match = _WEIBO_TIME_RE.match(text)
    if match:
        month = _WEIBO_MONTHS.get(match.group(1).title())
        if month:
            return (f"{int(match.group(7)):04d}-{month:02d}-{int(match.group(2)):02d} "
                    f"{match.group(3)}:{match.group(4)}")
    match = re.match(
        r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[ T](\d{1,2}):(\d{2}))?", text)
    if match:
        when = f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
        if match.group(4) is not None:
            when += f" {int(match.group(4)):02d}:{match.group(5)}"
        return when
    return ""


def _unix_time_text(raw: Any) -> str:
    num = _number(raw)
    if num is None or num <= 0:
        return ""
    if num > 1e11:
        num /= 1000.0
    try:
        return datetime.fromtimestamp(
            num, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return ""


def _comment_text(raw: Any, limit: int = 200) -> str:
    text = str(raw or "")
    if not text:
        return ""
    # 微博表情是 <img alt="[表情]">：先保留 alt 文本，再移除其余 HTML 标签。
    text = re.sub(r"<img\b[^>]*\balt\s*=\s*([\"'])(.*?)\1[^>]*>", r"\2",
                  text, flags=re.I | re.S)
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html_lib.unescape(text)
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[:max(1, limit - 1)] + "…"
    return text


def _comment_records(data: list) -> list[dict]:
    items = []
    for raw in data[:_MAX_ROWS]:
        if not isinstance(raw, dict):
            continue
        user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
        text = _comment_text(raw.get("text") or raw.get("content") or raw.get("message"))
        if not text:
            continue
        when = _weibo_time_text(raw.get("created_at")) if raw.get("created_at") else ""
        if not when:
            for key in ("create_time", "created_time", "timestamp", "time"):
                value = raw.get(key)
                if value in (None, ""):
                    continue
                when = _unix_time_text(value)
                if not when and isinstance(value, str):
                    when = _weibo_time_text(value)
                if when:
                    break
        name = str(user.get("screen_name") or user.get("nickname") or user.get("name")
                   or raw.get("author") or "").strip()
        likes_raw = raw.get("like_count")
        if likes_raw is None:
            likes_raw = raw.get("digg_count")
        if likes_raw is None:
            likes_raw = raw.get("likes")
        likes = _number(likes_raw)
        author = bool(raw.get("is_mblog_author")) or name == "封茗囧菌"
        items.append({
            "text": text,
            "time": when,
            "user": name,
            "likes": int(likes) if likes is not None and likes >= 0 else 0,
            "has_likes": likes is not None,
            "author": author,
        })
    items.sort(key=lambda item: item["time"], reverse=True)
    return items


def _count_files_bounded(root: Path, folder: Path, limit: int = 5000) -> int:
    try:
        folder.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return 0
    total = 0
    stack = [folder]
    while stack and total < limit:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if total >= limit:
                        break
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            child = Path(entry.path)
                            child.resolve().relative_to(root.resolve())
                            stack.append(child)
                        elif entry.is_file(follow_symlinks=False):
                            total += 1
                    except (OSError, ValueError):
                        continue
        except OSError:
            continue
    return total


def _work_has_png(work_dir: Path) -> bool:
    try:
        with os.scandir(work_dir) as entries:
            for entry in entries:
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    if entry.name.lower().endswith(_IMAGE_SIGNATURE_SUFFIXES):
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def _comments_index(root: Path) -> dict:
    accounts = []
    for platform, work_dir in _iter_work_dirs(root):
        json_path = _safe_file(root, work_dir / "comments.json")
        data = _read_json_list(json_path) if json_path is not None else None
        if json_path is not None and data is None:
            continue
        count = 0
        latest = ""
        if data:
            items = _comment_records(data)
            count = len(items)
            latest = max((item["time"] for item in items if item["time"]), default="")
        has_shot = _work_has_png(work_dir)
        if not count and not has_shot:
            continue
        if count:
            meta = f"{platform} · {count} 条评论"
            if latest:
                meta += f" · 最新 {latest[:10]}"
        else:
            meta = f"{platform} · 仅评论区截图，暂无结构化评论"
        accounts.append({
            "id": f"{platform}/{work_dir.name}",
            "name": work_dir.name,
            "platform": platform,
            "platform_label": platform,
            "meta": meta,
            "_count": count,
            "_order": _PLATFORM_ORDER.get(platform, 50),
        })
    if not accounts:
        raise ValueError("未找到评论区数据")
    accounts.sort(key=lambda a: (int(a["_order"]) if a.get("_order") is not None else 50,
                                 -int(a.get("_count") or 0), a["name"]))
    platforms, seen_platforms = [], set()
    for item in accounts:
        platform_id = str(item.get("platform") or "")
        if platform_id and platform_id not in seen_platforms:
            seen_platforms.add(platform_id)
            platforms.append({"id": platform_id,
                              "name": str(item.get("platform_label") or platform_id)})
    for item in accounts:
        item.pop("_count", None)
        item.pop("_order", None)
    return {
        "category": "采集资料/评论区",
        "profile": "comments_data",
        "title": PREVIEW_TITLES["comments_data"],
        "subtitle": f"数据来源：comments.json 与评论配图（只读） · {len(accounts)} 个作品",
        "selector_label": "作品",
        "platforms": platforms,
        "accounts": accounts,
        "default_account": accounts[0]["id"],
        "empty_text": "该作品暂无评论数据\n可能尚未采集评论，或评论已关闭",
    }


def _comments_account(cat: str, account_id: str, root: Path) -> dict:
    parts = account_id.split("/")
    if len(parts) != 2 or any(not part or part in (".", "..") for part in parts):
        raise ValueError("评论区标识无效")
    work_dir = _child_dir(root, parts[0], parts[1])
    platform = parts[0]
    json_path = _safe_file(root, work_dir / "comments.json")
    data = _read_json_list(json_path) if json_path is not None else None
    images_dir = work_dir / "images"
    image_count = (0 if images_dir.is_symlink() or not images_dir.is_dir()
                   else _count_files_bounded(root, images_dir))
    if data is None:
        if _work_has_png(work_dir):
            account = {"id": account_id, "name": parts[1],
                       "platform": platform, "platform_label": platform}
            meta = f"数据来源：评论区截图（只读） · {platform} · 暂无结构化评论"
            return _empty_payload(
                account, [{"label": "评论条数", "value": "0 条"}], meta,
                "该作品仅归档了评论区截图，暂无结构化评论数据\n"
                "可勾选右上角「原始文件」查看截图")
        raise ValueError("该作品暂无可读的评论数据")
    items = _comment_records(data)
    total_likes = sum(item["likes"] for item in items)
    author_count = sum(1 for item in items if item["author"])
    latest = items[0]["time"] if items else ""
    summary = [
        {"label": "评论条数", "value": f"{len(items):,} 条"},
        {"label": "总点赞", "value": _fmt_kpi(total_likes)},
        {"label": "作者回复", "value": f"{author_count} 条"},
        {"label": "评论配图", "value": f"{image_count} 张"},
    ]
    if latest:
        summary.append({"label": "最近评论", "value": latest[:16]})
    charts = []
    by_day: dict[str, int] = {}
    by_hour = [0] * 24
    for item in items:
        when = item["time"]
        if len(when) >= 10 and when[4] == "-":
            day = when[:10]
            by_day[day] = by_day.get(day, 0) + 1
        if len(when) >= 13 and when[10] == " " and when[11:13].isdigit():
            by_hour[int(when[11:13])] += 1
    if by_day:
        days = sorted(by_day)
        labels = [_chart_time(day) for day in days]
        counts = [by_day[day] for day in days]
        spec = _build_single_spec("每日评论数", "条", labels, counts, count_unit="天")
        if spec:
            charts.append({"id": "daily", "name": "每日评论数", "spec": spec})
    if items and any(by_hour):
        labels = [f"{hour:02d}时" for hour in range(24)]
        spec = _build_single_spec("评论时段分布", "条", labels, by_hour, count_unit="小时")
        if spec:
            charts.append({"id": "hourly", "name": "评论时段分布", "spec": spec})
    timeline = None
    if items:
        latest_items = items[:12]
        timeline = {
            "title": "最近评论",
            "total": len(items),
            "items": [{
                "time": item["time"] or "时间未知",
                "action": "作者" if item["author"] else "评论",
                "account": item["user"] or "匿名",
                "detail": item["text"],
            } for item in latest_items],
        }
    account = {"id": account_id, "name": parts[1],
               "platform": platform, "platform_label": platform}
    meta = f"数据来源：comments.json（只读） · {platform} · {len(items):,} 条评论"
    if image_count:
        meta += f" · {image_count} 张配图"
    empty_text = ("该作品暂无评论数据\n可能尚未采集评论，或评论已关闭" if not items
                  else "暂无可绘制的评论趋势\n评论数量不足或时间信息缺失")
    payload = _empty_payload(account, summary, meta, empty_text)
    payload["charts"] = _chart_list(charts)
    if timeline is not None:
        payload["timeline"] = timeline
    return payload


# ==================== 性能诊断报告 ====================

_PERF_EVENT_LABELS = {
    "worker": "后台任务",
    "callback": "回调",
    "page_preload": "页面预载",
    "page_switch": "页面切换",
    "ui_delay": "界面延迟",
    "startup_phase": "启动阶段",
    "mark": "手动标记",
    "subprocess": "子进程",
}


def _fmt_bytes_text(raw: Any) -> str:
    num = _number(raw)
    if num is None:
        return "-"
    sign = "-" if num < 0 else ""
    value = abs(num)
    if value >= 1024 ** 3:
        return f"{sign}{value / 1024 ** 3:.2f} GB"
    if value >= 1024 ** 2:
        return f"{sign}{value / 1024 ** 2:.1f} MB"
    if value >= 1024:
        return f"{sign}{value / 1024:.1f} KB"
    return f"{sign}{value:.0f} B"


def _fmt_elapsed_seconds(raw: Any) -> str:
    num = _number(raw)
    if num is None:
        return "-"
    value = max(0.0, float(num))
    if value < 60:
        return f"{value:.1f} 秒" if value < 10 else f"{value:.0f} 秒"
    minutes, seconds = divmod(int(round(value)), 60)
    if minutes < 60:
        return f"{minutes} 分 {seconds:02d} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes:02d} 分"


def _fmt_event_ms(raw: Any) -> str:
    num = _number(raw)
    if num is None:
        return ""
    if abs(num) >= 1000:
        return f"{num / 1000:.2f} 秒"
    if abs(num) >= 10:
        return f"{num:.1f} ms"
    return f"{num:.2f} ms"


def _performance_report_files(root: Path) -> list[Path]:
    files = []
    try:
        candidates = sorted(root.glob("*.json"), key=lambda p: p.name, reverse=True)
    except OSError:
        return files
    for path in candidates:
        if path.name.startswith("."):
            continue
        safe = _safe_file(root, path)
        if safe is not None:
            files.append(safe)
    return files


def _performance_index(root: Path) -> dict:
    accounts = []
    for path in _performance_report_files(root):
        data = _read_json(path)
        if not isinstance(data, dict):
            continue
        if not isinstance(data.get("samples"), list) and "started_at" not in data:
            continue
        samples = data.get("samples") if isinstance(data.get("samples"), list) else []
        events = data.get("events") if isinstance(data.get("events"), list) else []
        started = str(data.get("started_at") or "").strip()
        stopped = str(data.get("stopped_at") or "").strip()
        parts = [f"{len(samples)} 次采样", f"{len(events)} 条事件"]
        if started:
            parts.append(f"开始 {_time_label(started)}")
        if data.get("active") is True:
            parts.append("运行中")
        elif stopped:
            parts.append("已停止")
        accounts.append({
            "id": path.name,
            "name": path.stem,
            "platform": "performance",
            "platform_label": "",
            "meta": " · ".join(parts),
            "_started": started or path.stem,
            "_name": path.name,
        })
    if not accounts:
        raise ValueError("未找到性能诊断报告")
    accounts.sort(key=lambda item: (str(item.get("_started") or ""),
                                    str(item.get("_name") or "")), reverse=True)
    for item in accounts:
        item.pop("_started", None)
        item.pop("_name", None)
    return {
        "category": "性能诊断",
        "profile": "performance_reports",
        "title": PREVIEW_TITLES["performance_reports"],
        "subtitle": f"数据来源：性能诊断报告 JSON（只读） · {len(accounts)} 份报告",
        "selector_label": "报告",
        "accounts": accounts,
        "default_account": accounts[0]["id"],
        "empty_text": "该报告暂无采样数据\n可能刚开始记录或报告未包含监控阶段",
    }


def _performance_account(cat: str, account_id: str, root: Path) -> dict:
    if (not account_id or "/" in account_id or "\\" in account_id
            or account_id in (".", "..") or not account_id.lower().endswith(".json")):
        raise ValueError("性能诊断报告标识无效")
    path = _safe_file(root, root / account_id)
    if path is None:
        raise ValueError("性能诊断报告不存在或不可读")
    data = _read_json(path)
    if not isinstance(data, dict):
        raise ValueError("性能诊断报告内容不可读")
    raw_samples = data.get("samples") if isinstance(data.get("samples"), list) else []
    raw_events = data.get("events") if isinstance(data.get("events"), list) else []
    sample_points = []
    for raw in raw_samples[:_MAX_ROWS]:
        if not isinstance(raw, dict):
            continue
        seconds = _number(raw.get("seconds"))
        if seconds is None:
            continue
        sample_points.append((max(0.0, float(seconds)), raw))
    sample_points.sort(key=lambda pair: pair[0])
    events = [event for event in raw_events[:_MAX_ROWS] if isinstance(event, dict)]
    latest = sample_points[-1][1] if sample_points else {}
    times = [_format_clock(seconds) for seconds, _sample in sample_points]

    def _series(field: str, scale: float = 1.0) -> list:
        values = []
        for _seconds, sample in sample_points:
            value = _number(sample.get(field))
            values.append(None if value is None else value * scale)
        return values

    charts = []
    for chart_id, name, unit, values in (
        ("rss", "工作集", "MB", _series("rss", 1 / (1024 * 1024))),
        ("private", "私有提交", "MB", _series("private", 1 / (1024 * 1024))),
        ("cpu", "CPU 使用率", "%", _series("cpu_one_core_percent")),
        ("ui_lag", "界面延迟", "ms", _series("ui_lag_ms")),
        ("python", "Python 分配", "MB", _series("python_bytes", 1 / (1024 * 1024))),
    ):
        spec = _build_single_spec(name, unit, times, values, count_unit="次采样")
        if spec:
            charts.append({"id": chart_id, "name": name, "spec": spec})

    summary = [
        {"label": "采样次数", "value": f"{len(sample_points)} 次"},
        {"label": "采样时长",
         "value": _fmt_elapsed_seconds(sample_points[-1][0]) if sample_points else "-"},
    ]
    if latest:
        summary.append({"label": "最新工作集", "value": _fmt_bytes_text(latest.get("rss"))})
        summary.append({"label": "最新私有提交", "value": _fmt_bytes_text(latest.get("private"))})
    cpu_values = [value for value in _series("cpu_one_core_percent") if value is not None]
    if cpu_values:
        summary.append({"label": "峰值 CPU", "value": f"{max(cpu_values):.1f}%"})
    lag_values = [value for value in _series("ui_lag_ms") if value is not None]
    if lag_values:
        summary.append({"label": "最高界面延迟", "value": f"{max(lag_values):.0f} ms"})
    summary.append({"label": "事件数", "value": f"{len(events)} 条"})
    failed_events = sum(1 for event in events if event.get("failed"))
    if failed_events:
        summary.append({"label": "失败事件", "value": f"{failed_events} 条"})

    def _event_detail(event: dict) -> str:
        parts = []
        duration = _fmt_event_ms(event.get("duration_ms"))
        if duration:
            parts.append(f"耗时 {duration}")
        lag = _number(event.get("lag_ms"))
        if lag is not None:
            parts.append(f"界面延迟 {lag:.0f} ms")
        rss_delta = _number(event.get("rss_delta"))
        if rss_delta:
            parts.append(f"工作集 {_fmt_bytes_text(rss_delta)}")
        private_delta = _number(event.get("private_delta"))
        if private_delta:
            parts.append(f"私有提交 {_fmt_bytes_text(private_delta)}")
        if event.get("failed"):
            parts.append("失败")
        return " · ".join(parts) or "—"

    timed_events = []
    for event in raw_events[:_MAX_ROWS]:
        if not isinstance(event, dict):
            continue
        seconds = _number(event.get("seconds"))
        timed_events.append((seconds if seconds is not None else -1.0, event))
    timed_events.sort(key=lambda pair: pair[0], reverse=True)
    timeline = None
    if timed_events:
        items = []
        for seconds, event in timed_events[:12]:
            kind = str(event.get("kind") or "").strip()
            action = _PERF_EVENT_LABELS.get(kind, kind[:4] or "事件")
            items.append({
                "time": f"{max(0.0, seconds):.2f} 秒" if seconds >= 0 else "—",
                "action": action,
                "account": str(event.get("label") or "").strip() or "—",
                "detail": _event_detail(event),
            })
        timeline = {"title": "最近事件", "total": len(raw_events), "items": items}

    started = str(data.get("started_at") or "").strip()
    stopped = str(data.get("stopped_at") or "").strip()
    if data.get("active") is True:
        status = "运行中"
    elif stopped:
        status = "已停止"
    else:
        status = "已记录"
    meta_parts = ["数据来源：性能诊断报告（只读）", status]
    if started:
        meta_parts.append(f"开始 {_time_label(started)}")
    if stopped:
        meta_parts.append(f"停止 {_time_label(stopped)}")
    meta_parts.extend([f"{len(sample_points)} 次采样", f"{len(events)} 条事件"])
    dropped_samples = int(_number(data.get("dropped_samples")) or 0)
    dropped_events = int(_number(data.get("dropped_events")) or 0)
    if dropped_samples or dropped_events:
        meta_parts.append(f"丢弃 采样 {dropped_samples} / 事件 {dropped_events}")
    meta = " · ".join(meta_parts)
    account = {"id": account_id, "name": path.stem,
               "platform": "performance", "platform_label": ""}
    empty_text = ("该报告暂无采样数据\n可能刚开始记录或报告未包含监控阶段"
                  if not sample_points else
                  "该报告暂无可绘制的趋势\n采样点不足或各指标全程无变化")
    payload = _empty_payload(account, summary, meta, empty_text)
    payload["charts"] = _chart_list(charts)
    if timeline is not None:
        payload["timeline"] = timeline
    return payload


# ==================== 对外入口 ====================

def _build_index(cat: str, profile: str, base: Path) -> dict:
    if profile in ("web_accounts", "music_accounts"):
        return _history_index(base, profile)
    if profile == "fan_groups":
        return _fan_groups_index(base)
    if profile == "douyin_index":
        return _douyin_index(base)
    if profile == "netease_fans":
        return _netease_index(base)
    if profile == "weibo_super":
        return _weibo_index(base)
    if profile == "live_record_stats":
        return _live_record_index(base)
    if profile == "site_monitor":
        return _site_monitor_index(base)
    if profile == "tcdoc_data":
        return _tcdoc_index(base)
    if profile == "work_danmaku":
        return _work_danmaku_index(base)
    if profile == "comments_data":
        return _comments_index(base)
    if profile == "performance_reports":
        return _performance_index(base)
    raise ValueError("该目录不支持数据预览")


def _build_account(cat: str, profile: str, base: Path, account_id: str,
                   session_id=None) -> dict:
    if profile in ("web_accounts", "music_accounts"):
        return _history_account(cat, account_id, base, profile)
    if profile == "fan_groups":
        return _fan_groups_account(cat, account_id, base)
    if profile == "douyin_index":
        return _douyin_account(cat, account_id, base)
    if profile == "netease_fans":
        return _netease_account(cat, account_id, base)
    if profile == "weibo_super":
        return _weibo_account(cat, account_id, base)
    if profile == "live_record_stats":
        return _live_record_account(cat, account_id, base, session_id)
    if profile == "site_monitor":
        return _site_monitor_account(cat, account_id, base)
    if profile == "tcdoc_data":
        return _tcdoc_account(cat, account_id, base, session_id)
    if profile == "work_danmaku":
        return _work_danmaku_account(cat, account_id, base)
    if profile == "comments_data":
        return _comments_account(cat, account_id, base)
    if profile == "performance_reports":
        return _performance_account(cat, account_id, base)
    raise ValueError("该目录不支持数据预览")


def load_preview_index(cat: str, root=None) -> dict:
    profile = profile_for_category(cat)
    if not profile:
        raise ValueError("该目录不支持数据预览")
    base = _resolve_root(cat, root)
    return _cached_preview("index", cat, base, None, lambda: _build_index(cat, profile, base))


def load_preview_account(cat: str, account_id: str, root=None, *,
                         session_id=None) -> dict:
    profile = profile_for_category(cat)
    if not profile:
        raise ValueError("该目录不支持数据预览")
    base = _resolve_root(cat, root)
    account_id = str(account_id or "").strip()
    if not account_id:
        raise ValueError("未选择账号")
    session_id = str(session_id or "").strip() or None
    return _cached_preview(
        "account", cat, base, account_id,
        lambda: _build_account(cat, profile, base, account_id, session_id),
        session_id=session_id,
        include_images=(profile == "comments_data"))
