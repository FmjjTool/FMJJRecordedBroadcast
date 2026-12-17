"""AcFun 解析器：主页作品列表（动态接口 + Cookie）。

接口：GET https://www.acfun.cn/u/{uid}/dynamics?pcursor=返回
{"result":0,"feedList":[...],"pcursor":"..."}，按 pcursor 翻页。
作品字段：caption(标题) / coverUrl(封面) / createTime(毫秒) / videoId /
playDuration(毫秒) / viewCount / likeCount / commentCount / bananaCount /
detail(正文) / user.userName(作者)。

未登录也能拿到部分数据；登录后（Cookie 管理 → AcFun）条数与字段更完整。
"""

from __future__ import annotations

import json
import ipaddress
import math
import re
import time
from datetime import datetime
from typing import Optional
from urllib.parse import urlsplit

from .base import PlatformBase, VideoInfo, now_str

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")
USER_URL_RE = re.compile(r"acfun\.cn/u/(\d+)", re.I)
VIDEO_URL_RE = re.compile(r"acfun\.cn/v/(ac\d+)", re.I)
API = "https://www.acfun.cn/u/{uid}/dynamics"
MAX_ADAPTATION_SETS = 32
MAX_REPRESENTATIONS = 128
MAX_STREAM_URL_LENGTH = 8192
MAX_JSON_DEPTH = 32
MAX_JSON_TOKENS = 8192
MAX_JSON_NUMBER_LENGTH = 64
MAX_POSTS_PAGES = 200
MAX_POSTS_ITEMS_PER_PAGE = 1000
MAX_POSTS_BYTES = 32 * 1024 * 1024
MAX_POSTS_PAGE_BYTES = 1024 * 1024
MAX_POSTS_SECONDS = 120.0
_POSTS_SHAPE = "AcFun 主页数据结构不受支持"
_POSTS_LIMIT = "AcFun 主页采集超过安全限制"


def _cookie() -> str:
    try:
        from auth import get_cookie
        value = get_cookie("acfun")
        if (type(value) is not str or len(value) > 16384
                or any(ord(char) < 32 or ord(char) > 126 for char in value)):
            raise ValueError("Invalid account state")
        return value
    except Exception:
        raise RuntimeError("AcFun 账户状态无法确认") from None


def _posts_uid(url, count, stop_check):
    try:
        if (type(url) is not str or len(url) > 4096
                or any(ord(char) <= 32 or ord(char) == 127 for char in url)
                or "\\" in url or type(count) is not int or abs(count) > 10 ** 14
                or (stop_check is not None and not callable(stop_check))):
            raise ValueError
        parts = urlsplit(url)
        if (parts.scheme not in ("https", "http")
                or parts.hostname not in ("acfun.cn", "www.acfun.cn")
                or parts.username is not None or parts.password is not None
                or parts.port not in (None, 443 if parts.scheme == "https" else 80)):
            raise ValueError
        match = re.fullmatch(r"/u/([0-9]{1,20})/?", parts.path)
        if match is None:
            raise ValueError
        return match.group(1)
    except Exception:
        raise ValueError("AcFun 主页采集参数无效") from None


def _posts_stopped(stop_check):
    try:
        value = False if stop_check is None else stop_check()
        if type(value) is not bool:
            raise ValueError
        return value
    except Exception:
        raise RuntimeError("AcFun 主页采集停止状态无法确认") from None


def _post_mapping(parent, key):
    value = parent.get(key, {})
    if type(value) is not dict:
        raise ValueError("Invalid post mapping")
    return value


def _post_leaf(parent, key, limit, *, numeric=False, identity=False):
    value = parent.get(key)
    if value is None:
        return
    if type(value) is str and len(value) <= limit:
        return
    if (numeric and type(value) is int and len(str(value)) <= limit
            and (not identity or value >= 0)):
        return
    raise ValueError("Invalid post field")


def _validate_post(item):
    if type(item) is not dict:
        raise ValueError("Invalid post")
    for key, limit in (("caption", 8192), ("coverUrl", 8192)):
        _post_leaf(item, key, limit)
    detail = item.get("detail")
    if type(detail) is dict:
        # 2026-12 起动态接口把正文/时长移入 detail 对象
        for key, limit in (("description", 65536), ("title", 8192)):
            _post_leaf(detail, key, limit)
        for key in ("durationMillis", "createTimeMillis", "viewCount", "likeCount",
                    "commentCount", "shareCount", "stowCount", "bananaCount"):
            _post_leaf(detail, key, 64, numeric=True)
    else:
        _post_leaf(item, "detail", 65536)
    for key in ("videoId", "resourceId", "authorId"):
        _post_leaf(item, key, 64, numeric=True, identity=True)
    for key in ("viewCount", "likeCount", "commentCount", "shareCount", "stowCount",
                "playDuration", "createTime", "time", "bananaCount"):
        _post_leaf(item, key, 64, numeric=True)
    user = _post_mapping(item, "user")
    for key in ("userName", "name"):
        _post_leaf(user, key, 2048)
    _post_leaf(user, "userImg", 8192)
    _post_leaf(user, "userId", 64, numeric=True, identity=True)
    cover = _post_mapping(item, "coverImgInfo")
    thumbnail = _post_mapping(cover, "thumbnailImage")
    urls = thumbnail.get("cdnUrls", [])
    if type(urls) is not list:
        raise ValueError("Invalid post cover list")
    for row in urls:
        if type(row) is not dict:
            raise ValueError("Invalid post cover")
        _post_leaf(row, "url", 8192)


def _to_int(v) -> int:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return 0


def _ms_to_str(ms) -> str:
    try:
        ts = int(ms)
        if ts > 10 ** 12:
            ts //= 1000
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return ""


def _cover(item: dict) -> str:
    url = item.get("coverUrl") or ""
    if url:
        return url
    info = item.get("coverImgInfo") or {}
    thumb = (info.get("thumbnailImage") or {})
    for c in thumb.get("cdnUrls") or []:
        if c.get("url"):
            return c["url"]
    return ""


def _item_to_info(item: dict, uid: str) -> Optional[VideoInfo]:
    detail = item.get("detail")
    detail_data = detail if type(detail) is dict else {}
    vid = str(item.get("videoId") or "").strip()
    title = str(item.get("caption") or detail_data.get("title") or "").strip()
    if not vid or not title:
        return None
    user = item.get("user") or {}
    if type(user) is not dict:
        user = {}
    detail_user = detail_data.get("user") if isinstance(detail_data.get("user"), dict) else {}
    ac_id = str(item.get("resourceId") or detail_data.get("dougaId") or item.get("videoId") or "").strip()

    def _metric(key):
        value = item.get(key)
        if value is None:
            value = detail_data.get(key)
        return _to_int(value)

    duration_ms = _to_int(detail_data.get("durationMillis"))
    if not duration_ms:
        raw_duration = item.get("playDuration")
        if type(raw_duration) is str and ":" in raw_duration:
            pieces = raw_duration.split(":")
            if len(pieces) == 2 and pieces[0].isdigit() and pieces[1].isdigit():
                duration_ms = (int(pieces[0]) * 60 + int(pieces[1])) * 1000
        else:
            duration_ms = _to_int(raw_duration)
    cover = _cover(item) or str(detail_data.get("coverUrl") or "")
    info = VideoInfo(
        platform="acfun",
        kind="video",
        video_id=vid,
        title=title,
        description=str(detail_data.get("description")
                        or (detail if type(detail) is str else "") or ""),
        author=str(user.get("userName") or user.get("name")
                   or detail_user.get("name") or ""),
        author_id=str(item.get("authorId") or user.get("userId")
                      or detail_user.get("id") or uid),
        author_face=str(user.get("userImg") or user.get("userHead")
                        or detail_user.get("avatarImage") or ""),
        play_count=_metric("viewCount"),
        like_count=_metric("likeCount"),
        comment_count=_metric("commentCount"),
        share_count=_metric("shareCount"),
        favorite_count=_metric("stowCount"),
        duration=duration_ms // 1000,
        cover_url=cover,
        video_url=f"https://www.acfun.cn/v/ac{ac_id}",
        publish_time=_ms_to_str(item.get("createTime") or item.get("time")
                                or detail_data.get("createTimeMillis")),
        fetched_at=now_str(),
        raw_data=item,
    )
    return info


def _strict_json(text: str):
    """Bound structure before decoding and reject ambiguous JSON values."""
    depth = tokens = 0
    in_string = escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{}[],:":
            tokens += 1
            if char in "{[":
                depth += 1
            elif char in "}]":
                depth -= 1
            if (tokens > MAX_JSON_TOKENS or depth < 0
                    or depth > MAX_JSON_DEPTH):
                raise ValueError("JSON structure limit")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    def number(value, *, floating=False):
        if len(value) > MAX_JSON_NUMBER_LENGTH:
            raise ValueError("JSON number limit")
        parsed = float(value) if floating else int(value)
        if floating and not math.isfinite(parsed):
            raise ValueError("Non-finite JSON number")
        return parsed

    def constant(_value):
        raise ValueError("Non-finite JSON number")

    return json.loads(text, object_pairs_hook=pairs, parse_int=number,
                      parse_float=lambda value: number(value, floating=True),
                      parse_constant=constant)


def _balanced_json(text: str, marker: str):
    """Decode the first complete JSON object immediately after marker."""
    start = text.find(marker)
    if start < 0:
        return None
    start += len(marker)
    while start < len(text) and text[start] in " \t\r\n":
        start += 1
    if start == len(text) or text[start] != "{":
        raise ValueError("Missing JSON object")
    depth = 0
    in_string = escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "{[":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ValueError("JSON structure limit")
        elif char in "}]":
            depth -= 1
            if depth == 0:
                return _strict_json(text[start:index + 1])
    raise ValueError("Incomplete JSON object")


def fetch_streams(ac_id: str, cookie: str = "") -> list[tuple]:
    """返回 [(height, bitrate, m3u8_url)]，按清晰度从高到低。

    ac_id 是作品页 `ac` 后面的数字（即 feed 里的 resourceId）。
    """
    if type(ac_id) is int:
        ac_id = str(ac_id)
    if (not isinstance(ac_id, str)
            or re.fullmatch(r"[0-9]{1,20}", ac_id, re.ASCII) is None):
        raise ValueError("AcFun 稿件 ID 无效") from None

    from .acfun_play_page import fetch_play_page

    body = fetch_play_page(ac_id, cookie)

    try:
        page = _balanced_json(body.decode("utf-8-sig", errors="strict"),
                              "window.pageInfo = window.videoInfo = ")
    except (ValueError, TypeError, RecursionError):
        raise RuntimeError("AcFun 作品页数据结构不受支持") from None
    if not isinstance(page, dict):
        raise RuntimeError("AcFun 作品页未解析到 pageInfo（可能已下架或需要登录）") from None
    cvi = page.get("currentVideoInfo", {})
    if not isinstance(cvi, dict):
        raise RuntimeError("AcFun 作品页数据结构不受支持") from None
    ks_raw = cvi.get("ksPlayJson", "")
    try:
        ks = _strict_json(ks_raw) if isinstance(ks_raw, str) else ks_raw
    except (TypeError, ValueError, RecursionError):
        raise RuntimeError("AcFun 作品页数据结构不受支持") from None
    if not isinstance(ks, dict):
        raise RuntimeError("AcFun 作品页数据结构不受支持") from None
    adaptation_sets = ks.get("adaptationSet", [])
    if not isinstance(adaptation_sets, list):
        raise RuntimeError("AcFun 作品页数据结构不受支持") from None
    if len(adaptation_sets) > MAX_ADAPTATION_SETS:
        raise RuntimeError("AcFun 播放流数量超过安全限制") from None
    out = []
    representation_count = 0
    for adaptation in adaptation_sets:
        if not isinstance(adaptation, dict):
            raise RuntimeError("AcFun 播放流数据结构不受支持") from None
        representations = adaptation.get("representation", [])
        if not isinstance(representations, list):
            raise RuntimeError("AcFun 作品页数据结构不受支持") from None
        representation_count += len(representations)
        if representation_count > MAX_REPRESENTATIONS:
            raise RuntimeError("AcFun 播放流数量超过安全限制") from None
        for representation in representations:
            if not isinstance(representation, dict):
                raise RuntimeError("AcFun 播放流数据结构不受支持") from None
            url = representation.get("url")
            if url is None:
                continue
            if not isinstance(url, str) or len(url) > MAX_STREAM_URL_LENGTH:
                raise RuntimeError("AcFun 播放地址格式不受支持") from None
            if not url:
                continue
            if chr(92) in url or any(ord(char) <= 0x20 or ord(char) == 0x7F
                                     for char in url):
                raise RuntimeError("AcFun 播放地址格式不受支持") from None
            try:
                parsed = urlsplit(url)
                port = parsed.port
            except ValueError:
                raise RuntimeError("AcFun 播放地址格式不受支持") from None
            if (parsed.scheme.lower() != "https" or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or port not in (None, 443) or parsed.fragment):
                raise RuntimeError("AcFun 播放地址格式不受支持") from None
            try:
                address = ipaddress.ip_address(parsed.hostname)
            except ValueError:
                address = None
            if address is not None and not address.is_global:
                raise RuntimeError("AcFun 播放地址目标不受支持") from None
            height = representation.get("height", 0)
            bitrate = representation.get("avgBitrate", 0)
            if (type(height) not in (int, str) or type(bitrate) not in (int, str)
                    or (isinstance(height, str)
                        and re.fullmatch(r"[0-9]{1,10}", height) is None)
                    or (isinstance(bitrate, str)
                        and re.fullmatch(r"[0-9]{1,10}", bitrate) is None)):
                raise RuntimeError("AcFun 播放流数据结构不受支持") from None
            try:
                height, bitrate = int(height), int(bitrate)
            except ValueError:
                raise RuntimeError("AcFun 播放流数据结构不受支持") from None
            if not 0 <= height <= 16384 or not 0 <= bitrate <= 1_000_000_000:
                raise RuntimeError("AcFun 播放流数据结构不受支持") from None
            out.append((height, bitrate, url))
    out.sort(key=lambda x: (-x[0], -x[1]))
    if not out:
        raise RuntimeError("AcFun 未返回可用播放地址") from None
    return out


def download_video(ac_id: str, out_path: str, cookie: str = "", on_log=None) -> str:
    """在播放清单、子资源及输出边界完成验收前拒绝下载。"""
    raise RuntimeError(
        "AcFun 视频下载暂不可用：播放资源的安全校验尚未完成") from None


class AcfunPlatform(PlatformBase):
    name = "acfun"
    display_name = "AcFun"

    # ==================== URL 识别 ====================

    def match_user(self, url: str) -> bool:
        return bool(USER_URL_RE.search(url or ""))

    def match_video(self, url: str) -> bool:
        return bool(VIDEO_URL_RE.search(url or ""))

    def normalize_user_url(self, url: str) -> str:
        m = USER_URL_RE.search(url or "")
        return f"https://www.acfun.cn/u/{m.group(1)}" if m else url

    # ==================== 主页作品 ====================

    def fetch_user_posts(self, url: str, count: int = 20, **kwargs) -> list:
        stop_check = kwargs.get("stop_check")
        uid = _posts_uid(url, count, stop_check)
        want = max(1, count)
        cookie = _cookie()
        deadline = time.monotonic() + MAX_POSTS_SECONDS
        out, cursor, seen, cursors = [], "", set(), set()
        received = 0
        try:
            from .acfun_play_page import fetch_posts_page
        except Exception:
            raise RuntimeError("AcFun 主页请求未能安全完成") from None

        for _page in range(MAX_POSTS_PAGES):
            # Cancellation returns only whole pages confirmed in this session.
            stopped = _posts_stopped(stop_check)
            if _cookie() != cookie:
                raise RuntimeError("AcFun 账户状态已变化，请重新采集") from None
            if stopped:
                return out
            if time.monotonic() >= deadline:
                raise RuntimeError(_POSTS_LIMIT) from None
            try:
                body = fetch_posts_page(uid, cursor, cookie)
            except Exception:
                raise RuntimeError("AcFun 主页请求未能安全完成") from None
            if time.monotonic() >= deadline:
                raise RuntimeError(_POSTS_LIMIT) from None
            if type(body) is not bytes or len(body) > MAX_POSTS_PAGE_BYTES:
                raise RuntimeError(_POSTS_SHAPE) from None
            received += len(body)
            if received > MAX_POSTS_BYTES:
                raise RuntimeError(_POSTS_LIMIT) from None
            try:
                data = _strict_json(body.decode("utf-8-sig", errors="strict"))
                if type(data) is not dict:
                    raise ValueError("Invalid posts page")
            except Exception:
                raise RuntimeError(_POSTS_SHAPE) from None
            if "result" in data and (type(data["result"]) is not int or data["result"] != 0):
                raise RuntimeError("AcFun 主页接口返回异常") from None
            try:
                feeds = data.get("feedList", [])
                nxt = data.get("pcursor", "")
                if (type(feeds) is not list or len(feeds) > MAX_POSTS_ITEMS_PER_PAGE
                        or type(nxt) is not str or len(nxt) > 2048
                        or any(ord(char) < 32 or ord(char) > 126 for char in nxt)):
                    raise ValueError("Invalid posts pagination")
                page_infos = []
                for item in feeds:
                    _validate_post(item)
                    info = _item_to_info(item, uid)
                    if info:
                        page_infos.append(info)
            except Exception:
                raise RuntimeError(_POSTS_SHAPE) from None
            if _cookie() != cookie:
                raise RuntimeError("AcFun 账户状态已变化，请重新采集") from None
            if time.monotonic() >= deadline:
                raise RuntimeError(_POSTS_LIMIT) from None
            if nxt and nxt != cursor and nxt in cursors:
                raise RuntimeError(_POSTS_LIMIT) from None
            for info in page_infos:
                if info.video_id not in seen:
                    seen.add(info.video_id)
                    out.append(info)
                    if len(out) >= want:
                        return out
            if not feeds or not nxt or nxt == cursor:
                return out
            cursors.add(nxt)
            cursor = nxt
        raise RuntimeError(_POSTS_LIMIT) from None

    # ==================== 单条解析（基类接口） ====================

    def parse(self, url: str) -> Optional[VideoInfo]:
        """单条稿件：作品页字段要浏览器/播放接口才全，这里先给基础信息。"""
        return self.fetch_video(url)

    def extract_id(self, url: str) -> str:
        m = VIDEO_URL_RE.search(url or "")
        return m.group(1)[2:] if m else ""

    def fetch_video(self, url: str, **kwargs) -> VideoInfo:
        m = VIDEO_URL_RE.search(url or "")
        if not m:
            raise ValueError("不是 AcFun 稿件链接（应形如 https://www.acfun.cn/v/ac123456）")
        ac = m.group(1)
        vid = ac[2:]
        info = VideoInfo(
            platform="acfun", kind="video", video_id=vid,
            video_url=f"https://www.acfun.cn/v/{ac}", raw_url=url,
            fetched_at=now_str(),
        )
        return info
