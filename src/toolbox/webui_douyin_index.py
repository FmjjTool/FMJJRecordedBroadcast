"""WebUI 抖音指数：读取本地快照，并支持达人搜索与抓取。

读取本地 `latest.json`；搜索走 `platforms.douyin_index.search_daren`，
抓取复用 douyin_index_service，保存快照并按视频 ID 回写已有资产。
使用软件统一管理的登录状态。本模块 Qt-free。
"""

from __future__ import annotations

import json
from pathlib import Path

from platforms import douyin_index as dxi
from toolbox.output_privacy import json_bytes, public_payload
from toolbox.task_file_log import clean_message

_CORE_ROWS = [
    ("新增点赞量", "like_info", "new_like_count_by_"),
    ("净增粉丝量", "fans_info", "new_fans_count_by_"),
    ("新增分享量", "share_info", "new_share_count_by_"),
    ("新增评论量", "comment_info", "new_comment_count_by_"),
    ("新增作品量", "item_info", "new_item_count_by_"),
]
_WINDOWS = [("day", "昨日"), ("week", "近7天"),
            ("half_month", "近15天"), ("month", "近30天")]
_AVG_ROWS = [
    ("稿均点赞量", "like_info", "like_average_count_by_"),
    ("稿均涨粉量", "fans_info", "fans_average_count_by_"),
    ("稿均分享量", "share_info", "share_average_count_by_"),
    ("稿均评论量", "comment_info", "comment_average_count_by_"),
]
_FANS_DIMS = ("省份分布", "城市级别", "城市分布", "年龄分布", "性别分布",
              "手机品牌", "手机价格", "兴趣标签")


def _public_output(value):
    """Return only a bounded, safe final JSON representation."""
    try:
        return json.loads(json_bytes(public_payload(value)))
    except Exception:  # noqa: BLE001 - fixed failure text can also collide
        raise ValueError() from None


def _public_text(value, *fallbacks):
    """Check scalar alternatives before truth tests or string conversion."""
    for value in (value, *fallbacks):
        if type(value) not in (str, int, float, bool, type(None)):
            raise ValueError() from None
        if value:
            break
    return str(_public_output(value))


def _reports() -> list[dict]:
    from toolbox import douyin_index_service

    rows = []
    for name, meta, author, history_only in douyin_index_service.iter_history_reports():
        fetched_value = meta.get("fetched_at")
        if history_only or any(type(value) not in (str, int, float, type(None)) for value in (
                fetched_value, meta.get("days"), meta.get("uid"), author.get("user_name"),
                author.get("aweme_id"))):
            rows.append(("", {"name": name, "nick": name, "uid": "",
                              "fetched_at": "", "days": None, "history_only": True}))
            continue
        fetched_text = _public_text(fetched_value, "")
        # Keep the validated raw key private so filtering cannot reorder rows.
        rows.append((str(fetched_value or ""), {
            "name": name,
            "nick": _public_text(author.get("user_name"), name),
            "uid": _public_text(author.get("aweme_id"), meta.get("uid"), ""),
            "fetched_at": fetched_text,
            "days": meta.get("days"),
        }))
    rows.sort(key=lambda item: item[0], reverse=True)
    return [row for _sort_key, row in rows]


def overview() -> dict:
    rows = _reports()
    return _public_output({"reports": rows, "total": len(rows),
            "note": "抓取后保存指数快照，并按视频 ID 回写已有抖音资产；未匹配的作品不新建。"})


def _count(value) -> str:
    return dxi.fmt_count(value) if value is not None else "-"


def _pct(value) -> str:
    return dxi.fmt_pct(value) if value is not None else "-"


def load_report(name: str) -> dict:
    from toolbox import douyin_index_service

    data = douyin_index_service.load_latest_report(name)
    meta = data.get("meta") or {}
    author = data.get("author") or {}
    core = data.get("core_metrics") or {}
    item_metrics = data.get("item_metrics") or {}

    core_rows = []
    for label, seg, prefix in _CORE_ROWS:
        info = core.get(seg) or {}
        cells = []
        for suffix, _title in _WINDOWS:
            value = info.get(prefix + suffix)
            exchange = info.get("exchange_by_" + suffix)
            cells.append({
                "value": _count(value),
                "exchange": _pct(exchange),
                "exchange_raw": exchange if isinstance(exchange, (int, float))
                else None,
            })
        core_rows.append({"label": label, "cells": cells})

    avg_rows = []
    for label, seg, prefix in _AVG_ROWS:
        items = item_metrics.get(seg) or []
        info = items[0] if items else {}
        week = info.get(prefix + "week")
        month = info.get(prefix + "month")
        week_ex = info.get("exchange_by_week")
        month_ex = info.get("exchange_by_month")
        avg_rows.append({
            "label": label,
            "week": f"{week:.2f}" if isinstance(week, (int, float)) else "-",
            "month": f"{month:.2f}" if isinstance(month, (int, float)) else "-",
            "week_exchange": _pct(week_ex),
            "month_exchange": _pct(month_ex),
            "week_exchange_raw": week_ex if isinstance(week_ex, (int, float)) else None,
            "month_exchange_raw": month_ex if isinstance(month_ex, (int, float)) else None,
        })

    by_date = {}
    for key in ("likelistday", "fanslistday", "sharelistday",
                "commentlistday", "itemlistday"):
        for item in core.get(key) or []:
            day = _public_text(item.get("date"), "")
            if len(day) != 8:
                continue
            label = f"{day[:4]}-{day[4:6]}-{day[6:]}"
            by_date.setdefault(label, {})[key] = item.get("count")
    trend = []
    for day in sorted(by_date, reverse=True):
        row = by_date[day]
        trend.append({
            "date": day,
            "like": _count(row.get("likelistday")),
            "fans": _count(row.get("fanslistday")),
            "share": _count(row.get("sharelistday")),
            "comment": _count(row.get("commentlistday")),
            "item": _count(row.get("itemlistday")),
        })

    videos = []
    for video in sorted(data.get("videos") or [],
                        key=lambda v: str(v.get("create_time") or ""),
                        reverse=True):
        created = _public_text(video.get("create_time"), "")
        day = (f"{created[:4]}-{created[4:6]}-{created[6:]}"
               if len(created) == 8 else "-")
        item_id = _public_text(video.get("item_id"), "")
        videos.append({
            "date": day,
            "text": _public_text(video.get("video_text"), ""),
            "like": _count(video.get("like_cnt")),
            "comment": _count(video.get("coment_cnt")),
            "share": _count(video.get("share_cnt")),
            "favorite": _count(video.get("follow_cnt")),
            "index": _count(video.get("video_index")),
            "url": f"https://www.douyin.com/video/{item_id}" if item_id else "",
        })

    fans = data.get("fans_profile") or {}
    fan_rows = []
    for label in _FANS_DIMS:
        items = fans.get(label) or []
        tgi = {str(x.get("name")): x.get("value")
               for x in fans.get(label + "TGI") or []}
        for item in items:
            value = item.get("value")
            fan_rows.append({
                "dimension": label,
                "name": _public_text(item.get("name"), ""),
                "pct": (f"{value * 100:.2f}%"
                        if isinstance(value, (int, float)) else "-"),
                "tgi": (f"{tgi.get(str(item.get('name'))):.2f}"
                        if isinstance(tgi.get(str(item.get("name"))),
                                      (int, float)) else "-"),
            })

    similar = []
    for user in data.get("similar_users") or []:
        similar.append({
            "rank": user.get("rank"),
            "name": _public_text(user.get("user_name"), ""),
            "uid": _public_text(user.get("aweme_id"), "-"),
            "fans": _count(user.get("follow_count")),
            "likes": _count(user.get("like_count")),
            "items": user.get("item_count"),
            "tags": (f'{_public_text(user.get("first_tag_name"), "")}/'
                     f'{_public_text(user.get("second_tag_name"), "")}'),
        })

    return _public_output({
        "name": name,
        "meta": {"fetched_at": meta.get("fetched_at") or "",
                 "days": meta.get("days"),
                 "start_date": meta.get("start_date") or "",
                 "end_date": meta.get("end_date") or ""},
        "author": {
            "name": _public_text(author.get("user_name"), name),
            "uid": _public_text(author.get("aweme_id"), ""),
            "tags": (f'{_public_text(author.get("first_tag_name"), "")}/'
                     f'{_public_text(author.get("second_tag_name"), "")}').strip("/"),
            "fans": _count(author.get("fans_count")),
            "likes": _count(author.get("like_count")),
            "items": author.get("item_count"),
            "intro": _public_text(author.get("user_introduction"), "")[:200],
        },
        "core": core_rows,
        "avg": avg_rows,
        "trend": trend,
        "videos": videos,
        "fans": fan_rows,
        "similar": similar,
    })


def load_history(name: str) -> dict:
    """Return bounded local snapshot metrics through the shared read-only use case."""
    from toolbox import douyin_index_service

    try:
        return _public_output(douyin_index_service.load_history(name))
    except ValueError as exc:
        raise ValueError(str(exc)) from None
    except Exception:
        raise ValueError("无法安全读取抖音指数历史，请稍后刷新重试") from None


def search(payload: dict) -> dict:
    """按名称 / 抖音号搜索达人（只读，使用统一登录状态）。"""
    from toolbox import douyin_index_service

    keyword = str(payload.get("keyword") or "").strip()
    if not keyword:
        raise ValueError("请输入达人名称或抖音号")
    try:
        total = int(payload.get("limit") or 20)
    except (TypeError, ValueError):
        total = 20
    total = max(1, min(total, 50))
    try:
        rows = douyin_index_service.search_daren(keyword, total) or []
    except Exception as exc:  # noqa: BLE001 - 搜索接口异常类型较多
        raise ValueError("搜索失败：请检查登录状态与网络连接后重试") from exc
    items = []
    for row in rows:
        uid = _public_text(row.get("user_id"), row.get("uid"), "")
        if not uid:
            continue
        try:
            fans = int(next((row[key] for key in ("follow_count", "fans_count", "fans")
                             if row.get(key) not in (None, "")), 0))
        except (TypeError, ValueError):
            fans = 0
        items.append({
            "uid": uid,
            "name": _public_text(row.get("user_name"), row.get("nick_name"), ""),
            "douyin_id": _public_text(row.get("aweme_id"), row.get("unique_id"), row.get("short_id"), ""),
            "fans": fans,
            "avatar": _public_text(row.get("avatar_uri"), row.get("avatar_url"), ""),
        })
    return _public_output({"items": items, "total": len(items), "keyword": keyword,
            "note": "只读搜索；选择达人并确认后抓取快照、回写已有资产。"})


def fetch(payload: dict, on_progress=None, on_log=None,
          is_cancelled=None) -> dict:
    """确认后抓取快照并回写已有资产；返回去路径化的回写回执。"""
    from toolbox import douyin_index_service

    if payload.get("confirmed") is not True:
        raise ValueError("请先确认抓取并回写已有资产")
    uid = str(payload.get("uid") or "").strip()
    if not uid:
        raise ValueError("请选择要抓取的达人")
    try:
        days = int(payload.get("days") or 30)
    except (TypeError, ValueError):
        days = 30
    days = max(7, min(days, 365))
    if is_cancelled and is_cancelled():
        raise ValueError("任务已取消")

    def say(message) -> None:
        try:
            message = _public_output(clean_message(message))
        except Exception:  # noqa: BLE001 - unsafe output reaches neither callback
            return
        if on_log:
            on_log(message)
        if on_progress:
            on_progress(None, message)

    try:
        result = douyin_index_service.fetch_and_save(
            uid, days, progress=say, is_cancelled=is_cancelled)
    except douyin_index_service.FetchCancelled:
        return _public_output({"cancelled": True, "warning": True, "summary": "已取消，未回写资产"})
    except Exception as exc:  # noqa: BLE001
        raise ValueError("抓取或保存失败：请检查登录状态、网络连接与导出目录权限后重试") from exc
    data, path = result["data"], result["path"]
    outcome = result["writeback"]
    name = _public_text((data.get("author") or {}).get("user_name"), uid)
    videos = len(data.get("videos") or [])
    fetched_at = _public_text((data.get("meta") or {}).get("fetched_at"), "")
    return _public_output({
        "name": name,
        "file": Path(path).name,
        "videos": videos,
        "days": days,
        "fetched_at": fetched_at,
        "writeback": outcome,
        "warning": bool(outcome.get("errors") or outcome.get("invalid") or outcome.get("cancelled")),
        "summary": f"「{name}」指数快照已保存（{videos} 个视频 · 近 {days} 天）；{_public_text(outcome['summary'])}",
        "note": "在资产库刷新查看；仅更新精确匹配的视频指标，保留作品内容与本地文件。",
    })
