import asyncio
import base64
from contextlib import ExitStack
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

from ..config import DOUYIN_SEC_UID
from ._http_safety import (
    ResponseValidationError,
    parse_json_response,
)
from toolbox.browser import launch as pw_launch

# 统计有效性的最低要求：粉丝/获赞/作品至少一项有数字，否则整条记录不算成功。
_STAT_KEYS = ("fans", "likes", "video_count")
_SEC_UID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,256}\Z")
_PLAYWRIGHT_PROFILE_MAX_BYTES = 1024 * 1024
_PLAYWRIGHT_PROFILE_PATH = "/aweme/v1/web/user/profile/other/"
_PLAYWRIGHT_SELF_PATH = "/aweme/v1/web/user/profile/self/"
_PLAYWRIGHT_SELF_MAX_BYTES = 256 * 1024
_PLAYWRIGHT_SLOTS = threading.BoundedSemaphore(4)
_PLAYWRIGHT_OPERATION_SECONDS = 90
_HEADER_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}\Z")
_PLAYWRIGHT_CDP_READ_SIZE = 64 * 1024
_PLAYWRIGHT_CDP_MAX_READS = 4096
_PROFILE_INT_FIELDS = (
    "follower_count", "mplatform_followers_count", "following_count",
    "total_favorited", "aweme_count", "gender",
)
_PROFILE_TEXT_FIELDS = ("nickname", "signature", "short_id", "uid")
_PROFILE_MAX_COUNT = 10**12
_PROFILE_MAX_TEXT = 4096
_PLAYWRIGHT_CDP_READ_TIMEOUT = 15


def _normalized_sec_uid(value) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    normalized = str(value).strip()
    return normalized if _SEC_UID_PATTERN.fullmatch(normalized) else None


def _header_entries(headers) -> list[tuple[str, str]]:
    if isinstance(headers, dict):
        headers = list(headers.items())
    if not isinstance(headers, (list, tuple)) or len(headers) > 64:
        return []
    entries = []
    total = 0
    for item in headers:
        if isinstance(item, dict):
            name, value = item.get("name"), item.get("value")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            name, value = item
        else:
            name = getattr(item, "name", None)
            value = getattr(item, "value", None)
        if (type(name) is not str or type(value) is not str
                or not _HEADER_TOKEN.fullmatch(name) or len(value) > 4096
                or any(ord(ch) < 32 or ord(ch) > 126 for ch in value)):
            return []
        total += len(name) + len(value) + 4
        if total > 16384:
            return []
        entries.append((name, value.strip()))
    return entries


def _validate_playwright_profile_metadata(
    url_text: str, status: int, headers, expected_sec_uid: str,
    *, expected_host="www.douyin.com", expected_path=_PLAYWRIGHT_PROFILE_PATH,
    user_query_key="sec_user_id", max_bytes=_PLAYWRIGHT_PROFILE_MAX_BYTES,
) -> list[tuple[str, str]]:
    try:
        if (type(url_text) is not str or len(url_text) > 16384
                or any(ord(ch) < 32 or ord(ch) > 126 for ch in url_text)):
            raise ResponseValidationError("unexpected browser profile response")
        url = urlsplit(url_text)
        query = parse_qs(url.query, keep_blank_values=True, max_num_fields=128)
        if (url.scheme != "https" or url.hostname != expected_host
                or url.port not in (None, 443) or url.username or url.password
                or url.fragment
                or url.path != expected_path
                or (user_query_key is not None and query.get(user_query_key) != [expected_sec_uid])
                or type(status) is not int or status != 200):
            raise ResponseValidationError("unexpected browser profile response")
    except ResponseValidationError:
        raise
    except Exception:
        raise ResponseValidationError("unexpected browser profile response") from None

    entries = _header_entries(headers)
    if not entries:
        raise ResponseValidationError("browser profile response headers are invalid")
    grouped = {}
    for name, value in entries:
        grouped.setdefault(name.lower(), []).append(value)
    for name in ("content-type", "content-length", "content-encoding",
                 "transfer-encoding", "content-range", "location"):
        if len(grouped.get(name, [])) > 1:
            raise ResponseValidationError("duplicate browser profile response header")
    if ("content-range" in grouped or ("content-length" in grouped
            and "transfer-encoding" in grouped)):
        raise ResponseValidationError("unexpected browser profile response framing")
    content_types = grouped.get("content-type", [])
    if len(content_types) != 1 or content_types[0].partition(";")[0].strip().lower() != "application/json":
        raise ResponseValidationError("unexpected browser profile content type")
    content_lengths = grouped.get("content-length", [])
    if len(content_lengths) > 1:
        raise ResponseValidationError("duplicate browser profile content length")
    if content_lengths:
        content_length = content_lengths[0]
        if not re.fullmatch(r"[0-9]{1,12}", content_length):
            raise ResponseValidationError("invalid browser profile content length")
        if int(content_length) > max_bytes:
            raise ResponseValidationError("browser profile response exceeds size limit")
    return entries


def _parse_http_profile_response(response, expected_sec_uid: str, *, shared=False) -> dict:
    raw_headers = getattr(getattr(response, "raw", None), "headers", None)
    headers = raw_headers if hasattr(raw_headers, "items") else getattr(response, "headers", None)
    entries = list(headers.items()) if hasattr(headers, "items") else headers
    entries = _validate_playwright_profile_metadata(
        getattr(response, "url", None), getattr(response, "status_code", None),
        entries, expected_sec_uid,
        expected_host="www.iesdouyin.com" if shared else "www.douyin.com",
        expected_path="/web/api/v2/user/info/" if shared else _PLAYWRIGHT_PROFILE_PATH,
        user_query_key="sec_uid" if shared else "sec_user_id",
    )
    encodings = [value.lower() for name, value in entries if name.lower() == "content-encoding"]
    if len(encodings) > 1 or encodings and encodings != ["identity"]:
        raise ResponseValidationError("unexpected profile response encoding")
    data = parse_json_response(response, max_bytes=_PLAYWRIGHT_PROFILE_MAX_BYTES)
    if type(data.get("status_code")) is not int or data["status_code"] != 0:
        raise ResponseValidationError("profile API status is invalid")
    return _record_from_user(data.get("user_info" if shared else "user"), expected_sec_uid)


def _validated_profile_user(value: dict, expected_sec_uid: str | None = None) -> dict:
    if not isinstance(value, dict):
        raise ResponseValidationError("browser profile user structure is invalid")
    result = {}
    for field in _PROFILE_INT_FIELDS:
        if field not in value or value[field] is None:
            continue
        raw = value[field]
        if isinstance(raw, bool):
            raise ResponseValidationError("browser profile count is invalid")
        if isinstance(raw, int):
            parsed = raw
        elif isinstance(raw, str) and re.fullmatch(r"[0-9]{1,13}", raw.strip()):
            parsed = int(raw.strip())
        else:
            raise ResponseValidationError("browser profile count is invalid")
        field_max = 2 if field == "gender" else _PROFILE_MAX_COUNT
        if parsed < 0 or parsed > field_max:
            raise ResponseValidationError("browser profile count is out of range")
        result[field] = parsed
    for field in _PROFILE_TEXT_FIELDS:
        if field not in value or value[field] is None:
            continue
        raw = value[field]
        if not isinstance(raw, str) or len(raw) > _PROFILE_MAX_TEXT:
            raise ResponseValidationError("browser profile text field is invalid")
        result[field] = raw
    if "custom_verify" in value and value["custom_verify"] is not None:
        raw = value["custom_verify"]
        if not isinstance(raw, (bool, str)) or isinstance(raw, str) and len(raw) > _PROFILE_MAX_TEXT:
            raise ResponseValidationError("browser profile verification field is invalid")
        result["custom_verify"] = raw
    for field in ("avatar_larger", "avatar_medium", "avatar_168x168"):
        if field not in value or value[field] is None:
            continue
        obj = value[field]
        if not isinstance(obj, dict):
            raise ResponseValidationError("browser profile avatar structure is invalid")
        urls = obj.get("url_list")
        if not isinstance(urls, list) or len(urls) > 16:
            raise ResponseValidationError("browser profile avatar list is invalid")
        clean_urls = []
        for item in urls:
            if not isinstance(item, str) or len(item) > _PROFILE_MAX_TEXT:
                raise ResponseValidationError("browser profile avatar URL is invalid")
            parsed = urlsplit(item)
            if (parsed.scheme != "https" or not parsed.hostname
                    or parsed.username or parsed.password):
                raise ResponseValidationError("browser profile avatar URL is invalid")
            clean_urls.append(item)
        result[field] = {"url_list": clean_urls}
    if expected_sec_uid and "sec_uid" in value:
        if not isinstance(value["sec_uid"], str) or value["sec_uid"] != expected_sec_uid:
            raise ResponseValidationError("browser profile user does not match request")
    return result


def _read_cdp_profile_body(cdp, stream_handle: str, *,
                           max_bytes=_PLAYWRIGHT_PROFILE_MAX_BYTES, deadline=None) -> bytes:
    chunks = []
    total = 0
    deadline = min(time.monotonic() + _PLAYWRIGHT_CDP_READ_TIMEOUT,
                   deadline if deadline is not None else float("inf"))
    try:
        for _ in range(_PLAYWRIGHT_CDP_MAX_READS):
            if time.monotonic() >= deadline:
                raise ResponseValidationError("browser profile response timed out")
            result = cdp.send("IO.read", {"handle": stream_handle, "size": _PLAYWRIGHT_CDP_READ_SIZE})
            if time.monotonic() >= deadline:
                raise ResponseValidationError("browser profile response timed out")
            if not isinstance(result, dict):
                raise ResponseValidationError("browser profile stream is invalid")
            data = result.get("data")
            if (not isinstance(data, str)
                    or type(result.get("eof")) is not bool
                    or type(result.get("base64Encoded", False)) is not bool
                    or len(data) > _PLAYWRIGHT_CDP_READ_SIZE * 2):
                raise ResponseValidationError("browser profile stream is invalid")
            if result.get("base64Encoded"):
                try:
                    chunk = base64.b64decode(data, validate=True)
                except Exception:
                    raise ResponseValidationError("browser profile stream is invalid") from None
            else:
                chunk = data.encode("utf-8")
            if len(chunk) > _PLAYWRIGHT_CDP_READ_SIZE:
                raise ResponseValidationError("browser profile stream exceeded read size")
            total += len(chunk)
            if total > max_bytes:
                raise ResponseValidationError("browser profile response exceeds size limit")
            if chunk:
                chunks.append(chunk)
            if result.get("eof") is True:
                return b"".join(chunks)
        raise ResponseValidationError("browser profile response read limit exceeded")
    finally:
        try:
            cdp.send("IO.close", {"handle": stream_handle})
        except Exception:
            raise ResponseValidationError("browser profile stream close failed") from None


def _parse_cdp_payload(event: dict, cdp, expected_sec_uid=None, *, identity=False, deadline=None) -> dict:
    from platforms.douyin_posts_http import _Budget, _json

    request = event.get("request")
    url = request.get("url") if isinstance(request, dict) else None
    status = event.get("responseStatusCode")
    headers = event.get("responseHeaders")
    if not isinstance(url, str):
        raise ResponseValidationError("browser profile response URL is invalid")
    cap = _PLAYWRIGHT_SELF_MAX_BYTES if identity else _PLAYWRIGHT_PROFILE_MAX_BYTES
    _validate_playwright_profile_metadata(
        url, status, headers, expected_sec_uid,
        expected_path=_PLAYWRIGHT_SELF_PATH if identity else _PLAYWRIGHT_PROFILE_PATH,
        user_query_key=None if identity else "sec_user_id", max_bytes=cap,
    )
    request_id = event.get("requestId")
    if (type(request_id) is not str or not 0 < len(request_id) <= 256
            or any(ord(ch) < 32 or ord(ch) > 126 for ch in request_id)):
        raise ResponseValidationError("browser profile request id is invalid")
    stream = cdp.send("Fetch.takeResponseBodyAsStream", {"requestId": request_id})
    stream_handle = stream.get("stream") if isinstance(stream, dict) else None
    if (type(stream_handle) is not str or not 0 < len(stream_handle) <= 256
            or any(ord(ch) < 32 or ord(ch) > 126 for ch in stream_handle)):
        raise ResponseValidationError("browser profile response stream is unavailable")
    # CDP supplies decoded bytes; compressed wire lengths are not decoded lengths.
    content = _read_cdp_profile_body(cdp, stream_handle, max_bytes=cap, deadline=deadline)
    budget = _Budget(None)
    if deadline is not None:
        budget.deadline = min(budget.deadline, deadline)
    return _json(content, budget)


def _parse_cdp_profile_payload(event: dict, cdp, expected_sec_uid: str, *, deadline=None) -> dict:
    data = _parse_cdp_payload(event, cdp, expected_sec_uid, deadline=deadline)
    if type(data.get("status_code")) is not int or data.get("status_code") != 0:
        raise ResponseValidationError("browser profile API status is invalid")
    user = _validated_profile_user(data.get("user"), expected_sec_uid)
    if not any(user.get(key) is not None for key in ("follower_count", "mplatform_followers_count",
                                                   "total_favorited", "aweme_count")):
        raise ResponseValidationError("browser profile statistics are missing")
    return user


def _to_int(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _record_from_user(user_data: dict, expected_sec_uid: str | None = None) -> dict:
    """统一把抖音用户 JSON 转成采集记录。

    官方 profile 接口的 follower_count 是精确值；分享接口只有
    mplatform_followers_count（平台公开约数）。来源要跟着记录一起落库，
    否则「精确↔约数」切换时会被算成粉丝暴涨/暴跌。
    """
    user_data = _validated_profile_user(user_data, expected_sec_uid)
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

    identity_failed = False

    def _read_cookie():
        value = get_cookie("douyin")
        if value is None:
            return ""
        if (type(value) is not str or len(value) > 16384
                or (value and not value.strip())
                or any(ord(ch) < 32 or ord(ch) > 126 for ch in value)):
            raise ValueError("抖音登录状态无效")
        return value

    def _identity_matches():
        nonlocal identity_failed
        if identity_failed:
            return False
        try:
            if _read_cookie() != cookie:
                identity_failed = True
        except Exception:
            identity_failed = True
        return not identity_failed

    def _attempt(collect_fn, **kwargs):
        if not _identity_matches():
            return {"platform": "douyin", "error": "抖音登录状态已变化，本次采集已停止"}
        try:
            result = collect_fn(sec_uid, **kwargs)
        except Exception:
            result = {"platform": "douyin", "error": "抖音账号统计请求失败"}
        if not _identity_matches():
            return {"platform": "douyin", "error": "抖音登录状态已变化，本次采集已停止"}
        return result

    # 一级：先尝试管理器中已启用的登录态，避免游客响应的有效数字
    # 提前结束流程而跳过登录态刷新。
    try:
        from auth import get_cookie
        cookie = _read_cookie()
    except Exception:
        return {"platform": "douyin", "error": "抖音登录状态读取失败"}
    cookie_result = None
    if cookie:
        print("[抖音采集] 使用已启用的登录态获取最新账号统计")
        cookie_result = _attempt(_http_collect, cookie=cookie)
        if identity_failed:
            return cookie_result
        if (not cookie_result.get("error")
                and not cookie_result.get("fans_approximate")):
            return cookie_result
        # HTTP 通道被拒时会退到浏览器（很慢）；把被拒原因打出来，
        # 否则只看到"采集很久"，不知道是接口失败还是粉丝数被降级。
        print("[抖音采集] HTTP 结果未采用（error=%r，粉丝为近似值=%r），"
              "改走浏览器兜底" % (cookie_result.get("error"),
                                  cookie_result.get("fans_approximate")))
        # HTTP 直调被风控或签名链变化时，用同一 Cookie 打开临时浏览器上下文。
        # 不能改用游客统计，否则可能把旧的公开值写成当前账号数据。
        browser_result = _attempt(_playwright_collect, cookie=cookie)
        if identity_failed:
            return browser_result
        if (not browser_result.get("error")
                and not browser_result.get("fans_approximate")):
            return browser_result
        if browser_result.get("error") or browser_result.get("fans_approximate"):
            print("[抖音采集] 浏览器结果未采用（error=%r，粉丝为近似值=%r）"
                  % (browser_result.get("error"), browser_result.get("fans_approximate")))
        http_detail = cookie_result.get("error") or "仅取得近似粉丝"
        browser_detail = browser_result.get("error") or "仅取得近似粉丝"
        return {"platform": "douyin",
                "error": f"抖音登录态未取得最新账号统计（HTTP：{http_detail}；浏览器：{browser_detail}）"}

    # 二级：登录态失败或只返回约数时，再试游客 HTTP。
    guest_result = _attempt(_http_collect, cookie="")
    if identity_failed:
        return guest_result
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
    sec_uid = _normalized_sec_uid(
        DOUYIN_SEC_UID if sec_uid is None else sec_uid
    )
    if sec_uid is None:
        return {"platform": "douyin", "error": "抖音用户标识无效"}
    try:
        from ..config import MOBILE_USER_AGENT
        from platforms.douyin_posts_http import PostsSession

        # This fixed anonymous route never invokes the signing callback.
        with PostsSession("", user_agent=MOBILE_USER_AGENT, signer=lambda *_args: None) as session:
            data = session.shared_profile(sec_uid)
            if type(data.get("status_code")) is not int or data["status_code"] != 0:
                raise ResponseValidationError("share API status is invalid")
            return _record_from_user(data.get("user_info"), sec_uid)
    except ResponseValidationError:
        return {"platform": "douyin", "error": "抖音分享接口响应无效"}
    except Exception:
        return {"platform": "douyin", "error": "抖音分享接口请求失败"}


def _http_collect(sec_uid=None, cookie: str = "") -> dict:
    sec_uid = _normalized_sec_uid(
        DOUYIN_SEC_UID if sec_uid is None else sec_uid
    )
    if sec_uid is None:
        return {"platform": "douyin", "error": "抖音用户标识无效"}

    try:
        from multi_downloader import UA_PC, _douyin_abogus
        from platforms.douyin_posts_http import PostsSession

        with PostsSession(cookie, user_agent=UA_PC, signer=_douyin_abogus) as session:
            # 登录态只在采集前做一次服务端确认。原实现是
            # self_identity -> profile -> self_identity，每次请求都要单独跑一遍
            # Node a_bogus 签名 + TLS 握手 + 响应解析，是 HTTP 路径最重的固定开销。
            # 采集后那次全量身份复核改由 _sync_collect._attempt() 返回后的
            # _identity_matches() 比对 cookie 继续拦截（零网络请求）；profile
            # 响应本身仍由 _record_from_user 校验 sec_uid 与目标账号一致。
            # 浏览器兜底链路不变：此处任何异常依旧会退到 _playwright_collect。
            if cookie:
                session.self_identity()
            data = session.profile(sec_uid)
            if type(data.get("status_code")) is not int or data["status_code"] != 0:
                raise ResponseValidationError("profile API status is invalid")
            return _record_from_user(data.get("user"), sec_uid)
    except ResponseValidationError:
        return {"platform": "douyin", "error": "抖音资料接口响应无效，请稍后重试"}
    except Exception:
        return {"platform": "douyin", "error": "抖音资料接口请求失败"}


def _playwright_collect(sec_uid=None, cookie: str = "") -> dict:
    """临时上下文取统计；管理态须观察到有效且一致的自然 self 响应。"""
    sec_uid = _normalized_sec_uid(
        DOUYIN_SEC_UID if sec_uid is None else sec_uid
    )
    if sec_uid is None:
        return {"platform": "douyin", "error": "抖音用户标识无效"}
    if (type(cookie) is not str or len(cookie) > 16384
            or (cookie and not cookie.strip())
            or any(ord(ch) < 32 or ord(ch) > 126 for ch in cookie)):
        return {"platform": "douyin", "error": "抖音登录状态无效"}
    try:
        from toolbox.browser_process import sync_playwright
    except ImportError:
        return {"platform": "douyin", "error": "抖音采集浏览器不可用"}
    try:
        cookie_items = []
        if cookie:
            from toolbox.douyin_cookie_capture import browser_cookie_items
            cookie_items = browser_cookie_items(cookie)
            if not cookie_items:
                raise ValueError("invalid browser login input")
    except Exception:
        return {"platform": "douyin", "error": "抖音登录状态无效"}

    from ..config import BROWSER_USER_AGENT, PLAYWRIGHT_TIMEOUT

    user_url = f"https://www.douyin.com/user/{sec_uid}"
    if not _PLAYWRIGHT_SLOTS.acquire(blocking=False):
        return {"platform": "douyin", "error": "抖音采集浏览器繁忙"}
    browser = context = cdp = None
    deadline = time.monotonic() + _PLAYWRIGHT_OPERATION_SECONDS
    profile_error = False

    def remaining_timeout(limit):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ResponseValidationError("browser operation timed out")
        return max(1, min(limit, int(remaining * 1000)))

    def close_browser():
        nonlocal profile_error
        for resource, method in ((cdp, "detach"), (context, "close"), (browser, "close")):
            if resource is not None:
                try:
                    getattr(resource, method)()
                except Exception:
                    profile_error = True

    try:
        with sync_playwright() as pw, ExitStack() as cleanup:
            cleanup.callback(close_browser)
            from platforms.douyin_posts_http import _identity

            remaining_timeout(PLAYWRIGHT_TIMEOUT)
            browser = pw_launch(
                pw, headless=True,
                args=["--disable-blink-features=AutomationControlled", "--no-proxy-server"],
            )
            remaining_timeout(PLAYWRIGHT_TIMEOUT)
            context = browser.new_context(
                user_agent=BROWSER_USER_AGENT,
                viewport={"width": 1920, "height": 1080},
                locale="zh-CN",
                service_workers="block",
                accept_downloads=False,
            )
            if cookie_items:
                context.add_cookies(cookie_items)
            remaining_timeout(PLAYWRIGHT_TIMEOUT)
            page = context.new_page()
            page.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                "window.chrome={runtime:{}};"
            )
            page.set_default_timeout(remaining_timeout(PLAYWRIGHT_TIMEOUT * 2))
            cdp = context.new_cdp_session(page)
            user_data = {}
            attempts = {"profile": 0, "self": 0}
            viewer = None

            def on_request_paused(event):
                nonlocal profile_error, viewer
                request_id = event.get("requestId") if isinstance(event, dict) else None
                try:
                    if profile_error:
                        return
                    if time.monotonic() >= deadline or not isinstance(event, dict):
                        raise ResponseValidationError("browser response budget exceeded")
                    request = event.get("request")
                    url = request.get("url") if isinstance(request, dict) else None
                    path = urlsplit(url).path if isinstance(url, str) else None
                    kind = "self" if path == _PLAYWRIGHT_SELF_PATH else "profile"
                    attempts[kind] += 1
                    if attempts[kind] > 4:
                        raise ResponseValidationError("browser response budget exceeded")
                    if kind == "self":
                        current = _identity(_parse_cdp_payload(
                            event, cdp, identity=True, deadline=deadline))
                        if viewer is not None and current != viewer:
                            raise ResponseValidationError("browser login identity changed")
                        viewer = current
                    else:
                        user = _parse_cdp_profile_payload(event, cdp, sec_uid, deadline=deadline)
                        user_data.clear()
                        user_data.update(user)
                except Exception:
                    profile_error = True
                finally:
                    if isinstance(request_id, str) and request_id:
                        try:
                            cdp.send("Fetch.failRequest", {
                                "requestId": request_id, "errorReason": "Aborted",
                            })
                        except Exception:
                            profile_error = True

            cdp.on("Fetch.requestPaused", on_request_paused)
            patterns = [{
                "urlPattern": f"https://www.douyin.com{_PLAYWRIGHT_PROFILE_PATH}*",
                "requestStage": "Response",
            }]
            if cookie:
                patterns.append({
                    "urlPattern": f"https://www.douyin.com{_PLAYWRIGHT_SELF_PATH}*",
                    "requestStage": "Response",
                })
            cdp.send("Fetch.enable", {"patterns": patterns})
            navigation_failed = False
            try:
                page.goto(user_url, wait_until="domcontentloaded",
                          timeout=remaining_timeout(PLAYWRIGHT_TIMEOUT))
            except Exception:
                try:
                    page.goto(user_url, wait_until="commit", timeout=remaining_timeout(15000))
                except Exception:
                    navigation_failed = True
            if not navigation_failed:
                for _ in range(30):
                    if time.monotonic() >= deadline:
                        profile_error = True
                    if profile_error or (user_data and (not cookie or viewer is not None)):
                        break
                    page.wait_for_timeout(500)
            if time.monotonic() >= deadline:
                profile_error = True
            if navigation_failed:
                return {"platform": "douyin", "error": "page navigation failed"}
            if profile_error:
                return {"platform": "douyin", "error": "抖音资料接口响应校验失败"}
            if not user_data:
                return {"platform": "douyin", "error": "抖音资料接口未返回账号统计"}
            if cookie and viewer is None:
                return {"platform": "douyin", "error": "抖音登录身份未确认"}
        # Synchronous close/detach may dispatch queued responses. Publish only
        # after those callbacks and all cleanup have passed the same barrier.
        if profile_error or time.monotonic() >= deadline:
            return {"platform": "douyin", "error": "抖音资料接口响应校验失败"}
        return _record_from_user(user_data, sec_uid)
    except Exception as exc:
        from toolbox.component_trust import ComponentTrustError
        if isinstance(exc, ComponentTrustError) and str(exc):
            return {"platform": "douyin", "error": str(exc)[:120]}
        return {"platform": "douyin", "error": "抖音采集浏览器请求失败"}
    finally:
        _PLAYWRIGHT_SLOTS.release()


async def collect(sec_uid=None) -> dict:
    try:
        return await asyncio.to_thread(_sync_collect, sec_uid)
    except Exception:
        return {"platform": "douyin", "error": "抖音账号统计请求失败"}
