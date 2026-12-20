# -*- coding: utf-8 -*-
"""账号主页链接 → 直播间号（供「账号配置」自动预填直播间号）。

能力矩阵（比的是「主页链接能不能反推出直播房间号」）：
  · B站      space UID → roomid：游客接口 getRoomInfoOld，无需登录
  · 快手     主页 principalId 就是 live.kuaishou.com/u/{id}，离线可得
  · 抖音     主页 sec_uid → 抖音号（unique_id）→ room/enter 房间 → reflow 里的
              owner.web_rid（真正的直播间短号，如 582775732015）：纯 httpx，
              未开播也能走；房间没有历史场次（reflow 无数据）时才退回抖音号，
              抖音号同样能被 room/enter 认，录制不受影响
  · 微博     主页 UID → 最近动态里的直播卡片（ajax/statuses/mymblog）→ 当前直播
              live_id；需使用统一管理器里已保存的微博登录态（只读、内存中使用），
              再用直播状态接口确认确实在直播。匿名接口会拒绝，登录态不可用时
              提示手贴直播链接
  · 小红书   主页 user_id → 主页 SSR 数据里的 liveStream（当前直播）→ deeplink
              里的 flvUrl 房间号；同样只读复用已保存的小红书登录态；未开播时
              主页没有房间号，可手贴直播链接
  · 网易云  歌手/用户主页链接没有公开的房间号映射：解析主页只调用公开接口识别
            账号昵称与是否 LOOK 主播，并给出明确提示（不是主播 / 是主播请贴直播
            链接或房间号）；账号链接本身是 LOOK 直播链接（look.163.com/live?id=、
            h5.look.163.com 手机分享、h5.iplay.163.com 等）时自动抽出直播间号，
            并用 LOOK 房间接口核实房间与主播（参考 github.com/ihmily/DouyinLiveRecorder
            的 Look 直播接口）

微博 / 小红书的直播房间号按场次生成（每次开播可能变化），自动解析只返回当前
正在进行的直播房间；未开播时记为暂未取到，开播后可重试。

账号解析结果按账号 ID 缓存到 config/cache/live_rooms.json 的 accounts 分区。
空结果也写缓存，默认 6 小时内不重复开浏览器（抖音/微博/小红书等依赖当前直播
状态的结果 10 分钟后即可重试）；点「刷新」会强制重试。

未开播的抖音账号也能直接映射：抖音号（unique_id）就是 room/enter 认的 web_rid，
两个 httpx 请求即可确认，不需要开浏览器。只有抖音号拿不到时才退回浏览器读主页。
"""

from __future__ import annotations

import html
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qsl, quote, urljoin, urlsplit

import httpx

from toolbox import live_config_store

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")
XHS_MOBILE_UA = "ios/7.830 (ios 17.0; ; iPhone 15 (A2846/A3089/A3090/A3092))"

# 没解析出房间号的结果多久后允许再试（B站等稳定映射）
EMPTY_TTL = 6 * 3600
# 抖音 / 微博 / 小红书：房间号依赖当前是否开播，10 分钟后即可重试
LIVE_STATE_EMPTY_TTL = 10 * 60
DOUYIN_EMPTY_TTL = LIVE_STATE_EMPTY_TTL
# 解析算法版本：升级后旧缓存（可能是空结果/旧短号）会自动重解析一次
CACHE_VERSION = 3

# 网络边界：固定 HTTPS 域名、有限超时、不跟随重定向（短链展开单独逐跳校验）
_HTTP_TIMEOUT = 8
_JSON_BYTES = 256 * 1024
_ENTER_BYTES = 1024 * 1024
_PAGE_BYTES = 3 * 1024 * 1024
_WEIBO_LIVE_BYTES = 512 * 1024
_MAX_COOKIE_LEN = 32 * 1024

_SHORT_HOSTS = frozenset({"v.douyin.com", "b23.tv", "bili2233.cn", "xhslink.com"})
_SHORT_TARGET_HOSTS = frozenset({
    "v.douyin.com", "www.iesdouyin.com", "iesdouyin.com", "www.douyin.com", "douyin.com",
    "webcast.amemv.com", "live.douyin.com",
    "b23.tv", "bili2233.cn", "live.bilibili.com", "space.bilibili.com",
    "www.bilibili.com", "m.bilibili.com",
    "xhslink.com", "www.xiaohongshu.com", "xiaohongshu.com",
})

_SEC_UID_RE = re.compile(r"MS4wLjABAAAA[A-Za-z0-9_\-]{1,300}")
_BILI_UID_RE = re.compile(r"[1-9][0-9]{0,19}")
_WEIBO_UID_RE = re.compile(r"[0-9]{4,20}")
_WEIBO_ROOM_RE = re.compile(r"[0-9A-Za-z:_\-]{1,128}")
_XHS_USER_RE = re.compile(r"[0-9A-Za-z_\-]{4,64}")
_XHS_ROOM_RE = re.compile(r"[0-9A-Za-z_\-]{4,64}")
_DOUYIN_ID_RE = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
_DOUYIN_ROOM_RE = re.compile(r"[0-9]{6,32}")
_NETEASE_ID_RE = re.compile(r"[1-9][0-9]{0,19}")


def _platform(value: str) -> str:
    value = (value or "").strip().lower()
    return "bilibili" if value == "bili" else value


def _reject_json_constant(_value):
    raise ValueError("invalid JSON constant")


def _parse_json_object(raw):
    """严格解析单个 JSON 对象；非法内容、非对象、常量一律返回 None。"""
    if not raw:
        return None
    try:
        text = (raw.decode("utf-8-sig") if isinstance(raw, (bytes, bytearray))
                else str(raw))
        data = json.loads(text, parse_constant=_reject_json_constant)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _read_limited(resp, max_bytes):
    chunks = []
    total = 0
    try:
        for chunk in resp.iter_bytes():
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
    except Exception:
        return None
    return b"".join(chunks)


def _http_get(url, *, params=None, headers=None, timeout=_HTTP_TIMEOUT,
              max_bytes=_JSON_BYTES, follow_redirects=False):
    """固定 HTTPS 端点 GET：限时、限重定向、限响应体；返回 (状态码, 类型, 正文)。"""
    req_headers = {"User-Agent": UA}
    if headers:
        req_headers.update(headers)
    try:
        with httpx.Client(headers=req_headers, timeout=timeout,
                          follow_redirects=follow_redirects) as client:
            with client.stream("GET", url, params=params) as resp:
                status = resp.status_code
                ctype = str(resp.headers.get("content-type") or "").lower()
                if status != 200:
                    return status, ctype, None
                return status, ctype, _read_limited(resp, max_bytes)
    except Exception:
        return 0, "", None


def _clean_text(value, limit=60):
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _managed_cookie(platform):
    """只读复用统一管理器里已保存的登录态；失败/超限/含换行时按未登录处理。"""
    try:
        import auth
        raw = auth.get_cookie(platform) or ""
    except Exception:
        return ""
    try:
        raw = str(raw)
    except Exception:
        return ""
    if (not raw or len(raw) > _MAX_COOKIE_LEN
            or any(ch in raw for ch in ("\r", "\n", "\x00"))):
        return ""
    return raw


# ==================== 链接解析（纯离线） ====================

def parse_account_url(url):
    """账号 URL → (platform, room, uid, sec_uid)。识别不了返回 ("", "", "", "")。"""
    u = (url or "").strip()
    if not u:
        return "", "", "", ""
    m = re.search(r"live\.douyin\.com/(\d+)", u)
    if m:
        return "douyin", m.group(1), "", ""
    m = re.search(r"live\.bilibili\.com/(\d+)", u)
    if m:
        return "bili", m.group(1), "", ""
    m = re.search(r"space\.bilibili\.com/(\d+)", u)
    if m:
        return "bili", "", m.group(1), ""
    m = re.search(r"douyin\.com/user/([A-Za-z0-9_\-]+)", u)
    if m:
        return "douyin", "", "", m.group(1)
    m = re.search(r"live\.kuaishou\.com/u/([0-9A-Za-z_\-]+)", u)
    if m:
        return "kuaishou", m.group(1), "", ""
    m = (re.search(r"weibo\.com/l/wblive/p/show/([0-9A-Za-z:_\-]+)", u)
         or re.search(r"live\.weibo\.com/(?:show|room)\?(?:[^#]*&)?id=([0-9A-Za-z:_\-]+)", u))
    if m:
        return "weibo", m.group(1), "", ""
    if "xiaohongshu.com/livestream/" in u.lower():
        from toolbox import live_stream
        room = live_stream.parse_room("xiaohongshu", u)
        if room:
            return "xiaohongshu", room, "", ""
    m = re.search(r"xiaohongshu\.com/user/profile/([0-9A-Za-z_\-]{4,64})(?=[/?#]|$)", u)
    if m:
        return "xiaohongshu", "", m.group(1), ""
    m = (re.search(r"weibo\.com/u/([0-9]{4,20})(?:[/?#]|$)", u)
         or re.search(r"weibo\.com/([0-9]{4,20})(?:[/?#]|$)", u)
         or re.search(r"(?:m\.)?weibo\.cn/u/([0-9]{4,20})(?:[/?#]|$)", u)
         or re.search(r"(?:m\.)?weibo\.cn/profile/([0-9]{4,20})(?:[/?#]|$)", u))
    if m:
        return "weibo", "", m.group(1), ""
    if "163.com" in u.lower() and "/live" in u.lower():
        from toolbox import live_stream
        room = live_stream.parse_room("netease", u)
        if room:
            return "netease", room, "", ""
    ref = _parse_netease_account_url(u)
    if ref:
        return "netease", "", ref, ""
    return "", "", "", ""


def _parse_netease_account_url(url):
    """网易云歌手/用户主页链接 → artist:<id> / user:<id>（取不到返回空串）。"""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if (host != "music.163.com" and host != "y.music.163.com"
            and not host.endswith(".music.163.com")):
        return ""
    combined = (parts.path or "") + "?" + (parts.query or "") + "#" + (parts.fragment or "")
    m = re.search(r"/artist\?(?:[^#]*&)?id=(\d{1,20})(?:[&#]|$)", combined)
    if m and _NETEASE_ID_RE.fullmatch(m.group(1)):
        return "artist:" + m.group(1)
    m = re.search(r"/user(?:/home)?\?(?:[^#]*&)?id=(\d{1,20})(?:[&#]|$)", combined)
    if m and _NETEASE_ID_RE.fullmatch(m.group(1)):
        return "user:" + m.group(1)
    return ""


def douyin_sec_uid(value):
    """从抖音主页链接/纯 sec_uid 里取 sec_uid（取不到返回空串）。"""
    s = str(value or "").strip()
    m = (re.search(r"douyin\.com/user/([A-Za-z0-9_\-]+)", s)
         or re.search(r"sec_user_id=([A-Za-z0-9_\-]+)", s)
         or re.search(r"sec_uid=([A-Za-z0-9_\-]+)", s))
    if m:
        return m.group(1)
    return s if _SEC_UID_RE.fullmatch(s) else ""


def _douyin_room_from_text(s):
    m = (re.search(r"live\.douyin\.com/(\d+)", s)
         or re.search(r"web_rid=(\d+)", s)
         or re.search(r"webcast\.amemv\.com/douyin/webcast/reflow/(\d{6,})", s)
         or re.search(r"reflow/info/?(?:\?[^#]*?room_id=)(\d{6,})", s))
    return m.group(1) if m else ""


def expand_short_url(text):
    """跟随短链重定向（最多 5 跳，逐跳校验主机与协议），失败返回空串。

    只向固定短链域名发请求；重定向目标只校验协议/主机/端口，不再抓取目标页。
    """
    m = re.search(
        r"https?://(?:v\.douyin\.com|b23\.tv|bili2233\.cn|xhslink\.com)/[A-Za-z0-9_\-]+",
        str(text or ""))
    if not m:
        return ""
    url = m.group(0)
    try:
        with httpx.Client(headers={"User-Agent": UA}, timeout=6,
                          follow_redirects=False) as client:
            for _ in range(5):
                if len(url) > 4096 or any(ord(ch) < 32 for ch in url):
                    return ""
                try:
                    parts = urlsplit(url)
                except ValueError:
                    return ""
                host = (parts.hostname or "").lower()
                if (parts.scheme not in ("http", "https") or not host
                        or parts.username or parts.password or parts.port is not None
                        or host not in _SHORT_HOSTS):
                    return ""
                with client.stream("GET", url) as resp:
                    status = resp.status_code
                    loc = resp.headers.get("location") or ""
                if status in (301, 302, 303, 307, 308) and loc:
                    target = urljoin(url, loc.strip())
                    if len(target) > 4096 or any(ord(ch) < 32 for ch in target):
                        return ""
                    try:
                        tparts = urlsplit(target)
                    except ValueError:
                        return ""
                    thost = (tparts.hostname or "").lower()
                    if (tparts.scheme not in ("http", "https") or not thost
                            or tparts.username or tparts.password or tparts.port is not None
                            or thost not in _SHORT_TARGET_HOSTS):
                        return ""
                    if thost in _SHORT_HOSTS:
                        url = target
                        continue
                    return target
                if status == 200:
                    return url
                return ""
    except Exception:
        return ""
    return ""


def parse_room_input(platform, text):
    """把用户填的内容规整成房间号：房间号本身或直播间链接都接受。

    抖音支持直播间长链、web_rid、reflow 房间 ID、v.douyin.com 短链、抖音号，
    以及整段分享文案（「复制打开抖音…」里夹着的链接）。
    小红书支持 /livestream/<动态路径>/<房间号>、旧单段直播链接与 xhslink.com 短链。
    识别不了（比如抖音主页链接）返回空串，由调用方提示手填房间号。
    """
    s = str(text or "").strip()
    if not s:
        return ""
    plat = _platform(platform)
    if plat == "bilibili":
        if s.isdigit():
            return s
        m = (re.search(r"live\.bilibili\.com/(\d+)", s)
             or re.search(r"(?:roomid|room_id)=(\d+)", s))
        return m.group(1) if m else ""
    if plat == "douyin":
        if s.isdigit():
            return s
        room = _douyin_room_from_text(s)
        if room:
            return room
        if "v.douyin.com" in s:
            final = expand_short_url(s)
            if final:
                return _douyin_room_from_text(final) or (
                    final if final.isdigit() else "")
            return ""
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{1,29}", s):
            # 抖音号本身就是直播间号（room/enter 认这个 web_rid）
            return s
        m = re.search(r"(\d{6,})", s)
        return m.group(1) if m else ""
    if plat == "xiaohongshu":
        from toolbox import live_stream
        room = live_stream.parse_room("xiaohongshu", s)
        if room:
            return room
        if "xhslink.com" in s:
            final = expand_short_url(s)
            if final:
                return live_stream.parse_room("xiaohongshu", final)
        return ""
    from toolbox import live_stream
    return live_stream.parse_room(plat, s)


def kuaishou_principal(url):
    """快手主页链接（profile/{id} 或 /u/{id}）里的 principalId，也就是直播房间号。"""
    u = (url or "").strip()
    m = (re.search(r"kuaishou\.com/profile/([0-9A-Za-z_\-]+)", u)
         or re.search(r"kuaishou\.com/u/([0-9A-Za-z_\-]+)", u)
         or re.search(r"live\.kuaishou\.com/u/([0-9A-Za-z_\-]+)", u))
    if m and m.group(1) not in ("profile", "u"):
        return m.group(1)
    return ""


def bili_uid_to_room(uid, timeout=8):
    """B站 UID → 直播间号（游客接口，绝大多数主播 roomid≠uid 时也能取到）。"""
    s = str(uid or "").strip()
    if not _BILI_UID_RE.fullmatch(s):
        return ""
    status, ctype, body = _http_get(
        "https://api.live.bilibili.com/room/v1/Room/getRoomInfoOld",
        params={"mid": s},
        headers={"Referer": "https://live.bilibili.com/"},
        timeout=timeout, max_bytes=_JSON_BYTES)
    if status != 200 or body is None or "json" not in ctype:
        return ""
    data = _parse_json_object(body)
    if not data:
        return ""
    code = data.get("code")
    if type(code) is not int or code != 0:
        return ""
    info = data.get("data")
    if not isinstance(info, dict):
        return ""
    rid = info.get("roomid")
    if type(rid) is int and rid > 0:
        return str(rid)
    if isinstance(rid, str) and _BILI_UID_RE.fullmatch(rid.strip()):
        return rid.strip()
    return ""


def _douyin_api(sec_uid):
    import urllib.parse
    qs = urllib.parse.urlencode({
        "device_platform": "webapp", "aid": "6383", "channel": "channel_pc_web",
        "sec_user_id": sec_uid, "publish_video_strategy_type": "2",
        "version_code": "170400", "version_name": "17.4.0",
        "cookie_enabled": "true", "platform": "PC", "downlink": "10",
    })
    return "https://www.douyin.com/aweme/v1/web/user/profile/other/?" + qs


def _parse_douyin_profile(txt):
    """profile/other 响应 → (昵称, web_rid, 是否直播中)。"""
    if not txt or not txt.strip().startswith("{"):
        return "", "", False
    try:
        d = json.loads(txt)
    except Exception:
        return "", "", False
    if not isinstance(d, dict):
        return "", "", False
    u = d.get("user") or {}
    if not isinstance(u, dict):
        return "", "", False
    nick = _clean_text(u.get("nickname"), 60)
    try:
        live = bool(int(u.get("live_status") or 0))
    except (TypeError, ValueError):
        live = False
    rd = u.get("room_data")
    if isinstance(rd, str) and rd.strip():
        try:
            rd = json.loads(rd)
        except Exception:
            rd = None
    if not isinstance(rd, dict):
        return nick, "", live
    web_rid = ((rd.get("owner") or {}) if isinstance(rd.get("owner"), dict) else {}).get("web_rid") or ""
    web_rid = str(web_rid)
    if not _DOUYIN_ID_RE.fullmatch(web_rid):
        web_rid = ""
    return nick, web_rid, live


def resolve_douyin_many(sec_uids, timeout_ms=30000):
    """批量解析抖音主页：{sec_uid: (昵称, web_rid, 是否直播中)}。

    纯 httpx 请求 profile/other 会返回 200 + 空体（Argus 校验浏览器指纹），
    必须在 Playwright 页面上下文里 fetch 才拿得到数据（与下载器的兜底同源）。
    一批账号只起一次浏览器，逐个 fetch：4 个主播约 5 秒，比逐个起浏览器快一倍多。
    未开播时 room_data 为空 → web_rid 为空，只能拿到昵称。
    """
    secs = [s for s in dict.fromkeys(sec_uids or [])
            if isinstance(s, str) and _SEC_UID_RE.fullmatch(s)]
    result = {s: ("", "", False) for s in secs}
    if not secs:
        return result
    try:
        from toolbox.browser_process import sync_playwright
        from toolbox.browser import launch as pw_launch
    except Exception:
        return result
    try:
        with sync_playwright() as p:
            browser = pw_launch(p, headless=True,
                                args=["--disable-blink-features=AutomationControlled",
                                      "--no-sandbox", "--disable-dev-shm-usage"])
            try:
                ctx = browser.new_context(user_agent=UA, viewport={"width": 1920,
                                                                  "height": 1080},
                                          locale="zh-CN")
                ctx.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>false});")
                page = ctx.new_page()
                page.goto("https://www.douyin.com/", wait_until="domcontentloaded",
                          timeout=timeout_ms)
                page.wait_for_timeout(2500)
                for sec in secs:
                    try:
                        txt = page.evaluate(
                            """async (u) => {
                                const r = await fetch(u, {credentials: 'include'});
                                const t = await r.text();
                                return t.slice(0, 1048576);
                            }""", _douyin_api(sec))
                    except Exception:
                        continue
                    parsed = _parse_douyin_profile(txt)
                    if parsed[0] or parsed[1]:
                        result[sec] = parsed
            finally:
                browser.close()
    except Exception:
        return result
    return result


def douyin_unique_id(sec_uid, timeout=8):
    """sec_uid → 抖音号（iesdouyin 公开接口，纯 httpx，不开浏览器）。"""
    s = str(sec_uid or "").strip()
    if not _SEC_UID_RE.fullmatch(s):
        return ""
    status, ctype, body = _http_get(
        "https://www.iesdouyin.com/web/api/v2/user/info/",
        params={"sec_uid": s},
        headers={"Referer": "https://www.douyin.com/"},
        timeout=timeout, max_bytes=_JSON_BYTES)
    if status != 200 or body is None or "json" not in ctype:
        return ""
    data = _parse_json_object(body)
    if not data:
        return ""
    code = data.get("status_code")
    if type(code) is not int or code != 0:
        return ""
    info = data.get("user_info")
    if not isinstance(info, dict):
        return ""
    uid = str(info.get("unique_id") or "").strip()
    return uid if _DOUYIN_ID_RE.fullmatch(uid) else ""


def _douyin_enter(unique_id, expect_sec_uid="", timeout=8):
    """抖音号当 web_rid 请求 room/enter → (19 位 roomId, 主播 sec_uid, 昵称)。

    先访问一次 live.douyin.com/{抖音号} 拿临时游客 Cookie（只在内存里），再请求
    room/enter；响应里的 data.user.sec_uid 用来核对房间确实属于目标账号。
    未开播/乱填时 data.data 为空、status_code 非 0 或归属不一致，返回空。
    """
    s = str(unique_id or "").strip()
    if not _DOUYIN_ID_RE.fullmatch(s):
        return "", "", ""
    import urllib.parse
    params = {
        "aid": "6383", "app_name": "douyin_web", "live_id": "1",
        "device_platform": "web", "language": "zh-CN", "browser_language": "zh-CN",
        "browser_platform": "Win32", "browser_name": "Mozilla",
        "browser_version": UA, "web_rid": s,
    }
    page_url = "https://live.douyin.com/" + urllib.parse.quote(s, safe="")
    try:
        with httpx.Client(headers={"User-Agent": UA, "Referer": page_url},
                          follow_redirects=False, timeout=timeout) as client:
            try:
                with client.stream("GET", page_url) as warm:
                    pass
            except Exception:
                return "", "", ""
            with client.stream(
                    "GET", "https://live.douyin.com/webcast/room/web/enter/",
                    params=params) as r:
                if r.status_code != 200:
                    return "", "", ""
                ctype = str(r.headers.get("content-type") or "").lower()
                if "json" not in ctype:
                    return "", "", ""
                body = _read_limited(r, _ENTER_BYTES)
    except Exception:
        return "", "", ""
    data = _parse_json_object(body)
    if not data:
        return "", "", ""
    if type(data.get("status_code")) is not int or data.get("status_code") != 0:
        return "", "", ""
    payload = data.get("data")
    if not isinstance(payload, dict):
        return "", "", ""
    user = payload.get("user")
    if not isinstance(user, dict):
        return "", "", ""
    owner_sec = str(user.get("sec_uid") or "")
    if expect_sec_uid and owner_sec != expect_sec_uid:
        return "", owner_sec, ""
    nick = _clean_text(user.get("nickname"), 60)
    room_id = ""
    rooms = payload.get("data")
    if isinstance(rooms, list) and rooms and isinstance(rooms[0], dict):
        rid = rooms[0].get("id_str") or rooms[0].get("id")
        if isinstance(rid, (str, int)) and not isinstance(rid, bool):
            text = str(rid).strip()
            if _DOUYIN_ROOM_RE.fullmatch(text):
                room_id = text
    if not room_id:
        enter_rid = payload.get("enter_room_id")
        if isinstance(enter_rid, (str, int)) and not isinstance(enter_rid, bool):
            text = str(enter_rid).strip()
            if _DOUYIN_ROOM_RE.fullmatch(text):
                room_id = text
    if not room_id:
        return "", owner_sec, nick
    return room_id, owner_sec, nick


def douyin_room_id(unique_id, timeout=8, expect_sec_uid=""):
    """抖音号当 web_rid 请求 room/enter：有房间返回 19 位 roomId（未开播也算）。"""
    return _douyin_enter(unique_id, expect_sec_uid=expect_sec_uid,
                         timeout=timeout)[0]


def douyin_reflow_owner(room_id, timeout=8):
    """19 位 roomId → (直播间短号 web_rid, 主播 sec_uid, 昵称)；拿不到返回空串。

    room/enter 的离线响应里 owner 是空的，拿不到短号；reflow 接口对「有历史
    直播场次」的房间会返回 owner.web_rid（例如 封茗囧菌 → 582775732015）。
    """
    s = str(room_id or "").strip()
    if not _DOUYIN_ROOM_RE.fullmatch(s):
        return "", "", ""
    status, ctype, body = _http_get(
        "https://webcast.amemv.com/webcast/room/reflow/info/",
        params={"type_id": "0", "live_id": "1", "app_id": "1128", "room_id": s},
        headers={"Referer": "https://live.douyin.com/"},
        timeout=timeout, max_bytes=_ENTER_BYTES)
    if status != 200 or body is None or "json" not in ctype:
        return "", "", ""
    data = _parse_json_object(body)
    if not data:
        return "", "", ""
    payload = data.get("data")
    room = payload.get("room") if isinstance(payload, dict) else None
    owner = room.get("owner") if isinstance(room, dict) else None
    if not isinstance(owner, dict):
        return "", "", ""
    web_rid = str(owner.get("web_rid") or "").strip()
    if not _DOUYIN_ID_RE.fullmatch(web_rid):
        web_rid = ""
    owner_sec = str(owner.get("sec_uid") or "").strip()
    if owner_sec and not _SEC_UID_RE.fullmatch(owner_sec):
        owner_sec = ""
    nick = _clean_text(owner.get("nickname"), 60)
    return web_rid, owner_sec, nick


def resolve_douyin_offline(sec_uid, timeout=8):
    """抖音主页 → 直播间号（不开浏览器）：sec_uid → 抖音号 → 房间 → 直播间短号。

    返回 (房间号, 说明)；拿不到返回 ("", 原因)。
    """
    sec = str(sec_uid or "").strip()
    if not _SEC_UID_RE.fullmatch(sec):
        return "", "抖音账号链接无效"
    uid = douyin_unique_id(sec, timeout=timeout)
    if not uid:
        return "", "抖音主页没取到抖音号"
    room_id, owner_sec, _nick = _douyin_enter(uid, expect_sec_uid=sec, timeout=timeout)
    if not room_id:
        if owner_sec and owner_sec != sec:
            return "", "抖音号归属与账号不一致（可能是同名账号）"
        return "", "该抖音号没有直播间（可能从未开播）"
    web_rid, owner_sec, _nick = douyin_reflow_owner(room_id, timeout=timeout)
    if web_rid:
        if owner_sec and owner_sec != sec:
            return "", "直播间归属与账号不一致（可能是同名账号）"
        return web_rid, "抖音号 → 直播间短号"
    # reflow 只对有过直播场次的房间有数据；拿不到短号时抖音号同样能被 room/enter 认
    return uid, "抖音号即直播间号（未取到短号）"


def resolve_douyin_sec(sec_uid, timeout_ms=30000):
    """抖音主页 sec_uid → (昵称, web_rid, 是否直播中)。"""
    return resolve_douyin_many([sec_uid], timeout_ms=timeout_ms).get(
        sec_uid, ("", "", False))


# ==================== 微博 / 小红书主页解析 ====================

def _weibo_anchor_live(live_id, cookie, timeout=8):
    """核实微博直播 live_id 是否正在直播：("live"/"offline"/"error", 主播昵称)。"""
    headers = {
        "Referer": "https://weibo.com/",
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "Cookie": cookie,
    }
    status, ctype, body = _http_get(
        "https://weibo.com/l/pc/anchor/live",
        params={"live_id": live_id},
        headers=headers, timeout=timeout, max_bytes=_WEIBO_LIVE_BYTES)
    if status != 200 or body is None or "json" not in ctype:
        return "error", ""
    data = _parse_json_object(body)
    if not data:
        return "error", ""
    payload = data.get("data")
    if not isinstance(payload, dict):
        return "error", ""
    item = payload.get("item")
    if not isinstance(item, dict):
        return "error", ""
    state = item.get("status")
    if type(state) is not int:
        return "error", ""
    if state != 1:
        return ("offline" if state in (0, 2, 3, 4) else "error"), ""
    info = payload.get("user_info")
    name = ""
    if isinstance(info, dict):
        name = _clean_text(info.get("name") or info.get("screen_name"), 60)
    return "live", name


def _resolve_weibo_home(uid, timeout=8):
    """微博主页 UID → 当前直播 live_id（复用统一管理器只读登录态）。"""
    s = str(uid or "").strip()
    if not _WEIBO_UID_RE.fullmatch(s):
        return "", "微博账号链接无效"
    cookie = _managed_cookie("weibo")
    if not cookie:
        return "", "微博主页解析需要登录后重试；也可粘贴直播链接"
    headers = {
        "Referer": "https://weibo.com/u/" + s,
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "Cookie": cookie,
    }
    status, ctype, body = _http_get(
        "https://weibo.com/ajax/statuses/mymblog",
        params={"uid": s, "page": 1, "feature": 0},
        headers=headers, timeout=timeout, max_bytes=_PAGE_BYTES)
    if status in (301, 302, 303, 307, 308, 401, 403, 432):
        return "", "微博主页解析需要登录后重试；也可粘贴直播链接"
    if status != 200 or body is None or "json" not in ctype:
        return "", "微博主页读取失败，请稍后重试或粘贴直播链接"
    data = _parse_json_object(body)
    if not data:
        return "", "微博主页返回异常，请稍后重试或粘贴直播链接"
    payload = data.get("data")
    items = payload.get("list") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return "", "微博主页解析需要登录后重试；也可粘贴直播链接"
    cards = 0
    verify_failed = False
    for item in items[:40]:
        if not isinstance(item, dict):
            continue
        page = item.get("page_info")
        if not isinstance(page, dict) or page.get("object_type") != "live":
            continue
        oid = page.get("object_id")
        if not isinstance(oid, str):
            continue
        oid = oid.strip()
        if not _WEIBO_ROOM_RE.fullmatch(oid):
            continue
        cards += 1
        state, name = _weibo_anchor_live(oid, cookie, timeout=timeout)
        if state == "live":
            note = "微博主页当前直播（%s）" % name if name else "微博主页当前直播"
            return oid, note
        if state == "error":
            verify_failed = True
    if verify_failed:
        return "", "微博直播状态核实失败，请稍后重试或粘贴直播链接"
    if cards:
        return "", "微博主页近期直播卡片均已结束，开播后再试"
    return "", "微博主页近期没有直播卡片，开播后再试"


def _xhs_room_from_flv(url):
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    if parts.scheme and parts.scheme not in ("http", "https"):
        return ""
    m = re.search(r"/live/([0-9A-Za-z_\-]{4,64})\.(?:flv|m3u8)$",
                  parts.path or "", re.I)
    if not m:
        return ""
    room = m.group(1)
    return room if _XHS_ROOM_RE.fullmatch(room) else ""


def _xhs_room_from_path(path):
    m = re.search(r"/livestream/(?:[0-9A-Za-z_\-]+/)?([0-9A-Za-z_\-]{4,64})/?$",
                  path or "")
    if not m:
        return ""
    room = m.group(1)
    return room if _XHS_ROOM_RE.fullmatch(room) else ""


def _xhs_live_info(state):
    """解析小红书主页 __INITIAL_STATE__ 里的 liveStream → 状态与当前直播房间。"""
    live = state.get("liveStream") if isinstance(state, dict) else None
    if not isinstance(live, dict):
        return {"state": "missing"}
    if live.get("liveStatus") != "success":
        return {"state": "offline"}
    room_data = live.get("roomData")
    info = room_data.get("roomInfo") if isinstance(room_data, dict) else None
    if not isinstance(info, dict):
        return {"state": "empty"}
    title = _clean_text(info.get("roomTitle"), 120)
    deeplink = info.get("deeplink") if isinstance(info.get("deeplink"), str) else ""
    if not title and not deeplink:
        # 未开播/已结束时 liveStatus 仍可能是 success，但 roomInfo 为空壳
        return {"state": "empty"}
    if "回放" in title:
        return {"state": "replay"}
    room = ""
    nick = ""
    if deeplink:
        try:
            parts = urlsplit(deeplink)
            for key, value in parse_qsl(parts.query, keep_blank_values=False):
                if key == "host_nickname" and not nick:
                    nick = _clean_text(value, 60)
                elif key == "flvUrl" and not room:
                    room = _xhs_room_from_flv(value)
            if not room and parts.path:
                room = _xhs_room_from_path(parts.path)
        except ValueError:
            pass
    if not room:
        rid = info.get("roomId")
        if type(rid) is int and rid > 0:
            room = str(rid)
        elif isinstance(rid, str) and _DOUYIN_ROOM_RE.fullmatch(rid.strip()):
            room = rid.strip()
    if not _XHS_ROOM_RE.fullmatch(room):
        return {"state": "empty"}
    return {"state": "live", "room": room, "nick": nick, "title": title}


def _resolve_xhs_home(uid, timeout=8):
    """小红书主页 user_id → 当前直播房间号（复用统一管理器只读登录态）。"""
    s = str(uid or "").strip()
    if not _XHS_USER_RE.fullmatch(s):
        return "", "小红书账号链接无效"
    cookie = _managed_cookie("xiaohongshu")
    if not cookie:
        return "", "小红书主页解析需要登录后重试；也可粘贴直播链接"
    headers = {
        "User-Agent": XHS_MOBILE_UA,
        "xy-common-params": "platform=iOS&sid=session.1722166379345546829388",
        "referer": "https://app.xhs.cn/",
        "Cookie": cookie,
    }
    status, ctype, body = _http_get(
        "https://www.xiaohongshu.com/user/profile/" + quote(s, safe=""),
        headers=headers, timeout=timeout, max_bytes=_PAGE_BYTES)
    if status in (301, 302, 303, 307, 308):
        return "", "小红书主页解析需要登录后重试；也可粘贴直播链接"
    if status != 200 or body is None:
        return "", "小红书主页读取失败，请稍后重试或粘贴直播链接"
    if "html" not in ctype and "json" not in ctype:
        return "", "小红书主页返回异常，请稍后重试或粘贴直播链接"
    text = body.decode("utf-8", "replace")
    title_match = re.search(r"<title[^>]*>(.*?)</title>", text, re.S)
    page_title = _clean_text(html.unescape(title_match.group(1)) if title_match else "", 120)
    nick_match = re.search(r"<title[^>]*>@(.*?) 的个人主页</title>", text, re.S)
    nick = _clean_text(html.unescape(nick_match.group(1)) if nick_match else "", 60)
    state_match = re.search(
        r"<script>window\.__INITIAL_STATE__=(.*?)</script>", text, re.S)
    state = None
    if state_match:
        raw = state_match.group(1).replace("undefined", "null")
        state = _parse_json_object(raw)
    if not state:
        if "登录" in page_title:
            return "", "小红书主页解析需要登录后重试；也可粘贴直播链接"
        return "", ("小红书主页读取异常，请稍后重试或粘贴直播链接")
    if "liveStream" not in state and ("login" in state or "登录" in page_title):
        return "", "小红书主页解析需要登录后重试；也可粘贴直播链接"
    info = _xhs_live_info(state)
    if info.get("state") == "live":
        who = _clean_text(info.get("nick") or nick, 60)
        note = "小红书主页当前直播（%s）" % who if who else "小红书主页当前直播"
        return info["room"], note
    if info.get("state") == "replay":
        return "", "小红书主页显示直播回放，不是进行中的直播"
    who = _clean_text(info.get("nick") or nick, 60)
    if who:
        return "", "小红书未开播（%s），开播后再试" % who
    return "", "小红书主页未检测到直播，开播后再试"


def netease_room_info(room, timeout=8):
    """LOOK 直播间号 → (状态, 主播昵称, 主播网易云用户 ID, 是否直播中)。

    参考 github.com/ihmily/DouyinLiveRecorder 的 Look 直播取数（其 weapi 接口
    api.look.163.com/weapi/livestream/room/get/v3 按 {"liveRoomNo": 房间号} 查询）；
    网易云网页游客接口 music.163.com/api/livestream/room/get 同样只需房间号、
    不依赖登录，按同一份房间与主播数据核实房间。状态："ok" / "not_found" / "error"。
    """
    s = str(room or "").strip()
    if not re.fullmatch(r"\d{3,20}", s):
        return "error", "", "", False
    try:
        r = httpx.get("https://music.163.com/api/livestream/room/get",
                      params={"liveRoomNo": s},
                      headers={"User-Agent": UA, "Referer": "https://look.163.com/"},
                      timeout=timeout, follow_redirects=False)
        status = getattr(r, "status_code", 200)
        raw = getattr(r, "content", b"")
        if status != 200 or len(raw) > 256 * 1024:
            return "error", "", "", False
        data = r.json()
    except Exception:  # noqa: BLE001 - 网络 / 非 JSON 响应按未核实处理
        return "error", "", "", False
    if not isinstance(data, dict):
        return "error", "", "", False
    code = data.get("code")
    if type(code) is int and code == 404:
        return "not_found", "", "", False
    if type(code) is not int or code != 200:
        return "error", "", "", False
    info = data.get("data")
    anchor = info.get("anchor") if isinstance(info, dict) else None
    if not isinstance(anchor, dict):
        return "error", "", "", False
    live = info.get("liveStatus") == 1
    return ("ok", str(anchor.get("nickName") or ""),
            str(anchor.get("userId") or ""), live)


# ==================== 解析入口 ====================

def can_resolve_room(platform, url) -> bool:
    """账号主页是否能自动得到直播间号（可用于待开播主播持续重试与自动补号）。

    网易云歌手/用户主页只能识别是否 LOOK 主播，不能得到房间号，因此不算。
    """
    plat, room, uid, sec = parse_account_url(url)
    if room:
        return True
    plat = _platform(plat) or _platform(platform)
    if plat == "bilibili":
        return bool(uid)
    if plat == "douyin":
        return bool(sec)
    if plat == "kuaishou":
        return bool(kuaishou_principal(url))
    if plat in ("weibo", "xiaohongshu"):
        return bool(uid)
    return False


def can_resolve(platform, url) -> bool:
    """这条账号链接有没有可自动解析的信息（含网易云主页的主播身份识别）。"""
    if can_resolve_room(platform, url):
        return True
    plat, _room, uid, _sec = parse_account_url(url)
    plat = _platform(plat) or _platform(platform)
    return plat == "netease" and bool(uid)


def identify_only(platform, url) -> bool:
    """只做主播身份识别、无法自动得到直播间号的账号（目前是网易云主页）。"""
    return can_resolve(platform, url) and not can_resolve_room(platform, url)


def needs_live_state(platform, url) -> bool:
    """主页解析依赖当前直播状态和已保存登录态的账号（未勾选直播时不在后台预取）。"""
    plat, room, uid, _sec = parse_account_url(url)
    if room or not uid:
        return False
    return _platform(plat or platform) in ("weibo", "xiaohongshu")


def _netease_json_get(url, *, params=None, headers=None, timeout=8):
    status, ctype, body = _http_get(url, params=params, headers=headers,
                                    timeout=timeout, max_bytes=_JSON_BYTES)
    if status != 200 or body is None:
        return None
    if "json" not in ctype and "text/plain" not in ctype:
        return None
    data = _parse_json_object(body)
    if not data or type(data.get("code")) is not int or data.get("code") != 200:
        return None
    return data


def _netease_artist_head(artist_id, timeout=8):
    """歌手 ID → {昵称, 是否 LOOK 主播}；读取失败返回 None。"""
    s = str(artist_id or "").strip()
    if not _NETEASE_ID_RE.fullmatch(s):
        return None
    data = _netease_json_get(
        "https://music.163.com/api/artist/head/info/get",
        params={"id": s},
        headers={"Referer": "https://music.163.com/artist?id=" + s},
        timeout=timeout)
    if not data:
        return None
    payload = data.get("data")
    if not isinstance(payload, dict):
        return None
    artist = payload.get("artist") if isinstance(payload.get("artist"), dict) else {}
    user = payload.get("user") if isinstance(payload.get("user"), dict) else None
    nick = _clean_text(user.get("nickname"), 60) if user else ""
    if not nick:
        nick = _clean_text(artist.get("name"), 60)
    if not nick and user is None and not artist:
        return None
    if user is None:
        # 没有关联网易云用户的歌手不具备 LOOK 主播身份
        anchor = False
    else:
        raw = user.get("anchor")
        anchor = raw if isinstance(raw, bool) else None
    return {"nick": nick, "anchor": anchor}


def _netease_user_detail(user_id, timeout=8):
    """网易云用户 ID → {昵称, 关联歌手 ID}；读取失败返回 None。"""
    s = str(user_id or "").strip()
    if not _NETEASE_ID_RE.fullmatch(s):
        return None
    data = _netease_json_get(
        "https://music.163.com/api/v1/user/detail/" + s,
        headers={"Referer": "https://music.163.com/user/home?id=" + s},
        timeout=timeout)
    if not data:
        return None
    profile = data.get("profile")
    if not isinstance(profile, dict):
        return None
    nick = _clean_text(profile.get("nickname"), 60)
    artist_raw = profile.get("artistId")
    artist_id = ""
    if type(artist_raw) is int and artist_raw > 0:
        artist_id = str(artist_raw)
    elif isinstance(artist_raw, str) and _NETEASE_ID_RE.fullmatch(artist_raw.strip()):
        artist_id = artist_raw.strip()
    return {"nick": nick, "artist_id": artist_id}


def _netease_anchor_note(nick, anchor):
    who = _clean_text(nick, 24)
    if anchor is True:
        return (f"{who} 是 LOOK 主播；请粘贴直播链接或房间号" if who
                else "该网易云账号是 LOOK 主播；请粘贴直播链接或房间号")
    if anchor is False:
        return (f"{who} 未开通 LOOK 直播；可粘贴直播链接" if who
                else "该网易云账号未开通 LOOK 直播；可粘贴直播链接")
    return (f"{who} 的 LOOK 房间号未公开；请粘贴直播链接或房间号" if who
            else "该网易云账号未公开 LOOK 房间号；请粘贴直播链接或房间号")


def _resolve_netease_home(ref):
    """网易云歌手/用户主页 → 识别是否 LOOK 主播并给出提示（不返回房间号）。

    网易云公开接口只能按 LOOK 房间号查主播，歌手/用户 ID 不能反查房间号；
    这里查询公开接口只做主播身份识别与明确提示。
    """
    ref = str(ref or "").strip()
    kind, sep, ident = ref.partition(":")
    if not sep or not _NETEASE_ID_RE.fullmatch(ident or ""):
        return "", "网易云账号链接无效"
    if kind == "artist":
        info = _netease_artist_head(ident)
        if info is None:
            return "", "网易云主页读取失败，请稍后重试或粘贴直播链接"
        return "", _netease_anchor_note(info.get("nick"), info.get("anchor"))
    if kind == "user":
        profile = _netease_user_detail(ident)
        if profile is None:
            return "", "网易云主页读取失败，请稍后重试或粘贴直播链接"
        head = None
        if profile.get("artist_id"):
            head = _netease_artist_head(profile["artist_id"])
        anchor = head.get("anchor") if isinstance(head, dict) else None
        nick = profile.get("nick") or (head or {}).get("nick") or ""
        return "", _netease_anchor_note(nick, anchor)
    return "", "网易云账号链接无效"


def _resolve_netease_room(room):
    """网易云直播链接里的房间号：用 LOOK 房间接口核实房间与主播。

    房间明确不存在时拒绝；网络异常等无法核实时仍以链接里的房间号为准，
    避免已在播的账号因一次查询失败被缓存成空结果。
    """
    state, nick, _uid, _live = netease_room_info(room)
    if state == "ok":
        return room, (f"网易云 LOOK 直播间（{nick}）" if nick else "网易云 LOOK 直播间")
    if state == "not_found":
        return "", "网易云直播间不存在或已失效"
    return room, "网易云 LOOK 直播间（未核实）"


def resolve_room(platform, url, allow_browser=True):
    """解析直播间号，返回 (room, note)。room 为空时 note 说明原因。"""
    plat, room, uid, sec = parse_account_url(url)
    if room:
        plat = _platform(plat) or _platform(platform)
        if plat == "netease":
            return _resolve_netease_room(room)
        return room, "链接里直接带直播间号"
    plat = _platform(plat) or _platform(platform)
    if plat == "bilibili" and uid:
        rid = bili_uid_to_room(uid)
        if rid:
            return rid, "B站空间自动解析"
        return "", "B站接口没查到直播间"
    if plat == "kuaishou":
        pid = kuaishou_principal(url)
        if pid:
            return pid, "快手主页 ID 即直播间号"
        return "", "快手链接里没有 ID"
    if plat == "douyin" and sec:
        room, note = resolve_douyin_offline(sec)
        if room:
            return room, note
        if not allow_browser:
            return "", note or "抖音需要浏览器解析"
        nick, rid, live = resolve_douyin_sec(sec)
        if rid:
            return rid, "抖音主页自动解析"
        if nick:
            return "", f"抖音未开播（{nick}），开播后再试"
        return "", note or "抖音主页没取到数据"
    if plat == "weibo" and uid:
        return _resolve_weibo_home(uid)
    if plat == "xiaohongshu" and uid:
        return _resolve_xhs_home(uid)
    if plat == "netease" and uid:
        return _resolve_netease_home(uid)
    return "", "该平台主页链接推不出直播间号"


def resolve_many(items, allow_browser=True):
    """批量解析 [(platform, url)] → [(room, note)]（与 items 一一对应）。

    抖音先走「抖音号 → room/enter → reflow 短号」的离线链路；离线拿不到的再共用
    一次浏览器会话兜底，其余平台各走 resolve_room（微博 / 小红书主页走各自受限
    主页请求）。非浏览器的部分并发跑（最多 6 路），9 个账号从十几秒降到 2~3 秒。
    """
    items = list(items or [])
    out = [("", "该平台主页链接推不出直播间号") for _ in items]
    if not items:
        return out

    tasks = []
    for index, (platform, url) in enumerate(items):
        plat, room, _uid, sec = parse_account_url(url)
        if room and _platform(plat or platform) != "netease":
            out[index] = (room, "链接里直接带直播间号")
            continue
        tasks.append((index, platform, url, sec))

    def one(task):
        index, platform, url, sec = task
        if _platform(platform) == "douyin" and sec:
            return resolve_douyin_offline(sec)
        return resolve_room(platform, url, allow_browser=False)

    browser_secs = {}
    if tasks:
        with ThreadPoolExecutor(max_workers=min(6, len(tasks))) as pool:
            results = list(pool.map(one, tasks))
        for (index, platform, _url, sec), (got, note) in zip(tasks, results):
            out[index] = (got, note) if got else ("", note)
            if not got and sec and _platform(platform) == "douyin":
                browser_secs.setdefault(sec, []).append(index)
    if browser_secs and allow_browser:
        profiles = resolve_douyin_many(list(browser_secs))
        for sec, idxs in browser_secs.items():
            nick, rid, _live = profiles.get(sec, ("", "", False))
            if rid:
                value = (rid, "抖音主页自动解析")
            elif nick:
                value = ("", "抖音未开播（%s），开播后再试" % nick)
            else:
                value = out[idxs[0]]
            for index in idxs:
                out[index] = value
    return out


# ==================== 缓存 ====================

def load_cache() -> dict:
    return live_config_store.load_rooms("accounts")


def cached_room(account_id, url="") -> str:
    """缓存里该账号已知的直播间号（链接变了就不复用旧结果）。"""
    entry = load_cache().get(account_id) or {}
    if url and entry.get("url") and entry.get("url") != url:
        return ""
    return str(entry.get("room") or "")


def stale(account_id) -> bool:
    """缓存是旧版算法写的（例如把抖音号当房间号）：已有房间号也要重解析一次。"""
    entry = load_cache().get(account_id) or {}
    return bool(entry) and int(entry.get("v") or 0) != CACHE_VERSION


def cached_note(account_id, url="") -> str:
    """缓存里上一轮解析的说明（用于输入框占位提示：为什么还没号）。"""
    entry = load_cache().get(account_id) or {}
    if url and entry.get("url") and entry.get("url") != url:
        return ""
    if entry.get("room"):
        return ""
    return str(entry.get("note") or "")


def _empty_ttl(platform):
    return (LIVE_STATE_EMPTY_TTL if _platform(platform) in ("douyin", "weibo", "xiaohongshu")
            else EMPTY_TTL)


def should_try(account_id, platform, url) -> bool:
    """是否需要（重新）解析：没记录 / 链接变了 / 上次是空结果且过了重试间隔。"""
    entry = load_cache().get(account_id)
    if not entry:
        return True
    if int(entry.get("v") or 0) != CACHE_VERSION:
        return True  # 老版本缓存重解析一次
    if url and entry.get("url") and entry.get("url") != url:
        return True
    if entry.get("room"):
        return False
    try:
        age = time.time() - float(entry.get("ts") or 0)
    except (TypeError, ValueError):
        return True
    return age >= _empty_ttl(platform)


def remember(account_id, platform, url, room, note=""):
    """记录解析结果（空结果也记录，用于重试节流）。"""
    if not account_id:
        return
    return live_config_store.update_rooms("accounts", {str(account_id): {
        "platform": _platform(platform),
        "url": url or "",
        "room": str(room or ""),
        "note": note or "",
        "ts": time.time(),
        "v": CACHE_VERSION,
    }})
