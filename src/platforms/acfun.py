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
from datetime import datetime
from typing import Optional
from urllib.parse import urlsplit

import httpx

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


def _cookie() -> str:
    try:
        from auth import get_cookie
        return get_cookie("acfun") or ""
    except Exception:
        return ""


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
    vid = str(item.get("videoId") or "").strip()
    title = str(item.get("caption") or "").strip()
    if not vid or not title:
        return None
    user = item.get("user") or {}
    ac_id = str(item.get("resourceId") or item.get("videoId") or "").strip()
    info = VideoInfo(
        platform="acfun",
        kind="video",
        video_id=vid,
        title=title,
        description=str(item.get("detail") or ""),
        author=str(user.get("userName") or user.get("name") or ""),
        author_id=str(item.get("authorId") or user.get("userId") or uid),
        author_face=str(user.get("userImg") or ""),
        play_count=_to_int(item.get("viewCount")),
        like_count=_to_int(item.get("likeCount")),
        comment_count=_to_int(item.get("commentCount")),
        share_count=_to_int(item.get("shareCount")),
        favorite_count=_to_int(item.get("stowCount")),
        duration=_to_int(item.get("playDuration")) // 1000,
        cover_url=_cover(item),
        video_url=f"https://www.acfun.cn/v/ac{ac_id}",
        publish_time=_ms_to_str(item.get("createTime") or item.get("time")),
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
        m = USER_URL_RE.search(url or "")
        if not m:
            raise ValueError("不是 AcFun 主页链接（应形如 https://www.acfun.cn/u/550551）")
        uid = m.group(1)
        want = max(1, count)
        ck = _cookie()
        headers = {
            "User-Agent": UA,
            "Referer": f"https://www.acfun.cn/u/{uid}",
            "Accept": "application/json, text/plain, */*",
            "X-Requested-With": "XMLHttpRequest",
        }
        if ck:
            headers["Cookie"] = ck
        out, cursor, seen = [], "", set()
        stop_check = kwargs.get("stop_check")
        with httpx.Client(timeout=20, follow_redirects=True) as cli:
            for page in range(200):
                if stop_check is not None and stop_check():
                    break
                params = {"pcursor": cursor} if cursor else {}
                resp = cli.get(API.format(uid=uid), params=params, headers=headers)
                if resp.status_code != 200:
                    raise RuntimeError(f"AcFun 接口失败（HTTP {resp.status_code}）")
                data = resp.json()
                if data.get("result") not in (0, None):
                    raise RuntimeError(f"AcFun 接口返回异常：{data.get('error_msg') or data.get('result')}")
                feeds = data.get("feedList") or []
                if not feeds:
                    break
                for item in feeds:
                    info = _item_to_info(item, uid)
                    if info and info.video_id not in seen:
                        seen.add(info.video_id)
                        out.append(info)
                        if len(out) >= want:
                            return out
                nxt = str(data.get("pcursor") or "")
                if not nxt or nxt == cursor:
                    break
                cursor = nxt
        return out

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
