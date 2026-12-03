"""B站资源 API 封装：表情包 / 装扮 / 收藏集 / 视频 / 直播间 / 动态 / 空间 / 搜索。

复刻自 BiliResourceDownloader 的 APIFetch.ts，统一处理 WBI/App 签名、登录 Cookie、
设备指纹与 -352 风控重试。
"""

from __future__ import annotations

import json
import os
import time
import urllib.parse

import httpx

try:
    from auth import get_cookie  # 开发模式（src 在 sys.path）
except ImportError:
    from ..auth import get_cookie  # 打包/包内相对导入

from . import wbi

UA = wbi.UA
_cache_lock = __import__("threading").Lock()
_api_cache: dict[str, tuple[float, object]] = {}   # url -> (expire_ts, data)
CACHE_TTL = 300


class BiliApiError(Exception):
    def __init__(self, msg: str, code: int | None = None):
        super().__init__(msg)
        self.code = code


# 这些错误码下游客态被拒，接入登录 Cookie 通常可解（风控/需登录）
_RETRY_WITH_LOGIN_CODES = {-352, -403, -412, -799, -101}


def _cache_get(url: str):
    with _cache_lock:
        hit = _api_cache.get(url)
        if hit and hit[0] > time.time():
            return hit[1]
    return None


def _cache_put(url: str, data):
    with _cache_lock:
        _api_cache[url] = (time.time() + CACHE_TTL, data)


def api_get(url: str, params: dict | None = None, *,
            wbi_sign: bool = False, app_sign: bool = False,
            use_cache: bool = True, login_required: bool = False) -> dict:
    """统一 GET。返回 data 字段；code!=0 抛 BiliApiError。

    游客优先：默认不带登录 Cookie（设备指纹+ticket）；仅风控/需登录码被拒时
    才接入登录 Cookie 重试。login_required=True 的接口必须用 Cookie（三级链路不适用）。
    """
    params = {k: v for k, v in (params or {}).items() if v is not None}
    if app_sign:
        params = wbi.sign_app(params)
    client = httpx.Client(timeout=15, follow_redirects=True)
    try:
        login_cookie = get_cookie("bilibili")
        if login_required:
            if not login_cookie:
                raise BiliApiError("该接口需要登录 B站 Cookie（设置页 → Cookie 管理）")
            return _api_get_once(client, url, params, login_cookie, wbi_sign, use_cache)

        # 一级：游客（不带登录 Cookie）
        try:
            return _api_get_once(client, url, params, "", wbi_sign, use_cache)
        except BiliApiError as e:
            if not login_cookie or e.code not in _RETRY_WITH_LOGIN_CODES:
                raise
            print("[B站API] 游客请求被拒，接入Cookie重试...")
            # 三级：接入登录 Cookie（缓存键不含 Cookie，重试绕过缓存读）
            return _api_get_once(client, url, params, login_cookie, wbi_sign, use_cache)
    finally:
        client.close()


def _api_get_once(client: httpx.Client, url: str, params: dict,
                  login_cookie: str, wbi_sign: bool, use_cache: bool) -> dict:
    def _build_full() -> str:
        if wbi_sign:
            return wbi.sign_wbi(url, params, client)
        qs = urllib.parse.urlencode(params)
        return f"{url}?{qs}" if qs else url

    full = _build_full()
    if use_cache:
        cached = _cache_get(full)
        if cached is not None:
            return cached

    headers = {
        "User-Agent": UA,
        "Origin": "https://www.bilibili.com",
        "Referer": "https://www.bilibili.com/",
        "Cookie": wbi.build_cookie_header(client, login_cookie),
    }
    for attempt in range(2):
        r = client.get(full, headers=headers)
        try:
            js = r.json()
        except Exception:
            raise BiliApiError(f"[{r.status_code}] 接口返回异常（可能已下线）")
        code = js.get("code", -1)
        if code == 0:
            if js.get("data") is None:
                raise BiliApiError("接口返回空数据（该内容可能已下架或 ID 无效）")
            if use_cache:
                _cache_put(full, js["data"])
            return js["data"]
        if code in (-352, -403) and wbi_sign and attempt == 0:
            wbi.refresh_wbi()   # 刷新 WBI 密钥重试一次
            full = _build_full()
            continue
        if code == -101:
            if login_cookie:
                raise BiliApiError("B站登录已失效，请重新登录（设置页 → Cookie 管理）", code)
            raise BiliApiError("该接口需要登录 B站 Cookie（设置页 → Cookie 管理）", code)
        raise BiliApiError(f"[{code}] {js.get('message', '请求失败')}", code)
    raise BiliApiError("请求失败（WBI 风控重试后仍被拒绝）")


# ==================== 表情包 ====================

def emote_panel() -> list[dict]:
    """全部表情包（all_packages），需登录。"""
    d = api_get("https://api.bilibili.com/x/emote/setting/panel",
                {"business": "reply"}, login_required=True)
    return d.get("all_packages", [])


def emote_package(ids: list[str]) -> list[dict]:
    """表情包详情（含每个表情的 url/gif_url/webp_url）。"""
    d = api_get("https://api.bilibili.com/x/emote/package",
                {"ids": ",".join(ids), "business": "reply"})
    return d.get("packages", [])


def room_emoticons(room_id: str) -> list[dict]:
    """直播间表情（需登录）。响应为嵌套结构 data.data → [{pkg_name, emoticons:[{emoji,url}]}]。

    短号/不存在房号直接请求会得到 -500，先经 get_info 换成真实房号。"""
    room_id = str(room_id).strip()
    try:
        info = live_room_info(room_id)
    except BiliApiError as e:
        raise BiliApiError(f"房间 {room_id} 不存在或已关停（{e}），请检查房号")
    real = str(info.get("room_id") or room_id)
    d = api_get("https://api.live.bilibili.com/xlive/web-ucenter/v2/emoticon/GetEmoticons",
                {"platform": "pc", "room_id": real}, login_required=True)
    return d.get("data", []) or []


# ==================== 装扮 / 收藏集 ====================

def garb_search(keyword: str, page: int = 1) -> dict:
    """装扮商城搜索（收藏集 + 装扮）。"""
    return api_get("https://api.bilibili.com/x/garb/v2/mall/home/search",
                   {"key_word": keyword, "pn": page})


def garb_item(item_id: str) -> dict:
    """装扮/套装详情（suit_items 含表情/头像框/粉丝牌等全部资源）。"""
    return api_get("https://api.bilibili.com/x/garb/v2/user/suit/benefit",
                   {"item_id": item_id, "part": "cards"})


def act_basic(act_id: str) -> dict:
    """收藏集活动基础信息（标题/lottery_list）。"""
    return api_get("https://api.bilibili.com/x/vas/dlc_act/act/basic", {"act_id": act_id})


def asset_bag(act_id: str) -> dict:
    """收藏集资产包（含隐藏收藏集/勋章兑换列表）。"""
    return api_get("https://api.bilibili.com/x/vas/dlc_act/asset_bag",
                   {"act_id": act_id})


def lottery_home_detail(act_id: str, lottery_id: str) -> dict:
    """收藏集首页详情。"""
    return api_get("https://api.bilibili.com/x/vas/dlc_act/lottery_home_detail",
                   {"act_id": act_id, "lottery_id": lottery_id})


# ==================== 搜索 ====================

def search_all(keyword: str, page: int = 1) -> dict:
    """综合搜索（用户+视频，WBI 签名）。"""
    return api_get("https://api.bilibili.com/x/web-interface/wbi/search/all/v2",
                   {"keyword": keyword, "page": page}, wbi_sign=True)


# ==================== 直播间 ====================

def live_room_info(room_id: str) -> dict:
    """网页端房间信息（标题/封面/背景/关键帧）。"""
    return api_get("https://api.live.bilibili.com/room/v1/Room/get_info", {"room_id": room_id})


def live_room_app(room_id: str) -> dict:
    """App 端房间详情（App 签名）。"""
    return api_get("https://api.live.bilibili.com/xlive/app-room/v1/index/getInfoByRoom",
                   {"room_id": room_id, "platform": "android", "device": "android"}, app_sign=True)


def live_master_info(uid: str) -> dict:
    """主播信息（粉丝数/粉丝牌/公告）。"""
    return api_get("https://api.live.bilibili.com/live_user/v1/Master/info", {"uid": uid})


def normalize_room_controlled(value: str) -> str:
    """Web 直播间输入只接受数字与精确 HTTPS 房间链接，不解析短链。"""
    import re
    if type(value) is not str or not 1 <= len(value) <= 128:
        raise ValueError("请填写数字直播间号或 HTTPS 直播间链接")
    value = value.strip()
    if re.fullmatch(r"[1-9][0-9]{0,17}", value):
        return value
    match = re.fullmatch(r"https://live[.]bilibili[.]com/([1-9][0-9]{0,17})/?", value)
    if match:
        return match.group(1)
    raise ValueError("请填写数字直播间号或 HTTPS 直播间链接")


def _room_document_controlled(url, *, budget, cookie="") -> dict:
    """独立受控链；不走 api_get、设备票据、磁盘、缓存或默认客户端。"""
    from toolbox import media_download_http as transport
    result = transport.get_json(url, "bilibili", budget, cookie=cookie)
    stack, count, strings = [(result, 0)], 0, 0
    while stack:
        value, depth = stack.pop()
        count += 1
        if count > 20000 or depth > 12:
            raise ValueError("直播间响应结构超过安全上限")
        if type(value) is dict:
            if len(value) > 2000 or any(type(key) is not str or len(key) > 256 for key in value):
                raise ValueError("直播间响应结构超过安全上限")
            strings += sum(len(key) for key in value)
            stack.extend((item, depth + 1) for item in value.values())
        elif type(value) is list:
            if len(value) > 2000:
                raise ValueError("直播间响应列表超过安全上限")
            stack.extend((item, depth + 1) for item in value)
        elif type(value) is str:
            if len(value) > 16384:
                raise ValueError("直播间响应文本超过安全上限")
            strings += len(value)
        elif value is not None and type(value) not in (int, float, bool):
            raise ValueError("直播间响应结构已变化")
        if strings > 1024 * 1024:
            raise ValueError("直播间响应文本超过安全上限")
        if count % 128 == 0:
            budget.check(effect=True)
    if type(result.get("code")) is not int or result["code"] != 0:
        raise ValueError("平台拒绝了本段直播间资源请求")
    data = result.get("data")
    if type(data) is not dict:
        raise ValueError("直播间响应字段已变化")
    budget.check(effect=True)
    return data


def collect_room_controlled(room_id: str, *, budget, cookie="") -> dict:
    """有界四接口房间清单；公共图片匿名，表情失败独立报告。"""
    import re
    import unicodedata
    from toolbox import bili_assets
    from toolbox import media_download_http as transport
    room_id = normalize_room_controlled(room_id)
    if (type(cookie) is not str or len(cookie) > 16384
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in cookie)):
        raise ValueError("直播间账户状态不可安全使用")
    try:
        cookie.encode("latin-1")
    except UnicodeError:
        raise ValueError("直播间账户状态不可安全使用") from None

    def ident(value):
        if type(value) is int and value > 0:
            value = str(value)
        if type(value) is not str or not re.fullmatch(r"[1-9][0-9]{0,17}", value):
            raise ValueError("直播间来源标识已变化")
        return value

    def node(value):
        if type(value) is not dict:
            raise ValueError("直播间响应字段已变化")
        return value

    def text(value, default=""):
        if value is None:
            return default
        if type(value) is not str or len(value) > 1024:
            raise ValueError("直播间资源名称已变化")
        return "".join(ch for ch in value if not unicodedata.category(ch).startswith("C"))[:120] or default

    def image(value):
        if not value:
            return ""
        if type(value) is not str or len(value) > 4096:
            raise ValueError("直播间资源地址已变化")
        if value.startswith("http://"):
            value = "https://" + value[7:]
        transport.target(value, "bilibili")
        return value

    def get(path, params, *, auth="", app=False):
        budget.check(effect=True)
        if app:
            params = wbi.sign_app(params)
        return _room_document_controlled("https://api.live.bilibili.com" + path + "?"
            + urllib.parse.urlencode(params), budget=budget, cookie=auth)

    def critical(error):
        return isinstance(error, transport.MediaDownloadError) and error.code in {
            "cancelled", "timeout", "checkpoint", "budget"}

    room = get("/room/v1/Room/get_info", {"room_id": room_id})
    canonical, uid = ident(room.get("room_id")), ident(room.get("uid"))
    notes, public_state = [], "ok"
    name = text(room.get("title"))
    images = {"封面": image(room.get("user_cover")), "关键帧": image(room.get("keyframe")),
              "网页端背景图": image(room.get("background"))}
    try:
        app = get("/xlive/app-room/v1/index/getInfoByRoom",
                  {"room_id": canonical, "platform": "android", "device": "android"}, app=True)
        info = node(app.get("room_info"))
        # If the server supplies identifiers, it must describe this same room.
        if "room_id" in info and ident(info["room_id"]) != canonical:
            raise ValueError("直播间来源不一致")
        anchor = node(node(app.get("anchor_info")).get("base_info"))
        if "uid" in anchor and ident(anchor["uid"]) != uid:
            raise ValueError("直播间主播来源不一致")
        name = text(anchor.get("uname")) or name
        images = {"主播头像": image(anchor.get("face")), "封面": image(info.get("cover")),
                  "网页端背景图": image(info.get("background")),
                  "App端背景图": image(info.get("app_background")), "关键帧": image(info.get("keyframe"))}
    except Exception as error:
        if critical(error):
            raise
        public_state = "partial"
        notes.append("App端房间信息未完成，已使用网页端公共图片")
        try:
            master = node(get("/live_user/v1/Master/info", {"uid": uid}).get("info"))
            if "uid" in master and ident(master["uid"]) != uid:
                raise ValueError("直播间主播来源不一致")
            name = text(master.get("uname")) or name
            images = {"主播头像": image(master.get("face")), **images}
        except Exception as error:
            if critical(error):
                raise
            notes.append("主播资料未完成，公共房间图片仍可使用")
    packages = []
    emotes_state = "auth_required" if not cookie else "error"
    if cookie:
        try:
            data = get("/xlive/web-ucenter/v2/emoticon/GetEmoticons",
                       {"platform": "pc", "room_id": canonical}, auth=cookie)
            rows = data.get("data")
            if type(rows) is not list or len(rows) > 100:
                raise ValueError("直播间表情分组结构已变化")
            count = 0
            for package in rows:
                package = node(package)
                emotes = package.get("emoticons")
                if type(emotes) is not list or len(emotes) > 2000:
                    raise ValueError("直播间表情结构已变化")
                count += len(emotes)
                if count > 2000:
                    raise ValueError("直播间表情超过安全上限")
                entries = []
                for entry in emotes:
                    budget.check(effect=True)
                    entry = node(entry)
                    url = image(entry.get("url"))
                    if not url:
                        raise ValueError("直播间表情缺少资源地址")
                    entries.append({"emoji": text(entry.get("emoji"), "表情"), "url": url})
                packages.append({"pkg_name": text(package.get("pkg_name"), "房间表情"), "emoticons": entries})
            emotes_state = "ok" if count else "empty"
        except Exception as error:
            if critical(error):
                raise
            packages = []
            notes.append("直播间表情获取失败，公共图片仍可使用")
    elif not cookie:
        notes.append("当前无可用账户状态，仅抓取公共图片；表情尚未抓取")
    result = bili_assets.room_files(canonical, name, images, packages, notes)
    if not result["preview_urls"] and public_state == "ok":
        public_state = "empty"
    result.update({"room_id": canonical, "segments": {"public": public_state, "emotes": emotes_state}})
    return result


# ==================== 空间 ====================

def user_card(mid: str) -> dict:
    """用户基础信息卡。"""
    return api_get("https://api.bilibili.com/x/web-interface/card", {"mid": mid, "photo": "true"})


def space_notice(mid: str) -> str:
    """空间公告（接口直接返回纯文本）。"""
    client = httpx.Client(timeout=15, follow_redirects=True)
    try:
        r = client.get(f"https://api.bilibili.com/x/space/notice?mid={mid}",
                       headers={"User-Agent": UA, "Referer": "https://space.bilibili.com/"})
        js = r.json()
        return js["data"] if js.get("code") == 0 else ""
    except Exception:
        return ""
    finally:
        client.close()


def upower_emote(mid: str) -> list:
    """充电专属表情（取最高充电等级的 emote 权益，字段为 icon）。"""
    try:
        d = api_get("https://api.bilibili.com/x/upowerv2/gw/rights/index", {"up_mid": mid})
    except BiliApiError:
        return []
    rights = d.get("privilege_rights", {}) or {}
    levels = sorted(rights.keys(), key=lambda k: int(k) if str(k).isdigit() else 0, reverse=True)
    if not levels:
        return []
    return rights[levels[0]].get("emote", {}).get("emojis", []) or []


def app_space(mid: str) -> dict:
    """App 端空间信息（App头图/夜间头图/投稿封面/收藏集卡牌封面，App 签名）。"""
    return api_get("https://app.bilibili.com/x/v2/space",
                   {"vmid": mid, "mobi_app": "android"}, app_sign=True)


# ==================== 工具 ====================

def sanitize(name: str) -> str:
    """清理文件/目录名非法字符。"""
    for ch in '\\/:*?"<>|':
        name = name.replace(ch, "_")
    return name.strip().rstrip(".") or "unnamed"
