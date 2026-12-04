import asyncio
import json
import re

from ..config import WEIBO_UID, MOBILE_USER_AGENT
from ._http_safety import (
    MAX_PROFILE_HTML_BYTES,
    MAX_PROFILE_JSON_BYTES,
    ResponseValidationError,
    parse_json_document,
    parse_json_response,
    read_bounded_text_response,
)
from toolbox.browser import launch as pw_launch

PC_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                 "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")
_MAX_VISITOR_RESPONSE_BYTES = 256 * 1024
_MAX_COOKIE_CHARS = 16_384
_UID_RE = re.compile(r"[0-9]{1,20}\Z")
_VISITOR_JSONP_RE = re.compile(
    r"\s*gen_callback\s*\(\s*(\{.*\})\s*\)\s*;?\s*\Z",
    re.DOTALL,
)
_VISITOR_TID_RE = re.compile(r"[^\x00-\x20\x7f]{1,1024}\Z")


def _validate_uid(uid: object) -> str:
    if type(uid) is bool:
        raise ResponseValidationError("微博用户标识无效")
    if type(uid) is int:
        if uid < 0 or uid > 99_999_999_999_999_999_999:
            raise ResponseValidationError("微博用户标识无效")
    elif type(uid) is not str:
        raise ResponseValidationError("微博用户标识无效")
    value = str(uid).strip()
    if not _UID_RE.fullmatch(value):
        raise ResponseValidationError("微博用户标识无效")
    return value


def _validate_cookie(cookie: object) -> str:
    if cookie is None:
        return ""
    if type(cookie) is not str:
        raise ResponseValidationError("微博登录状态不可用")
    if not cookie:
        return ""
    if (len(cookie) > _MAX_COOKIE_CHARS or "\r" in cookie or "\n" in cookie):
        raise ResponseValidationError("微博登录状态不可用")
    return cookie


def _close_response(response) -> None:
    if response is not None:
        try:
            response.close()
        except Exception:
            pass


def _read_visitor_jsonp(response) -> dict:
    body = read_bounded_text_response(
        response,
        _MAX_VISITOR_RESPONSE_BYTES,
        allowed_media_types=(
            "application/javascript", "text/javascript",
            "application/json", "text/plain",
        ),
    )
    match = _VISITOR_JSONP_RE.fullmatch(body)
    if not match:
        raise ResponseValidationError("微博访客响应结构无效")
    return parse_json_document(match.group(1))


def _parse_num(s: object) -> int | None:
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return int(s)
    s = str(s).strip()
    if not s:
        return None
    s = s.replace(",", "").replace(" ", "")
    m = re.match(r"([\d.]+)\u4e07", s)
    if m:
        return int(float(m.group(1)) * 10000)
    m = re.match(r"([\d.]+)\u4ebf", s)
    if m:
        return int(float(m.group(1)) * 100000000)
    try:
        return int(float(s))
    except (ValueError, TypeError):
        return None


def _is_vague(s: object) -> bool:
    """m端接口把粉丝数脱敏成「126.6万」这类万化文本。"""
    return isinstance(s, str) and ("万" in s or "亿" in s)


def _record_from_user(ui: dict, uid: str, source: str) -> dict:
    """把 m 端 / 桌面端用户 JSON 统一成采集记录。

    粉丝来源（精确 / 万化约数）必须跟着记录一起落库：口径切换时才能判定
    「不可比较」，而不是把 126.6万 → 1,266,412 算成粉丝暴涨。
    """
    raw_followers = ui.get("followers_count")
    counters = ui.get("status_total_counter") or {}
    likes = _parse_num(counters.get("like_cnt"))
    rounded = _is_vague(raw_followers)
    following_raw = ui.get("friends_count")
    if following_raw in (None, ""):
        following_raw = ui.get("follow_count")

    record = {
        "platform": "weibo",
        "name": ui.get("screen_name"),
        "fans": _parse_num(raw_followers),
        "following": _parse_num(following_raw),
        "weibo_count": _parse_num(ui.get("statuses_count")),
        "likes": likes,
        "sign": ui.get("description"),
        "avatar": ui.get("avatar_hd") or ui.get("profile_image_url"),
        "verified": ui.get("verified"),
        "verified_reason": ui.get("verified_reason"),
        "gender": ui.get("gender"),
        "cover": ui.get("cover_image_phone"),
        "level": ui.get("mbrank"),
        "uid": uid,
        "fans_source": f"{source}:{'rounded' if rounded else 'exact'}",
        "fans_approximate": rounded,
    }
    # 转评赞合计（卡片第二指标）：三项齐全才算，缺一项就是空而非 0。
    reposts = _parse_num(counters.get("repost_cnt"))
    comments = _parse_num(counters.get("comment_cnt"))
    if likes is not None and reposts is not None and comments is not None:
        record["interactions"] = likes + reposts + comments
    if all(record.get(k) is None for k in ("fans", "weibo_count", "likes")):
        raise ValueError("微博接口未返回账号统计")
    return record


def _precise_counts(uid: str, cookie: str = "") -> dict:
    """PC端 weibo.com/ajax/profile/info 拿精确 粉丝/关注/微博数。

    游客走 passport visitor 系统生成 SUB/SUBP；有 Cookie 直接用。
    失败返回 {}（调用方保持 m 端万化值兜底）。
    """
    import requests

    try:
        uid = _validate_uid(uid)
        cookie = _validate_cookie(cookie)
    except ResponseValidationError:
        return {}

    with requests.Session() as s:
        s.headers.update({"User-Agent": PC_USER_AGENT})
        if cookie:
            s.headers["Cookie"] = cookie
        else:
            try:
                rv = s.post(
                    "https://passport.weibo.com/visitor/genvisitor",
                    data={"cb": "gen_callback",
                          "fp": json.dumps({"os": "1", "browser": "Chrome134",
                                            "fonts": "undefined",
                                            "screenInfo": "1920*1080*24",
                                            "plugins": ""})},
                    timeout=15, allow_redirects=False, stream=True)
                try:
                    document = _read_visitor_jsonp(rv)
                finally:
                    _close_response(rv)
                data = document.get("data")
                tid = data.get("tid") if isinstance(data, dict) else None
                if (not isinstance(tid, str) or not _VISITOR_TID_RE.fullmatch(tid)):
                    return {}
                incarnation = s.get(
                    "https://passport.weibo.com/visitor/visitor",
                    params={"a": "incarnate", "t": tid, "w": "2", "c": "095",
                            "gc": "", "cb": "cross_domain", "from": "weibo",
                            "_rand": "0.123"},
                    timeout=15, allow_redirects=False, stream=True,
                )
                try:
                    read_bounded_text_response(
                        incarnation,
                        MAX_PROFILE_HTML_BYTES,
                        allowed_media_types=(
                            "text/html", "application/xhtml+xml", "application/json",
                            "application/javascript", "text/javascript", "text/plain",
                        ),
                    )
                finally:
                    _close_response(incarnation)
            except Exception:
                return {}
        try:
            r = s.get(f"https://weibo.com/ajax/profile/info?uid={uid}",
                      headers={"Referer": f"https://weibo.com/u/{uid}/",
                               "X-Requested-With": "XMLHttpRequest"},
                      timeout=15, allow_redirects=False, stream=True)
            try:
                document = parse_json_response(r, max_bytes=MAX_PROFILE_JSON_BYTES)
            finally:
                _close_response(r)
            data = document.get("data")
            if not isinstance(data, dict):
                return {}
            user = data.get("user")
            if not isinstance(user, dict):
                return {}
            out = {}
            if type(user.get("followers_count")) is int and user["followers_count"] >= 0:
                out["fans"] = user["followers_count"]
                # PC 端是精确整数：来源标记同步更新，后续才能与上次记录比较。
                out["fans_source"] = "pc:exact"
                out["fans_approximate"] = False
            if type(user.get("friends_count")) is int and user["friends_count"] >= 0:
                out["following"] = user["friends_count"]
            if type(user.get("statuses_count")) is int and user["statuses_count"] >= 0:
                out["weibo_count"] = user["statuses_count"]
            # 获赞数（m端接口无此字段）：status_total_counter.like_cnt，
            # 格式化字符串如 "6,138,945"
            stc = user.get("status_total_counter") or {}
            if not isinstance(stc, dict):
                stc = {}
            likes = _parse_num(stc.get("like_cnt"))
            if likes is not None:
                out["likes"] = likes
            # 转评赞合计只有 PC 端拿得到三项齐全的计数（m 端没有 status_total_counter）。
            reposts = _parse_num(stc.get("repost_cnt"))
            comments = _parse_num(stc.get("comment_cnt"))
            if likes is not None and reposts is not None and comments is not None:
                out["interactions"] = likes + reposts + comments
            return out
        except Exception:
            return {}


def _apply_precise(result: dict, uid: str, cookie: str, raw_followers) -> dict:
    """PC端精确数覆盖：粉丝数万化值修正 + 获赞数（m端没有该字段）。

    同时把 fans_source / fans_approximate 改成 pc:exact，避免下一次采集
    把「万化值 → 精确值」误判成粉丝变化。
    """
    if not _is_vague(raw_followers) and result.get("likes") is not None:
        return result
    precise = _precise_counts(uid, cookie)
    for k, v in precise.items():
        if v is not None:
            result[k] = v
    return result


def _sync_collect(uid=None) -> dict:
    """三级回退：① 游客 HTTP（含临时游客票重试）→ ② Cookie HTTP → ③ 游客 Playwright。

    游客成功时不读取已存 Cookie；HTTP 全部失败后才启动浏览器。
    """
    try:
        uid = _validate_uid(WEIBO_UID if uid is None else uid)
    except ResponseValidationError:
        return {"platform": "weibo", "error": "微博用户标识无效"}
    try:
        r = _http_collect(uid, cookie="")
        if not r.get("error"):
            return r
    except Exception:
        pass  # 单层请求/解析异常不能中断后续回退

    try:
        from auth import get_cookie
        cookie = get_cookie("weibo") or ""  # 仍遵守总开关与有效期
    except Exception:
        cookie = ""
    if cookie:
        print("[微博采集] 游客方式失败，接入 Cookie 重试")
        try:
            r = _http_collect(uid, cookie=cookie)
            if not r.get("error"):
                return r
        except Exception:
            pass

    try:
        r = _playwright_collect(uid)
        if not r.get("error"):
            return r
    except Exception:
        pass
    return {"platform": "weibo", "error": "游客与 Cookie 方式均失败：请在「Cookie 管理」中登录微博后重试"}


def _http_collect(uid=None, cookie: str = "") -> dict:
    import requests

    try:
        uid = _validate_uid(WEIBO_UID if uid is None else uid)
        cookie = _validate_cookie(cookie)
    except ResponseValidationError as exc:
        return {"platform": "weibo", "error": str(exc)}
    headers = {
        "User-Agent": MOBILE_USER_AGENT,
        "Referer": f"https://m.weibo.cn/u/{uid}/",
        "X-Requested-With": "XMLHttpRequest",
    }
    url = f"https://m.weibo.cn/api/container/getIndex?type=uid&value={uid}&containerid=100505{uid}"
    ui = {}
    error = "no user data from API"
    with requests.Session() as s:
        s.headers.update(headers)
        if cookie:
            s.headers["Cookie"] = cookie
        else:
            # 首页票据有时已足够；被拒时再补 SUB/SUBP，避免直接启动浏览器。
            response = None
            try:
                response = s.get(
                    "https://m.weibo.cn/", timeout=15,
                    allow_redirects=False, stream=True,
                )
                read_bounded_text_response(
                    response,
                    MAX_PROFILE_HTML_BYTES,
                    allowed_media_types=("text/html", "application/xhtml+xml"),
                )
            except Exception:
                pass
            finally:
                _close_response(response)

        for attempt in range(1 if cookie else 2):
            if attempt:
                try:
                    from platforms.weibo import WeiboParser
                    visitor_cookie = WeiboParser()._get_visitor_cookie()
                except Exception:
                    visitor_cookie = ""
                if not visitor_cookie:
                    break
                try:
                    s.headers["Cookie"] = _validate_cookie(visitor_cookie)
                except ResponseValidationError:
                    break
            response = None
            try:
                response = s.get(
                    url, timeout=15, allow_redirects=False, stream=True,
                )
                data = parse_json_response(response, max_bytes=MAX_PROFILE_JSON_BYTES)
                if type(data.get("ok")) is not int or data.get("ok") != 1:
                    error = "接口拒绝访问，请在 Cookie 管理中登录微博后重试"
                    continue
                payload = data.get("data")
                user = payload.get("userInfo") if isinstance(payload, dict) else None
                if isinstance(user, dict) and user:
                    ui = user
                    break
                error = "no user data from API"
            except Exception as exc:
                if isinstance(exc, ResponseValidationError):
                    error = "微博资料接口响应异常或已变化"
                else:
                    error = f"微博资料接口请求失败（{type(exc).__name__}）"
            finally:
                _close_response(response)
    if not ui:
        return {"platform": "weibo", "error": error}

    try:
        result = _record_from_user(ui, uid, "mobile")
    except ValueError as exc:
        return {"platform": "weibo", "error": str(exc)}
    return _apply_precise(result, uid, cookie, ui.get("followers_count"))


def _playwright_collect(uid=None) -> dict:
    """游客态兜底：本机有 Playwright 时用无头浏览器；没有则提示登录。"""
    try:
        from toolbox.browser_process import sync_playwright
    except ImportError:
        return {"platform": "weibo", "error": "未登录微博：请在「Cookie 管理」中登录后再采集"}

    from ..config import PLAYWRIGHT_TIMEOUT

    try:
        uid = _validate_uid(WEIBO_UID if uid is None else uid)
    except ResponseValidationError:
        return {"platform": "weibo", "error": "微博用户标识无效"}
    user_url = f"https://m.weibo.cn/u/{uid}"
    with sync_playwright() as pw:
        browser = pw_launch(
            pw, headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        context = browser.new_context(
            user_agent=MOBILE_USER_AGENT,
            viewport={"width": 414, "height": 896},
            locale="zh-CN",
        )
        page = context.new_page()
        page.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            "window.chrome={runtime:{}};"
        )
        page.set_default_timeout(PLAYWRIGHT_TIMEOUT)

        user_info = {}

        def on_response(response):
            if (
                "container/getIndex" in response.url
                and f"containerid=100505{uid}" in response.url
            ):
                try:
                    data = response.json()
                    if data.get("ok") == 1:
                        ui = data["data"].get("userInfo", {})
                        user_info.update(ui)
                except Exception:
                    pass

        page.on("response", on_response)
        try:
            page.goto(user_url, wait_until="domcontentloaded", timeout=PLAYWRIGHT_TIMEOUT)
        except Exception:
            try:
                page.goto(user_url, wait_until="commit", timeout=15000)
            except Exception:
                context.close()
                browser.close()
                return {"platform": "weibo", "error": "page navigation failed"}

        for _ in range(20):
            if user_info:
                break
            page.wait_for_timeout(500)
        context.close()
        browser.close()

        if not user_info:
            return {"platform": "weibo", "error": "未登录微博：请在「Cookie 管理」中登录后再采集"}
        try:
            result = _record_from_user(user_info, uid, "playwright")
        except ValueError as exc:
            return {"platform": "weibo", "error": str(exc)}
        return _apply_precise(result, uid, "", user_info.get("followers_count"))


async def collect(uid=None) -> dict:
    try:
        return await asyncio.to_thread(_sync_collect, uid)
    except Exception:
        return {"platform": "weibo", "error": "微博数据暂时不可用，请稍后重试"}
