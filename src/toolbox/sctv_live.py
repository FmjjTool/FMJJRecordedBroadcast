# -*- coding: utf-8 -*-
"""四川观察 H5 直播分享页适配（L4，无账户与配置读写）。

能力：精确识别 liveShare.html；匿名 HTTP 查询官方详情接口，区分预约/
直播/结束；只采用接口公开返回的 HLS/FLV 地址。每次重新解析时获取
当前地址，不把已失效的辅助抓流直链作为房间身份。无需浏览器或新增依赖。
限制：无弹幕；回放不自动录制；仅 ARTC、需登录或 DRM 的源明确失败，
不猜测替代地址、不绕过访问限制。媒体验证复用网页取流的公网/DRM门禁。
"""

from __future__ import annotations

import json
import re
import time
from urllib.parse import parse_qsl, urljoin, urlsplit

from toolbox import webpage_stream

_PAGE_HOSTS = frozenset({"kscgc.sctv.com", "kscgc.scgchc.com"})
_PAGE_PATH = "/sctv/h5/v7/liveShare.html"
_API_HOST = "gw.scgchc.com"
_API_ROOT = "https://gw.scgchc.com/app/v1/lives/"
_MAX_JSON_BYTES = 512 * 1024
_MAX_STREAMS = 60
_MEDIA_PATH = re.compile(r"\.(?:m3u8|flv)$", re.I)
_SAVED_MEDIA_PATH = re.compile(r"\.(?:m3u8|flv|ts)$", re.I)


class _SourceError(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def _page_id(value):
    raw = str(value or "").strip()
    if webpage_stream.parse_url(raw) != raw:
        return ""
    try:
        parts = urlsplit(raw)
        if (parts.hostname or "").lower() not in _PAGE_HOSTS:
            return ""
        if parts.path != _PAGE_PATH or parts.fragment:
            return ""
        if parts.port not in (None, 443 if parts.scheme == "https" else 80):
            return ""
        ids = [v for k, v in parse_qsl(parts.query, keep_blank_values=True) if k == "id"]
    except ValueError:
        return ""
    if len(ids) != 1 or not re.fullmatch(r"[1-9][0-9]{0,19}", ids[0]):
        return ""
    return ids[0]


def source_page(room, referer=""):
    """返回规范分享页；兼容旧直链 + 原分享页 Referer，不修改保存配置。"""
    live_id = _page_id(room)
    if not live_id:
        raw = str(room or "").strip()
        if webpage_stream._media_url(raw) != raw:
            return ""
        if not _SAVED_MEDIA_PATH.search(urlsplit(raw).path):
            return ""
        live_id = _page_id(referer)
    return ("https://kscgc.sctv.com%s?id=%s" % (_PAGE_PATH, live_id)
            if live_id else "")


def _result(**fields):
    info = {"live": False, "status": None, "title": "", "name": "四川观察",
            "online": 0, "cover": "", "stream": "", "quality": "",
            "quality_key": "", "qualities": {}, "is_hls": False,
            "headers": {}, "error": ""}
    info.update(fields)
    return info


def _text(value, limit=120):
    if not isinstance(value, str):
        return ""
    return re.sub(r"[\x00-\x1f\x7f]", " ", value).strip()[:limit]


def _read_detail(live_id, headers, host_ok, transport):
    import httpx

    current = _API_ROOT + live_id
    check = host_ok or webpage_stream._default_host_ok
    cache = {}
    options = {"trust_env": False, "follow_redirects": False, "timeout": 8.0}
    if transport is not None:
        options["transport"] = transport
    deadline = time.monotonic() + 12.0
    with httpx.Client(**options) as client:
        for hop in range(4):
            if time.monotonic() >= deadline:
                raise _SourceError("NetworkError", "四川观察状态接口请求超时")
            parts = urlsplit(current)
            if (webpage_stream._media_url(current) != current
                    or parts.scheme != "https" or parts.hostname != _API_HOST
                    or parts.port not in (None, 443)
                    or parts.path != "/app/v1/lives/" + live_id
                    or parts.query or parts.fragment
                    or not webpage_stream._host_allowed(
                        _API_HOST, parts.port, check, cache)):
                raise _SourceError("Blocked", "四川观察状态接口目标校验失败")
            # 响应 Set-Cookie 仅在临时客户端内存中；下一跳仍显式清空。
            client.cookies.clear()
            with client.stream("GET", current, headers=headers) as response:
                status = response.status_code
                if status in (301, 302, 303, 307, 308):
                    location = response.headers.get("location") or ""
                    if not location or hop >= 3:
                        raise _SourceError("Blocked", "四川观察状态接口重定向异常")
                    current = urljoin(current, location)
                    continue
                if status in (401, 403):
                    kind = "AuthRequired" if status == 401 else "Blocked"
                    raise _SourceError(kind, "四川观察状态接口暂时拒绝访问")
                if status == 429:
                    raise _SourceError("RateLimited", "四川观察请求过于频繁，请稍后再试")
                if status != 200:
                    raise _SourceError("NetworkError", "四川观察状态接口请求失败")
                ctype = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if ctype != "application/json" and not ctype.endswith("+json"):
                    raise _SourceError("ParseChanged", "四川观察状态接口返回格式已变化")
                body = bytearray()
                for chunk in response.iter_bytes():
                    if time.monotonic() >= deadline:
                        raise _SourceError("NetworkError", "四川观察状态接口请求超时")
                    body.extend(chunk)
                    if len(body) > _MAX_JSON_BYTES:
                        raise _SourceError("ParseChanged", "四川观察状态接口响应超出限制")
                try:
                    payload = json.loads(bytes(body))
                except (ValueError, UnicodeError):
                    raise _SourceError("ParseChanged", "四川观察状态接口内容无法解析") from None
                return payload
    raise _SourceError("NetworkError", "四川观察状态接口请求失败")


def fetch(page_url, quality="", *, host_ok=None, transport=None, status_only=False):
    """查询当前状态和新流地址；错误返回未知状态，避免误判下播。"""
    live_id = _page_id(page_url)
    if not live_id:
        return _result(error_kind="Unsupported", error="无法识别四川观察直播分享地址")
    page_url = source_page(page_url)
    headers = webpage_stream.sanitize_headers({
        "Referer": page_url, "Origin": "https://kscgc.sctv.com",
        "User-Agent": webpage_stream.UA, "Accept-Language": "zh-CN,zh;q=0.9",
    })
    try:
        payload = _read_detail(live_id, headers, host_ok, transport)
        if not isinstance(payload, dict):
            raise _SourceError("ParseChanged", "四川观察状态接口结构已变化")
        code = payload.get("rs")
        if type(code) not in (int, str) or str(code) != "200":
            kind = {"401": "AuthRequired", "403": "Blocked",
                    "429": "RateLimited"}.get(str(code), "ParseChanged")
            raise _SourceError(kind, "四川观察状态接口未返回有效直播信息")
        detail = payload.get("data")
        if not isinstance(detail, dict) or str(detail.get("id")) != live_id:
            raise _SourceError("ParseChanged", "四川观察直播信息缺失或场次不匹配")
        state = detail.get("status")
        if type(state) not in (int, str) or str(state) not in ("0", "1", "2"):
            raise _SourceError("ParseChanged", "四川观察直播状态无法识别")
        anchor = detail.get("anchor")
        info = _result(
            title=_text(detail.get("title")),
            name=(_text(anchor.get("userName")) if isinstance(anchor, dict) else "") or "四川观察",
            cover=webpage_stream._media_url(detail.get("cover")) or "",
            scheduled_start=_text(detail.get("startTime"), 32),
        )
        if str(state) in ("0", "2"):
            # 预约/已结束，即使附带回放地址也不能当作正在直播。
            info.update(status=0)
            return info
        if status_only:
            info.update(live=True, status=1)
            return info
        streams = detail.get("stream")
        if not isinstance(streams, list) or len(streams) > _MAX_STREAMS:
            raise _SourceError("ParseChanged", "四川观察直播流信息结构已变化")
        candidates = {}
        for entry in streams:
            if not isinstance(entry, dict):
                continue
            url = webpage_stream._media_url(entry.get("address"))
            if url and _MEDIA_PATH.search(urlsplit(url).path):
                webpage_stream._record_candidate(candidates, url, headers)
        if not candidates:
            raise _SourceError("Unsupported", "四川观察已开播，暂未提供可录制的公开 HLS/FLV 地址")
        from toolbox.sctv_quality import SelectionError, select_stream
        try:
            selected = select_stream(
                candidates, headers, quality, host_ok=host_ok, transport=transport)
        except SelectionError as exc:
            raise _SourceError(exc.kind, str(exc)) from None
        info.update(live=True, status=1, headers=headers, **selected)
        return info
    except _SourceError as exc:
        return _result(error_kind=exc.kind, error=str(exc))
    except Exception:  # noqa: BLE001 - 网络/结构异常不得携带带签名地址或响应正文
        return _result(error_kind="NetworkError", error="四川观察直播信息读取失败，请稍后重试")


def fetch_status(page_url, *, host_ok=None, transport=None):
    """监控仅查询官方开关播状态，不读取媒体、不启动浏览器。"""
    return fetch(page_url, host_ok=host_ok, transport=transport, status_only=True)
