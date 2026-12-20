# -*- coding: utf-8 -*-
"""资产库数据型目录的只读预览聚合（L3）。

只读取 download 下六个账号追踪目录中的既有数据库、JSON 与 xlsx，
返回账号列表和可直接交给图表控件的 DTO；不写文件、不连接网络、不依赖 Qt。
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
from collections import OrderedDict
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from typing import Any

CATEGORY_PROFILES = {
    "账号追踪/网媒账号": "web_accounts",
    "账号追踪/音乐账号": "music_accounts",
    "账号追踪/粉丝群": "fan_groups",
    "账号追踪/抖音指数": "douyin_index",
    "账号追踪/网易云乐迷团": "netease_fans",
    "账号追踪/微博超话": "weibo_super",
}

PREVIEW_TITLES = {
    "web_accounts": "网媒账号追踪",
    "music_accounts": "音乐账号追踪",
    "fan_groups": "粉丝群数据",
    "douyin_index": "抖音指数",
    "netease_fans": "网易云乐迷团",
    "weibo_super": "微博超话",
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
_MAX_ROWS = 8000
_MAX_CHART_POINTS = 3000
_PREVIEW_CACHE_MAX = 24
_PREVIEW_CACHE_LOCK = threading.Lock()
_PREVIEW_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_PREVIEW_SIGNATURE_SUFFIXES = (".db", ".db-wal", ".db-shm", ".json", ".xlsx")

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


def _resolve_root(cat: str, root=None) -> Path:
    if root is not None:
        path = Path(root)
    else:
        from toolbox.asset_query import AssetQueryService
        path = Path(AssetQueryService().folder_root(cat))
    if not path.is_dir() or path.is_symlink():
        raise ValueError("数据预览目录不存在或不可读")
    return path


def clear_preview_cache() -> None:
    """清空账号追踪数据预览的内存缓存（测试与外部需要强制刷新时调用）。"""
    with _PREVIEW_CACHE_LOCK:
        _PREVIEW_CACHE.clear()


def _tree_signature(root: Path) -> tuple:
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
                        if not name.lower().endswith(_PREVIEW_SIGNATURE_SUFFIXES):
                            continue
                        stat = entry.stat(follow_symlinks=False)
                        found.append((entry.path, stat.st_mtime_ns, stat.st_size))
                    except OSError:
                        continue
        except OSError:
            continue
    found.sort()
    return tuple(found)


def _cached_preview(kind: str, cat: str, base: Path, account_id, builder) -> dict:
    key = (kind, cat, str(base.resolve()))
    if account_id is not None:
        key = key + (str(account_id),)
    signature = _tree_signature(base)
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


def _connect_ro(path: Path) -> sqlite3.Connection:
    if path.is_symlink() or not path.is_file():
        raise ValueError("数据库文件不存在")
    if path.stat().st_size > _MAX_DB_BYTES:
        raise ValueError("数据库文件超过预览上限")
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)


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
            "SELECT * FROM records WHERE account = ? ORDER BY time, id LIMIT ?",
            (account_id, _MAX_ROWS)).fetchall()
        live_rows = conn.execute(
            "SELECT start FROM live_records WHERE account = ? AND COALESCE(start, '') <> '' "
            "ORDER BY start LIMIT ?", (account_id, _MAX_ROWS)).fetchall()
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
                "ORDER BY s.fetched_at, s.id LIMIT ?",
                (platform, owner, _MAX_ROWS * 8)).fetchall()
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
        series = [snapshots[k] for k in sorted(snapshots)]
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
        meta = latest.get("meta") or {}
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
    raise ValueError("该目录不支持数据预览")


def _build_account(cat: str, profile: str, base: Path, account_id: str) -> dict:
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
    raise ValueError("该目录不支持数据预览")


def load_preview_index(cat: str, root=None) -> dict:
    profile = profile_for_category(cat)
    if not profile:
        raise ValueError("该目录不支持数据预览")
    base = _resolve_root(cat, root)
    return _cached_preview("index", cat, base, None, lambda: _build_index(cat, profile, base))


def load_preview_account(cat: str, account_id: str, root=None) -> dict:
    profile = profile_for_category(cat)
    if not profile:
        raise ValueError("该目录不支持数据预览")
    base = _resolve_root(cat, root)
    account_id = str(account_id or "").strip()
    if not account_id:
        raise ValueError("未选择账号")
    return _cached_preview("account", cat, base, account_id,
                           lambda: _build_account(cat, profile, base, account_id))
