"""快手登录态检测的独立实现。

快手网页资料接口在登录态有效时也可能返回
`{"result": 2001, "error_msg": "[2001] antispam need captcha"}`；
这属于平台风控，不是登录失效。账号健康层必须将此类响应当成
「无法验证 / 平台限制」，不能标成「登录态已失效」。

本模块只读本机已保存 Cookie，不写文件、不打印 Cookie 值。
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse

import requests

MAX_RESPONSE_BYTES = 1024 * 1024


def _cookie_field(cookie: str, name: str) -> str:
    for part in (cookie or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return ""


def _nick(cookie: str) -> str:
    match = re.search(r"ptnick_\d+=([^;]+)", cookie)
    if not match:
        return ""
    raw = match.group(1).strip()
    try:
        if re.fullmatch(r"[0-9a-fA-F]+", raw) and len(raw) % 6 == 0:
            return bytes.fromhex(raw).decode("utf-8", "ignore")
        if raw.startswith(("%", "%25")):
            return urllib.parse.unquote(raw)
    except Exception:
        return ""
    return ""



def verify_candidate(cookie: str) -> dict:
    """用给定 Cookie 快速验证；供登录窗捕获阶段即时确认，不启动无头浏览器。"""
    cookie = (cookie or "").strip()
    if not cookie:
        return {"ok": False, "username": ""}
    ticket = any(_cookie_field(cookie, key) for key in
                 ("kuaishou.server.web_st", "kuaishou.server.webday7_st",
                  "passToken"))
    nickname = _nick(cookie)
    if not ticket:
        return {"ok": False, "username": ""}
    user_id = _cookie_field(cookie, "userId") or _cookie_field(cookie, "userid")
    if not re.fullmatch(r"[0-9]{1,32}", user_id.strip()):
        return {"ok": None, "username": nickname or "已保存登录票",
                "reason": "identity_mismatch"}

    from multi_downloader import UA_PC
    headers = {
        "User-Agent": UA_PC,
        "Cookie": cookie,
        "Referer": "https://www.kuaishou.com/new-reco",
        "Origin": "https://www.kuaishou.com",
        "Accept": "application/json",
    }
    try:
        with requests.get("https://www.kuaishou.com/rest/wd/user/profile",
                          headers=headers, timeout=(5, 10), stream=True) as response:
            if response.status_code in (401, 403):
                return {"ok": False, "username": ""}
            if response.status_code != 200:
                return {"ok": None, "username": nickname, "reason": "network"}
            length = response.headers.get("content-length")
            if (length is not None
                    and (not re.fullmatch(r"[0-9]{1,10}", length)
                         or int(length) > MAX_RESPONSE_BYTES)):
                return {"ok": None, "username": nickname,
                        "reason": "response_incompatible"}
            body = bytearray()
            for chunk in response.iter_content(16384):
                if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                    return {"ok": None, "username": nickname,
                            "reason": "response_incompatible"}
                body.extend(chunk)
    except requests.RequestException:
        return {"ok": None, "username": nickname, "reason": "network"}
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError):
        return {"ok": None, "username": nickname,
                "reason": "response_incompatible"}
    if not isinstance(data, dict):
        return {"ok": None, "username": nickname,
                "reason": "response_incompatible"}
    result = data.get("result")
    if result in (2, 109) or data.get("loginUrl"):
        return {"ok": False, "username": ""}
    if result == 1:
        profile = data.get("userProfile") or data.get("user") or {}
        if isinstance(profile, dict) and profile:
            name = profile.get("user_name") or profile.get("userName") or nickname
            return {"ok": True, "username": str(name or "已登录")[:64]}
    if result in (50, 2001):
        # 2001 = antispam need captcha；接口无法确认浏览器会话是否有效，
        # 不能仅凭票名判为已登录（与内嵌浏览器实际状态可能不一致）。
        return {"ok": None, "username": nickname, "reason": "platform_restricted"}
    return {"ok": None, "username": nickname,
            "reason": "response_incompatible"}


def _state_has_login(state) -> bool:
    """storage_state 中是否仍带可恢复的登录票（不读取或输出值）。"""
    if not isinstance(state, dict):
        return False
    cookies = state.get("cookies")
    if not isinstance(cookies, list):
        return False
    now = time.time()
    names = set()
    for c in cookies:
        if not isinstance(c, dict) or not c.get("value"):
            continue
        expires = c.get("expires")
        if (isinstance(expires, (int, float)) and not isinstance(expires, bool)
                and 0 < expires < now):
            continue
        names.add(str(c.get("name")))
    return "userId" in names and bool(
        names & {"passToken", "kuaishou.server.web_st",
                 "kuaishou.server.webday7_st"})


def probe() -> dict:
    """返回 whoami 兼容结果；优先用已保存的 storage_state 证明登录恢复。"""
    try:
        import auth
        cookie = (auth.load_cookies().get("kuaishou", "") or "").strip()
    except Exception:
        return {"ok": None, "username": "", "reason": "unknown"}
    result = verify_candidate(cookie)
    if result.get("ok") is True:
        return result
    try:
        from toolbox import login_state_store
        state = login_state_store.load_state("kuaishou")
    except Exception:
        state = None
    if _state_has_login(state):
        # 浏览器登录窗已成功保存完整 storage_state；资料接口被风控时
        # 以可恢复的加密登录态作为登录证据，避免与实际浏览器状态相反。
        return {"ok": True, "username": _nick(cookie) or "已登录"}
    return result


def install() -> None:
    """让 whoami.verify 对快手也走快速验证，避免登录窗卡在无头浏览器探测。"""
    try:
        from tracker import whoami
        whoami._VERIFIERS["kuaishou"] = verify_candidate
    except Exception:
        pass