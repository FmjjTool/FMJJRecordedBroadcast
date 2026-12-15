"""网易云音乐乐迷团统计适配器（L4，Qt-free）。

只读两个固定 EAPI 接口，不写任何平台数据：
1. ``/eapi/community/artist/fans/info?artistId=<歌手ID>``：从 ``archiveActionUrl``
   解析乐迷团 ``groupId``；
2. ``/eapi/social/fansgroup/bff/detail/get?groupId=<乐迷团ID>``：读取乐迷团公开
   统计（成员数、活跃成员、本周新增、今日播放歌曲 UV、今日发布笔记 UV）。

登录信息由 L3 用例从统一认证管理层读取后传入；本模块不读写凭据文件，不保存或
记录请求头、请求体与响应原文。今日播放歌曲 UV / 今日发布笔记 UV 为每日 0 点重置
的计数器，未登录时平台返回 0。错误统一为 ``FansGroupError``，消息不含凭据与路径。
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urlsplit

_HOST = "interface3.music.163.com"
_ARTIST_FANS_PATH = "/eapi/community/artist/fans/info"
_GROUP_DETAIL_PATH = "/eapi/social/fansgroup/bff/detail/get"
_ARTIST_ID = re.compile(r"[1-9][0-9]{0,18}")
_GROUP_ID = re.compile(r"[1-9][0-9]{0,18}")
_MAX_ID = 2**63 - 1
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_NAME_CHARS = 200
_TIMEOUT = (10, 20)
_RETRIES = 3
_ALLOWED_ARTIST_HOSTS = frozenset({"music.163.com", "y.music.163.com"})
_KNOWN_ARTIST_NAMES = {"封茗囧菌": "12172529"}
DEFAULT_ARTIST_NAME = "封茗囧菌"
_SCHEMA_VERSION = 1


class FansGroupError(Exception):
    """平台只读查询失败；code 为错误分类，消息面向用户且不含凭据。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _invalid_input() -> FansGroupError:
    return FansGroupError("invalid_input", "请输入网易云歌手 ID、歌手主页链接或歌手名「封茗囧菌」")


def _parse_artist_digits(value: str) -> str:
    value = value.strip()
    if _ARTIST_ID.fullmatch(value) and int(value) <= _MAX_ID:
        return value
    raise _invalid_input()


def parse_artist_id(text) -> str:
    """接受纯数字歌手 ID 或 music.163.com / y.music.163.com 歌手主页链接。"""
    if type(text) is not str:
        raise _invalid_input()
    value = text.strip()
    if (not value or len(value) > 512
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise _invalid_input()
    if _ARTIST_ID.fullmatch(value):
        return _parse_artist_digits(value)
    if value in _KNOWN_ARTIST_NAMES:
        return _KNOWN_ARTIST_NAMES[value]
    try:
        parts = urlsplit(value)
        port = parts.port
    except (TypeError, ValueError):
        raise _invalid_input() from None
    host = (parts.hostname or "").lower()
    if (parts.scheme not in ("https", "http") or host not in _ALLOWED_ARTIST_HOSTS
            or parts.username is not None or parts.password is not None
            or port not in (None, 443 if parts.scheme == "https" else 80)):
        raise _invalid_input()
    query_parts = [parts.query]
    fragment = parts.fragment
    if "?" in fragment:
        query_parts.append(fragment.split("?", 1)[1])
    # 只接受歌手主页路由，避免把专辑/歌单等其它页面的 id 误当歌手 ID。
    route_segments = [seg for seg in (parts.path or "").split("/") if seg]
    route_segments += [seg for seg in fragment.split("?", 1)[0].split("/") if seg]
    if "artist" not in route_segments:
        raise _invalid_input()
    for query in query_parts:
        if not query:
            continue
        for candidate in parse_qs(query).get("id") or []:
            if type(candidate) is str and _ARTIST_ID.fullmatch(candidate.strip()):
                return _parse_artist_digits(candidate)
    raise _invalid_input()


def _check_cancel(is_cancelled) -> None:
    if is_cancelled is not None and is_cancelled():
        raise FansGroupError("cancelled", "已取消")


def _response_json(session, path: str, query: dict, cookie: str, is_cancelled,
                   timeout) -> dict:
    """向固定主机发送 EAPI 只读请求，校验 TLS、重定向、大小与 JSON 结构。"""
    from netease.music_api import APIConstants, CryptoUtils

    url = f"https://{_HOST}{path}?{urlencode(query)}"
    try:
        params = CryptoUtils.encrypt_params(url, query)
    except Exception:
        raise FansGroupError("unsupported", "网易云接口暂不可用") from None
    headers = {
        "User-Agent": APIConstants.USER_AGENT,
        "Referer": "https://music.163.com/",
        "Accept": "application/json",
    }
    if cookie:
        headers["Cookie"] = cookie
    cookies = {"os": "pc", "appver": "2.10.2.200154",
               "osver": "Windows 10", "deviceId": "pyncm!"}
    request_timeout = _TIMEOUT if timeout is None else timeout
    if (type(request_timeout) not in (int, float) or not 1 <= request_timeout <= 60):
        request_timeout = _TIMEOUT

    last_network_error = False
    for attempt in range(_RETRIES):
        _check_cancel(is_cancelled)
        response = None
        try:
            response = session.post(
                url, data={"params": params}, headers=headers, cookies=cookies,
                timeout=request_timeout, allow_redirects=False, stream=True,
                verify=True)
            status = response.status_code
            if 300 <= status < 400:
                raise FansGroupError("blocked", "平台返回了重定向，已拒绝继续请求")
            if status in (401, 403):
                raise FansGroupError("auth_required", "网易云登录状态无效或已过期，请重新登录后再试")
            if status == 429:
                raise FansGroupError("rate_limited", "请求过于频繁，请稍后再试")
            if status >= 500:
                last_network_error = True
                if attempt < _RETRIES - 1:
                    time.sleep(2 ** attempt)
                    continue
                raise FansGroupError("network", "网络异常，请检查网络或代理后重试")
            if status != 200:
                raise FansGroupError("blocked", "平台暂时拒绝访问，请稍后再试")
            content_type = str(response.headers.get("Content-Type") or "").lower()
            if "application/json" not in content_type:
                raise FansGroupError("parse_changed", "乐迷团接口返回格式已变化，暂无法读取统计")
            declared = response.headers.get("Content-Length")
            if declared is not None:
                declared = str(declared).strip()
                if not declared.isdecimal() or int(declared) > _MAX_RESPONSE_BYTES:
                    raise FansGroupError("parse_changed", "乐迷团接口返回内容超出安全上限")
            body = bytearray()
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                    raise FansGroupError("parse_changed", "乐迷团接口返回内容超出安全上限")
                body.extend(chunk)
            try:
                data = json.loads(bytes(body).decode("utf-8-sig"))
            except (UnicodeError, ValueError):
                raise FansGroupError("parse_changed", "乐迷团接口返回格式已变化，暂无法读取统计") from None
            if not isinstance(data, dict) or type(data.get("code")) is not int:
                raise FansGroupError("parse_changed", "乐迷团接口返回格式已变化，暂无法读取统计")
            code = data["code"]
            if code in (301, 302, 401, 403):
                raise FansGroupError("auth_required", "网易云登录状态无效或已过期，请重新登录后再试")
            if code in (400, 404, -404):
                raise FansGroupError("not_found", "未找到该歌手或乐迷团")
            if code in (405, 429):
                raise FansGroupError("rate_limited", "请求过于频繁，请稍后再试")
            if code != 200:
                raise FansGroupError("blocked", "平台暂时拒绝访问，请稍后再试")
            return data
        except FansGroupError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一映射，不泄露响应/请求细节
            name = type(exc).__name__
            if name in ("SSLError", "CertificateError") or "ssl" in name.lower():
                raise FansGroupError("tls", "网易云接口证书校验失败，已停止请求") from None
            last_network_error = True
            if attempt < _RETRIES - 1:
                _check_cancel(is_cancelled)
                time.sleep(2 ** attempt)
                continue
            raise FansGroupError("network", "网络异常，请检查网络或代理后重试") from None
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
    if last_network_error:
        raise FansGroupError("network", "网络异常，请检查网络或代理后重试")
    raise FansGroupError("network", "网络异常，请检查网络或代理后重试")


def _safe_text(value, label: str, *, required: bool = True, limit: int = _MAX_NAME_CHARS) -> str:
    if value is None:
        if required:
            raise FansGroupError("parse_changed", "乐迷团接口返回格式已变化，暂无法读取统计")
        return ""
    if type(value) is not str:
        raise FansGroupError("parse_changed", "乐迷团接口返回格式已变化，暂无法读取统计")
    value = value.strip()
    if (len(value) > limit
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or (required and not value)):
        raise FansGroupError("parse_changed", "乐迷团接口返回格式已变化，暂无法读取统计")
    return value


def _count(info: dict, key: str) -> int:
    value = info.get(key)
    if type(value) is not int or not 0 <= value <= (2**53 - 1):
        raise FansGroupError("parse_changed", "乐迷团接口返回格式已变化，暂无法读取统计")
    return value


def _extract_group_id(archive_url, artist_id: str) -> str:
    if type(archive_url) is not str or not archive_url or len(archive_url) > 4096:
        raise FansGroupError("not_found", "该歌手暂未开通乐迷团")
    try:
        parsed = urlsplit(archive_url)
        query = parse_qs(parsed.query)
    except (TypeError, ValueError):
        raise FansGroupError("parse_changed", "乐迷团接口返回格式已变化，暂无法读取统计") from None
    group_ids = query.get("groupId") or []
    if not group_ids:
        raise FansGroupError("not_found", "该歌手暂未开通乐迷团")
    group_id = str(group_ids[0]).strip()
    if not _GROUP_ID.fullmatch(group_id) or int(group_id) > _MAX_ID:
        raise FansGroupError("parse_changed", "乐迷团接口返回格式已变化，暂无法读取统计")
    artists = query.get("artistId")
    if artists and str(artists[0]).strip() != artist_id:
        raise FansGroupError("parse_changed", "乐迷团归属歌手与请求不一致，已停止读取")
    return group_id


def _parse_group_info(info: dict, artist_id: str, group_id: str) -> dict:
    if not isinstance(info, dict):
        raise FansGroupError("parse_changed", "乐迷团接口返回格式已变化，暂无法读取统计")
    returned_group = info.get("fansGroupId")
    if type(returned_group) not in (str, int) or str(returned_group).strip() != group_id:
        raise FansGroupError("parse_changed", "乐迷团接口返回格式已变化，暂无法读取统计")
    head_type = info.get("headIdType")
    head_id = info.get("headId")
    if head_type is not None and str(head_type) != "ARTIST_ID":
        raise FansGroupError("parse_changed", "乐迷团接口返回格式已变化，暂无法读取统计")
    if head_type == "ARTIST_ID" and str(head_id).strip() != artist_id:
        raise FansGroupError("parse_changed", "乐迷团归属歌手与请求不一致，已停止读取")
    return {
        "artist": {
            "artist_id": artist_id,
            "name": _safe_text(info.get("artistName"), "artistName"),
        },
        "group": {
            "group_id": group_id,
            "name": _safe_text(info.get("fansGroupName"), "fansGroupName"),
            "fans_nameplate": _safe_text(info.get("fansNameplate"), "fansNameplate",
                                         required=False, limit=40),
            "brief": _safe_text(info.get("brief"), "brief", required=False, limit=300),
        },
        "stats": {
            "total_members": _count(info, "totalMembersCount"),
            "active_members": _count(info, "activeMembersCount"),
            "new_members_week": _count(info, "newMembersThisWeekCount"),
            "played_song_uv": _count(info, "playedSongUvCount"),
            "fans_note_uv": _count(info, "fansNoteUvCount"),
        },
    }


def fetch_fans_group(artist_id, *, cookie: str = "", timeout=None,
                     session=None, is_cancelled=None) -> dict:
    """读取一个歌手乐迷团的统计，返回规范化快照 DTO（不含凭据）。"""
    artist_id = parse_artist_id(artist_id)
    if type(cookie) is not str:
        cookie = ""
    cookie = cookie.strip()
    if any(ord(char) < 32 or ord(char) == 127 for char in cookie):
        raise FansGroupError("auth_required", "网易云登录状态无效或已过期，请重新登录后再试")
    if is_cancelled is not None and not callable(is_cancelled):
        raise FansGroupError("invalid_input", "取消参数无效")
    owned_session = None
    if session is None:
        import requests
        owned_session = requests.Session()
        owned_session.trust_env = True
        session = owned_session
    try:
        _check_cancel(is_cancelled)
        artist_data = _response_json(
            session, _ARTIST_FANS_PATH, {"artistId": artist_id}, cookie,
            is_cancelled, timeout)
        _check_cancel(is_cancelled)
        group_id = _extract_group_id(
            (artist_data.get("data") or {}).get("archiveActionUrl")
            if isinstance(artist_data.get("data"), dict) else None, artist_id)
        detail = _response_json(
            session, _GROUP_DETAIL_PATH, {"groupId": group_id}, cookie,
            is_cancelled, timeout)
        _check_cancel(is_cancelled)
        detail_data = detail.get("data")
        if not isinstance(detail_data, dict):
            raise FansGroupError("parse_changed", "乐迷团接口返回格式已变化，暂无法读取统计")
        info = detail_data.get("fansGroupInfo")
        parsed = _parse_group_info(info, artist_id, group_id)
        now = datetime.now()
        return {
            "meta": {
                "platform": "netease_fans",
                "schema_version": _SCHEMA_VERSION,
                "artist_id": artist_id,
                "group_id": group_id,
                "fetched_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                "date": now.strftime("%Y-%m-%d"),
                "logged_in": bool(cookie),
            },
            "artist": parsed["artist"],
            "group": parsed["group"],
            "stats": parsed["stats"],
        }
    finally:
        if owned_session is not None:
            owned_session.close()
