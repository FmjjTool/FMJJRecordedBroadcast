"""小红书账号采集：游客 HTTP 拉主页 __INITIAL_STATE__（粉丝/关注/获赞），
游客被频控时回退 Cookie。"""

import asyncio
import re

from ._http_safety import (
    MAX_PROFILE_HTML_BYTES,
    ResponseValidationError,
    read_bounded_text_response,
)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")


def _sync_collect(user_id=None) -> dict:
    import httpx
    from platforms.xiaohongshu import _balanced_json, _parse_cn_count

    if isinstance(user_id, bool) or not isinstance(user_id, (str, int)):
        return {"platform": "xiaohongshu", "error": "小红书用户标识无效"}
    user_id = str(user_id).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", user_id):
        return {"platform": "xiaohongshu", "error": "小红书用户标识无效"}

    url = f"https://www.xiaohongshu.com/user/profile/{user_id}"

    def _pull(cookie: str = ""):
        headers = {"User-Agent": UA,
                   "Referer": "https://www.xiaohongshu.com/",
                   "Accept-Language": "zh-CN,zh;q=0.9"}
        if cookie:
            headers["Cookie"] = cookie
        try:
            with httpx.stream(
                "GET",
                url,
                headers=headers,
                timeout=20,
                follow_redirects=False,
            ) as resp:
                page = read_bounded_text_response(
                    resp,
                    MAX_PROFILE_HTML_BYTES,
                    allowed_media_types=("text/html", "application/xhtml+xml"),
                )
            data = _balanced_json(page, r"window\.__INITIAL_STATE__")
            if not isinstance(data, dict):
                return None, {}, "页面解析失败（可能需要 Cookie）"
            user_data = data.get("user")
            if not isinstance(user_data, dict):
                return None, {}, "页面未返回用户资料"
            upd = user_data.get("userPageData")
            if not isinstance(upd, dict):
                return None, {}, "页面未返回用户资料"
            basic = upd.get("basicInfo")
            if not isinstance(basic, dict):
                return None, {}, "页面未返回用户资料"
            return basic, upd, None
        except ResponseValidationError as exc:
            return None, {}, str(exc)
        except Exception as exc:
            # 各种失败统一三元组，游客网络/解析异常也能接上 Cookie 回退。
            return None, {}, f"请求失败（{type(exc).__name__}）"

    basic, upd, err = _pull()
    if not basic:
        # 游客被频控（页面无用户数据）→ Cookie 重试
        try:
            from auth import get_cookie
            ck = get_cookie("xiaohongshu") or ""
        except Exception:
            ck = ""
        if ck:
            basic, upd, err = _pull(ck)
    if not basic:
        return {"platform": "xiaohongshu",
                "error": err or "无用户数据（游客被限流，可在 Cookie 管理登录小红书后重试）"}
    fans = following = likes = 0
    interactions = upd.get("interactions")
    if interactions is not None and not isinstance(interactions, list):
        return {"platform": "xiaohongshu", "error": "页面接口结构已变化"}
    for it in interactions or []:
        if not isinstance(it, dict):
            return {"platform": "xiaohongshu", "error": "页面接口结构已变化"}
        t = it.get("type")
        if t == "fans":
            fans = _parse_cn_count(it.get("count"))
        elif t == "follows":
            following = _parse_cn_count(it.get("count"))
        elif t == "interaction":
            likes = _parse_cn_count(it.get("count"))
    return {
        "platform": "xiaohongshu",
        "name": basic.get("nickname") or "",
        "fans": fans,
        "following": following,
        "likes": likes,
        "sign": basic.get("desc") or "",
        "uid": basic.get("redId") or "",
    }


async def collect(user_id=None) -> dict:
    try:
        return await asyncio.to_thread(_sync_collect, user_id)
    except Exception as e:
        return {"platform": "xiaohongshu", "error": str(e)}
