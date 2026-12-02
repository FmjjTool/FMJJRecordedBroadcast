import asyncio
import re
from urllib.parse import parse_qs, urlsplit

from ..config import DOUYIN_SEC_UID
from ._http_safety import (
    ResponseValidationError,
    parse_json_document,
    parse_json_response,
)
from toolbox.browser import launch as pw_launch

# 统计有效性的最低要求：粉丝/获赞/作品至少一项有数字，否则整条记录不算成功。
_STAT_KEYS = ("fans", "likes", "video_count")
_SEC_UID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,256}\Z")
_PLAYWRIGHT_PROFILE_MAX_BYTES = 1024 * 1024
_PLAYWRIGHT_PROFILE_PATH = "/aweme/v1/web/user/profile/other/"


def _normalized_sec_uid(value) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    normalized = str(value).strip()
    return normalized if _SEC_UID_PATTERN.fullmatch(normalized) else None


def _parse_playwright_profile_response(response, expected_sec_uid: str) -> dict:
    """Parse only the expected same-origin profile response with bounded JSON."""
    try:
        url = urlsplit(response.url)
        status = response.status
        headers = response.headers
        if (url.scheme != "https" or url.hostname != "www.douyin.com"
                or url.port not in (None, 443) or url.username or url.password
                or url.path != _PLAYWRIGHT_PROFILE_PATH
                or parse_qs(url.query, keep_blank_values=True).get("sec_user_id") != [expected_sec_uid]
                or type(status) is not int or status != 200
                or not hasattr(headers, "items")):
            raise ResponseValidationError("unexpected browser profile response")
        content_type = next((str(value) for key, value in headers.items()
                             if str(key).lower() == "content-type"), "")
        if content_type.partition(";")[0].strip().lower() != "application/json":
            raise ResponseValidationError("unexpected browser profile content type")
        content_length = next((str(value).strip() for key, value in headers.items()
                               if str(key).lower() == "content-length"), "")
        if content_length:
            if not re.fullmatch(r"[0-9]+", content_length):
                raise ResponseValidationError("invalid browser profile content length")
            if int(content_length) > _PLAYWRIGHT_PROFILE_MAX_BYTES:
                raise ResponseValidationError("browser profile response exceeds size limit")
        body = response.body()
        if not isinstance(body, bytes) or len(body) > _PLAYWRIGHT_PROFILE_MAX_BYTES:
            raise ResponseValidationError("browser profile response exceeds size limit")
        return parse_json_document(body)
    except ResponseValidationError:
        raise
    except Exception:
        raise ResponseValidationError("browser profile response is invalid") from None


def _to_int(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _record_from_user(user_data: dict) -> dict:
    """统一把抖音用户 JSON 转成采集记录。

    官方 profile 接口的 follower_count 是精确值；分享接口只有
    mplatform_followers_count（平台公开约数）。来源要跟着记录一起落库，
    否则「精确↔约数」切换时会被算成粉丝暴涨/暴跌。
    """
    avatar_url = None
    for key in ("avatar_larger", "avatar_medium", "avatar_168x168"):
        obj = user_data.get(key)
        if isinstance(obj, dict):
            urls = obj.get("url_list")
            if urls:
                avatar_url = urls[0]
                break

    exact = _to_int(user_data.get("follower_count"))
    shared = _to_int(user_data.get("mplatform_followers_count"))
    if exact is not None:
        fans, source = exact, "follower_count"
    elif shared is not None:
        fans, source = shared, "mplatform_followers_count"
    else:
        fans, source = None, None

    record = {
        "platform": "douyin",
        "name": user_data.get("nickname"),
        "fans": fans,
        "following": user_data.get("following_count"),
        "likes": user_data.get("total_favorited"),
        "sign": user_data.get("signature"),
        "video_count": user_data.get("aweme_count"),
        "avatar": avatar_url,
        "short_id": user_data.get("short_id"),
        "uid": user_data.get("uid"),
        "gender": user_data.get("gender"),
        "verified": bool(user_data.get("custom_verify")),
        "fans_source": source,
        "fans_approximate": exact is None and shared is not None,
    }
    if not any(_to_int(record.get(k)) is not None for k in _STAT_KEYS):
        raise ValueError("抖音接口未返回账号统计")
    return record


def _sync_collect(sec_uid=None) -> dict:
    """优先用统一管理的登录态获取精确统计，失败不降级为游客数据。"""
    sec_uid = _normalized_sec_uid(
        DOUYIN_SEC_UID if sec_uid is None else sec_uid
    )
    if sec_uid is None:
        return {"platform": "douyin", "error": "抖音用户标识无效"}

    def _attempt(collect_fn, **kwargs):
        try:
            return collect_fn(sec_uid, **kwargs)
        except Exception as exc:
            return {"platform": "douyin", "error": str(exc) or type(exc).__name__}

    # 一级：先尝试管理器中已启用的登录态，避免游客响应的有效数字
    # 提前结束流程而跳过登录态刷新。
    try:
        from auth import get_cookie
        cookie = get_cookie("douyin") or ""
    except Exception:
        cookie = ""
    cookie_result = None
    if cookie:
        print("[抖音采集] 使用已启用的登录态获取最新账号统计")
        cookie_result = _attempt(_http_collect, cookie=cookie)
        if (not cookie_result.get("error")
                and not cookie_result.get("fans_approximate")):
            return cookie_result
        # HTTP 直调被风控或签名链变化时，用同一 Cookie 打开临时浏览器上下文。
        # 不能改用游客统计，否则可能把旧的公开值写成当前账号数据。
        browser_result = _attempt(_playwright_collect, cookie=cookie)
        if (not browser_result.get("error")
                and not browser_result.get("fans_approximate")):
            return browser_result
        return {"platform": "douyin",
                "error": "抖音登录态未取得最新账号统计，请在账号与登录中重新登录"}

    # 二级：登录态失败或只返回约数时，再试游客 HTTP。
    guest_result = _attempt(_http_collect, cookie="")
    if not guest_result.get("error") and not guest_result.get("fans_approximate"):
        return guest_result

    # 三级：HTTP 没有精确值时，分享接口只提供平台公开约数。
    shared_result = None
    if guest_result.get("error"):
        shared_result = _attempt(_share_collect)

    # 未配置登录态时，所有游客 HTTP 结果均无效才启动游客浏览器兜底。
    browser_result = None
    candidates = (cookie_result, guest_result, shared_result)
    if not any(c and not c.get("error") for c in candidates):
        browser_result = _attempt(_playwright_collect)
        if not browser_result.get("error") and not browser_result.get("fans_approximate"):
            return browser_result

    # 只剩约数/错误：优先使用认证来源，其次游客 HTTP 与分享接口。
    for candidate in (cookie_result, guest_result, shared_result, browser_result):
        if candidate and not candidate.get("error"):
            return candidate
    for candidate in (cookie_result, guest_result, shared_result, browser_result):
        if candidate and candidate.get("error"):
            return candidate
    return {"platform": "douyin", "error": "抖音账号统计接口均未返回有效数据"}


def _share_collect(sec_uid=None) -> dict:
    """官方分享接口：不需要签名与登录，只暴露平台公开约数粉丝。"""
    import requests

    from ..config import MOBILE_USER_AGENT

    sec_uid = _normalized_sec_uid(
        DOUYIN_SEC_UID if sec_uid is None else sec_uid
    )
    if sec_uid is None:
        return {"platform": "douyin", "error": "抖音用户标识无效"}
    url = f"https://www.iesdouyin.com/web/api/v2/user/info/?sec_uid={sec_uid}"
    try:
        resp = requests.get(url, headers={
            "User-Agent": MOBILE_USER_AGENT,
            "Referer": "https://www.iesdouyin.com/",
            "Accept": "application/json, text/plain, */*",
        }, timeout=15, stream=True, allow_redirects=False)
        try:
            data = parse_json_response(resp)
        finally:
            resp.close()
    except ResponseValidationError:
        return {"platform": "douyin", "error": "抖音分享接口响应无效"}
    if data.get("status_code") != 0 or not isinstance(data.get("user_info"), dict):
        return {"platform": "douyin", "error": "抖音分享接口没有返回用户"}
    return _record_from_user(data["user_info"])


def _http_collect(sec_uid=None, cookie: str = "") -> dict:
    sec_uid = _normalized_sec_uid(
        DOUYIN_SEC_UID if sec_uid is None else sec_uid
    )
    if sec_uid is None:
        return {"platform": "douyin", "error": "抖音用户标识无效"}

    import requests
    from urllib.parse import urlencode

    from multi_downloader import UA_PC, _douyin_abogus

    params = {
        "device_platform": "webapp",
        "aid": "6383",
        "version_code": "170808",
        "sec_user_id": sec_uid,
        "personal_center_strategy": "1",
    }
    query = urlencode(params)
    a_bogus = _douyin_abogus(query)
    if not a_bogus:
        return {"platform": "douyin", "error": "a_bogus 签名失败（需要本机安装 node.js）"}

    url = f"https://www.douyin.com/aweme/v1/web/user/profile/other/?{query}&a_bogus={a_bogus}"
    with requests.Session() as s:
        s.headers.update({
            "User-Agent": UA_PC,
            "Referer": "https://www.douyin.com/",
        })
        if cookie:
            s.headers["Cookie"] = cookie
        else:
            # 游客态：先访问首页拿 ttwid 等游客 cookie，否则接口直接拒绝
            try:
                seed_response = s.get(
                    "https://www.douyin.com/",
                    timeout=15,
                    stream=True,
                    allow_redirects=False,
                )
                try:
                    if not 200 <= seed_response.status_code < 300:
                        return {"platform": "douyin", "error": "抖音游客会话初始化失败"}
                finally:
                    seed_response.close()
            except Exception:
                pass

        r = s.get(url, timeout=15, stream=True, allow_redirects=False)
    try:
        data = parse_json_response(r)
    except ResponseValidationError:
        return {"platform": "douyin", "error": "抖音资料接口响应无效，请稍后重试"}
    finally:
        r.close()
    if data.get("status_code") != 0 or not data.get("user"):
        code = data.get("status_code")
        if code in (8, "8"):
            return {"platform": "douyin", "error": "需要登录：请在 Cookie 管理中登录抖音"}
        return {"platform": "douyin", "error": f"接口返回异常（status_code={code}），建议登录抖音后重试"}

    user_data = data["user"]
    try:
        return _record_from_user(user_data)
    except ValueError as exc:
        return {"platform": "douyin", "error": str(exc)}


def _playwright_collect(sec_uid=None, cookie: str = "") -> dict:
    """在临时浏览器上下文取统计；带 Cookie 时保持同一登录身份。"""
    sec_uid = _normalized_sec_uid(
        DOUYIN_SEC_UID if sec_uid is None else sec_uid
    )
    if sec_uid is None:
        return {"platform": "douyin", "error": "抖音用户标识无效"}
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {"platform": "douyin", "error": "未登录抖音：请在「Cookie 管理」中登录后再采集"}
    cookie_items = []
    if cookie:
        from toolbox.douyin_cookie_capture import browser_cookie_items
        cookie_items = browser_cookie_items(cookie)

    from ..config import BROWSER_USER_AGENT, PLAYWRIGHT_TIMEOUT

    user_url = f"https://www.douyin.com/user/{sec_uid}"
    with sync_playwright() as pw:
        browser = pw_launch(
            pw, headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        context = browser.new_context(
            user_agent=BROWSER_USER_AGENT,
            viewport={"width": 1920, "height": 1080},
            locale="zh-CN",
        )
        if cookie_items:
            try:
                context.add_cookies(cookie_items)
            except Exception:
                try:
                    context.close()
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass
                raise RuntimeError("登录态未能注入临时浏览器") from None
        page = context.new_page()
        page.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            "window.chrome={runtime:{}};"
        )
        page.set_default_timeout(PLAYWRIGHT_TIMEOUT * 2)

        user_data = {}

        def on_response(response):
            try:
                data = _parse_playwright_profile_response(response, sec_uid)
                if (type(data.get("status_code")) is int and data["status_code"] == 0
                        and isinstance(data.get("user"), dict)):
                    user_data.update(data["user"])
            except ResponseValidationError:
                pass

        page.on("response", on_response)
        navigation_failed = False
        try:
            try:
                page.goto(user_url, wait_until="domcontentloaded", timeout=PLAYWRIGHT_TIMEOUT)
            except Exception:
                try:
                    page.goto(user_url, wait_until="commit", timeout=15000)
                except Exception:
                    navigation_failed = True
            if not navigation_failed:
                for _ in range(30):
                    if user_data:
                        break
                    page.wait_for_timeout(500)
        finally:
            try:
                context.close()
            finally:
                browser.close()
        if navigation_failed:
            return {"platform": "douyin", "error": "page navigation failed"}

        if not user_data:
            return {"platform": "douyin", "error": "未登录抖音：请在「Cookie 管理」中登录后再采集"}
        try:
            return _record_from_user(user_data)
        except ValueError as exc:
            return {"platform": "douyin", "error": str(exc)}


async def collect(sec_uid=None) -> dict:
    try:
        return await asyncio.to_thread(_sync_collect, sec_uid)
    except Exception as e:
        return {"platform": "douyin", "error": str(e)}
