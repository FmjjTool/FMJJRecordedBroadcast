# -*- coding: utf-8 -*-
"""抖音直播真实数据抓取器（供 GUI 调用的后台模块）。

弹幕接入链路：
  1. room/enter 接口（web_rid 短号换 roomId）+ 主播信息
  2. im/fetch 接口（带 ttwid cookie）→ cursor / internalExt / pushServer
  3. Playwright 真实浏览器（真实指纹 + 真实 mssdk.js）→ frontierSign 生成有效签名
  4. WebSocket 连接（临时 ttwid + 统一账号提供的完整有效登录凭据，
     优先核验登录，明确失效或首次接入失败时回退一次游客并提示资料可能缺失）
     → 完整协议（ack + 心跳 hb）保持连接
  5. 解析 PushFrame → Response → Webcast* 消息（弹幕/礼物/进场/点赞/关注）
  6. WS 确认收到服务端推送后关闭匿名浏览器；账号仅在握手内存中使用

用法：
  fetcher = DouyinLiveFetcher(room_num, on_message=..., on_room_info=..., on_status=...)
  fetcher.start()
  # 收到数据时回调触发；fetcher.stop() 停止
"""

import time
import re
import json
import threading
import hashlib
import socket
import ssl
from collections import deque
from urllib.parse import parse_qs, urlsplit

import httpx

from toolbox import live_config_store
from toolbox.avatar_cache import checked_url
from toolbox.browser import launch as pw_launch
from toolbox.douyin_danmaku_transport import (
    checked_target as _checked_ws_target, cookie_fields as _ws_cookie_fields,
    open_socket as _open_danmaku_socket, new_websocket as _new_danmaku_websocket,
)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
SDK_VERSION = "1.0.14-beta.0"
DEFAULT_UNIQUE_ID = "7673531686768002601"

# 已知房间号 → roomId（稳定标识，room/enter 被风控时兜底）
KNOWN_ROOM_IDS = {
    "6096197105": "7673693264163261218",
    "310114857513": "7673480294665669411",
}

# Webcast 消息类型 → (中文名, 分类)
# 分类：chat 弹幕 / gift 礼物 / member 进场 / like 点赞 / social 关注 / other 日志
MSG_TYPES = {
    "RoomSnapshot": ("房间快照", "other"),
    "WebcastChatMessage": ("弹幕", "chat"),
    "WebcastGiftMessage": ("礼物", "gift"),
    "WebcastBindingGiftMessage": ("礼物", "gift"),
    "WebcastMemberMessage": ("进场", "member"),
    "WebcastLikeMessage": ("点赞", "like"),
    "WebcastSocialMessage": ("关注", "social"),
    "WebcastEmojiChatMessage": ("表情弹幕", "chat"),
    "WebcastRoomMessage": ("系统消息", "other"),
    "WebcastRoomIntroMessage": ("房间介绍", "other"),
    "WebcastRoomUserSeqMessage": ("在线人数", "other"),
    "WebcastInRoomBannerMessage": ("横幅", "other"),
    "WebcastRoomStatsMessage": ("直播数据", "other"),
    "WebcastRoomDataSyncMessage": ("数据同步", "other"),
    "WebcastRanklistHourEntranceMessage": ("小时榜", "other"),
    "WebcastFansclubMessage": ("粉丝团", "other"),
    "WebcastRoomRankMessage": ("排行榜", "other"),
    "WebcastHotChatMessage": ("热议", "other"),
    "WebcastLotteryDrawResultEventMessage": ("抽奖", "other"),
}


def stub_md5(room_id, unique_id):
    stub = (
        f"live_id=1,aid=6383,version_code=180800,webcast_sdk_version={SDK_VERSION},"
        f"room_id={room_id},sub_room_id=,sub_channel_id=,did_rule=3,"
        f"user_unique_id={unique_id},device_platform=web,device_type=,ac=,identity=audience"
    )
    return hashlib.md5(stub.encode()).hexdigest()


def _query_enter(info, c, web_rid, cookie_str, cache, cache_key, *,
                 cache_result=True, timeout=15):
    """调用 room/web/enter 解析房间信息写入 info；成功返回 True。"""
    import urllib.parse as up
    params = {
        "aid": "6383", "app_name": "douyin_web", "live_id": "1",
        "device_platform": "web", "language": "zh-CN", "browser_language": "zh-CN",
        "browser_platform": "Win32", "browser_name": "Mozilla",
        "browser_version": UA, "web_rid": web_rid,
    }
    url = "https://live.douyin.com/webcast/room/web/enter/?" + up.urlencode(params)
    r = c.get(url, headers={"User-Agent": UA, "Referer": f"https://live.douyin.com/{web_rid}", "Cookie": cookie_str},
              timeout=timeout, follow_redirects=False)
    if r.status_code != 200 or not r.text.strip():
        # HTTP 200 + 空包是抖音拒绝失效登录态的固定表现（同一请求去掉 sessionid 就能读到数据）
        if not r.text.strip():
            info["_empty_body"] = True
        info["error"] = f"room/enter 接口返回异常（可能被风控），状态 {r.status_code}"
        return False
    d = r.json()
    room = (d.get("data", {}).get("data") or [{}])[0]
    if room.get("id_str"):
        info["roomId"] = room["id_str"]
    owner = room.get("owner") if isinstance(room.get("owner"), dict) else {}
    if owner.get("nickname"):
        info["anchor"] = owner["nickname"]
    if room.get("title"):
        info["title"] = room["title"]
    if room.get("status") is not None:
        info["status"] = int(room["status"])
    _read_room_counts(info, room)
    # 封面 / 主播头像（弹幕姬左栏展示；web 端字段为 cover，兼容 cover_url）
    cover = room.get("cover") or room.get("cover_url") or {}
    if isinstance(cover, dict):
        cover = cover.get("url_list") or [""]
    cover_url = cover[0] if isinstance(cover, (list, tuple)) and cover else (cover or "")
    if cover_url:
        info["cover"] = cover_url
    avatar = owner.get("avatar_thumb") or {}
    if isinstance(avatar, dict):
        av_list = avatar.get("url_list") or []
        if av_list:
            info["avatar"] = av_list[0]
    # 直播流（清晰度 → FLV 拉流地址），供预览播放 / 录制
    _set_room_streams(info, room.get("stream_url"))
    # 更新缓存（roomId 是稳定标识，缓存起来供风控时兜底）
    if info.get("roomId"):
        if cache_result:
            cache[cache_key] = {
                "roomId": info["roomId"],
                "anchor": info.get("anchor", ""),
                "title": info.get("title", ""),
            }
            _save_room_cache({cache_key: cache[cache_key]})
        info.pop("error", None)
        return True
    # enter 业务失败（HTTP 200 但无房间数据）：房间不存在 / 内容不可查看（下播清除、
    # 被封禁等）——透传官方提示，避免「无错误也无房间」的静默失败；
    # 标记业务错误，让缓存兜底只在风控/网络故障时生效（内容不可看时用旧 roomId
    # 强连只会得到 WS 失败的困惑表现）
    info["error"] = (d.get("data") or {}).get("prompts") or \
        f"未获取到房间信息（直播间可能不存在或已结束，code={d.get('status_code')}）"
    info["_biz_error"] = True
    return False


_ttwid_cache = {"value": "", "ts": 0.0}   # 游客 ttwid 缓存（6 小时内复用，免每次访问首页）


def _ttwid_valid() -> bool:
    return bool(_ttwid_cache["value"]) and time.time() - _ttwid_cache["ts"] < 6 * 3600


def _merge_login_cookie(cookie_str: str, login_cookie: str) -> str:
    """把登录 Cookie 合并进会话 Cookie 串（不覆盖已有键）。"""
    if not login_cookie:
        return cookie_str
    have = {p.split("=", 1)[0].strip()
            for p in cookie_str.split(";") if "=" in p}
    extra = [p.strip() for p in login_cookie.split(";")
             if "=" in p and p.split("=", 1)[0].strip() not in have]
    return "; ".join([cookie_str] + extra) if extra else cookie_str


def _ssr_room(page_text):
    """从直播间页面 SSR 数据里取出 roomStore.roomInfo.room 对象。

    页面里是转义过的 JSON（\\" 形式），且同一页会出现多处 roomStore
    （前几处 roomInfo 为空对象），所以逐处尝试取第一个带房间数据的。
    """
    room, page_text = _structured_page_room(page_text)
    if room:
        return room
    pos = 0
    while True:
        i = page_text.find("roomStore", pos)
        if i < 0:
            return {}
        pos = i + len("roomStore")
        room = _ssr_room_at(page_text[max(0, i - 200):i + 400000])
        if room:
            return room


def _current_payload_room(data):
    """只认 roomStore.roomInfo.room，推荐房间不能成为当前直播间。"""
    pending = [data]
    for _ in range(10000):
        if not pending:
            break
        node = pending.pop()
        if isinstance(node, dict):
            store = _json_dict(node.get("roomStore"))
            room = _json_dict(_json_dict(store.get("roomInfo")).get("room"))
            if room.get("id_str"):
                return room
            pending.extend(value for key, value in reversed(list(node.items()))
                           if key != "similar_rooms" and isinstance(value, (dict, list)))
        elif isinstance(node, list):
            pending.extend(reversed(node))
    return {}


def _structured_page_room(page_text):
    """完整解码 React Flight / RENDER_DATA，保留内部流 JSON 的转义。"""
    import html
    import re
    from urllib.parse import unquote
    rooms = []
    count = 0

    def decode(match, flight):
        nonlocal count
        count += 1
        if count <= 128:
            try:
                if flight:
                    payload = json.loads(match[1])
                    chunks = [payload] + payload.splitlines()[:64]
                else:
                    chunks = [unquote(html.unescape(match[1]))]
                for chunk in chunks:
                    if flight:
                        chunk = re.sub(r"^[0-9a-fA-F]+:", "", chunk, count=1)
                    try:
                        room = _current_payload_room(json.loads(chunk))
                    except (ValueError, TypeError, RecursionError):
                        continue
                    if room:
                        rooms.append(room)
                        break
            except (ValueError, TypeError, AttributeError, RecursionError):
                pass
        # 已结构化的块不交给文本兜底，避免兜底误选其中的 similar_rooms。
        return ""

    flight_pattern = r'self\.__pace_f\.push\(\s*\[\s*1\s*,\s*("(?:\\.|[^"\\])*")\s*\]\s*\)'
    remaining = re.sub(flight_pattern, lambda match: decode(match, True), page_text)
    render_pattern = r"<script\b[^>]*\bid\s*=\s*[\"']RENDER_DATA[\"'][^>]*>(.*?)</script>"
    remaining = re.sub(render_pattern, lambda match: decode(match, False), remaining, flags=re.I | re.S)
    return (rooms[0] if rooms else {}), remaining


def _ssr_room_at(raw):
    """把一处 roomStore 片段还原成 room dict；取不到返回 {}。"""
    # 原生 JSON 先直接解析，避免误解开 stream_data 内部仍需保留的转义。
    for seg in (raw, raw.replace('\\"', '"')):
        room = _ssr_room_json(seg)
        if room:
            return room
    return {}


def _ssr_room_json(seg):
    j = seg.find('"roomInfo"')
    if j < 0:
        return {}
    k = seg.find('"room":', j)
    start = seg.find("{", k if k >= 0 else j)
    if start < 0:
        return {}
    depth = 0
    in_str = False
    esc = False
    for pos in range(start, min(len(seg), start + 300000)):
        ch = seg[pos]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    room = json.loads(seg[start:pos + 1])
                except Exception:
                    return {}
                return room if isinstance(room, dict) and room.get("id_str") else {}
    return {}


def _page_room_state(room_num, cookie_str="", *, timeout=15):
    """页面兜底：从直播间页面 SSR 读房间状态/标题/在线/流地址。

    对应参考实现（FMJJLiveMonitorAndRecorder）的 RENDER_DATA / 页面解析兜底，
    用于 room/enter 被风控返回 200 空包时仍能判断开播状态。
    """
    try:
        r = httpx.get("https://live.douyin.com/%s" % room_num,
                      headers={"User-Agent": UA, "Cookie": cookie_str or "",
                               "Referer": "https://live.douyin.com/"},
                      timeout=timeout, follow_redirects=False)
    except Exception:
        return {}
    if r.status_code != 200:
        return {}
    room = _ssr_room(r.text or "")
    if not room:
        return {}
    out = {}
    if room.get("id_str"):
        out["roomId"] = str(room["id_str"])
    if room.get("status") is not None:
        try:
            out["status"] = int(room["status"])
        except (ValueError, TypeError, OverflowError):
            return {}
    if room.get("title"):
        out["title"] = room["title"]
    owner = room.get("owner") or {}
    if isinstance(owner, dict) and owner.get("nickname"):
        out["anchor"] = owner["nickname"]
    _read_room_counts(out, room)
    _set_room_streams(out, room.get("stream_url"))
    return out


def room_id_kind(value):
    """抖音输入类型判定。

    - room_id：17 位以上纯数字（直播间真实 ID，如 7710257134692633395）
    - web_rid：8~16 位纯数字（live.douyin.com/ 后面那段短号）
    - other：链接/抖音号等，交给上层解析
    """
    s = str(value or "").strip()
    if not s.isdigit():
        return "other"
    if len(s) >= 17:
        return "room_id"
    if len(s) >= 8:
        return "web_rid"
    return "other"


def _fetch_by_room_id(room_id):
    """用 19 位直播间 ID 取房间信息（reflow 接口，游客可用、无需登录）。

    room/enter 只认 web_rid，抖音分享面板给的是 19 位房间 ID，
    这里走 amemv 的 reflow 接口，status/title/主播/各档直链都能拿到。
    """
    try:
        r = httpx.get(
            "https://webcast.amemv.com/webcast/room/reflow/info/"
            "?type_id=0&live_id=1&app_id=1128&room_id=%s" % room_id,
            headers={"User-Agent": UA, "Referer": "https://live.douyin.com/"},
            timeout=15, follow_redirects=True)
        if r.status_code != 200:
            return {}
        d = r.json()
    except Exception:
        return {}
    room = _json_dict(_json_dict(d).get("data")).get("room") or {}
    if not isinstance(room, dict) or not room:
        return {}
    out = {"roomId": str(room.get("id_str") or room_id)}
    if room.get("status") is not None:
        try:
            out["status"] = int(room["status"])
        except (ValueError, TypeError, OverflowError):
            return {}
    if room.get("title"):
        out["title"] = room["title"]
    owner = room.get("owner") or {}
    if isinstance(owner, dict) and owner.get("nickname"):
        out["anchor"] = owner["nickname"]
    _read_room_counts(out, room)
    cover = room.get("cover") or {}
    if isinstance(cover, dict):
        urls = cover.get("url_list") or []
        if urls:
            out["cover"] = urls[0]
    _set_room_streams(out, room.get("stream_url"))
    return out


def _recording_cookie(cookie):
    """仅当次请求的原画偏好，不改统一账户中保存的凭据。"""
    # 参考 LiveMonitorAndRecorder bd567d3 的录制质量请求约定。
    names = {"live_local_quality", "webcast_local_quality"}
    parts = [part.strip() for part in cookie.split(";")
             if "=" in part and part.split("=", 1)[0].strip() not in names]
    return "; ".join(parts + [f"{name}=or4" for name in sorted(names)])


def _recording_room_info(room_num, login_cookie, cache):
    """录制专用：登录态优先，失败后匿名；额外请求有界且不污染主结果。"""
    info = {"roomNum": room_num, "uniqueId": DEFAULT_UNIQUE_ID}

    def read_page(cookie="", timeout=5):
        try:
            return _page_room_state(room_num, _recording_cookie(cookie), timeout=timeout)
        except Exception:
            return {}

    page = None
    if room_id_kind(room_num) == "room_id":
        # reflow 属于 amemv，不发送抖音登录态；长号先用抖音页面尝试。
        if login_cookie:
            page = read_page(login_cookie, 15)
            if str(page.get("roomId")) == str(room_num):
                info.update(page)
                info["login_used"] = True
        if (not info.get("roomId") or info.get("status") is None
                or (info.get("status") == 2 and not info.get("streams"))):
            try:
                public = _fetch_by_room_id(room_num)
            except Exception:
                public = {}
            if str(public.get("roomId")) == str(room_num):
                info.update(public)
                info.pop("login_used", None)
                if login_cookie:
                    info["login_note"] = "登录态取流不可用，本次已回退游客态"
        if page is None and info.get("status") == 2:
            page = read_page()
            _merge_room_streams(info, page)
    else:
        with httpx.Client(headers={"User-Agent": UA, "Referer": "https://live.douyin.com/"},
                          follow_redirects=False) as c:
            if _ttwid_valid():
                c.cookies.set("ttwid", _ttwid_cache["value"], domain=".douyin.com")
            else:
                try:
                    c.get(f"https://live.douyin.com/{room_num}", timeout=15)
                    ttwid = c.cookies.get("ttwid") or ""
                    if ttwid:
                        _ttwid_cache.update(value=ttwid, ts=time.time())
                except Exception:
                    pass
            # 匿名回退使用登录请求前的游客快照，不混入响应里新增的账号票据。
            public_cookie = "; ".join(f"{k}={v}" for k, v in c.cookies.items())

            def enter(cookie, timeout):
                out = {}
                try:
                    _query_enter(out, c, room_num, _recording_cookie(cookie), cache, room_num,
                                 cache_result=False, timeout=timeout)
                except Exception as error:
                    out["error"] = room_request_error(error)
                return out

            result = enter(_merge_login_cookie(public_cookie, login_cookie), 15)
            used_login = bool(login_cookie)
            # 明确的业务拒绝/已下播是有效状态，不能用其它来源覆盖。
            if (login_cookie and not result.get("_biz_error")
                    and (not result.get("roomId") or result.get("status") is None
                         or (result.get("status") == 2 and not result.get("streams")))):
                guest = enter(public_cookie, 5)
                if (guest.get("_biz_error") or not result.get("roomId")
                        or str(result["roomId"]) == str(guest.get("roomId"))):
                    result = guest
                used_login = False
                info["login_note"] = "登录态取流不可用，本次已回退游客态"
            info.update(result)
            if used_login and info.get("roomId"):
                info["login_used"] = True
            if (not info.get("_biz_error")
                    and (info.get("status") == 2 or not info.get("roomId"))):
                page = read_page(_merge_login_cookie(public_cookie, login_cookie if used_login else ""))
                if info.get("roomId"):
                    _merge_room_streams(info, page)
                elif page.get("roomId"):
                    info.update(page)
                    info["from_page"] = True
                    if used_login:
                        info["login_used"] = True
                    info.pop("error", None)
    if info.get("roomId") and not info.get("_biz_error"):
        cache[room_num] = {"roomId": info["roomId"], "anchor": info.get("anchor", ""),
                           "title": info.get("title", "")}
        _save_room_cache({room_num: cache[room_num]})
    elif not info.get("error"):
        info["error"] = "未获取到抖音房间信息，请稍后重试"
    info.pop("_empty_body", None)
    info.pop("_biz_error", None)
    return info


def room_request_error(error, stage="房间状态查询"):
    """只返回固定阶段和原因，不把异常中的地址、签名或请求头带入日志。"""
    if stage not in {"直播间页面", "房间状态查询", "直播间请求"}:
        stage = "直播间请求"
    chain, seen = [], set()
    for _ in range(8):
        if not isinstance(error, BaseException) or id(error) in seen:
            break
        seen.add(id(error))
        chain.append(error)
        error = error.__cause__ or error.__context__
    messages = " ".join(str(item)[:2048].lower() for item in chain)

    def is_kind(*classes):
        return any(isinstance(item, classes) for item in chain)

    if is_kind(ssl.SSLCertVerificationError) or "certificate_verify_failed" in messages:
        reason = "TLS 证书校验失败"
    elif "handshake" in messages and ("timed out" in messages or "timeout" in messages):
        reason = "TLS 握手超时"
    elif is_kind(httpx.ReadTimeout) or "read operation timed out" in messages:
        reason = "响应读取超时"
    elif is_kind(httpx.ConnectTimeout):
        reason = "连接超时"
    elif is_kind(httpx.WriteTimeout):
        reason = "请求发送超时"
    elif is_kind(httpx.PoolTimeout):
        reason = "等待可用连接超时"
    elif is_kind(httpx.TimeoutException, TimeoutError):
        reason = "请求超时"
    elif is_kind(socket.gaierror):
        reason = "域名解析失败"
    elif is_kind(ssl.SSLError):
        reason = "TLS 连接失败"
    elif is_kind(httpx.ConnectError, ConnectionError):
        reason = "连接失败"
    else:
        reason = "请求失败，未取得有效响应"
    return stage + "：" + reason


def fetch_room_info(room_num, login=True, *, best_quality=False):
    """通过 room/enter 接口拿房间信息 + 主播信息。

    login=True 可使用统一管理的登录态（建连/录制用，一次性）；
    login=False 游客态（统计采集/开播监控等高频循环用，不占用账号）。
    best_quality=True 仅供录制：登录优先、失败匿名，并补全同房间 SDK/页面候选流。

    输入可以是 web_rid 短号，也可以是 19 位长号（新格式 web_rid 本身就是长号）。
    """
    info = {"roomNum": room_num, "uniqueId": DEFAULT_UNIQUE_ID}
    cache = _load_room_cache()
    cached = cache.get(room_num, {})
    login_cookie = _get_douyin_cookie() if login else ""
    if best_quality and login:
        return _recording_room_info(room_num, login_cookie, cache)

    # 19 位直播间 ID（抖音分享面板给的房间号）走 reflow 接口，room/enter 不认这种号
    if room_id_kind(room_num) == "room_id":
        by_id = _fetch_by_room_id(room_num)
        if by_id:
            info.update(by_id)
            cache[room_num] = {"roomId": by_id["roomId"],
                               "anchor": by_id.get("anchor", ""),
                               "title": by_id.get("title", "")}
            _save_room_cache({room_num: cache[room_num]})
            return info
        info["error"] = "房间不存在或已结束（19 位房间 ID 读取失败）"
        return info

    request_stage = "直播间请求"
    try:
        with httpx.Client(headers={"User-Agent": UA, "Referer": "https://live.douyin.com/"}, follow_redirects=True) as c:
            def _session_cookies(extra_login: str) -> str:
                cs = "; ".join(f"{k}={v}" for k, v in c.cookies.items())
                return _merge_login_cookie(cs, extra_login)

            # 游客 ttwid 缓存命中：跳过首页访问（实测省 ~1s；enter 失败再回源刷新）
            used_cache = False
            if _ttwid_valid():
                c.cookies.set("ttwid", _ttwid_cache["value"], domain=".douyin.com")
                used_cache = True
            else:
                request_stage = "直播间页面"
                c.get(f"https://live.douyin.com/{room_num}", timeout=15)
                ttwid = c.cookies.get("ttwid") or ""
                if ttwid:
                    _ttwid_cache["value"] = ttwid
                    _ttwid_cache["ts"] = time.time()
            # 游客态优先：room/enter 带 sessionid 时抖音会对非浏览器请求回 200 空包
            # （2026-11 实测，登录态刷新后依旧），游客态反而能读到完整数据且含原画直链
            request_stage = "房间状态查询"
            ok = _query_enter(info, c, room_num, _session_cookies(""), cache, room_num)
            if not ok and used_cache:
                # 缓存的 ttwid 可能已失效：回源刷新一次再试
                c.cookies.delete("ttwid", domain=".douyin.com")
                try:
                    request_stage = "直播间页面"
                    c.get(f"https://live.douyin.com/{room_num}", timeout=15)
                    ttwid = c.cookies.get("ttwid") or ""
                    if ttwid:
                        _ttwid_cache["value"] = ttwid
                        _ttwid_cache["ts"] = time.time()
                    request_stage = "房间状态查询"
                    ok = _query_enter(info, c, room_num, _session_cookies(""), cache, room_num)
                except Exception:
                    pass
            if not ok and login_cookie and not info.get("_biz_error"):
                # 游客态读不到（需要登录的房间）时再带上登录态试一次；
                # 用独立 dict 收结果，被空包拒绝也不污染游客态的 error
                with_login = {}
                request_stage = "房间状态查询"
                ok2 = _query_enter(with_login, c, room_num,
                                   _session_cookies(login_cookie), cache, room_num)
                if ok2:
                    info.update(with_login)
                    info["login_used"] = True
                elif with_login.get("_empty_body"):
                    info["login_note"] = "抖音拒绝了带登录态的请求（200 空包），本次按游客态读取"
            if not ok and not info.get("roomId") and not info.get("_biz_error"):
                # enter 兜底：直播间页面 SSR（roomStore）里也有房间状态/标题/在线
                request_stage = "直播间页面"
                page = _page_room_state(room_num, _session_cookies(login_cookie))
                if page:
                    info.update(page)
                    info["from_page"] = True
                    if page.get("roomId"):
                        cache[room_num] = {"roomId": page["roomId"],
                                           "anchor": page.get("anchor", ""),
                                           "title": page.get("title", "")}
                        _save_room_cache({room_num: cache[room_num]})
                        info.pop("error", None)
    except Exception as e:
        info["error"] = room_request_error(e, request_stage)
    info.pop("_empty_body", None)
    # 缓存兜底：room/enter 失败（被风控/网络故障）时，用缓存的 roomId 继续连接；
    # 业务错误（内容不可查看/房间不存在）不兜底
    if (not info.get("roomId") and not info.get("_biz_error")
            and cached.get("roomId")):
        info["roomId"] = cached["roomId"]
        info["anchor"] = cached.get("anchor", "")
        info["title"] = cached.get("title", "")
        info["from_cache"] = True
    # 内置映射兜底：缓存也没有时，用已知 roomId
    if (not info.get("roomId") and not info.get("_biz_error")
            and room_num in KNOWN_ROOM_IDS):
        info["roomId"] = KNOWN_ROOM_IDS[room_num]
        info["from_cache"] = True
    info.pop("_biz_error", None)
    return info


def _load_room_cache():
    return live_config_store.load_rooms("douyin")


def _save_room_cache(entries):
    return live_config_store.update_rooms("douyin", entries)


# ==================== 设置存储 ====================
DEFAULT_SETTINGS = {
    "monitor_interval": 30,     # 开播监控检测间隔（秒，供「开播监控」用）
    "stats_interval": 1,        # 统计数据采集间隔（秒）
    "poll_interval": 60,        # 轮询间隔（秒）
    "save_danmaku": False,      # 保存弹幕到文件
    "save_stats": True,         # 保存统计数据（默认勾选）
    "keep_scroll": True,        # 保持滚动（强制最新）
    "dark_mode": True,          # 深色模式
    "last_room": "582775732015",  # 默认房号
    "poll_enabled": True,       # 轮询开关（顶栏）
    "mode": "danmaku_only",     # 弹幕方式：默认仅弹幕
    "auto_save_danmaku": True,  # 自动导出回放包
}


def load_settings():
    data = live_config_store.load_settings("douyin")
    # 保留旧版默认值变更规则。标记写入后尊重用户手动设置的保存统计开关。
    if not data.get("_cfg_v1"):
        data.pop("save_stats", None)
        data["_cfg_v1"] = True
    return {**DEFAULT_SETTINGS, **data}


def _login_state_path():
    """抖音登录态（playwright storage_state）文件路径。"""
    try:
        from toolbox.config_manager import get_config_dir
        return get_config_dir() / "douyin_login_state.json"
    except Exception:
        from pathlib import Path
        return Path(__file__).resolve().parent.parent.parent / "config" / "douyin_login_state.json"


def _get_douyin_cookie():
    """复用主程序的抖音 Cookie（config/cookies.json，由 Cookie 管理登录保存）。"""
    try:
        from auth import get_cookie
        return get_cookie("douyin")
    except Exception:
        return ""


def _verify_douyin_login(cookie, cancelled):
    """复用统一账号的只读平台核验；未知与明确失效分开，不保存响应票据。"""
    try:
        from multi_downloader import UA_PC, _douyin_abogus
        from platforms.douyin_posts_http import PostsSession
        with PostsSession(cookie, user_agent=UA_PC, cancelled=cancelled,
                          signer=_douyin_abogus) as session:
            result = session.login_status()
        return result.get("ok") if type(result) is dict else None
    except Exception:
        return None


class _DanmakuAccountChanged(RuntimeError):
    pass


class _DanmakuNoPush(RuntimeError):
    pass


def _json_dict(value):
    # 上游 stream_data / sdk_params 有单层或双重 JSON 字符串两种返回。
    for _ in range(2):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


def _positive_int(value):
    try:
        return max(0, int(value)) if not isinstance(value, bool) else 0
    except (ValueError, TypeError, OverflowError):
        return 0


_VIDEO_CODECS = {"avc": "h264", "avc1": "h264", "h264": "h264", "h.264": "h264",
                 "h265": "hevc", "h.265": "hevc", "hevc": "hevc", "hvc1": "hevc",
                 "av01": "av1", "av1": "av1", "vp9": "vp9"}


def _stream_metadata(value):
    """只保留声明值中的有限数值和已知编码。各字段独立，尺寸必须成对。"""
    params = _json_dict(value)
    params = {**params, **_json_dict(params.get("sdk_params"))}
    out = {}
    resolution = params.get("resolution")
    match = (re.fullmatch(r"\s*(\d{1,5})\s*[xX×]\s*(\d{1,5})\s*", resolution)
             if isinstance(resolution, str) else None)
    width = _positive_int(match[1] if match else params.get("width"))
    height = _positive_int(match[2] if match else params.get("height"))
    if 0 < width <= 16384 and 0 < height <= 16384:
        out.update(width=width, height=height)
    bitrate = _positive_int(params.get("vbitrate") or params.get("v_bit_rate") or params.get("bitrate"))
    if 0 < bitrate <= 1_000_000_000:
        out["bitrate"] = bitrate
    fps = params.get("fps") or params.get("v_fps")
    try:
        if not isinstance(fps, bool) and 0 < float(fps) <= 240:
            out["fps"] = round(float(fps), 3)
    except (TypeError, ValueError, OverflowError):
        pass
    codec = params.get("VCodec") or params.get("v_codec") or params.get("codec")
    if isinstance(codec, str) and codec.strip().lower() in _VIDEO_CODECS:
        out["codec"] = _VIDEO_CODECS[codec.strip().lower()]
    return out


def _quality_options(pull, name):
    """只使用当前 pull 中精确匹配 sdk_key 的声明，遇到多来源歧义不借值。"""
    options = _json_dict(pull.get("options"))
    rows = options.get("qualities")
    rows = rows[:64] if isinstance(rows, list) else []
    matches = [_stream_metadata(row) for row in rows if isinstance(row, dict)
               and row.get("sdk_key") == name]
    if matches:
        return matches[0] if all(item == matches[0] for item in matches) else {}
    default = _json_dict(options.get("default_quality"))
    return _stream_metadata(default) if default.get("sdk_key") == name else {}


def _better_stream(current, candidate):
    """仅在元数据可比较时择优；不同编码的码率不能直接比较。"""
    current, candidate = _json_dict(current), _json_dict(candidate)
    area = _positive_int(current.get("width")) * _positive_int(current.get("height"))
    new_area = _positive_int(candidate.get("width")) * _positive_int(candidate.get("height"))
    if area and new_area and area != new_area:
        return new_area > area
    if not area or not new_area:
        return False
    fps, new_fps = current.get("fps"), candidate.get("fps")
    if fps and new_fps and fps != new_fps:
        return new_fps > fps
    codec = current.get("codec")
    rate, new_rate = _positive_int(current.get("bitrate")), _positive_int(candidate.get("bitrate"))
    return bool(codec and codec == candidate.get("codec") and rate and new_rate > rate)


def _valid_stream(value):
    return isinstance(value, str) and value.strip().startswith(("https://", "http://"))


def _add_stream(streams, metadata, key, url, candidate):
    if key not in streams or _better_stream(metadata.get(key), candidate):
        streams[key], metadata[key] = url, candidate
    elif streams[key] == url:
        # 同一条 URL 的补充元数据可用于跨档比较；已知字段保持稳定。
        metadata[key] = {**candidate, **metadata.get(key, {})}


def _extract_core_streams(stream_url, metadata=None):
    """合并新版 SDK 与旧版 pull_data 中的原画/蓝光 FLV。

    新版质量树在 stream_data.data，旧版在根下。档位名不能保证实际尺寸；
    同档重复源仅在尺寸或同编码码率可比较时替换，未知时保留先到的源。
    """
    stream_url = _json_dict(stream_url)
    outs, meta = {}, {}
    sdk = _json_dict(stream_url.get("live_core_sdk_data"))
    for parent in (sdk, stream_url):
        pull = _json_dict(parent.get("pull_data"))
        data = _json_dict(pull.get("stream_data"))
        data = _json_dict(data.get("data")) or data
        for key, name in (("_origin", "origin"), ("_md", "md")):
            main = _json_dict(_json_dict(data.get(name)).get("main"))
            flv = main.get("flv")
            if not _valid_stream(flv):
                continue
            candidate = {**_quality_options(pull, name), **_stream_metadata(main)}
            _add_stream(outs, meta, key, flv.strip(), candidate)
    if metadata is not None:
        metadata.update(meta)
    return outs


def _set_room_streams(info, stream_url):
    stream_url = _json_dict(stream_url)
    meta = {}
    streams = _extract_core_streams(stream_url, meta)
    params = _json_dict(stream_url.get("flv_pull_url_params"))
    for key, url in _json_dict(stream_url.get("flv_pull_url")).items():
        if (not _valid_stream(url) or not isinstance(key, str)
                or not re.fullmatch(r"[A-Za-z0-9_]{1,32}", key) or key == "best_verified"):
            continue
        candidate = _stream_metadata(params.get(key))
        _add_stream(streams, meta, key, url.strip(), candidate)
    if streams:
        info["streams"] = streams
        info["stream_meta"] = meta
    if _valid_stream(stream_url.get("hls_pull_url")):
        info["hls"] = stream_url["hls_pull_url"]


def _merge_room_streams(info, candidate):
    """补流不能改变当前房间、直播状态或已确认的有效来源。"""
    if (not info.get("roomId") or str(info["roomId"]) != str(candidate.get("roomId"))
            or info.get("status") != 2 or candidate.get("status") != 2):
        return
    streams = info.setdefault("streams", {})
    meta = info.setdefault("stream_meta", {})
    for key, url in candidate.get("streams", {}).items():
        candidate_meta = candidate.get("stream_meta", {}).get(key, {})
        if _valid_stream(url):
            _add_stream(streams, meta, key, url, candidate_meta)


def _parse_cookie_str(cookie_str, domain):
    """把 'name1=v1; name2=v2' 字符串解析为 playwright add_cookies 格式。"""
    cookies = []
    for part in cookie_str.split(";"):
        part = part.strip()
        if "=" in part:
            name, _, value = part.partition("=")
            name = name.strip()
            if name:
                cookies.append({"name": name, "value": value.strip(), "domain": domain, "path": "/"})
    return cookies


def save_settings(s):
    live_config_store.save_settings("douyin", s)


def check_live_status(room_num):
    """检测直播间是否在直播（游客态，不占用 Cookie）。返回 (是否直播中, info)。"""
    info = fetch_room_info(room_num, login=False)
    return info.get("status") == 2, info


def _danmaku_dir(*, room=None, create=True, realtime=False):
    """回放、统计与实时日志按平台/主播并入直播录制目录，路径不可用时拒绝另选位置。"""
    from toolbox.live_record import live_danmaku_dir
    return live_danmaku_dir("douyin", room, create=create, realtime=realtime)


def append_stats_file(room_num, stats_line):
    from toolbox.danmaku_output import append_stats
    return append_stats(_danmaku_dir, room_num, stats_line)


class StatsCollector:
    """统计数据采集器：定时调用 room/enter 拿最新 stats，通过回调推送。"""

    def __init__(self, room_num, interval, on_stats=None):
        self.room_num = room_num
        self.interval = max(1, int(interval))
        self.on_stats = on_stats
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.is_set():
            try:
                info = fetch_room_info(self.room_num, login=False)
                if self.on_stats:
                    try:
                        self.on_stats(info)
                    except Exception:
                        pass
            except Exception:
                pass
            self._stop.wait(self.interval)


class LiveMonitor:
    """开播监控：定时检测直播状态，状态变化时回调。"""

    def __init__(self, room_num, interval=30, on_change=None):
        self.room_num = room_num
        self.interval = max(10, int(interval))
        self.on_change = on_change  # (is_live, info) -> None
        self._stop = threading.Event()
        self._thread = None
        self._last = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.is_set():
            try:
                is_live, info = check_live_status(self.room_num)
                if self._last is None or is_live != self._last:
                    self._last = is_live
                    if self.on_change:
                        try:
                            self.on_change(is_live, info)
                        except Exception:
                            pass
            except Exception:
                pass
            self._stop.wait(self.interval)


# ============ 浏览器端 JS（过风控 + 拿 WS 连接参数，随即关浏览器释放 Cookie） ============
_PREP_JS = r"""
async (args) => {
  const roomId = args.roomId, uniqueId = args.uniqueId, md5hex = args.md5hex;
  const out = {};
  const UA = navigator.userAgent;

  function makeReader(b){let p=0;return{varint(){let r=0n,s=0n;while(true){const x=b[p++];r|=BigInt(x&0x7f)<<s;if(!(x&0x80))break;s+=7n;}return r;},str(l){const s=new TextDecoder().decode(b.slice(p,p+l));p+=l;return s;},take(l){const s=b.slice(p,p+l);p+=l;return s;},skip(n){p+=n;},get pos(){return p;}};}
  function decodeResponse(b){const r=makeReader(b);let needAck=false,cursor=null,internalExt=null;const messages=[];
    while(r.pos<b.length){const tag=Number(r.varint());const f=tag>>3,w=tag&7;
      if(w===0){const v=r.varint();if(f===9)needAck=(v===1n);}
      else if(w===2){const l=Number(r.varint());if(f===1){messages.push(b.slice(r.pos,r.pos+l));r.skip(l);}else if(f===2)cursor=r.str(l);else if(f===5)internalExt=r.str(l);else r.skip(l);}
      else if(w===1)r.skip(8);else if(w===5)r.skip(4);else break;}
    return{needAck,cursor,internalExt,messages};}

  out.signature = window.byted_acrawler.frontierSign({'X-MS-STUB':md5hex})['X-Bogus'];

  const msToken = Array.from({length:184},()=> 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'[Math.floor(Math.random()*64)]).join('');
  const params = new URLSearchParams({aid:'6383',app_name:'douyin_web',browser_language:'zh-CN',browser_name:'Mozilla',browser_online:'true',browser_platform:'Win32',browser_version:UA,cookie_enabled:'true',cursor:'',device_id:'',device_platform:'web',did_rule:'3',endpoint:'live_pc',fetch_rule:'1',identity:'audience',insert_task_id:'',internal_ext:'',last_rtt:'0',live_id:'1',live_reason:'',need_persist_msg_count:'15',resp_content_type:'protobuf',screen_height:screen.height,screen_width:screen.width,support_wrds:'1',tz_name:'Asia/Shanghai',version_code:'180800',msToken:msToken,room_id:roomId,user_unique_id:uniqueId,live_pc:roomId,a_bogus:'00000000'});
  let cursor=null,internalExt=null,pushServer=null;
  try{
    const resp=await fetch('/webcast/im/fetch/?'+params.toString(),{credentials:'include'});
    const buf=new Uint8Array(await resp.arrayBuffer());
    const res=decodeResponse(buf);
    cursor=res.cursor;internalExt=res.internalExt;
    const r2=makeReader(buf);
    while(r2.pos<buf.length){const tag=Number(r2.varint());const f=tag>>3,w=tag&7;
      if(w===2){const l=Number(r2.varint());if(f===10)pushServer=r2.str(l);else r2.skip(l);}
      else if(w===0)r2.varint();else if(w===1)r2.skip(8);else if(w===5)r2.skip(4);else break;}
  }catch(e){out.error='imfetch:'+e.message;}

  if(!cursor||!internalExt||!pushServer||!out.signature){out.result='missing';return out;}
  out.cursor=cursor;
  out.internalExt=internalExt;
  out.pushServer=pushServer;
  out.screenHeight=screen.height;
  out.screenWidth=screen.width;
  return out;
}
"""


# ==================== Python 端 protobuf 编解码（WS 弹幕消息） ====================
# 浏览器准备连接参数与临时 ttwid；完整有效账号只在 Python 的受控握手中使用。
# WS 确认收流后关闭匿名浏览器，不读取或保存浏览器登录快照。

import gzip as _gzip
import io as _io
import re as _re


_MAX_PUSH_BYTES = 4 * 1024 * 1024
_MAX_PUSH_PAYLOAD = 8 * 1024 * 1024


class _Reader:
    """protobuf 流式读取器（对应 JS makeReader）。"""

    __slots__ = ("b", "p")

    def __init__(self, b):
        self.b = b
        self.p = 0

    def varint(self):
        r = 0
        s = 0
        while True:
            x = self.b[self.p]
            self.p += 1
            r |= (x & 0x7F) << s
            if not (x & 0x80):
                break
            s += 7
            if s >= 70:
                raise ValueError("弹幕字段长度无效")
        return r

    def str_(self, length):
        return self.take(length).decode("utf-8", errors="replace")

    def take(self, length):
        start = self.p
        self.skip(length)
        return bytes(self.b[start:self.p])

    def skip(self, n):
        if n < 0 or n > len(self.b) - self.p:
            raise ValueError("弹幕字段不完整")
        self.p += n

    @property
    def pos(self):
        return self.p


def _enc_varint(n):
    a = []
    while n > 0x7F:
        a.append((n & 0x7F) | 0x80)
        n >>= 7
    a.append(n)
    return bytes(a)


def _enc_push_frame(payload_type="", payload=b"", log_id=None):
    """编码 PushFrame（心跳 hb / 应答 ack），字段号与 JS encPushFrame 一致。"""
    parts = []
    if payload_type:
        s = payload_type.encode()
        parts.append(b"\x3a" + _enc_varint(len(s)) + s)   # field 7 LEN
    if payload:
        parts.append(b"\x42" + _enc_varint(len(payload)) + payload)  # field 8 LEN
    if log_id:
        parts.append(b"\x10" + _enc_varint(log_id))       # field 2 VARINT
    return b"".join(parts)


def _heartbeat():
    return _enc_push_frame(payload_type="hb")


def _ack_msg(ext, log_id):
    return _enc_push_frame(payload_type="ack", payload=(ext or "").encode(), log_id=log_id)


def decode_push_frame(b):
    """解码 PushFrame → {logId, payloadType, payload, headers}。"""
    r = _Reader(b)
    log_id = None
    payload_type = None
    payload = None
    headers = {}
    while r.pos < len(b):
        tag = r.varint()
        f, w = tag >> 3, tag & 7
        if w == 0:
            v = r.varint()
            if f == 2:
                log_id = v
        elif w == 2:
            l = r.varint()
            if f == 5:  # headers map<str,str>
                end = r.pos + l
                if end > len(b):
                    raise ValueError("弹幕帧头不完整")
                key = val = None
                while r.pos < end:
                    t2 = r.varint()
                    f2, w2 = t2 >> 3, t2 & 7
                    if w2 != 2:
                        raise ValueError("弹幕帧头字段无效")
                    l2 = r.varint()
                    if l2 > end - r.pos:
                        raise ValueError("弹幕帧头字段不完整")
                    if f2 == 1:
                        key = r.str_(l2)
                    elif f2 == 2:
                        val = r.str_(l2)
                    else:
                        r.skip(l2)
                if key is not None:
                    headers[key] = val or ""
            elif f == 7:
                payload_type = r.str_(l)
            elif f == 8:
                payload = r.take(l)
            else:
                r.skip(l)
        elif w == 1:
            r.skip(8)
        elif w == 5:
            r.skip(4)
        else:
            break
    return {"logId": log_id, "payloadType": payload_type, "payload": payload, "headers": headers}


def decode_response(b):
    """进房响应和推送共用同一套长度、条数和完整性检查。"""
    if not isinstance(b, bytes) or not b or len(b) > _MAX_PUSH_PAYLOAD:
        raise ValueError("弹幕响应无效或过大")
    r = _Reader(b)
    need_ack = False
    cursor = internal_ext = push_server = None
    messages = []
    while r.pos < len(b):
        tag = r.varint()
        f, w = tag >> 3, tag & 7
        if w == 0:
            v = r.varint()
            if f == 9:
                need_ack = (v == 1)
        elif w == 2:
            l = r.varint()
            if f == 1:
                if len(messages) >= 4096:
                    raise ValueError("弹幕推送消息过多或不完整")
                messages.append(r.take(l))
            elif f == 2:
                cursor = r.str_(l)
            elif f == 5:
                internal_ext = r.str_(l)
            elif f == 10:
                push_server = r.str_(l)
            else:
                r.skip(l)
        elif w == 1:
            r.skip(8)
        elif w == 5:
            r.skip(4)
        else:
            raise ValueError("弹幕响应字段无效")
        if not f:
            raise ValueError("弹幕响应字段无效")
    return {"needAck": need_ack, "cursor": cursor, "internalExt": internal_ext,
            "pushServer": push_server, "messages": messages}


def _parse_user(b, *, with_avatar=False):
    """User → nickname（field 3）；with_avatar 时同时取头像缩略图（field 9）。"""
    r = _Reader(b)
    nickname, avatar = "", ""
    while r.pos < len(b):
        tag = r.varint()
        f, w = tag >> 3, tag & 7
        if w == 2:
            l = r.varint()
            if f == 3 and not nickname:
                nickname = r.str_(l)
                if not with_avatar:
                    return nickname
            elif f == 9 and with_avatar and not avatar:
                data = r.take(min(l, 8192))
                if l > 8192:
                    r.skip(l - 8192)
                try:
                    avatar = _parse_image_url(data, allowed=checked_url) or ""
                except (IndexError, ValueError):
                    pass  # 可选头像损坏仍保留昵称和消息
            else:
                r.skip(l)
        elif w == 0:
            r.varint()
        elif w == 1:
            r.skip(8)
        elif w == 5:
            r.skip(4)
        else:
            break
    if with_avatar:
        return nickname or None, avatar
    return nickname or None


def _parse_gift(b):
    """GiftStruct → name(16)/diamondCount(12)/image(1)。
    字段号参考 dycast 项目 src/core/model.ts（历史抓包依据）：
    f4=duration(特效时长ms) f5=id f9=forFansclub(bool) f11=type
    f12=diamondCount(抖币价) f14=primaryEffectId f16=name。"""
    r = _Reader(b)
    name = price = icon = None
    while r.pos < len(b):
        tag = r.varint()
        f, w = tag >> 3, tag & 7
        if w == 0:
            v = r.varint()
            if f == 12:
                price = v
        elif w == 2:
            l = r.varint()
            if f == 16:
                name = r.str_(l)
            elif f == 1:
                icon = _parse_image_url(r.take(l))
            else:
                r.skip(l)
        elif w == 1:
            r.skip(8)
        elif w == 5:
            r.skip(4)
        else:
            break
    return {"name": name, "price": price, "icon": icon}


_IMG_URL_RE = _re.compile(r"https?://[^\s\"'\\]{8,400}")


def _scan_image_urls(b, depth=0):
    """兜底：在嵌套 protobuf 里找图片 URL（VIP 表情等非标准片段结构）。
    仅认 douyinstatic/webcastcdn 域或图片扩展名，防二进制误报。"""
    if depth > 3 or not isinstance(b, (bytes, bytearray)):
        return []
    urls = []
    try:
        r = _Reader(b)
    except Exception:
        return urls
    while r.pos < len(r.b):
        try:
            tag = r.varint()
        except Exception:
            break
        f, w = tag >> 3, tag & 7
        if w == 2:
            try:
                l = r.varint()
                d = r.take(l)
            except Exception:
                break
            if len(d) < 8:
                continue
            printable = sum(32 <= c < 127 for c in d) / len(d)
            if printable > 0.9:
                s = d.decode("utf-8", errors="replace")
                for u in _IMG_URL_RE.findall(s):
                    low = u.lower()
                    if ("webcastcdn" in low or "douyinstatic" in low
                            or low.endswith((".png", ".gif", ".webp", ".jpg", ".jpeg"))):
                        urls.append(u)
            else:
                urls.extend(_scan_image_urls(d, depth + 1))
        elif w == 0:
            try:
                r.varint()
            except Exception:
                break
        elif w == 1:
            r.skip(8)
        elif w == 5:
            r.skip(4)
        else:
            break
    return urls


def _parse_image_url(b, *, allowed=None):
    """Image 结构 → URL。兼容两种布局：
    f1=纯 URL 字符串（ChatMessage 表情片段）；f1=嵌套消息{repeated f1=url_list
    双镜像, f2=uri, f5=颜色}（EmojiChat/VIP 表情）。返回首个 http URL 或 None。"""
    r = _Reader(b)
    while r.pos < len(b):
        try:
            tag = r.varint()
        except Exception:
            return None
        f, w = tag >> 3, tag & 7
        if w == 2:
            try:
                l = r.varint()
                d = r.take(l)
            except Exception:
                return None
            if f != 1:
                continue
            s = d.decode("utf-8", errors="replace")
            if s.startswith("http"):
                if allowed is None or allowed(s):
                    return s
                continue  # 首个镜像不可用时尝试同一图片的下一地址
            # f1 是嵌套 Image（url_list）：再进一层取 repeated f1
            r2 = _Reader(d)
            while r2.pos < len(d):
                try:
                    t2 = r2.varint()
                except Exception:
                    break
                f2, w2 = t2 >> 3, t2 & 7
                if w2 == 2:
                    try:
                        l2 = r2.varint()
                        d2 = r2.take(l2)
                    except Exception:
                        break
                    if f2 == 1:
                        s2 = d2.decode("utf-8", errors="replace")
                        if s2.startswith("http") and (allowed is None or allowed(s2)):
                            return s2
                elif w2 == 0:
                    r2.varint()
                elif w2 == 1:
                    r2.skip(8)
                elif w2 == 5:
                    r2.skip(4)
                else:
                    break
        elif w == 0:
            try:
                r.varint()
            except Exception:
                return None
        elif w == 1:
            r.skip(8)
        elif w == 5:
            r.skip(4)
        else:
            return None
    return None


def _parse_pieces(b):
    """Text.pieces(4)：[{type:1 text stringValue=11} | {type:2 emoji imageValue=25→image=1}]。"""
    r = _Reader(b)
    out = []
    while r.pos < len(b):
        tag = r.varint()
        f, w = tag >> 3, tag & 7
        if w == 2:
            l = r.varint()
            d = r.take(l)
            if f == 4:
                pr = _Reader(d)
                ptype = None
                sval = None
                img = None
                while pr.pos < len(d):
                    t2 = pr.varint()
                    f2, w2 = t2 >> 3, t2 & 7
                    if w2 == 0:
                        v = pr.varint()
                        if f2 == 1:
                            ptype = v
                    elif w2 == 2:
                        l2 = pr.varint()
                        if f2 == 11:
                            sval = pr.str_(l2)
                        elif f2 == 25:
                            imgb = pr.take(l2)
                            u = _parse_image_url(imgb)
                            if u:
                                img = u
                        else:
                            pr.skip(l2)
                    elif w2 == 1:
                        pr.skip(8)
                    elif w2 == 5:
                        pr.skip(4)
                    else:
                        break
                if img:
                    out.append({"type": 2, "url": img, "text": sval or ""})
                elif sval is not None:
                    out.append({"type": 1, "text": sval})
                else:
                    # 非标准片段兜底（VIP 表情等）：扫嵌套结构里的图片 URL
                    for u in _scan_image_urls(d)[:2]:
                        out.append({"type": 2, "url": u, "text": ""})
        elif w == 0:
            r.varint()
        elif w == 1:
            r.skip(8)
        elif w == 5:
            r.skip(4)
        else:
            break
    return out


def _parse_text(b):
    """Text → defaultPattern（field 2，礼物显示名）。"""
    r = _Reader(b)
    while r.pos < len(b):
        tag = r.varint()
        f, w = tag >> 3, tag & 7
        if w == 2:
            l = r.varint()
            if f == 2:
                return r.str_(l)
            r.skip(l)
        elif w == 0:
            r.varint()
        elif w == 1:
            r.skip(8)
        elif w == 5:
            r.skip(4)
        else:
            break
    return None


def _parse_tray_info(b):
    """GiftTrayInfo → trayDisplayText.defaultPattern（field 1 → Text field 2）。"""
    r = _Reader(b)
    while r.pos < len(b):
        tag = r.varint()
        f, w = tag >> 3, tag & 7
        if w == 2:
            l = r.varint()
            d = r.take(l)
            if f == 1:
                s = _parse_text(d)
                if s:
                    return s
        elif w == 0:
            r.varint()
        elif w == 1:
            r.skip(8)
        elif w == 5:
            r.skip(4)
        else:
            break
    return None


_NOISE_RE = _re.compile(
    r"荣誉等级|粉丝团等级|级勋章|勋章|人气开场|重庆|中部|新星|万粉团|多阶段任务|tier_icon|"
    r"default_selector|is_current|desc|icon_src|selector|直播已结束|http|douyinpic|\.com|\.png|"
    r"\.jpg|\.webp|\.mp4|\.jpeg|\.gif|current|target|status|already|light_current|a_type_roof_text|"
    r"pro_conf|reward_list|小时榜|挑战榜|人气榜")
_CN_PHRASE_RE = _re.compile(r"[\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9_\s]{3,60}")
_TAIL_JUNK_RE = _re.compile(r'["\x2C:;\\]+$')

_USER_FIELD_MAP = {
    "WebcastGiftMessage": 7,
    "WebcastBindingGiftMessage": 7,
    "WebcastLikeMessage": 5,
    "WebcastChatMessage": 2,
    "WebcastMemberMessage": 2,
    "WebcastSocialMessage": 2,
    "WebcastEmojiChatMessage": 2,
}

# 按礼物处理的消息类型（GiftMessage 同构：f5/f6=数量 f7=user f15=GiftStruct）
_GIFT_TYPES = ("WebcastGiftMessage", "WebcastBindingGiftMessage")

# 会员/粉丝团类礼物的兜底抖币价。
# 背景：点亮粉丝团、粉丝团灯牌这类「会员加入」动作在网页端推送的 GiftStruct 里
# diamondCount 常缺失（f12=0），打赏榜价值算出来是 0，被排到 150 名之后，
# 表现就是「会员加入没计入打赏榜」。官方最低档 1 抖币，按 1 兜底；
# 有真实价格时永远用真实价格（下面的逻辑只在 price<=0 时才套用）。
_FANSCLUB_PRICE_FALLBACK = 1
_FANSCLUB_NAME_RE = _re.compile(
    r"粉丝团|灯牌|点亮|会员|守护|团票|续费|入团|团卡|粉丝牌|粉丝徽章|贵族|会员卡")


def _clean_gift_name(s):
    """把托盘文案洗成纯礼物名。

    trayDisplayText 常是「送出了点亮粉丝团 x1」「送出 粉丝团灯牌 ×3」这种整句，
    直接当 giftName 会让打赏榜按「送出了点亮粉丝团 x1」分组，同款礼物被拆成
    多个 key（同一个人反复送就永远累计不起来）。这里只保留礼物名本身。
    """
    if not s:
        return ""
    t = str(s).strip()
    t = _re.sub(r"^送出了?\s*", "", t)
    t = _re.sub(r"\s*[x×]\s*\d+\s*$", "", t)
    return t.strip()


def _gift_price_or_fallback(name, price):
    """礼物抖币价：有真实价用真实价；会员/粉丝团类缺失时按最低档兜底。"""
    try:
        p = int(price or 0)
    except (TypeError, ValueError):
        p = 0
    if p > 0:
        return p
    if name and _FANSCLUB_NAME_RE.search(str(name)):
        return _FANSCLUB_PRICE_FALLBACK
    return p


_BANNER_TYPE_NAMES = {
    "fans": "粉丝团", "ai_gift": "AI 礼物", "tier": "周榜任务", "activity": "活动",
    "gift": "礼物", "rank": "榜单", "task": "任务", "subscribe": "订阅", "vip": "会员",
    "qixi": "七夕", "flow": "充能",
}

_BANNER_TASK_NAMES = {"gift_task": "礼物任务", "quota_task": "额度任务",
                      "anchor_gift_task": "主播礼物任务"}

_TASK_STATUS_NAMES = {0: "未开始", 1: "进行中", 2: "已完成", 3: "已结束"}


def _banner_fans_summary(node):
    """粉丝团榜横幅：p_*_hrank/drank.foot.extra.selectors=分组（如"百万粉团"）。"""
    outs = []
    for k, sub in node.items():
        if not isinstance(sub, dict):
            continue
        core = sub.get(k) or {}
        if not isinstance(core, dict):
            continue
        extra = ((core.get("foot") or {}).get("extra") or {})
        sel = [s for s in (extra.get("selectors") or []) if isinstance(s, str)]
        if sel:
            period = "日榜" if "drank" in k else "时榜"
            outs.append(f"{sel[0]}{period}")
    return outs


def _banner_flow_summary(node):
    """充能类运行横幅：banner_detail.role2views.*.banners[].basic_props（title/desc）。"""
    bd = node.get("banner_detail") or {}
    outs = []
    for rv in (bd.get("role2views") or {}).values():
        if not isinstance(rv, dict):
            continue
        for bn in rv.get("banners") or []:
            bp = (bn or {}).get("basic_props") or {}
            title = (bp.get("title") or [""])[0]
            desc = (bp.get("desc") or [""])[0]
            if title or desc:
                outs.append(" ".join(x for x in (title, desc) if x))
    return outs


def _banner_task_summary(node):
    """任务型横幅节点：遍历 *_task.task_items 提取「任务名 状态 进度」摘要。"""
    outs = []
    for k, sub in node.items():
        if not isinstance(sub, dict) or "task_items" not in sub:
            continue
        cname = sub.get("component_name") or k
        label = _BANNER_TASK_NAMES.get(cname, _BANNER_TYPE_NAMES.get(cname, cname))
        bits = []
        for item in sub.get("task_items") or []:
            st_name = _TASK_STATUS_NAMES.get(item.get("status"), "")
            conds = []
            for ph in item.get("phases") or []:
                for c in ph.get("conditions") or []:
                    tgt = c.get("target")
                    if tgt:
                        conds.append(f"{c.get('current') or 0}/{tgt}")
            if st_name:
                bits.append(f"{st_name} {' '.join(conds)}".strip())
        if bits:
            outs.append(f"{label}：{'；'.join(bits)}")
    return outs


def _parse_banner_json(raw):
    """横幅 f2 字段是完整 JSON（活动配置树）。提取人类可读的完整描述：
    活动型→标题/副标题/规则/状态；任务型→gift_task 等进度摘要。失败返回 None。"""
    try:
        data = json.loads(raw)
    except Exception:
        return None
    outs = []
    for key, node in data.items():
        if not isinstance(node, dict):
            continue
        # key 形如 "25v_7_fans" → 取末段语义名映射为中文
        short = key.rsplit("_", 1)[-1] if "_" in key else key
        label = _BANNER_TYPE_NAMES.get(short, short)
        title = node.get("title") or node.get("name") or ""
        sub = node.get("subtitle") or node.get("desc") or node.get("description") or ""
        # 进度/状态类字段
        parts = [p for p in (title, sub) if p]
        status = node.get("status")
        if isinstance(status, dict):
            nm = status.get("Name") or status.get("name")
            if nm:
                parts.append(f"[{nm}]")
        # _extra.step 是运行状态，_extra 里常有 rule 文本
        extra = node.get("_extra") or {}
        if isinstance(extra, dict):
            rule = extra.get("rule") or extra.get("text") or ""
            if rule and len(str(rule)) < 150:
                parts.append(str(rule))
        # 任务型横幅（无 title，进度藏在 *_task.task_items.conditions）
        if not parts:
            parts = _banner_task_summary(node)
            if not parts:
                parts = _banner_fans_summary(node)
            if not parts:
                parts = _banner_flow_summary(node)
            if not parts and isinstance(extra, dict):
                nm = (extra.get("step") or {}).get("Name")
                if nm:
                    parts.append(f"[{nm}]")
        if parts:
            outs.append(f"{label}·{' | '.join(str(p) for p in parts)}")
    return "；".join(outs) if outs else None


def _exact_room_count(key, value):
    if type(value) is str and _re.fullmatch(r"[0-9]{1,19}|[0-9]{1,3}(?:,[0-9]{3}){1,6}", value):
        value = int(value.replace(",", ""))
    limit = 1_000_000_000 if key == "online" else 2**63 - 1
    return value if type(value) is int and 0 <= value <= limit else None


def _short_count(value):
    return (type(value) is str and len(value) <= 16
            and _re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[万亿]\+?|\+)", value))


def _read_room_counts(info, room):
    """三种进房路径优先采用精确计数。缩略值只用于显示，不挡住其它有效字段。"""
    stats = room.get("stats") if isinstance(room.get("stats"), dict) else {}
    owner = room.get("owner") if isinstance(room.get("owner"), dict) else {}
    candidates = {
        "online": (room.get("user_count"), stats.get("user_count"), stats.get("user_count_str")),
        "fans": (owner.get("follower_count"), owner.get("followers"), stats.get("follower_count")),
        "total_viewers": (stats.get("total_user"), stats.get("total_user_count"), stats.get("total_user_str")),
        "like_count": (stats.get("like_count"), stats.get("like_count_str")),
    }
    for key, values in candidates.items():
        display = None
        for value in values:
            count = _exact_room_count(key, value)
            if count is not None:
                info[key] = f"{count:,}"
                break
            if not display and _short_count(value):
                display = value
        else:
            if display:
                info[key] = display


def _room_snapshot(info):
    """只取本次直播的计数，缩略显示值独立保存，不用缓存补人数。"""
    if info.get("status") != 2 or info.get("from_cache"):
        return {}
    counts = {}
    for key, field in (("online", "roomTotal"), ("total_viewers", "roomTotalUser"),
                       ("like_count", "likeTotal"), ("fans", "followCount")):
        value = info.get(key)
        count = _exact_room_count(key, value)
        if count is not None:
            counts[field] = count
        elif _short_count(value):
            counts[field + "Str"] = value
    return {"type": "RoomSnapshot", "source": "room", **counts} if counts else {}


def _common_clock(data):
    """只取 Common 的消息号和生成时间。可选字段异常不影响正文。"""
    r = _Reader(data)
    msg_id = stamp = None
    try:
        while r.pos < len(data):
            tag = r.varint()
            f, w = tag >> 3, tag & 7
            if w == 0:
                v = r.varint()
                if f == 2 and 0 < v < 2**64:
                    msg_id = str(v)
                elif f == 4:
                    if 1_000_000_000 <= v < 10_000_000_000:
                        v *= 1000
                    if 1_000_000_000_000 <= v < 10_000_000_000_000:
                        stamp = v
            elif w == 2:
                r.skip(r.varint())
            elif w in (1, 5):
                r.skip(8 if w == 1 else 4)
            else:
                return None, None
            if not f:
                return None, None
            if msg_id and stamp:
                break
    except (IndexError, ValueError):
        return None, None
    return msg_id, stamp


def extract_msg(m):
    """解码单条业务消息。长 ID 用十进制字符串，时间统一为毫秒。"""
    r0 = _Reader(m)
    message_id = server_ts = None
    method = None
    payload = None
    while r0.pos < len(m):
        tag = r0.varint()
        f, w = tag >> 3, tag & 7
        if not f:
            raise ValueError("弹幕消息字段无效")
        if w == 2:
            l = r0.varint()
            d = r0.take(l)
            if f == 1:
                method = d.decode("utf-8", errors="replace")
            elif f == 2:
                payload = d
        elif w == 0:
            v = r0.varint()
            if f == 3 and 0 < v < 2**64:
                message_id = str(v)
        elif w == 1:
            r0.skip(8)
        elif w == 5:
            r0.skip(4)
        else:
            raise ValueError("弹幕消息字段无效")
    if not payload or not method or not _re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,255}", method):
        raise ValueError("弹幕消息类型或正文无效")
    mtype = method
    if mtype == "WebcastBindingGiftMessage":
        # 实测 payload 多包一层：{f1: 真正 body, f2: Common}，剥壳后与 GiftMessage 同构
        rb = _Reader(payload)
        while rb.pos < len(payload):
            tag = rb.varint()
            f, w = tag >> 3, tag & 7
            if w == 2:
                l = rb.varint()
                d = rb.take(l)
                if f == 1 and l > 64:
                    payload = d
                    break
            elif w == 0:
                rb.varint()
            elif w == 1:
                rb.skip(8)
            elif w == 5:
                rb.skip(4)
            else:
                break

    user_field = _USER_FIELD_MAP.get(mtype)
    # 未识别的业务类型保留外层类型、编号和已有的文本摘要，不套用已知字段布局。
    r = _Reader(payload if mtype in MSG_TYPES else b"")
    nickname = content = gift_name = gift_price = gift_icon = None
    avatar = ""
    combo_count = repeat_count = action = tray_text = None
    repeat_end = gift_id = like_total = like_count = follow_count = None
    room_total = room_total_user = room_total_user_str = member_count = rtf = None
    banner_json = hot_label = lottery_json = None
    while r.pos < len(r.b):
        tag = r.varint()
        f, w = tag >> 3, tag & 7
        if not f:
            raise ValueError("弹幕正文字段无效")
        if w == 0:
            v = r.varint()
            if f == 5:
                if mtype in _GIFT_TYPES:
                    repeat_count = v
                elif mtype == "WebcastRoomStatsMessage":
                    room_total = v  # 真实在线人数（display 文本如"3万"只是格式化展示）
            elif f == 6:
                if mtype in _GIFT_TYPES:
                    combo_count = v
                elif mtype == "WebcastSocialMessage":
                    follow_count = v
            elif f == 2:
                if mtype in _GIFT_TYPES:
                    gift_id = str(v) if 0 < v < 2**64 else None
                elif mtype == "WebcastLikeMessage":
                    like_count = v
            elif f == 3:
                if mtype == "WebcastLikeMessage":
                    like_total = v
                elif mtype == "WebcastRoomUserSeqMessage":
                    room_total = v  # 真实在线人数（varint，非"3万"文本）
                elif mtype == "WebcastMemberMessage":
                    member_count = v
            elif f == 7:
                if mtype == "WebcastRoomUserSeqMessage":
                    room_total_user = v  # 真实累计观看（varint）
            elif f == 9:
                if mtype in _GIFT_TYPES:
                    repeat_end = v
        elif w == 2:
            l = r.varint()
            d = r.take(l)
            if f == 1:
                inner_id, server_ts = _common_clock(d)
                message_id = message_id or inner_id
            elif f == user_field:
                nickname, avatar = _parse_user(d, with_avatar=True)
            elif f == 3 and mtype not in ("WebcastLikeMessage", "WebcastRoomUserSeqMessage"):
                content = d.decode("utf-8", errors="replace")
            elif f == 8 and mtype == "WebcastRoomUserSeqMessage":
                room_total_user_str = d.decode("utf-8", errors="replace")  # 如"10万+"，展示用；不覆盖 f7 真实值
            elif f == 15 and mtype in _GIFT_TYPES:
                g = _parse_gift(d)
                if g["name"]:
                    gift_name = g["name"]
                if g["price"] is not None:
                    gift_price = g["price"]
                if g["icon"]:
                    gift_icon = g["icon"]
            elif f == 11:
                action = d.decode("utf-8", errors="replace")
            elif f == 2 and mtype == "WebcastInRoomBannerMessage":
                # f2 是完整活动 JSON（千字节级配置树，正则只能抓到"锋芒II"这类碎片）
                s = d.decode("utf-8", errors="replace")
                if s.lstrip()[:1] == "{":
                    banner_json = s
            elif f == 2 and mtype == "WebcastHotChatMessage":
                hot_label = d.decode("utf-8", errors="replace")  # 栏目名，如"大家说"
            elif f == 4 and mtype == "WebcastLotteryDrawResultEventMessage":
                lottery_json = d.decode("utf-8", errors="replace")  # 结果 JSON
            elif f == 5 and mtype == "WebcastEmojiChatMessage":
                content = d.decode("utf-8", errors="replace")  # "[表情]" 文字兜底
            elif f == 19:
                tray_text = _parse_text(d)
            elif f == 21:
                t = _parse_tray_info(d)
                if t:
                    tray_text = t
            elif ((f == 41 and mtype == "WebcastChatMessage")
                  or (f == 4 and mtype == "WebcastEmojiChatMessage")):
                try:
                    rtf = _parse_pieces(d)
                except (IndexError, ValueError):
                    pass  # 可选富文本损坏时保留原始文字。
        elif w == 1:
            r.skip(8)
        elif w == 5:
            r.skip(4)
        else:
            raise ValueError("弹幕正文字段无效")

    out_content = ""
    if mtype in _GIFT_TYPES:
        # repeatCount(f5) 是连击权威累计值（x7→x19→x34 每帧递增，最终帧即总数）；
        # 显示行与 giftCount 统一取值优先级，保证界面显示与打赏榜统计一致。
        # BindingGift（捆绑礼物如 66个小心心）同构：f15 GiftStruct 含真实价格
        cnt = repeat_count if repeat_count is not None else (combo_count if combo_count is not None else 1)
        # 礼物名：GiftStruct.name 优先；缺失时用托盘文案洗出纯名
        # （托盘常是「送出了点亮粉丝团 x1」整句，不洗会让打赏榜同款礼物被拆成多个 key）
        if not gift_name and tray_text:
            gift_name = _clean_gift_name(tray_text)
        gname = gift_name or "礼物"
        # 会员/粉丝团类礼物价格缺失 → 按最低档兜底，保证能计入打赏榜价值
        gift_price = _gift_price_or_fallback(gname, gift_price)
        out_content = f"送出了{gname} x{cnt}"
    elif mtype == "WebcastMemberMessage":
        out_content = action or "进入直播间"
    elif mtype == "WebcastLikeMessage":
        out_content = f"为主播点赞了({like_count if like_count is not None else 1})"
    elif mtype == "WebcastSocialMessage":
        out_content = "关注了主播"
    elif mtype in ("WebcastChatMessage", "WebcastEmojiChatMessage"):
        out_content = content or ""
    elif mtype == "WebcastRoomStatsMessage":
        out_content = content or ""
    elif mtype == "WebcastHotChatMessage":
        # f2=栏目名（大家说），f3=热评内容
        out_content = f"{hot_label}：{content}" if (hot_label and content) else (content or "")
    elif mtype == "WebcastLotteryDrawResultEventMessage":
        out_content = ""
        if lottery_json:
            try:
                d = json.loads(lottery_json)
                bits = []
                for k, v in d.items():
                    kn = {"candidate_num": "候选"}.get(k, k)
                    bits.append(f"{kn} {v}")
                out_content = "抽奖结果：" + "，".join(bits)
            except Exception:
                pass
    elif mtype == "WebcastInRoomBannerMessage":
        # 优先完整 JSON 解析（活动名/规则/状态/任务进度），失败退回正则片段
        out_content = _parse_banner_json(banner_json) if banner_json else ""
        if not out_content:
            out_content = content or ""
        if len(out_content) > 200:
            out_content = out_content[:200] + "…"
    else:
        txt = payload.decode("utf-8", errors="replace")
        parts = []
        for t in _CN_PHRASE_RE.findall(txt):
            t = _TAIL_JUNK_RE.sub("", t).strip()
            if len(t) >= 4 and not _NOISE_RE.search(t):
                parts.append(t)
        out_content = parts[0] if parts else ""
        if len(out_content) > 40:
            out_content = out_content[:40] + "…"

    return {
        "type": mtype, "nickname": nickname, "content": out_content,
        "avatar": avatar, "messageId": message_id, "serverTimestamp": server_ts,
        "giftName": gift_name, "giftPrice": gift_price, "giftIcon": gift_icon,
        "giftId": gift_id, "repeatCount": repeat_count, "comboCount": combo_count,
        "repeatEnd": repeat_end,
        "giftCount": repeat_count if repeat_count is not None else (combo_count if combo_count is not None else 1),
        "likeTotal": like_total, "likeCount": like_count, "followCount": follow_count,
        "roomTotal": room_total, "roomTotalUser": room_total_user,
        "roomTotalUserStr": room_total_user_str, "memberCount": member_count,
        "rtf": rtf if (rtf and len(rtf)) else None,
    }


def build_ws_url(push_server, room_id, unique_id, cursor, internal_ext, signature,
                 screen_h=1080, screen_w=1920):
    """组 WS 连接地址（参数与 JS wsParams 一致）。"""
    import urllib.parse as up
    target = _checked_ws_target(push_server)
    if (target.query or not re.fullmatch(r"[0-9]{1,30}", str(room_id))
            or not re.fullmatch(r"[0-9]{1,30}", str(unique_id))
            or any(type(value) is not str or not 0 < len(value) <= 8192
                   or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
                   for value in (cursor, internal_ext, signature))):
        raise ValueError("弹幕连接参数无效")
    params = {
        "aid": "6383", "app_name": "douyin_web", "browser_language": "zh-CN",
        "browser_name": "Mozilla", "browser_online": "true", "browser_platform": "Win32",
        "browser_version": UA, "compress": "gzip", "cookie_enabled": "true",
        "device_platform": "web", "did_rule": "3", "endpoint": "live_pc",
        "heartbeatDuration": "0", "host": "https://live.douyin.com", "identity": "audience",
        "insert_task_id": "", "live_id": "1", "live_reason": "",
        "need_persist_msg_count": "15", "screen_height": str(screen_h),
        "screen_width": str(screen_w), "support_wrds": "1", "tz_name": "Asia/Shanghai",
        "update_version_code": "1.0.14-beta.0", "version_code": "180800",
        "webcast_sdk_version": "1.0.14-beta.0", "room_id": str(room_id),
        "user_unique_id": str(unique_id), "cursor": cursor,
        "internal_ext": internal_ext, "signature": signature,
    }
    return push_server + "?" + up.urlencode(params)


class DouyinLiveFetcher:
    """抖音直播真实数据抓取器（后台线程）。"""

    def __init__(self, room_num, on_message=None, on_room_info=None, on_status=None,
                 *, interactive=True):
        """
        on_message(name, text, fields): 收到一条消息。name 为中文类型（弹幕/礼物/进场/点赞/关注...），text 为内容。
        on_room_info(info): 房间信息 dict（anchor/title/online/status...）。
        on_status(status, msg): 状态变化（connecting/connected/disconnected/error）。
        """
        self.room_num = room_num
        self.on_message = on_message
        self.on_room_info = on_room_info
        self.on_status = on_status
        self.interactive = interactive
        self._stop = threading.Event()
        self._captcha_event = threading.Event()
        self._thread = None
        self._initial_messages = set()

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._initial_messages.clear()
        self._captcha_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._captcha_event.set()

    def continue_captcha(self):
        """用户在浏览器里过完验证码后调用，让连接流程继续。"""
        self._captcha_event.set()

    def _emit(self, cb, *args):
        if cb:
            try:
                cb(*args)
            except Exception:
                pass

    @staticmethod
    def _has_acrawler(page):
        """检测 mssdk.js（byted_acrawler）是否加载成功（加载失败=被风控）。"""
        try:
            return bool(page.evaluate("() => typeof window.byted_acrawler !== 'undefined'"))
        except Exception:
            return False

    @classmethod
    def _wait_acrawler(cls, page, timeout: float = 4.0) -> bool:
        """轮询等待 mssdk.js 就绪（150ms 间隔，就绪即返回）。

        goto(wait_until="commit") 后 JS 上下文可能尚未建立，evaluate 会抛
        "Execution context" 类异常 → 视为未就绪继续等。超时返回 False（风控）。
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cls._has_acrawler(page):
                return True
            try:
                page.wait_for_timeout(150)
            except Exception:
                break
        return cls._has_acrawler(page)

    @staticmethod
    def _arm_im_capture(page):
        """在页面发请求前布好 im/fetch 响应捕获，返回收集列表。

        注意：handler 里只存 response 对象，**不读 body**（sync API 在事件
        回调里读 body 会重入报错），业务处理时再读取并使用响应到达时间。
        """
        holder = deque(maxlen=64)

        def _on_resp(resp):
            try:
                url = urlsplit(resp.url)
                if (resp.status == 200 and url.scheme == "https" and url.port in (None, 443)
                        and url.username is None and url.password is None
                        and (url.hostname or "").endswith(".douyin.com")
                        and url.path.rstrip("/") == "/webcast/im/fetch"):
                    holder.append((resp, int(time.time() * 1000)))
            except Exception:
                pass

        try:
            page.on("response", _on_resp)
        except Exception:
            pass
        return holder

    @staticmethod
    def _parse_im_body(body):
        if not isinstance(body, bytes) or not body or body[:1] in (b"{", b"["):
            return {}
        try:
            return decode_response(body)
        except (IndexError, ValueError):
            return {}

    def _dispatch_messages(self, messages, received_ms, source):
        """进房、首帧和后续推送共用回调。只消除有 ID 且内容完全一致的进房重叠。"""
        received = False
        for raw in messages:
            if self._stop.is_set():
                break
            try:
                event = extract_msg(raw)
            except Exception:
                # 一个未知消息体不能中断同批后续消息和 WS 应答。
                continue
            method = event.get("type")
            if not method or method == "RoomSnapshot":
                continue
            received = True  # 首个 WS 消息即使与进房批次重复，也能证明收到业务推送。
            if event.get("messageId") and (source == "im" or self._initial_messages):
                digest = hashlib.sha256(raw).digest()
                if digest in self._initial_messages:
                    continue
                if source == "im" and len(self._initial_messages) < 4096:
                    self._initial_messages.add(digest)
            event.update(ts=received_ms, source=source)
            name = MSG_TYPES.get(method, (method if len(method) <= 64 else "其他消息", "other"))[0]
            line = self._format_line(name, event.get("nickname"), event.get("content"))
            self._emit(self.on_message, name, line or "", event)
        return received

    def _prep_from_capture(self, page, holder, info, wait=12.0):
        """依次消费本房间进房响应。空响应不抢占后续有效批次，消息先于 WS 交付。"""
        want = str(info.get("roomId") or "")
        if not want:
            return {}
        deadline = time.monotonic() + wait
        while not self._stop.is_set() and time.monotonic() < deadline:
            if not holder:
                try:
                    page.wait_for_timeout(200)
                except Exception:
                    return {}
                continue
            parsed = self._consume_im_response(holder.popleft(), want)
            if parsed:
                return parsed
        return {}

    def _consume_im_response(self, captured, want):
        """消费一批本房间的消息，连接信息缺失时仍交付该批业务数据。"""
        resp, received_ms = captured
        try:
            query = parse_qs(urlsplit(resp.url).query, keep_blank_values=True, max_num_fields=256)
            if not want or query.get("room_id") != [want]:
                return {}
            size = resp.headers.get("content-length")
            if size is not None and not 0 < int(size) <= _MAX_PUSH_PAYLOAD:
                return {}
            parsed = self._parse_im_body(resp.body())
        except Exception:
            return {}
        if not parsed:
            return {}
        self._dispatch_messages(parsed.pop("messages"), received_ms, "im")
        if not (parsed.get("cursor") and parsed.get("internalExt") and parsed.get("pushServer")):
            return {}
        # did：页面自己的 user_unique_id（internalExt 的 wss_push_did 最可靠，
        # 退而求其次从请求 URL 取）——WS 的 user_unique_id 必须与 fetch 时一致
        did = ""
        m = _re.search(r"wss_push_did:(\d+)", parsed.get("internalExt") or "")
        if m:
            did = m.group(1)
        if not did:
            did = (query.get("user_unique_id") or [""])[0]
        parsed["did"] = did
        return parsed

    def _prep_ws_params(self, page, holder, info, md5hex):
        """拿 WS 连接参数：优先截页面自身的 im/fetch 响应，失败回退旧的自造请求。

        返回 cursor/internalExt/pushServer/signature/uniqueId/screenW/H；
        失败时带 result='missing'（或 error），由调用方统一报错。
        """
        cap = self._prep_from_capture(page, holder, info)
        try:
            return self._resolve_ws_params(page, cap, info, md5hex)
        finally:
            # 切换到推送前，处理准备期间已到达的批次。只消费现有队列，不额外等包。
            want = str(info.get("roomId") or "")
            for _ in range(len(holder)):
                if self._stop.is_set():
                    break
                self._consume_im_response(holder.popleft(), want)

    def _resolve_ws_params(self, page, cap, info, md5hex):
        if self._stop.is_set():
            return {"result": "missing"}
        if cap:
            did = cap.get("did") or info["uniqueId"]
            # 握手签名与 user_unique_id 必须同源：用同一个 did 重算 stub md5
            md5hex2 = stub_md5(info["roomId"], did)
            sig, sw, sh = "", 1920, 1080
            try:
                sig, sw, sh = page.evaluate(
                    """m => { const s = window.byted_acrawler.frontierSign({'X-MS-STUB': m});
                              return [s['X-Bogus'], screen.width, screen.height]; }""",
                    md5hex2)
            except Exception:
                pass
            if sig:
                return {"cursor": cap["cursor"], "internalExt": cap["internalExt"],
                        "pushServer": cap["pushServer"], "signature": sig,
                        "uniqueId": did, "screenWidth": sw, "screenHeight": sh}
        # 旧路径兜底：自己拼参数发 im/fetch（风控期会拿到空体 → missing）
        try:
            return page.evaluate(_PREP_JS, {"roomId": info["roomId"],
                                            "uniqueId": info["uniqueId"],
                                            "md5hex": md5hex})
        except Exception:
            return {"error": "弹幕连接参数获取异常"}

    @staticmethod
    def _format_line(name, nickname, content):
        """构建 '[昵称]：内容' 格式字符串（不含时间戳，时间戳由 UI 端加）。

        nickname 为 protobuf 精确解析出的用户昵称，content 为消息内容。
        """
        nickname = (nickname or "").strip()
        content = (content or "").strip()
        if name == "进场":
            return f"[{nickname}]：{content or '进入直播间'}" if nickname else (content or "进入直播间")
        if name == "关注":
            return f"[{nickname}]：关注了主播" if nickname else "关注了主播"
        if name == "点赞":
            # content 已含次数：为主播点赞了(N)
            if nickname:
                return f"[{nickname}]：{content or '为主播点赞了'}"
            return content or "为主播点赞了"
        # 弹幕 / 礼物 / 表情弹幕 / 其他
        if nickname and content:
            return f"[{nickname}]：{content}"
        if nickname:
            return f"[{nickname}]："
        return content

    def _run(self):
        try:
            self._emit(self.on_status, "connecting", "正在获取房间信息...")
            # 房间与签名准备保持匿名；统一账号只在受控握手中按需使用。
            info = fetch_room_info(self.room_num, login=False)
            received_ms = int(time.time() * 1000)
            self._emit(self.on_room_info, info)
            if not info.get("roomId"):
                self._emit(self.on_status, "error", info.get("error") or "未获取到房间信息（直播间可能不存在或已结束）")
                return
            # 未开播：不硬建浏览器/WS 连接，直接回报状态（UI 提示后由轮询或用户手动重试）
            if info.get("status") is not None and int(info["status"]) != 2:
                self._emit(self.on_status, "not_live",
                           f"主播当前未开播（房间 {self.room_num}）")
                return

            if self._stop.is_set():
                return
            snapshot = _room_snapshot(info)
            if snapshot:
                self._emit(self.on_message, "房间快照", "", dict(snapshot, ts=received_ms))

            md5hex = stub_md5(info["roomId"], info["uniqueId"])
            self._emit(self.on_status, "connecting", "正在连接弹幕，等待平台推送…")

            from toolbox.browser_process import sync_playwright
            with sync_playwright() as p:
                # 不加载旧登录快照，也不把真实账号注入临时浏览器。
                ctx_kwargs = {"user_agent": UA, "viewport": {"width": 1920, "height": 1080}}

                browser = pw_launch(p, headless=True, args=["--mute-audio"])
                ctx = browser.new_context(**ctx_kwargs)
                page = ctx.new_page()
                # 页面自己那条 im/fetch 响应是连接参数的可靠来源，必须在
                # goto 之前就挂上监听（页面加载后会自动发起）
                cap = self._arm_im_capture(page)
                # commit 即返回（DOM 未就绪由下方 acrawler 轮询兜底），
                # domcontentloaded 要等整个 DOM 解析完成，实测多耗 1.5~2s
                try:
                    page.goto(f"https://live.douyin.com/{self.room_num}",
                              wait_until="commit", timeout=30000)
                except Exception:
                    page.goto(f"https://live.douyin.com/{self.room_num}",
                              wait_until="domcontentloaded", timeout=30000)
                # 等 mssdk.js（byted_acrawler）就绪：150ms 轮询、就绪即返回
                # （原固定 4 秒等待，实测 acrawler 在 goto 后 0~1 秒内就绪，白等 3 秒+）
                if not self._wait_acrawler(page, timeout=4.0):
                    browser.close()
                    if self._stop.is_set():
                        return
                    if not self.interactive:
                        self._emit(self.on_status, "error", "弹幕连接受限，本次未建立推送通道")
                        return
                    self._emit(self.on_status, "captcha", "检测到抖音风控，请在弹出的浏览器窗口手动完成验证码...")
                    # 切换有头浏览器，弹出验证窗口，等待用户手动过验证码
                    # 可见窗口（验证码弹窗）走统一浏览器层（Edge → Chrome → 默认）
                    browser = pw_launch(p, headless=False, args=["--mute-audio"])
                    ctx = browser.new_context(**ctx_kwargs)
                    page = ctx.new_page()
                    cap = self._arm_im_capture(page)
                    try:
                        page.goto(f"https://live.douyin.com/{self.room_num}", wait_until="domcontentloaded", timeout=30000)
                    except Exception:
                        pass
                    # 等待用户手动过验证码（GUI 弹「继续」按钮，点击后 continue_captcha）
                    if not self._captcha_event.wait(timeout=600):
                        self._emit(self.on_status, "error", "验证超时，请稍后重试")
                        browser.close()
                        return
                    # stop() 也会唤醒验证码等待；取消绝不等于用户完成验证。
                    if self._stop.is_set():
                        browser.close()
                        return
                    self._emit(self.on_status, "connecting", "验证通过，继续连接...")

                result = self._prep_ws_params(page, cap, info, md5hex)
                if self._stop.is_set():
                    browser.close()
                    return
                if result.get("error"):
                    browser.close()
                    self._emit(self.on_status, "error", "连接弹幕失败，房间信息不完整，请稍后重试")
                    return
                if result.get("result") == "missing":
                    browser.close()
                    self._emit(self.on_status, "error", "连接参数不完整（可能被抖音风控拦截）")
                    return
                # 页面仅提供本房间匿名会话；完整有效账号在 _ws_loop 内存合并。
                ck = {}
                try:
                    ck = {c["name"]: c["value"] for c in
                          ctx.cookies([f"https://live.douyin.com/{self.room_num}"])}
                except Exception:
                    pass
                cred = []
                if ck.get("ttwid"):
                    cred.append("ttwid=" + ck["ttwid"])
                if not cred:
                    browser.close()
                    self._emit(self.on_status, "error", "未获取到会话凭证（ttwid），无法建立弹幕通道")
                    return
                result["wsCookie"] = "; ".join(cred)

                # Cookie 链接（浏览器）保持到弹幕通道确认收流后再释放：
                # 握手失败 / 收不到服务端推送时立即报错，不会带着假连接状态放走。
                released = [False]

                def _release_browser():
                    if not released[0]:
                        released[0] = True
                        try:
                            browser.close()
                        except Exception:
                            pass

                try:
                    self._ws_loop(result, info, release=_release_browser)
                except Exception:
                    self._emit(self.on_status, "error", "连接弹幕失败，未能持续接收推送，请稍后重试")
                finally:
                    _release_browser()
                    # 终态统一在此上报一次（覆盖握手失败/心跳失败/recv 断开/空帧/手动停止全部路径），
                    # _ws_loop 内部不再发 disconnected，避免双重上报互相覆盖文案
                    self._emit(self.on_status, "disconnected",
                               "已停止" if self._stop.is_set() else "直播已结束 / 连接断开")
                return
        except Exception:
            self._emit(self.on_status, "error", "连接弹幕失败，未能完成进房，请稍后重试")
            return

    def _ws_loop(self, params, info, release=None):
        """优先完整有效账号；明确失效或首次握手失败时仅回退一次游客。"""
        import websocket
        # 先校验目标，拒绝后不读取账号、不发出任何握手。
        build_ws_url(params["pushServer"], info["roomId"],
                     params.get("uniqueId") or info["uniqueId"],
                     params["cursor"], params["internalExt"], params["signature"])
        identity = _get_douyin_cookie()
        login = _ws_cookie_fields(identity)
        # 不接受调用者夹带的旧登录态，游客票据仅保留 ttwid。
        supplied = _ws_cookie_fields(params.get("wsCookie", ""))
        guest = {"ttwid": supplied["ttwid"]} if supplied.get("ttwid") else {}
        params = dict(params)
        self._ws_confirmed = False

        def check_account():
            if _get_douyin_cookie() != identity:
                raise _DanmakuAccountChanged("账号状态已变化，本次弹幕连接已停止")

        def cancelled():
            check_account()
            return self._stop.is_set()

        try:
            check_account()
            authenticated = bool(login.get("sessionid") or login.get("sessionid_ss"))
            verified = _verify_douyin_login(identity, cancelled) if authenticated else False
            check_account()
            if self._stop.is_set():
                return
            if verified is False:
                authenticated = False
            if authenticated:
                merged = {**login, **guest}
                params["wsCookie"] = "; ".join(k + "=" + v for k, v in merged.items())
                params["guest"], params["loginVerified"] = False, verified is True
                status = "auth_login" if verified is True else "auth_unverified"
                self._emit(self.on_status, status, "已核验登录态" if verified is True
                           else "已携带现有登录态，平台暂未确认身份")
                try:
                    return self._receive_ws(params, info, release, cancelled)
                except (websocket.WebSocketException, OSError, _DanmakuNoPush):
                    check_account()
                    if self._ws_confirmed or self._stop.is_set():
                        raise
            if not guest:
                raise ValueError("缺少弹幕临时会话，无法回退游客连接")
            self._emit(self.on_status, "auth_guest",
                       "登录态不可用，已回退游客；礼物和部分资料可能缺失")
            params["wsCookie"] = "ttwid=" + guest["ttwid"]
            params["guest"], params["loginVerified"] = True, False
            return self._receive_ws(params, info, release, cancelled)
        except _DanmakuAccountChanged:
            self._emit(self.on_status, "auth_changed", "账号状态已变化，本次弹幕连接已停止")
            raise
        finally:
            params.pop("wsCookie", None)
            login.clear()
            identity = ""
            if release:
                release()

    def _receive_ws(self, params, info, release=None, cancelled=None):
        """首个有效业务推送确认连接。空包和心跳不确认，失败或停止时释放资源。"""
        import websocket
        ws_url = build_ws_url(
            params["pushServer"], info["roomId"],
            params.get("uniqueId") or info["uniqueId"],
            params["cursor"], params["internalExt"], params["signature"],
            screen_h=params.get("screenHeight") or 1080,
            screen_w=params.get("screenWidth") or 1920)
        headers = ["User-Agent: " + UA]
        if params.get("wsCookie"):
            headers.append("Cookie: " + params["wsCookie"])
        ws = _new_danmaku_websocket()
        stream = None
        confirmed = False
        try:
            if cancelled and cancelled():
                return
            stream = _open_danmaku_socket(ws_url, cancelled or self._stop.is_set)
            ws.connect(ws_url, header=headers, origin="https://live.douyin.com",
                       timeout=10, socket=stream, redirect_limit=0)
            ws.settimeout(2)
            ws.send(_heartbeat())
            last_hb = time.monotonic()
            confirm_deadline = last_hb + 20
            while not self._stop.is_set():
                if cancelled and cancelled():
                    break
                now = time.monotonic()
                if not confirmed and now >= confirm_deadline:
                    break
                if now - last_hb >= 10:
                    ws.send(_heartbeat())
                    last_hb = now
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                except websocket.WebSocketConnectionClosedException:
                    break
                if not raw:
                    break
                if not isinstance(raw, bytes) or len(raw) > _MAX_PUSH_BYTES:
                    continue
                received_ms = int(time.time() * 1000)
                try:
                    frame = decode_push_frame(raw)
                    payload = frame.get("payload")
                    if not payload:
                        continue
                    frame_headers = frame.get("headers") or {}
                    if frame_headers.get("compress_type") == "gzip":
                        with _gzip.GzipFile(fileobj=_io.BytesIO(payload)) as compressed:
                            payload = compressed.read(_MAX_PUSH_PAYLOAD + 1)
                    response = decode_response(payload)
                except Exception:
                    continue  # 不能让一个损坏的帧打断后续接收。
                received = self._dispatch_messages(response["messages"], received_ms, "ws")
                if response["needAck"]:
                    ext = response["internalExt"] or frame_headers.get("im-internal_ext", "")
                    ws.send(_ack_msg(ext, frame.get("logId")))
                if received and not confirmed and not self._stop.is_set():
                    confirmed = True
                    self._ws_confirmed = True
                    if release:
                        release()
                    note = ("游客模式，礼物和部分资料可能缺失" if params.get("guest")
                            else "登录态已核验，已收到推送" if params.get("loginVerified")
                            else "已携带登录态，身份尚未确认")
                    self._emit(self.on_status, "connected", f"已连接 · 房间 {self.room_num}（{note}）")
            if not confirmed and not self._stop.is_set():
                raise _DanmakuNoPush("未收到有效的弹幕推送")
        finally:
            try:
                ws.close()
            except Exception:
                pass
            if stream is not None:
                stream.close()


# 弹幕姬页统一抓取器入口（bili_live.LiveFetcher 同名同构）
LiveFetcher = DouyinLiveFetcher
