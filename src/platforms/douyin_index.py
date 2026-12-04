"""抖音指数（创作者中心 · 达人详情）API 层：搜索 + 作者/作品/粉丝分析全量抓取。

接口（2026-09-27 实测抓包，creator.douyin.com/api/v2/daren/*，POST JSON，需抖音登录 Cookie）：
- get_sug_great_user_list   搜索达人（名称/抖音号 → 指数系统 uid）
- get_author_info           达人信息（头像/简介/粉丝/获赞/作品/涨粉里程碑/主页链接）
- get_great_user_mile_Info  核心指标（昨日/近7天/近15天/近30天 新增点赞/净增粉丝/分享/评论/作品
                            + 各期环比 + 每日趋势序列）
- get_great_item_mile_Info 稿均指标（近7天/近30天 稿均点赞/涨粉/分享/评论 + 环比）
- get_great_user_top_video  达人视频（时间范围内作品：点赞/评论/分享/收藏/封面/链接/发布日期）
- item_index_exist         视频指数（单视频指数数值）
- get_great_user_fans_info 粉丝画像（省份/城市/城市级别/年龄/性别/手机品牌/手机价格/兴趣标签 + TGI）
- get_similar_users        相似达人

游客态一律 401 Unauthorized；接口无需 a_bogus / msToken / csrf-token，
仅需登录 Cookie + referer + appsource 头。
"""

from __future__ import annotations

import json
import hashlib
import hmac
import math
import os
import re
import tempfile
import threading
import time
import weakref
from datetime import datetime, timedelta
from pathlib import Path

import httpx

_BASE = "https://creator.douyin.com"
_REFERER = ("https://creator.douyin.com/creator-micro/creator-count/"
            "arithmetic-index/daren/detail")
UA_PC = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")

# 粉丝画像键 → 中文标签（*_Tgi 后缀由解析层统一追加 TGI）
FANS_KEYS = {
    "Province": "省份分布",
    "City": "城市分布",
    "CityLabel": "城市级别",
    "Age": "年龄分布",
    "Gender": "性别分布",
    "DeviceBrand": "手机品牌",
    "DevicePrice": "手机价格",
    "FirstTag": "兴趣标签",
    "SecondTag": "兴趣二级标签",
}

_GENDER_CN = {"male": "男性", "female": "女性"}
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_JSON_NODES = 100000
_MAX_JSON_DEPTH = 32
_MAX_JSON_TEXT = 1024 * 1024
_MAX_SEARCH_TOTAL = 50
_MAX_DAYS = 365
# Application safety limits, not claims about the remote protocol's maxima.
_MAX_TOP_VIDEOS = 1000
_MAX_FETCH_REQUESTS = _MAX_TOP_VIDEOS + 6
_MANAGED_CLIENTS = weakref.WeakKeyDictionary()
_CLIENT_STATE_LOCK = threading.RLock()
_ENDPOINTS = frozenset({
    "get_sug_great_user_list", "get_author_info",
    "get_great_user_mile_Info", "get_great_item_mile_Info",
    "get_great_user_top_video", "item_index_exist",
    "get_great_user_fans_info", "get_similar_users",
})
_PATHS = frozenset("/api/v2/daren/" + name for name in _ENDPOINTS)


def _invalid_request() -> RuntimeError:
    return RuntimeError("抖音指数请求参数无效或超出安全范围")


def _identifier(value, *, digits_only=False):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise _invalid_request()
    if isinstance(value, str) and len(value) > 256 or isinstance(value, int) and (value < 0 or value.bit_length() > 1024):
        raise _invalid_request()
    text = str(value).strip()
    if (not 1 <= len(text) <= 256 or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text)
            or digits_only and not re.fullmatch(r"[0-9]+", text)):
        raise _invalid_request()
    return text if isinstance(value, str) else value


def _days(value) -> int:
    if type(value) is not int or not 1 <= value <= _MAX_DAYS:
        raise _invalid_request()
    return value


def _dates(start, end) -> tuple[str, str]:
    if not all(isinstance(value, str) and re.fullmatch(r"[0-9]{8}", value) for value in (start, end)):
        raise _invalid_request()
    try:
        first, last = (datetime.strptime(value, "%Y%m%d") for value in (start, end))
    except ValueError:
        raise _invalid_request() from None
    if not 0 <= (last - first).days < _MAX_DAYS:
        raise _invalid_request()
    return start, end


def _request_payload(path: str, payload: dict) -> dict:
    if not isinstance(path, str) or path not in _PATHS or not isinstance(payload, dict):
        raise _invalid_request()
    endpoint = path.rsplit("/", 1)[-1]
    if endpoint == "get_sug_great_user_list":
        if set(payload) != {"keyword", "total"}:
            raise _invalid_request()
        keyword, total = payload["keyword"], payload["total"]
        if (not isinstance(keyword, str) or not 1 <= len(keyword) <= 256 or not keyword.strip()
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in keyword)):
            raise _invalid_request()
        if isinstance(total, str) and re.fullmatch(r"[0-9]{1,3}", total):
            total = int(total)
        if type(total) is not int or not 1 <= total <= _MAX_SEARCH_TOTAL:
            raise _invalid_request()
        return {"keyword": keyword.strip(), "total": str(total)}
    if endpoint == "item_index_exist":
        if set(payload) != {"itemId", "startDate", "endDate"}:
            raise _invalid_request()
        start, end = _dates(payload["startDate"], payload["endDate"])
        return {"itemId": str(_identifier(payload["itemId"], digits_only=True)),
                "startDate": start, "endDate": end}
    keys = {"user_id", "start_date", "end_date"} if endpoint == "get_great_user_top_video" else {"user_id"}
    if set(payload) != keys:
        raise _invalid_request()
    result = {"user_id": _identifier(payload["user_id"])}
    if endpoint == "get_great_user_top_video":
        result["start_date"], result["end_date"] = _dates(payload["start_date"], payload["end_date"])
    return result


def _identity_digest(cookie) -> bytes:
    if not isinstance(cookie, str) or not cookie or len(cookie) > 4 * 1024 * 1024:
        raise RuntimeError("抖音指数需要登录")
    return hashlib.sha256(cookie.encode("utf-8")).digest()


def _check_client_identity(client) -> None:
    """Managed clients retain a sticky in-memory identity guard, even when injected.

    A caller-created client is a trusted transport/credential injection boundary.
    Merely passing a make_client() instance explicitly never bypasses this guard.
    """
    with _CLIENT_STATE_LOCK:
        state = _MANAGED_CLIENTS.get(client)
        if state is None:
            return
        if state["stopped"]:
            raise RuntimeError("抖音登录状态已变化，本次任务已停止")
        try:
            current = _identity_digest(_cookie())
            if not hmac.compare_digest(current, state["identity"]):
                raise RuntimeError()
        except Exception:
            state["stopped"] = True
            raise RuntimeError("抖音登录状态不可用或已变化，本次任务已停止") from None


def _invalid_response() -> RuntimeError:
    return RuntimeError("抖音指数接口响应格式已变化，请稍后重试")


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _invalid_response()
        result[key] = value
    return result


def _reject_json_constant(_value):
    raise _invalid_response()


def _check_json_tree(value) -> None:
    pending = [(value, 0)]
    count = 0
    while pending:
        node, depth = pending.pop()
        count += 1
        if count > _MAX_JSON_NODES or depth > _MAX_JSON_DEPTH:
            raise _invalid_response()
        if isinstance(node, dict):
            for key, item in node.items():
                if not isinstance(key, str) or len(key) > 4096:
                    raise _invalid_response()
                pending.append((item, depth + 1))
        elif isinstance(node, list):
            pending.extend((item, depth + 1) for item in node)
        elif isinstance(node, str):
            if len(node) > _MAX_JSON_TEXT:
                raise _invalid_response()
        elif isinstance(node, float):
            if not math.isfinite(node):
                raise _invalid_response()
        elif isinstance(node, int) and not isinstance(node, bool):
            if node.bit_length() > 256:
                raise _invalid_response()
        elif node is not None and not isinstance(node, bool):
            raise _invalid_response()


def _strict_json(raw):
    try:
        value = json.loads(raw, object_pairs_hook=_unique_json_object,
                           parse_constant=_reject_json_constant)
        _check_json_tree(value)
        return value
    except Exception:
        raise _invalid_response() from None


def _list_of_objects(value) -> list[dict]:
    # Optional list fields have historically used null or been omitted.
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise _invalid_response()
    return value


def _check_scalar_fields(row: dict, text=(), numeric=(), identifiers=()) -> None:
    for key in text:
        value = row.get(key)
        if value is not None and not isinstance(value, str):
            raise _invalid_response()
    for key in identifiers:
        value = row.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (str, int))):
            raise _invalid_response()
    for key in numeric:
        value = row.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise _invalid_response()
        try:
            if not math.isfinite(float(value)):
                raise _invalid_response()
        except (ValueError, OverflowError):
            raise _invalid_response() from None


def _validate_data(path: str, data: dict) -> dict:
    endpoint = path.rsplit("/", 1)[-1]
    if endpoint in {"get_sug_great_user_list", "get_similar_users"}:
        key = "userlist" if endpoint == "get_sug_great_user_list" else "similar_user_list"
        for row in _list_of_objects(data.get(key)):
            _check_scalar_fields(row,
                text=("user_name", "first_tag_name", "second_tag_name", "avatar_uri", "avatar_url"),
                identifiers=("user_id", "aweme_id"),
                numeric=("rank", "follow_count", "fans_count", "like_count", "item_count"))
    elif endpoint == "get_author_info":
        _check_scalar_fields(data,
            text=("user_name", "first_tag_name", "second_tag_name", "user_introduction"),
            identifiers=("user_id", "aweme_id"),
            numeric=("fans_count", "like_count", "item_count"))
        milestone = data.get("fans_milestone")
        if milestone is not None and not isinstance(milestone, dict):
            raise _invalid_response()
        if milestone:
            _check_scalar_fields(milestone, identifiers=("first_1w_fans_date", "first_10w_fans_date",
                                                        "first_30w_fans_date", "first_100w_fans_date"))
    elif endpoint in {"get_great_user_mile_Info", "get_great_item_mile_Info"}:
        for key in ("like_info", "fans_info", "share_info", "comment_info", "item_info"):
            segment = data.get(key)
            if segment is None:
                continue
            if endpoint == "get_great_item_mile_Info":
                rows = _list_of_objects(segment)
            elif isinstance(segment, dict):
                rows = [segment]
            else:
                raise _invalid_response()
            for row in rows:
                keys = [name for name in row if name.startswith(("new_", "exchange_by_"))
                        or "_average_count_by_" in name]
                _check_scalar_fields(row, numeric=keys)
        for key in ("likelistday", "fanslistday", "sharelistday", "commentlistday", "itemlistday"):
            for row in _list_of_objects(data.get(key)):
                _check_scalar_fields(row, identifiers=("date",), numeric=("count",))
    elif endpoint == "get_great_user_top_video":
        videos = _list_of_objects(data.get("like_list"))
        if len(videos) > _MAX_TOP_VIDEOS:
            raise RuntimeError("抖音指数作品数量超出安全上限，本次任务已停止")
        for row in videos:
            _check_scalar_fields(row, text=("video_text",),
                identifiers=("item_id", "create_time"),
                numeric=("like_cnt", "coment_cnt", "share_cnt", "follow_cnt"))
    elif endpoint == "item_index_exist":
        _check_scalar_fields(data, text=("item_statue",), numeric=("item_index",))
    elif endpoint == "get_great_user_fans_info":
        for key in FANS_KEYS:
            _parse_dist(data.get(key))
            _parse_dist(data.get(key + "_Tgi"))
    return data


def _cookie() -> str:
    from auth import get_cookie
    return get_cookie("douyin") or ""


def _parse_cookie(s: str) -> dict:
    out = {}
    for part in s.split(";"):
        part = part.strip()
        if part and "=" in part:
            k, _, v = part.partition("=")
            out[k] = v
    return out


def make_client() -> httpx.Client:
    """带抖音登录态的 HTTP 客户端（无 Cookie 时抛清晰错误）。"""
    try:
        cookie = _cookie()
        identity = _identity_digest(cookie)
    except Exception:
        raise RuntimeError("抖音指数登录状态不可用") from None
    client = httpx.Client(
        headers={
            "user-agent": UA_PC,
            "accept": "application/json, text/plain, */*",
            "appsource": "PC",
            "referer": _REFERER,
        },
        cookies=_parse_cookie(cookie),
        timeout=httpx.Timeout(20, connect=10),
        follow_redirects=False,
        trust_env=False,
    )
    with _CLIENT_STATE_LOCK:
        _MANAGED_CLIENTS[client] = {"identity": identity, "stopped": False}
    return client


def _post(client: httpx.Client, path: str, payload: dict) -> dict:
    payload = _request_payload(path, payload)
    _check_client_identity(client)
    try:
        with client.stream("POST", _BASE + path, json=payload,
                           headers={"content-type": "application/json"},
                           timeout=httpx.Timeout(20, connect=10), follow_redirects=False) as response:
            status = response.status_code
            if status == 401:
                raise RuntimeError("抖音指数需要登录")
            if type(status) is not int or not 200 <= status < 300:
                raise RuntimeError("抖音指数请求未成功，请稍后重试")
            media_types = response.headers.get_list("content-type")
            if len(media_types) != 1 or media_types[0].partition(";")[0].strip().lower() != "application/json":
                raise _invalid_response()
            lengths = response.headers.get_list("content-length")
            if len(lengths) > 1:
                raise _invalid_response()
            if lengths and (not re.fullmatch(r"[0-9]+", lengths[0].strip())
                            or int(lengths[0]) > _MAX_RESPONSE_BYTES):
                raise _invalid_response()
            body = bytearray()
            deadline = time.monotonic() + 30
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                if time.monotonic() >= deadline or len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                    raise RuntimeError("抖音指数响应超出安全限额")
                body.extend(chunk)
            d = _strict_json(bytes(body).decode("utf-8-sig", errors="strict"))
    except httpx.HTTPError:
        raise RuntimeError("抖音指数网络请求失败，请稍后重试") from None
    except (UnicodeError, ValueError):
        raise _invalid_response() from None
    finally:
        _check_client_identity(client)
    if not isinstance(d, dict) or type(d.get("status")) is not int:
        raise _invalid_response()
    if d["status"] != 0:
        raise RuntimeError("抖音指数接口拒绝本次请求，请检查登录状态或稍后重试")
    data = d.get("data")
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise _invalid_response()
    result = _validate_data(path, data)
    _check_client_identity(client)
    return result


# ==================== 单接口 ====================

def search_daren(keyword: str, total: int = 20,
                 client: httpx.Client | None = None) -> list[dict]:
    """按名称/抖音号搜索达人 → 候选列表（含指数 uid）。"""
    own = client is None
    c = client or make_client()
    try:
        data = _post(c, "/api/v2/daren/get_sug_great_user_list",
                     {"keyword": keyword, "total": total})
        return data.get("userlist") or []
    finally:
        if own:
            c.close()


def get_author_info(uid: str, client: httpx.Client | None = None) -> dict:
    own = client is None
    c = client or make_client()
    try:
        return _post(c, "/api/v2/daren/get_author_info", {"user_id": uid})
    finally:
        if own:
            c.close()


def get_core_metrics(uid: str, client: httpx.Client | None = None) -> dict:
    """核心指标：昨日/近7天/近15天/近30天 新增点赞/净增粉丝/分享/评论/作品 + 环比 + 每日序列。"""
    own = client is None
    c = client or make_client()
    try:
        return _post(c, "/api/v2/daren/get_great_user_mile_Info", {"user_id": uid})
    finally:
        if own:
            c.close()


def get_item_metrics(uid: str, client: httpx.Client | None = None) -> dict:
    """稿均指标：近7天/近30天 稿均点赞/涨粉/分享/评论 + 环比。"""
    own = client is None
    c = client or make_client()
    try:
        return _post(c, "/api/v2/daren/get_great_item_mile_Info", {"user_id": uid})
    finally:
        if own:
            c.close()


def get_top_videos(uid: str, start_date: str, end_date: str,
                   client: httpx.Client | None = None) -> list[dict]:
    """达人视频列表（按点赞排名，含点赞/评论/分享/收藏计数）。"""
    own = client is None
    c = client or make_client()
    try:
        data = _post(c, "/api/v2/daren/get_great_user_top_video",
                     {"user_id": uid, "start_date": start_date, "end_date": end_date})
        return data.get("like_list") or []
    finally:
        if own:
            c.close()


def get_item_index(item_id: str, start_date: str, end_date: str,
                   client: httpx.Client | None = None) -> str:
    """单视频的视频指数数值（无指数数据返回空串）。"""
    own = client is None
    c = client or make_client()
    try:
        data = _post(c, "/api/v2/daren/item_index_exist",
                     {"itemId": item_id, "startDate": start_date, "endDate": end_date})
        return str(data.get("item_index") or "") if data.get("item_statue") == "succeed" else ""
    finally:
        if own:
            c.close()


def get_fans_profile(uid: str, client: httpx.Client | None = None) -> dict:
    """粉丝画像：各维度分布占比 + TGI（原接口各键为二次 JSON 字符串，这里解析成列表）。"""
    own = client is None
    c = client or make_client()
    try:
        data = _post(c, "/api/v2/daren/get_great_user_fans_info", {"user_id": uid})
    finally:
        if own:
            c.close()
    out = {}
    for key, label in FANS_KEYS.items():
        items = _parse_dist(data.get(key))
        for it in items:
            if key == "Gender":
                it["name"] = _GENDER_CN.get(it.get("name"), it.get("name"))
        if items:
            out[label] = items
        tgi = _parse_dist(data.get(key + "_Tgi"))
        for it in tgi:
            if key == "Gender":
                it["name"] = _GENDER_CN.get(it.get("name"), it.get("name"))
        if tgi:
            out[label + "TGI"] = tgi
    return out


def get_similar_users(uid: str, client: httpx.Client | None = None) -> list[dict]:
    own = client is None
    c = client or make_client()
    try:
        data = _post(c, "/api/v2/daren/get_similar_users", {"user_id": uid})
        return data.get("similar_user_list") or []
    finally:
        if own:
            c.close()


def _parse_dist(raw) -> list[dict]:
    """Validate secondary JSON; missing/null/empty fields remain legitimate empties."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        if len(raw) > _MAX_JSON_TEXT:
            raise _invalid_response()
        items = _strict_json(raw)
    else:
        items = raw
        _check_json_tree(items)
    if items is None:
        return []
    items = _list_of_objects(items)
    for item in items:
        _check_scalar_fields(item, text=("name",), numeric=("value",))
    return items


# ==================== 全量抓取 ====================

def date_range(days: int = 30) -> tuple[str, str]:
    """视频统计时间范围：[今天-days+1, 今天]，格式 YYYYMMDD。"""
    days = _days(days)
    end = datetime.now()
    start = end - timedelta(days=days - 1)
    return start.strftime("%Y%m%d"), end.strftime("%Y%m%d")


def fetch_daren_all(uid: str, days: int = 30, progress=None) -> dict:
    """抓取一个达人的全部抖音指数数据（作者分析 + 作品分析 + 粉丝分析）。

    progress(msg) 可选回调（后台线程内调用）。
    """
    uid = _identifier(uid)
    days = _days(days)
    if progress is not None and not callable(progress):
        raise _invalid_request()
    say = progress or (lambda msg: None)
    start_date, end_date = date_range(days)
    client = make_client()
    request_count = 0

    def request(call, *args):
        nonlocal request_count
        request_count += 1
        if request_count > _MAX_FETCH_REQUESTS:
            raise RuntimeError("抖音指数请求数量超出安全上限，本次任务已停止")
        return call(*args, client=client)

    try:
        say("获取达人信息...")
        author = request(get_author_info, uid)
        time.sleep(0.4)
        say("获取核心指标（昨日/近7天/近15天/近30天）...")
        core = request(get_core_metrics, uid)
        time.sleep(0.4)
        say("获取稿均指标...")
        item_metrics = request(get_item_metrics, uid)
        time.sleep(0.4)
        say("获取达人视频列表...")
        videos = request(get_top_videos, uid, start_date, end_date)
        for i, v in enumerate(videos):
            time.sleep(0.4)
            say(f"获取视频指数 {i + 1}/{len(videos)}...")
            item_id = v.get("item_id")
            # Removed/private rows without an ID have no index query target.
            v["video_index"] = (request(get_item_index, item_id, start_date, end_date)
                                if item_id not in (None, "") else "")
        time.sleep(0.4)
        say("获取粉丝画像（地域/年龄/性别/手机/兴趣）...")
        fans = request(get_fans_profile, uid)
        time.sleep(0.4)
        say("获取相似达人...")
        similar = request(get_similar_users, uid)
    finally:
        client.close()

    return {
        "meta": {
            "platform": "douyin_index",
            "uid": uid,
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "days": days,
            "start_date": start_date,
            "end_date": end_date,
        },
        "author": author,
        "core_metrics": core,
        "item_metrics": item_metrics,
        "videos": videos,
        "fans_profile": fans,
        "similar_users": similar,
    }


# ==================== 本地保存 ====================

def _safe_name(name: str) -> str:
    from toolbox.utils import sanitize_filename
    return sanitize_filename(str(name or ""), 80, "未知达人", collapse_ws=False)


def index_dir() -> Path:
    """数据保存根目录：download/抖音指数/。"""
    from toolbox.config_manager import get_export_subdir
    return get_export_subdir("douyin_index")


def save_snapshot(data: dict) -> Path:
    """全量快照落盘：download/抖音指数/<达人名>/抖音指数_时间戳.json（+ latest.json 副本）。"""
    from toolbox.durable_io import atomic_write_json

    if not isinstance(data, dict):
        raise ValueError("抖音指数快照格式无效")
    author = data.get("author")
    if author is not None and not isinstance(author, dict):
        raise ValueError("抖音指数快照格式无效")
    raw_name = (author or {}).get("user_name")
    if raw_name is not None and not isinstance(raw_name, str):
        raise ValueError("抖音指数达人名称无效")
    name = _safe_name(raw_name)
    if (Path(name).name != name or name in (".", "..")
            or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise ValueError("抖音指数达人名称无效")
    # 在落盘前完成序列化，并让历史文件与 latest 使用同一份独立快照。
    text = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)
    snapshot = json.loads(text)
    root = Path(index_dir()).absolute()
    directory = root / name
    latest = directory / "latest.json"

    def check_directory():
        for candidate in (directory, *directory.parents, latest):
            if (candidate.is_symlink()
                    or getattr(os.path, "isjunction", lambda _p: False)(candidate)):
                raise OSError("抖音指数保存路径不安全")
        if latest.exists() and not latest.is_file():
            raise OSError("抖音指数快照目标不可写")

    check_directory()
    directory.mkdir(parents=True, exist_ok=True)
    check_directory()
    fd, temporary = tempfile.mkstemp(prefix=".douyin-index-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        check_directory()
        # 完整临时文件排他发布：同秒/并发抓取不覆盖已有历史快照。
        for sequence in range(1000):
            suffix = f"_{sequence + 1}" if sequence else ""
            path = directory / f"抖音指数_{ts}{suffix}.json"
            try:
                os.link(temporary, path)
                break
            except FileExistsError:
                continue
        else:
            raise FileExistsError("抖音指数快照名称已占用，请稍后重试")
        check_directory()
        # 更新失败时保留已有 latest 及全部完整历史，不截断原文件。
        atomic_write_json(latest, snapshot)
        return path
    finally:
        Path(temporary).unlink(missing_ok=True)


# ==================== 展示格式化 ====================

def fmt_count(v) -> str:
    """计数 → 中文紧凑格式：4518751 → 451.9万；34594 → 3.5万；387 → 387。"""
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        return str(v or 0)
    sign = "-" if n < 0 else ""
    n = abs(n)
    if n >= 100000000:
        return f"{sign}{n / 100000000:.2f}亿"
    if n >= 10000:
        return f"{sign}{n / 10000:.1f}万"
    return f"{sign}{n}"


def fmt_pct(v) -> str:
    """环比小数（0.9915）→ 百分比文本（+99.15%）。"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "-"
    return f"{'+' if x > 0 else ''}{x * 100:.2f}%"
