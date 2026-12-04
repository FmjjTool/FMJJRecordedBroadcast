"""WebUI 微博超话：本地 SQLite 累计数据，以及解析 / 采集 / 导出 Excel。

本地数据只读（config/weibo_chaohua.db）；解析与采集走平台同一套实现，
采集结果入库后可导出与桌面同格式的 Excel。
"""

from __future__ import annotations

import hashlib
import copy
import json
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType

from platforms import weibo_chaohua_store as chs
from .output_privacy import clean_text, json_bytes, public_payload

_CST = timezone(timedelta(hours=8))


def _ts(value) -> str:
    try:
        return datetime.fromtimestamp(float(value), _CST).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _page_url(value):
    if (type(value) is str and re.fullmatch(
            r"https://(?:www\.)?weibo\.com/[A-Za-z0-9_/-]{1,300}", value) is not None):
        return value
    return ""


def overview() -> dict:
    stored = chs.load_topics_readonly()
    if not stored["total"]:
        return _output_success({"topics": [], "total": 0,
                "note": "本地暂无超话数据库。桌面端完成一次采集后入库，刷新本页即可查看。"})
    topics = [{
        "topic_id": row["topic_id"],
        "nick": row["nick"] or row["topic_id"],
        "post_count": row["post_count_str"] or "-",
        "fans": (f'{row["fans_label"] or ""}{row["fans_str"] or ""}'.strip()
                 or "-"),
        "last_seen": _ts(row["last_seen"]),
        "url": _page_url(row["url"]),
    } for row in stored["rows"]]
    return _response({"topics": topics, "total": stored["total"],
                      "truncated": stored["truncated"],
                      "note": "历史累计只读展示；本次采集明细与统计通过独立结果快照查看。"})


def analysis(topic_id: str) -> dict:
    _topic_id(topic_id)
    result = chs.load_analysis_readonly(topic_id)
    if not result.get("topic"):
        raise ValueError("未找到该超话的本地记录")
    topic = result.get("topic") or {}
    last_run = result.get("last_run") or {}
    return _response({
        "topic": {
            "topic_id": topic.get("topic_id") or topic_id,
            "nick": topic.get("nick") or topic_id,
            "desc": _output_text(str(topic.get("desc") or ""))[:200],
            "url": _page_url(topic.get("url")),
        },
        "total_posts": result.get("total_posts") or 0,
        "total_runs": result.get("total_runs") or 0,
        "first_seen": _ts(result.get("first_seen")),
        "last_seen": _ts(result.get("last_seen")),
        "last_run": {
            "finished_at": _ts(last_run.get("finished_at")),
            "new_posts": last_run.get("new_posts") or 0,
            "unique_total": last_run.get("unique_total") or 0,
            "status": last_run.get("status") or "",
        } if last_run else {},
        "runs": [{
            "finished_at": _ts(row.get("finished_at")),
            "channels": row.get("channels") or "-",
            "raw_total": row.get("raw_total") or 0,
            "unique_total": row.get("unique_total") or 0,
            "new_posts": row.get("new_posts") or 0,
            "status": row.get("status") or "",
        } for row in result.get("runs") or []],
        "snapshots": [{
            "captured_at": _ts(row.get("captured_at")),
            "checkin": row.get("checkin_text") or "-",
            "category": row.get("category_text") or "-",
            "post_count": row.get("post_count_str") or "-",
            "fans": (f'{row.get("fans_label") or ""}'
                     f'{row.get("fans_str") or ""}'.strip() or "-"),
        } for row in result.get("snapshots") or []],
        "daily_new": [{"day": day, "count": count}
                      for day, count in result.get("daily_new") or []],
        "top_posts": [{
            "author": row.get("author") or "-",
            "dt": row.get("dt") or "-",
            "text": _output_text(str(row.get("text") or ""))[:120],
            "likes": row.get("last_likes"),
            "comments": row.get("last_comments"),
            "reposts": row.get("last_reposts"),
            "url": _page_url(row.get("url")),
        } for row in result.get("top_posts") or []],
        "growth": [{
            "author": row.get("author") or "-",
            "dt": row.get("dt") or "-",
            "text": _output_text(str(row.get("text") or ""))[:120],
            "min_likes": row.get("min_likes"),
            "max_likes": row.get("max_likes"),
            "captures": row.get("captures"),
        } for row in result.get("growth") or []],
    })


_CACHE = OrderedDict()
_CACHE_LOCK = threading.RLock()
_EXPORT_LOCK = threading.Lock()
_RESULT_LOCK = threading.RLock()
_RESULTS = OrderedDict()
_RESULT_SECONDS = 3600
_MAX_RESULT_BYTES = 8 * 1024 * 1024
_MAX_CACHED_BYTES = 16 * 1024 * 1024
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_RESULT_SORTS = ("dt", "channel", "author", "likes", "comments", "reposts",
                 "pics", "region", "source", "text")
_RESULT_COLUMNS = [
    {"key": key, "label": label} for key, label in (
        ("dt", "时间"), ("channel", "频道"), ("author", "作者"),
        ("likes", "赞"), ("comments", "评论"), ("reposts", "转发"),
        ("pics", "图片"), ("region", "地区"), ("source", "设备"), ("text", "正文"))]


@dataclass(frozen=True)
class _ResultSnapshot:
    result_id: str
    topic_id: str
    nick: str
    captured_at: str
    deadline: float
    rows: tuple
    channels: tuple
    statistics_json: str
    input_bytes: int
    saved: bool
    stopped: bool
    run_id: int | None


def _topic_id(value):
    if type(value) is not str or re.fullmatch(r"10080[0-9a-fA-F]{10,64}", value) is None:
        raise ValueError("超话 ID 格式无效")
    return value


def _response(value):
    cleaned = public_payload(value)
    data = json_bytes(cleaned)
    if len(data) > _MAX_RESPONSE_BYTES:
        raise ValueError("超话结果超过响应预算，请缩小分页数量")
    return cleaned


def _text(value, limit):
    if type(value) is not str or len(value) > limit:
        raise ValueError("超话本次结果字段格式或大小无效")
    try:
        if len(value.encode("utf-8")) > 65536:
            raise ValueError("超话本次结果字段超过文本预算")
    except UnicodeError:
        raise ValueError("超话本次结果文本编码无效") from None
    return clean_text(value)


def _integer(value):
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ValueError("超话本次结果计数字段无效")
    return value


def _prune_results(now):
    for key in tuple(_RESULTS):
        if _RESULTS[key].deadline <= now:
            del _RESULTS[key]


def _remember_result(topic_id, info, data, db_result, stopped):
    """Freeze this crawl only; never query or merge historical post rows.

    Rows follow the desktop detail view's per-channel occurrence semantics.
    build_summary remains the sole statistics implementation: global metrics
    use the first occurrence of each post ID; channel metrics keep occurrences.
    """
    _topic_id(topic_id)
    if (type(data) is not dict or len(data) > 32 or type(info) is not dict
            or sum(len(posts) if type(posts) is list else 5001
                   for posts in data.values()) > 5000):
        raise ValueError("超话本次结果超过 32 个频道或 5000 条原始记录预算")
    result_id = secrets.token_hex(16)
    rows, normalized, total_bytes, channel_names = [], {}, 0, set()
    for channel_index, (name, posts) in enumerate(data.items()):
        channel = _text(name, 200)
        if not channel or channel in channel_names or type(posts) is not list:
            raise ValueError("超话本次结果频道无效或脱敏后重名")
        channel_names.add(channel)
        normalized[channel] = []
        for index, post in enumerate(posts):
            if type(post) is not dict:
                raise ValueError("超话本次结果帖子格式无效")
            post_id = post.get("id")
            if type(post_id) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", post_id) is None:
                raise ValueError("超话本次结果帖子 ID 无效")
            dt = post.get("dt")
            if dt is not None:
                if type(dt) is not datetime:
                    raise ValueError("超话本次结果时间无效")
                if dt.tzinfo is not None:
                    dt = dt.astimezone(_CST).replace(tzinfo=None)
                dt = dt.replace(microsecond=0)
            item = {"id": post_id, "channel": channel,
                    "dt": dt.isoformat(sep=" ", timespec="seconds") if dt else "",
                    "author": _text(post.get("author", ""), 300),
                    "text": _text(post.get("text", ""), 32767),
                    "source": _text(post.get("source", ""), 300),
                    "region": _text(post.get("region", ""), 300),
                    "url": _text(post.get("url", ""), 2048)}
            for field in ("likes", "comments", "reposts", "pics"):
                item[field] = _integer(post.get(field, 0))
            # Public links are display-only and must be platform page links.
            item["url"] = _page_url(item["url"])
            normalized[channel].append(dict(item, dt=dt))
            item["row_id"] = hashlib.sha256(
                f"{result_id}:{channel_index}:{index}:{post_id}".encode("ascii")).hexdigest()[:32]
            # Charge original public fields before redaction; repeated hidden
            # values must not evade the aggregate input/memory admission cap.
            total_bytes += (sum(len(post.get(field, "").encode("utf-8"))
                                for field in ("author", "text", "source", "region", "url"))
                            + len(name.encode("utf-8")) + 256)
            if total_bytes > _MAX_RESULT_BYTES:
                raise ValueError("超话本次结果超过 8 MiB 文本预算")
            rows.append(MappingProxyType(item))
    summary = _wch().build_summary(normalized)
    statistics = {
        "unique": summary["unique"], "raw_total": summary["raw_total"],
        "channels": summary["channels"],
        "authors_top": [{"author": name, "count": count}
                        for name, count in summary["authors_top"]],
        "likes_top": [{"author": name, "likes": likes, "max_likes": maximum}
                      for name, likes, maximum in summary["likes_top"]],
        "months": [{"month": month, "count": row["count"], "likes": row["likes"],
                    "avg_likes": row["likes"] / row["count"], "max_likes": row["max"]}
                   for month, row in summary["months"][-12:]],
        "sources_top": [{"name": name, "count": count} for name, count in summary["sources_top"]],
        "regions_top": [{"name": name, "count": count} for name, count in summary["regions_top"]],
        "hours": [{"hour": hour, "count": count} for hour, count in enumerate(summary["hours"])],
        "weekdays": [{"day": day, "label": _wch().WEEKDAY_NAMES[day], "count": count}
                     for day, count in enumerate(summary["weekdays"])],
    }
    statistics_json = json.dumps(_response(statistics), ensure_ascii=False, allow_nan=False)
    snapshot = _ResultSnapshot(
        result_id, topic_id, _text(info.get("nick") or topic_id, 300),
        _ts(time.time()), time.monotonic() + _RESULT_SECONDS, tuple(rows),
        tuple((name, len(posts)) for name, posts in normalized.items()),
        statistics_json, total_bytes, not bool(db_result.get("error")), bool(stopped),
        db_result.get("run_id") if type(db_result.get("run_id")) is int else None)
    with _RESULT_LOCK:
        _prune_results(time.monotonic())
        while _RESULTS and (len(_RESULTS) >= 8 or
                sum(item.input_bytes for item in _RESULTS.values()) + total_bytes > _MAX_CACHED_BYTES):
            _RESULTS.popitem(last=False)
        _RESULTS[snapshot.result_id] = snapshot
    return snapshot.result_id


def _result_request(payload, allowed):
    if type(payload) is not dict or set(payload) - allowed:
        raise ValueError("超话结果查询含未知参数或格式无效")
    result_id = payload.get("result_id")
    if type(result_id) is not str or re.fullmatch(r"[a-f0-9]{32}", result_id) is None:
        raise ValueError("请选择已完成采集的本次结果")
    with _RESULT_LOCK:
        _prune_results(time.monotonic())
        snapshot = _RESULTS.get(result_id)
    if snapshot is None:
        raise ValueError("本次结果已过期、被容量回收或服务已重启，请重新采集")
    return snapshot


def _post_dto(row, full=False):
    result = {key: value for key, value in row.items() if key != "id"}
    if not full:
        result["text"] = _output_text(row["text"])[:2000]
    result["text_truncated"] = not full and len(row["text"]) > 2000
    result["text_length"] = len(row["text"])
    return result


def result(payload):
    """Filter/sort the complete immutable current-run result, then paginate."""
    snapshot = _result_request(payload, {
        "result_id", "channel", "keyword", "page", "page_size", "sort", "direction"})
    channel, keyword = payload.get("channel", ""), payload.get("keyword", "")
    page, page_size = payload.get("page", 1), payload.get("page_size", 50)
    sort, direction = payload.get("sort", "dt"), payload.get("direction", "desc")
    if (type(channel) is not str or len(channel) > 200
            or channel and channel not in dict(snapshot.channels)
            or type(keyword) is not str or len(keyword) > 128
            or any(ord(char) < 32 for char in keyword)
            or type(page) is not int or not 1 <= page <= 10000
            or type(page_size) is not int or not 1 <= page_size <= 100
            or type(sort) is not str or sort not in _RESULT_SORTS
            or type(direction) is not str or direction not in {"asc", "desc"}):
        raise ValueError("超话结果筛选、排序或分页参数无效")
    keyword = keyword.strip()
    literal = keyword.casefold()
    rows = [row for row in snapshot.rows
            if (not channel or row["channel"] == channel) and
            (not literal or literal in (row["author"] + " " + row["text"]).casefold())]
    rows.sort(key=lambda row: row["row_id"])
    filled = [row for row in rows if row[sort] != ""]
    empty = [row for row in rows if row[sort] == ""]
    filled.sort(key=lambda row: row[sort].casefold() if type(row[sort]) is str else row[sort],
                reverse=direction == "desc")
    rows = filled + empty
    start = (page - 1) * page_size
    statistics = json.loads(snapshot.statistics_json)
    return _response({
        "result_id": snapshot.result_id, "topic_id": snapshot.topic_id,
        "nick": snapshot.nick, "captured_at": snapshot.captured_at,
        "expires_in": max(0, int(snapshot.deadline - time.monotonic())),
        "saved": snapshot.saved, "stopped": snapshot.stopped, "run_id": snapshot.run_id,
        "raw_total": len(snapshot.rows), "unique_total": statistics["unique"],
        "total": len(rows), "page": page, "page_size": page_size,
        "pages": (len(rows) + page_size - 1) // page_size,
        "sort": sort, "direction": direction, "channel": channel, "keyword": keyword,
        "columns": _RESULT_COLUMNS,
        "channels": [{"name": name, "count": count} for name, count in snapshot.channels],
        "items": [_post_dto(row) for row in rows[start:start + page_size]],
        "statistics": statistics,
        "detail_scope": "本次采集的频道原始记录；同一帖子出现在不同频道时分别展示。筛选只影响明细。",
        "statistics_scope": "统计针对本次完整结果，不混历史；全局按帖子 ID 去重并保留首次频道，频道统计保留原始记录。月份展示最近 12 个有记录月份。",
        "note": "正文支持作者/正文的字面关键词搜索；表格正文预览最多 2000 字，可打开详情查看完整脱敏正文。结果仅内存保留最多 1 小时，容量回收或服务重启后需重新采集。",
    })


def result_post(payload):
    """One public field whitelist row, bound to exactly one result identity."""
    snapshot = _result_request(payload, {"result_id", "row_id"})
    row_id = payload.get("row_id")
    if type(row_id) is not str or re.fullmatch(r"[a-f0-9]{32}", row_id) is None:
        raise ValueError("帖子明细标识无效")
    for row in snapshot.rows:
        if row["row_id"] == row_id:
            return _response({"result_id": snapshot.result_id,
                              "topic_id": snapshot.topic_id, "item": _post_dto(row, full=True)})
    raise ValueError("本次结果中不存在该帖子明细")


def _output_text(value):
    try:
        cleaned = clean_text(value)
        if type(cleaned) is not str or json.loads(json_bytes(cleaned)) != cleaned:
            raise ValueError
        return cleaned
    except Exception:
        raise ValueError() from None


def _output_success(value, controls=()):
    try:
        cleaned = _response(value)
        if type(cleaned) is not dict or json.loads(json_bytes(cleaned)) != cleaned:
            raise ValueError
        for key in controls:
            if (type(value[key]) is not bool or type(cleaned.get(key)) is not bool
                    or cleaned[key] is not value[key]):
                raise ValueError
        return cleaned
    except Exception:
        raise ValueError() from None


def _output_log(consumer):
    def log(message):
        try:
            cleaned = _output_text(message)
            if len(cleaned.encode("utf-8")) > 16 * 1024:
                return
            output = _output_success({"message": cleaned})
            text = output["message"]
            if type(text) is not str or text != cleaned:
                return
        except Exception:
            return
        consumer(text)
    return log


def _wch():
    from platforms import weibo_chaohua as wch
    return wch


def _request(payload, allowed):
    if type(payload) is not dict or set(payload) - allowed:
        raise ValueError("超话请求含未知参数或格式无效")
    return dict(payload)


def _parse_request(payload):
    payload = _request(payload, {"text"})
    raw = payload.get("text")
    if (type(raw) is not str or not 1 <= len(raw) <= 4096
            or any(ord(char) < 32 and char not in "\r\n\t" for char in raw)):
        raise ValueError("请输入有效的超话链接或 ID")
    raw = raw.strip()
    _wch().extract_topic_id(raw)
    return {"text": raw}


def _collect_request(payload):
    payload = _request(payload, {"topic_id", "channels"})
    topic_id = _topic_id(payload.get("topic_id")).lower()
    channels = payload.get("channels")
    if type(channels) is not list or not 1 <= len(channels) <= 16:
        raise ValueError("请选择 1 至 16 个超话频道")
    selected, names, flows = [], set(), set()
    for channel in channels:
        if type(channel) is not dict or set(channel) != {"name", "flow_id", "max_pages"}:
            raise ValueError("超话频道参数无效")
        name, flow, pages = channel["name"], channel["flow_id"], channel["max_pages"]
        if (type(name) is not str or not 1 <= len(name) <= 200
                or any(ord(char) < 32 or ord(char) == 127 for char in name)
                or name in names or type(flow) is not str
                or not flow.startswith(topic_id + "_") or len(flow) > len(topic_id) + 128
                or re.fullmatch(r"[A-Za-z0-9_-]+", flow) is None or flow in flows
                or type(pages) is not int or not 1 <= pages <= 500):
            raise ValueError("超话频道、目标或页数无效")
        names.add(name)
        flows.add(flow)
        selected.append({"name": name, "flow_id": flow, "max_pages": pages})
    return {"topic_id": topic_id, "channels": selected}


def _export_request(payload):
    payload = _request(payload, {"topic_id"})
    return {"topic_id": _topic_id(payload.get("topic_id")).lower()}


class _StopFlag:
    def __init__(self, callback):
        self.callback = callback

    def is_set(self):
        return bool(self.callback and self.callback())

    def check(self):
        if self.is_set():
            raise ChaohuaCancelled("已停止")


class ChaohuaCancelled(ValueError):
    """A cancelled Web use case; the thin job adapter maps its lifecycle."""


def _fetch_info(topic_id, log, flag):
    flag.check()
    try:
        info = _wch().fetch_overview(topic_id, progress=log, stop_event=flag)
    except _wch().ChaohuaStopped:
        raise ChaohuaCancelled("已停止") from None
    flag.check()
    return info


def _cache_value(info, data):
    """Admit the complete export input before persistence or cache publication."""
    size, nodes = 0, 0
    deadline = time.monotonic() + 5

    def visit(value, depth=0):
        nonlocal size, nodes
        nodes += 1
        if depth > 16 or nodes > 100000 or time.monotonic() >= deadline:
            raise ValueError("超话缓存结构超过安全预算")
        if type(value) is str:
            if len(value) > 32767:
                raise ValueError("超话缓存文本超过安全预算")
            size += len(value.encode("utf-8")) + 32
        elif type(value) is dict:
            if len(value) > 64 or any(type(key) is not str for key in value):
                raise ValueError("超话缓存结构无效")
            size += 64
            for key, item in value.items():
                visit(key, depth + 1)
                visit(item, depth + 1)
        elif type(value) is list:
            if len(value) > 5000:
                raise ValueError("超话缓存记录超过安全预算")
            size += 64
            for item in value:
                visit(item, depth + 1)
        elif value is None or type(value) in (bool, datetime):
            size += 64
        elif type(value) is int and -(2**53 - 1) <= value <= 2**53 - 1:
            size += 32
        else:
            raise ValueError("超话缓存字段类型无效")
        if size > 8 * 1024 * 1024:
            raise ValueError("超话缓存超过 8 MiB 预算")

    if (type(info) is not dict or data is not None and
            (type(data) is not dict or len(data) > 16
             or any(type(posts) is not list for posts in data.values())
             or sum(len(posts) for posts in data.values()) > 5000)):
        raise ValueError("超话缓存记录无效或超过 5000 条")
    visit(info)
    visit(data)
    return {"info": copy.deepcopy(info), "data": copy.deepcopy(data),
            "size": size, "deadline": time.monotonic() + 3600}


def _prune_cache(now):
    for key in tuple(_CACHE):
        if _CACHE[key]["deadline"] <= now:
            del _CACHE[key]


def _cache_get(topic_id):
    with _CACHE_LOCK:
        _prune_cache(time.monotonic())
        value = _CACHE.get(topic_id)
        return copy.deepcopy(value) if value is not None else {}


def _cache_put(topic_id, value, flag):
    with _CACHE_LOCK:
        flag.check()
        _prune_cache(time.monotonic())
        _CACHE.pop(topic_id, None)
        while _CACHE and (len(_CACHE) >= 8 or
                sum(item["size"] for item in _CACHE.values()) + value["size"] > 16 * 1024 * 1024):
            _CACHE.popitem(last=False)
        flag.check()
        _CACHE[topic_id] = value


def parse(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """解析超话链接 / ID，返回概览与频道列表。"""
    wch = _wch()
    log = _output_log(on_log or (lambda _msg: None))
    raw = _parse_request(payload)["text"]
    flag = _StopFlag(is_cancelled)
    flag.check()
    try:
        topic_id = wch.extract_topic_id(raw).lower()
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    log(f"解析超话 {topic_id} …")
    info = _fetch_info(topic_id, log, flag)
    info.setdefault("topic_id", topic_id)
    channels = [{
        "name": channel.get("name") or "频道",
        "flow_id": channel.get("flow_id") or "",
        "max_pages": int(channel.get("max_pages") or 10),
    } for channel in info.get("channels") or []]
    cached = _cache_value(info, None)
    result = _output_success({
        "topic_id": topic_id,
        "nick": info.get("nick") or topic_id,
        "desc": _output_text(str(info.get("desc") or ""))[:300],
        "labels": info.get("labels") or [],
        "post_count": info.get("post_count_str") or "-",
        "fans": (f'{info.get("fans_label") or ""}{info.get("fans_str") or ""}'
                 .strip() or "-"),
        "channels": channels,
        "summary": f'已解析「{info.get("nick") or topic_id}」'
                   f'，{len(channels)} 个频道',
    })
    _cache_put(topic_id, cached, flag)
    return result


def collect(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """采集所选频道并入库；结果缓存供导出。"""
    import time

    wch = _wch()
    log = _output_log(on_log or (lambda _msg: None))
    request = _collect_request(payload)
    topic_id, selected = request["topic_id"], request["channels"]
    flag = _StopFlag(is_cancelled)
    flag.check()

    cached = _cache_get(topic_id)
    info = cached.get("info")
    if not info:
        log("重新解析超话概览…")
        info = _fetch_info(topic_id, log, flag)
        info.setdefault("topic_id", topic_id)

    started = time.time()
    log(f"开始采集 {len(selected)} 个频道…")
    client = wch.ChaohuaClient(topic_id, progress=lambda msg: log(str(msg)),
                               stop_event=flag)
    data = client.crawl(selected)
    stopped = bool(is_cancelled and is_cancelled())
    cached = _cache_value(info, data)
    if not stopped:
        flag.check()
    db_result = {"error": ""}
    try:
        db_result = chs.save_crawl(info, data, started, time.time(),
                                   status="stopped" if stopped else "done")
    except Exception:  # 入库失败不影响本次结果，不暴露路径或数据库原始异常。
        db_result = {"error": "本次采集入库失败；本次内存结果仍可查看"}
        log(db_result["error"])

    merged = wch.merge_posts(data)
    channel_counts = [{"name": name, "count": len(posts)}
                      for name, posts in (data or {}).items()]
    result_id, result_error = "", ""
    try:
        result_id = _remember_result(topic_id, info, data, db_result, stopped)
    except ValueError as error:
        result_error = str(error)
    except Exception:
        result_error = "本次结果未能生成安全的只读快照；历史数据不作为本次结果展示"
    summary = (f"采集完成：{len(merged)} 条（{len(selected)} 个频道）"
               if not stopped else f"已停止：{len(merged)} 条")
    result = _output_success({
        "topic_id": topic_id,
        "nick": info.get("nick") or topic_id,
        "total": len(merged),
        "channels": channel_counts,
        "saved": not (db_result or {}).get("error"),
        "db_error": str((db_result or {}).get("error") or ""),
        "run_id": db_result.get("run_id") if type(db_result.get("run_id")) is int else None,
        "result_id": result_id,
        "result_error": result_error,
        "stopped": stopped,
        "summary": summary,
    }, controls=("saved", "stopped"))
    if not stopped:
        _cache_put(topic_id, cached, flag)
    return result


def export(payload: dict) -> dict:
    """把最近一次采集结果导出为 Excel（返回字节）。"""
    wch = _wch()
    topic_id = _export_request(payload)["topic_id"]
    cached = _cache_get(topic_id)
    if not cached.get("data"):
        raise ValueError("请先采集一次再导出")
    info, data = cached["info"], cached["data"]
    if not _EXPORT_LOCK.acquire(blocking=False):
        raise ValueError("超话导出正在进行，请稍后重试")
    download = None
    try:
        from toolbox.recording_download import RecordingDownload, RecordingReceipt
        target, receipt = wch.export_xlsx(info, data, with_receipt=True)
        if (type(target) is not type(Path()) or type(receipt) is not RecordingReceipt
                or not 0 < receipt.size <= 32 * 1024 * 1024):
            raise ValueError
        download = RecordingDownload(target, receipt, deadline=time.monotonic() + 30)
        download.open()
        parts, remaining = [], receipt.size
        while remaining:
            chunk = download.read(min(65536, remaining))
            if type(chunk) is not bytes or not chunk or len(chunk) > remaining:
                raise ValueError
            parts.append(chunk)
            remaining -= len(chunk)
        download.verify_end()
        if download.close() is not True:
            raise ValueError
        payload_bytes = b"".join(parts)
        return {"data": payload_bytes, "filename": target.name,
                "summary": f"已导出 {target.name}"}
    except Exception:
        raise ValueError("超话导出、下载身份或收尾校验失败，请重新采集后重试") from None
    finally:
        if download is not None:
            download.close()
        _EXPORT_LOCK.release()
