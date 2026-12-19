"""Cookie 身份验证：用已保存 Cookie 拉取当前登录用户名（12 平台）。

probe(platform) 返回：
    {"ok": True,  "username": "昵称"}  Cookie 有效且拿到用户名
    {"ok": True,  "username": ""}      Cookie 有效但拿不到用户名
    {"ok": None,  "username": "用户ID xxx"} 无法远程验证，展示 Cookie 中的 ID
    {"ok": None,  "username": ""}      该平台暂不支持自动验证
    {"ok": False, "username": ""}      Cookie 已失效/未登录

verify(platform, cookie) 是同一套判定，但用传入的 Cookie 串（Cookie 管理弹窗
捕获过程中即时校验用，不落盘）。

probe_details / verify_details 为管理状态补充固定失败原因；QQ 音乐、酷我、
5sing、网易云两槽在无法确认时细分原因，其它平台沿用旧验证结果并附固定回退原因。
"""

from __future__ import annotations

from urllib.parse import urlencode

try:
    from . import nick_cache
except ImportError:  # 直接以顶层模块方式导入（个别脚本 sys.path 指到 tracker/）
    import nick_cache  # type: ignore[no-redef]


_FIXED_WARNING_REASONS = {
    "invalid_input", "missing_fields", "web_verification_unsupported", "busy",
    "cancelled", "timeout", "network", "platform_restricted",
    "response_incompatible", "identity_mismatch", "profile_unconfirmed",
    "cleanup_failed", "unsupported", "unknown",
}


def _cookie_field(cookie: str, name: str) -> str:
    for part in (cookie or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return ""


def _headers(cookie: str) -> dict:
    from multi_downloader import UA_PC

    return {"User-Agent": UA_PC, "Cookie": cookie}


def probe(platform: str) -> dict:
    import auth

    # whoami 仅服务于 Cookie 管理弹窗的"状态展示/验证"——读已存储 Cookie，
    # 不受总开关限制（总开关只控制采集功能是否用 Cookie）
    if platform in ("douyin", "5sing", "qqgroup", "kuwo", "qq",
                    "netease", "netease_playlist"):
        try:
            stored = auth.load_cookies()
            if type(stored) is not dict:
                return {"ok": None, "username": ""}
            cookie = stored.get(platform, "")
        except Exception:
            return {"ok": None, "username": ""}
        return verify(platform, cookie)
    cookie = (auth.load_cookies().get(platform, "") or "").strip()
    return verify(platform, cookie)


def verify(platform: str, cookie: str) -> dict:
    """用指定 Cookie 串验证登录态（不读存储；弹窗捕获中即时校验用）。"""
    if platform == "kuaishou":
        try:
            from tracker import kuaishou_health
            kuaishou_health.install()
        except Exception:
            pass
    if platform == "douyin":
        return _douyin(cookie)
    if platform == "5sing":
        return _fivesing(cookie)
    if platform == "qqgroup":
        try:
            return _qqgroup(cookie)
        except Exception:
            return {"ok": None, "username": ""}
    if platform == "kuwo":
        return _kuwo(cookie)
    if platform == "qq":
        return _qq(cookie)
    if platform in ("netease", "netease_playlist"):
        try:
            return _netease(cookie)
        except Exception:
            return {"ok": None, "username": ""}
    cookie = (cookie or "").strip()
    if not cookie:
        return {"ok": False, "username": ""}
    fn = _VERIFIERS.get(platform)
    if fn is None:
        return {"ok": None, "username": ""}  # 该平台暂不支持自动验证
    try:
        return fn(cookie)
    except Exception:
        return {"ok": None, "username": ""}


def probe_details(platform: str) -> dict:
    """Manager diagnostics; probe() keeps its legacy result contract."""
    if type(platform) is not str:
        return {"ok": None, "username": "", "reason": "invalid_input"}
    if platform in ("5sing", "kuwo", "qq", "netease", "netease_playlist"):
        try:
            import auth

            stored = auth.load_cookies()
            if type(stored) is not dict:
                raise ValueError("Invalid account storage")
            cookie = stored.get(platform, "")
        except Exception:
            return {"ok": None, "username": "", "reason": "unknown"}
        return verify_details(platform, cookie)
    try:
        result = probe(platform)
        if type(result) is dict and result.get("ok") is None:
            return {**result, "reason": "unsupported" if platform not in _VERIFIERS
                    and platform not in ("douyin", "qqgroup") else "unknown"}
        return result
    except Exception:
        return {"ok": None, "username": "", "reason": "unknown"}


def verify_details(platform: str, cookie: str) -> dict:
    """Opt-in fixed reasons; never return remote errors or persist candidates."""
    if type(platform) is not str:
        return {"ok": None, "username": "", "reason": "invalid_input"}
    if platform in ("5sing", "kuwo", "qq", "netease", "netease_playlist"):
        try:
            from multi_downloader import UA_PC
            from platforms.login_probe import verify_login

            provider = "netease" if platform == "netease_playlist" else platform
            return verify_login(provider, cookie, user_agent=UA_PC, with_reason=True)
        except Exception:
            return {"ok": None, "username": "", "reason": "unknown"}
    try:
        result = verify(platform, cookie)
        if type(result) is dict and result.get("ok") is None:
            if result.get("reason") not in _FIXED_WARNING_REASONS:
                return {**result, "reason": "unsupported" if platform not in _VERIFIERS
                        and platform not in ("douyin", "qqgroup") else "unknown"}
        return result
    except Exception:
        return {"ok": None, "username": "", "reason": "unknown"}


def _tb_nick(cookie: str) -> str:
    """淘宝 Cookie 内的昵称字段（tracknick/dnk/_nk_ 为 URL 编码昵称）。"""
    from urllib.parse import unquote

    for name in ("tracknick", "dnk", "_nk_"):
        v = _cookie_field(cookie, name)
        if v:
            v = unquote(v).strip()
            if v:
                return v
    return ""


def _taobao(cookie: str) -> dict:
    # 远程真实验证：复用商品采集同款 mtop 接口（wandering.get，需登录会话）——
    #   ret 含 SUCCESS → 登录有效（商品采集可用）；FAIL_SYS_SESSION_EXPIRED → 登录失效；
    #   RGV587 等风控假响应 → 无法判定（ok=None，可稍后重试）。
    # 注意淘宝会话分层：网页层（i.taobao.com 跳登录）与 mtop 层独立，
    # 商品采集只依赖 mtop 层，故以 mtop 接口为准。
    unb = _cookie_field(cookie, "unb")
    nick = _tb_nick(cookie)
    id_text = nick or (f"淘宝ID {unb}" if unb else "")
    fallback = {"ok": None, "username": id_text}
    try:
        from shopping import _taobao_get_token, _taobao_mtop, get_verify_seller_id
        sid = get_verify_seller_id()
        if not sid:
            return fallback
        tk, cd = _taobao_get_token(cookie)
        data = {"direction": 1, "userId": sid, "pageSize": 20,
                "needPreNew": True, "id": 0, "curPage": 1, "preItemId": 0}
        resp = _taobao_mtop("mtop.taobao.wireless.shop.index.wandering.get",
                            "1.0", data, cd, tk)
        ret = ";".join(str(x) for x in (resp.get("ret") or []))
        if "SUCCESS" in ret:
            return {"ok": True, "username": id_text}
        if "SESSION_EXPIRED" in ret or "NEED_LOGIN" in ret:
            return {"ok": False, "username": ""}
        return fallback
    except Exception:
        return fallback


def _xianyu(cookie: str) -> dict:
    from platforms.xianyu import verify_login
    return verify_login(cookie)


def _xhs_state(html: str) -> dict:
    """取页面内嵌的 window.__INITIAL_STATE__（复用笔记解析的花括号配平逻辑）。"""
    try:
        from platforms.xiaohongshu import _balanced_json
        d = _balanced_json(html, r"window\.__INITIAL_STATE__")
    except Exception:
        return {}
    return d if isinstance(d, dict) else {}


def _xiaohongshu(cookie: str) -> dict:
    # 登录态在探索页 SSR 的 user.loggedIn / user.userInfo 里；
    # 首页（www.xiaohongshu.com/）是 JS 壳，没有 __INITIAL_STATE__，
    # 旧实现只抓首页再正则，永远解析不到 → 恒显示「无法验证」
    import requests

    h = _headers(cookie)
    h["Referer"] = "https://www.xiaohongshu.com/"
    for url in ("https://www.xiaohongshu.com/explore",
                "https://www.xiaohongshu.com/"):
        try:
            html = requests.get(url, headers=h, timeout=15).text
        except Exception:
            continue
        st = _xhs_state(html)
        if not st:
            continue
        user = st.get("user") or {}
        info = user.get("userInfo") or {}
        nick = (info.get("nickname") or info.get("nickName")
                or info.get("nick_name") or "").strip()
        guest = info.get("guest")
        if user.get("loggedIn") is True and guest is not True:
            return {"ok": True, "username": nick}
        if user.get("loggedIn") is False:
            return {"ok": False, "username": ""}
        if nick and guest is False:
            return {"ok": True, "username": nick}
        return {"ok": False, "username": ""}
    return {"ok": None, "username": ""}  # 页面没拿到 state：无法判定


def _bili(cookie: str) -> dict:
    from platforms.login_probe import verify_login

    return verify_login('bilibili', cookie, user_agent=_headers(cookie)['User-Agent'])


def _douyin(cookie: str) -> dict:
    unknown = {"ok": None, "username": ""}
    if (type(cookie) is not str or len(cookie) > 16384
            or (cookie and not cookie.strip())
            or any(ord(ch) < 32 or ord(ch) > 126 for ch in cookie)):
        return unknown
    if not cookie:
        return {"ok": False, "username": ""}
    try:
        from multi_downloader import UA_PC, _douyin_abogus
        from platforms.douyin_posts_http import PostsSession

        with PostsSession(cookie, user_agent=UA_PC, signer=_douyin_abogus) as session:
            result = session.login_status()
        return result
    except Exception:
        return unknown


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise ValueError("invalid JSON constant")


def _weibo(cookie: str) -> dict:
    from platforms.login_probe import verify_login

    return verify_login('weibo', cookie, user_agent=_headers(cookie)['User-Agent'])


def _netease(cookie: str) -> dict:
    from platforms.login_probe import verify_login

    return verify_login('netease', cookie, user_agent=_headers(cookie)['User-Agent'])


def netease_identity(cookie: str, *, transport=None) -> dict:
    """Verify the supplied in-memory session and return its stable account ID.

    Does not load stored state, follow redirects, retry, cache, or save response
    tickets. Business callers must first obtain the effective session from auth;
    unlike probe(), this function cannot bypass the manager's enabled state.
    """
    import json

    import httpx

    def result(ok=None, reason="parse_changed", account_id="", username=""):
        return {"ok": ok, "username": username, "account_id": account_id,
                "reason": reason}

    def ident(value):
        if type(value) not in (int, str):
            return ""
        text = str(value)
        return (text if text.isascii() and text.isdecimal() and len(text) <= 20
                and text[0] != "0" else "")

    if not isinstance(cookie, str) or not cookie.strip():
        return result(False, "auth_required")
    try:
        with httpx.Client(timeout=10, follow_redirects=False, transport=transport) as client:
            with client.stream(
                "POST", "https://music.163.com/api/nuser/account/get",
                headers={"Cookie": cookie, "Referer": "https://music.163.com/"},
                data={},
            ) as response:
                if response.status_code in (301, 401, 403):
                    return result(False, "auth_required")
                if response.status_code == 429:
                    return result(reason="rate_limited")
                if response.status_code != 200:
                    return result(reason="network_error")
                media = response.headers.get("content-type", "").split(";", 1)[0].strip()
                if media != "application/json" and not media.endswith("+json"):
                    return result()
                raw = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    if len(raw) + len(chunk) > 256 * 1024:
                        return result()
                    raw.extend(chunk)
        data = json.loads(raw)
        if not isinstance(data, dict):
            return result()
        code = data.get("code")
        if type(code) is not int:
            return result()
        if code in (301, 302, 401):
            return result(False, "auth_required")
        if code == 429:
            return result(reason="rate_limited")
        profile = data.get("profile")
        if code != 200 or not isinstance(profile, dict):
            return result()
        account_id = ident(profile.get("userId"))
        account = data.get("account")
        if (not account_id or (account is not None and
                (not isinstance(account, dict) or ident(account.get("id")) != account_id))):
            return result()
        username = profile.get("nickname", "")
        if not isinstance(username, str) or len(username) > 160:
            username = ""
        username = "".join(character for character in username if ord(character) >= 32)
        return result(True, "", account_id, username)
    except httpx.HTTPError:
        return result(reason="network_error")
    except (ValueError, TypeError, RecursionError):
        return result()


def _qq_hash33(skey: str) -> int:
    """QQ 音乐的 g_tk（网页内嵌页公参）：h = h*33 + ord(ch)，初值 5381。"""
    h = 5381
    for ch in (skey or ""):
        h = (h + (h << 5) + ord(ch)) & 0xFFFFFFFF
    return h & 0x7FFFFFFF


def _qq_account(cookie: str) -> tuple[str, str, int]:
    """从 Cookie 解出 (musicid, musickey, tmeLoginType)。

    QQ 登录是 QQ 号，微信登录是 0 开头的 musicid（可能带 o 前缀），两种都要认。
    """
    uid = (_cookie_field(cookie, "uin") or _cookie_field(cookie, "qqmusic_uin")
           or _cookie_field(cookie, "wxuin") or "").strip()
    if uid[:1] in ("o", "O"):
        uid = uid[1:]
    uid = uid.lstrip("0") or uid
    key = ""
    for name in ("qm_keyst", "qqmusic_key", "music_key", "musickey"):
        key = _cookie_field(cookie, name).strip()
        if key:
            break
    login_type = 1 if (_cookie_field(cookie, "tmeLoginType").strip() == "1"
                       or key.startswith("W_X")) else 2
    return uid, key, login_type


def qq_identity(cookie: str, *, transport=None) -> dict:
    """Verify an in-memory QQ session against the official self profile.

    Identity comes only from the server response to userid=0. This independent
    probe never loads stored state, uses nickname caches, retries, or saves
    response tickets; callers must obtain the effective session from auth.
    """
    import json
    import re
    import time

    import httpx

    def result(ok=None, reason="parse_changed", account_id="", encrypted_id=""):
        return {"ok": ok, "reason": reason, "account_id": account_id,
                "encrypted_account_id": encrypted_id}

    def ident(value):
        if type(value) not in (int, str):
            return ""
        text = str(value)
        return (text if re.fullmatch(r"[1-9][0-9]{0,19}", text) else "")

    def unique_object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate JSON field")
            obj[key] = value
        return obj

    def reject_constant(_value):
        raise ValueError("invalid JSON constant")

    if (not isinstance(cookie, str) or not cookie.strip()
            or len(cookie) > 65536 or not cookie.isascii()
            or any(ord(char) < 32 or ord(char) == 127 for char in cookie)):
        return result(False, "auth_required")
    uid, key, _login_type = _qq_account(cookie)
    if not ident(uid) or not key:
        return result(False, "auth_required")
    g_tk = _qq_hash33(key)
    params = {"format": "json", "cid": "205360838", "userid": "0", "uin": uid,
              "reqfrom": "1", "reqtype": "0", "ct": "20", "cv": "2276",
              "platform": "yqq.json", "g_tk": g_tk, "g_tk_new_20200303": g_tk}
    deadline = time.monotonic() + 30
    try:
        with httpx.Client(timeout=10, follow_redirects=False, verify=True,
                          transport=transport) as client:
            with client.stream(
                "GET", "https://c.y.qq.com/rsc/fcgi-bin/fcg_get_profile_homepage.fcg",
                params=params,
                headers={"Cookie": cookie, "Referer": "https://y.qq.com/",
                         "Accept": "application/json", "Accept-Encoding": "identity"},
            ) as response:
                if time.monotonic() >= deadline:
                    return result(reason="network_error")
                if response.status_code in (401, 403):
                    return result(False, "auth_required")
                if response.status_code == 429:
                    return result(reason="rate_limited")
                if response.status_code != 200:
                    return result(reason="network_error")
                media = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if media != "application/json" and not (
                        media.startswith("application/") and media.endswith("+json")):
                    return result()
                encoding = response.headers.get("content-encoding", "").strip().lower()
                if encoding not in ("", "identity"):
                    return result()
                length = response.headers.get("content-length")
                if length is not None and (not re.fullmatch(r"[0-9]+", length)
                        or len(length) > 10 or int(length) > 1024 * 1024):
                    return result()
                raw = bytearray()
                for chunk in response.iter_raw():
                    if time.monotonic() >= deadline:
                        return result(reason="network_error")
                    if len(raw) + len(chunk) > 1024 * 1024:
                        return result()
                    raw.extend(chunk)
                if time.monotonic() >= deadline:
                    return result(reason="network_error")
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                          parse_constant=reject_constant)
        if not isinstance(data, dict) or type(data.get("code")) is not int:
            return result()
        if data["code"] in (1000, -1000):
            return result(False, "auth_required")
        if data["code"] == 429:
            return result(reason="rate_limited")
        profile = data.get("data")
        if data["code"] != 0 or not isinstance(profile, dict):
            return result()
        creator = profile.get("creator")
        if not isinstance(creator, dict):
            return result()
        account_id = ident(creator.get("uin"))
        encrypted_id = creator.get("encrypt_uin")
        if (not account_id or not isinstance(encrypted_id, str)
                or not re.fullmatch(r"[!-~]{1,256}", encrypted_id)):
            return result()
        return result(True, "", account_id, encrypted_id)
    except httpx.HTTPError:
        return result(reason="network_error")
    except (ValueError, TypeError, RecursionError, httpx.StreamError):
        return result()


def _qq(cookie: str) -> dict:
    """管理状态只确认当前会话；业务稳定主体检查保持独立。"""
    try:
        from platforms.login_probe import verify_login

        return verify_login('qq', cookie, user_agent=_headers(cookie)['User-Agent'])
    except Exception:
        return {"ok": None, "username": ""}


def _kuaishou_browser_check(uid: str):
    """用与采集相同的浏览器主页链路确认登录态；仅对已保存 Cookie 调用。"""
    try:
        from platforms.kuaishou import KuaishouParser
        posts = KuaishouParser().fetch_user_posts(
            "https://www.kuaishou.com/profile/" + uid, count=1)
        return True if posts else None
    except RuntimeError as exc:
        text = str(exc)
        if "需要登录" in text or "未捕获到作品数据" in text:
            return False
        return None
    except Exception:
        return None


def _kuaishou_browser_fallback(uid: str, stored: bool, nick: str):
    if not stored:
        return None
    state = _kuaishou_browser_check(uid)
    if state is True:
        return {"ok": True, "username": nick or "已登录"}
    if state is False:
        return {"ok": False, "username": ""}
    return None


def _kuaishou(cookie: str) -> dict:
    """真实会话校验：主页 feed 接口 result=1 才算登录。

    仅凭 Cookie 名会把过期票误判为已登录；result=109/loginUrl 明确失效，
    result=50 属前端签名风控（无法判定，不冒充成功）。
    """
    import json
    import re
    import urllib.parse

    ticket = any(_cookie_field(cookie, key) for key in
                 ("kuaishou.server.web_st", "kuaishou.server.webday7_st",
                  "passToken"))
    nick = ""
    match = re.search(r"ptnick_\d+=([^;]+)", cookie)
    if match:
        raw = match.group(1).strip()
        try:
            if re.fullmatch(r"[0-9a-fA-F]+", raw) and len(raw) % 6 == 0:
                nick = bytes.fromhex(raw).decode("utf-8", "ignore")
            elif raw.startswith("%") or raw.startswith("%25"):
                nick = urllib.parse.unquote(raw)
        except Exception:
            nick = ""
    if not ticket:
        return {"ok": False, "username": ""}
    uid = ((_cookie_field(cookie, "userId")
            or _cookie_field(cookie, "userid")) or "").strip()
    if not re.fullmatch(r"[0-9]{1,32}", uid):
        return {"ok": None, "username": nick or "已保存登录票",
                "reason": "identity_mismatch"}
    stored = False
    try:
        import auth
        current = (auth.load_cookies().get("kuaishou", "") or "").strip()
        stored = bool(current) and current == cookie.strip()
    except Exception:
        stored = False
    import requests

    headers = _headers(cookie)
    headers.update({
        "Referer": "https://www.kuaishou.com/new-reco",
        "Origin": "https://www.kuaishou.com",
        "Accept": "application/json",
    })
    try:
        with requests.get("https://www.kuaishou.com/rest/wd/user/profile",
                          headers=headers, timeout=(5, 10), stream=True) as response:
            if response.status_code in (401, 403):
                return {"ok": False, "username": ""}
            if response.status_code != 200:
                return {"ok": None, "username": nick, "reason": "network"}
            length = response.headers.get("content-length")
            if length is not None and (not re.fullmatch(r"[0-9]{1,10}", length)
                                       or int(length) > 1024 * 1024):
                return {"ok": None, "username": nick,
                        "reason": "response_incompatible"}
            raw = bytearray()
            for chunk in response.iter_content(16384):
                if len(raw) + len(chunk) > 1024 * 1024:
                    return {"ok": None, "username": nick,
                            "reason": "response_incompatible"}
                raw.extend(chunk)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return {"ok": None, "username": nick, "reason": "response_incompatible"}
        result = data.get("result")
        if result in (2, 109) or data.get("loginUrl"):
            return {"ok": False, "username": ""}
        profile = data.get("userProfile") or data.get("user") or {}
        if result == 1 and isinstance(profile, dict) and profile:
            name = profile.get("user_name") or profile.get("userName") or nick
            return {"ok": True, "username": str(name or "已登录")[:64]}
        if result in (50, 2001):
            fallback = _kuaishou_browser_fallback(uid, stored, nick)
            if fallback is not None:
                return fallback
            return {"ok": None, "username": nick, "reason": "platform_restricted"}
        fallback = _kuaishou_browser_fallback(uid, stored, nick)
        if fallback is not None:
            return fallback
        return {"ok": None, "username": nick, "reason": "response_incompatible"}
    except requests.RequestException:
        return {"ok": None, "username": nick, "reason": "network"}
    except (ValueError, TypeError, RecursionError):
        return {"ok": None, "username": nick, "reason": "response_incompatible"}


def _kuwo(cookie: str) -> dict:
    """Only a bounded official response can confirm the candidate session."""
    try:
        from platforms.login_probe import verify_login

        return verify_login('kuwo', cookie, user_agent=_headers(cookie)['User-Agent'])
    except Exception:
        return {"ok": None, "username": ""}


def _kw_uname3(cookie: str) -> str:
    """解码酷我 uname3（JS escape 汉字昵称）；无该字段或解不出返回空。"""
    import re
    from urllib.parse import unquote

    v = _cookie_field(cookie, "uname3")
    if not v:
        return ""
    for _ in range(2):  # 至多剥两层 URL 编码（%25u… → %u… → 汉字由正则接手）
        d = unquote(v)
        if d == v:
            break
        v = d
    m = re.findall(r"%u([0-9a-fA-F]{4})", v)
    if m:
        return "".join(chr(int(x, 16)) for x in m)
    return v if v and "%" not in v else ""


def _kugou_nick(v: str) -> str:
    """解码酷狗 NickName（URL 百分号编码；老账号可能是 %uXXXX 或 GBK）。"""
    import re
    from urllib.parse import unquote

    v = (v or "").strip()
    if not v:
        return ""
    m = re.findall(r"%u([0-9a-fA-F]{4})", v)  # JS escape 编码（酷狗老账号）
    if m:
        return "".join(chr(int(x, 16)) for x in m)
    for _ in range(2):  # 至多剥两层（%25E6… → %E6… → 汉字）
        if "%" not in v:
            break
        for enc in ("utf-8", "gbk"):
            try:
                d = unquote(v, encoding=enc, errors="strict")
            except Exception:
                continue
            if d and d != v:
                v = d
                break
        else:
            break
    return v


def _kugoo_fields(cookie: str) -> dict:
    """解析酷狗登录态 Cookie `KuGoo`（形如 KugooID=123&NickName=%E6%AD%8C&Pic=…）。

    酷狗网页端 cmhead.min.js 的 islogined() 就是读这个 Cookie，登录态和昵称
    全在里面，并不存在独立的 KugooID Cookie——旧实现只找 KugooID 字段，导致
    明明登录了也判成"无法验证"。
    """
    raw = _cookie_field(cookie, "KuGoo")
    if not raw:
        return {}
    out = {}
    for part in raw.split("&"):
        k, _, v = part.partition("=")
        k = k.strip()
        if k:
            out[k] = v
    return out


def _kugou(cookie: str) -> dict:
    # 远程用户接口全被拦（userservice 404/passport 403/mobilecdn Access Deny），
    # 只能解析 Cookie：KuGoo（登录态本体，含 KugooID/NickName）→ 老式 KugooID+t
    kg = _kugoo_fields(cookie)
    uid = (kg.get("KugooID") or kg.get("KugouID")
           or _cookie_field(cookie, "KugooID")
           or _cookie_field(cookie, "KugouID")
           or _cookie_field(cookie, "userid"))
    nick = (_kugou_nick(kg.get("NickName") or kg.get("UserName") or "")
            or _kugou_nick(_cookie_field(cookie, "UserName")))
    if nick and nick != f"kgopen{uid}":
        return {"ok": True, "username": nick}
    if uid and (kg or _cookie_field(cookie, "t")):
        return {"ok": True, "username": f"用户ID {uid}"}
    if uid:
        return {"ok": None, "username": f"用户ID {uid}"}
    # 连 uid / KuGoo 都没有 = 明确的游客态（不是"无法验证"）
    return {"ok": False, "username": ""}


def fivesing_identity(raw: str, *, transport=None, deadline: float | None = None) -> dict:
    """Read the official 5sing self identity without reading or saving state.

    Official globals.js consumes checkStatus.isLogin and checkStatus.id.  Local
    account-looking fields, nicknames and the legacy display probe are not an
    identity authority.  Unavailable responses remain unknown, never logged in.
    """
    import json
    import math
    import re
    import time

    import httpx

    def result(ok=None, reason="parse_changed", account_id=""):
        return {"ok": ok, "account_id": account_id, "reason": reason}

    def unique_object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate response field")
            obj[key] = value
        return obj

    def reject_constant(_value):
        raise ValueError("invalid JSON constant")

    if (not isinstance(raw, str) or not raw.strip() or len(raw) > 65536
            or not raw.isascii()
            or any(ord(char) < 32 or ord(char) == 127 for char in raw)):
        return result(False, "auth_required")
    now = time.monotonic()
    if deadline is not None and (type(deadline) not in (int, float)
                                 or type(deadline) is float and not math.isfinite(deadline)):
        return result()
    deadline = min(now + 20.0, deadline) if deadline is not None else now + 20.0
    if now >= deadline:
        return result(reason="network_error")
    try:
        timeout = min(5.0, deadline - now)
        with httpx.Client(timeout=httpx.Timeout(timeout, connect=timeout),
                          follow_redirects=False, verify=True, trust_env=False,
                          transport=transport) as client:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return result(reason="network_error")
            with client.stream(
                "GET", "https://5sservice.kugou.com/user/checkstatus",
                timeout=httpx.Timeout(min(5.0, remaining)),
                headers={"Cookie": raw, "Referer": "https://5sing.kugou.com/",
                         "Accept": "application/json", "Accept-Encoding": "identity"},
            ) as response:
                if time.monotonic() >= deadline:
                    return result(reason="network_error")
                if response.status_code in (401, 403):
                    return result(False, "auth_required")
                if response.status_code == 429:
                    return result(reason="rate_limited")
                if response.status_code != 200:
                    return result(reason="network_error")
                if any(len(response.headers.get_list(name)) > 1 for name in
                       ("content-type", "content-encoding", "content-length")):
                    return result()
                media = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if media != "application/json" and not (
                        media.startswith("application/") and media.endswith("+json")):
                    return result()
                # This fixed HTTPS service mislabels uncompressed JSON as
                # text/plain. Read raw bytes only; all other encodings fail.
                if response.headers.get("content-encoding", "").lower() not in ("", "identity", "text/plain"):
                    return result()
                length = response.headers.get("content-length")
                if length is not None and (not re.fullmatch(r"[0-9]{1,10}", length)
                                          or int(length) > 1024 * 1024):
                    return result()
                body = bytearray()
                for chunk in response.iter_raw():
                    if time.monotonic() >= deadline:
                        return result(reason="network_error")
                    if len(body) + len(chunk) > 1024 * 1024:
                        return result()
                    body.extend(chunk)
                if time.monotonic() >= deadline:
                    return result(reason="network_error")
        data = json.loads(body.decode("utf-8"), object_pairs_hook=unique_object,
                          parse_constant=reject_constant)
        if not isinstance(data, dict):
            return result()
        if data.get("isLogin") is False:
            return result(False, "auth_required")
        if data.get("isLogin") is not True:
            return result()
        account_id = data.get("id")
        if type(account_id) not in (int, str):
            return result()
        account_id = str(account_id)
        if not re.fullmatch(r"[1-9][0-9]{0,19}", account_id):
            return result()
        return result(True, "", account_id)
    except httpx.HTTPError:
        return result(reason="network_error")
    except (ValueError, TypeError, RecursionError, httpx.StreamError):
        return result()


def _five_checkstatus(cookie: str) -> dict | None:
    """Read one fixed HTTPS identity route without changing authentication state."""
    try:
        from platforms.login_probe import verify_login

        return verify_login('5sing', cookie, user_agent=_headers(cookie)['User-Agent'])
    except Exception:
        return {"ok": None, "username": ""}


def _fivesing(cookie: str) -> dict:
    """5sing 登录态：只能问站内 user/checkstatus 接口。

    5sing 的登录态在服务端会话里（sl-session 这类 HttpOnly 会话 Cookie 游客也有），
    Cookie 名上没有可靠的"登录特征"；个人中心页 /my/ 的 HTML 是 JS 渲染的空壳，
    游客标记恒在，不能用它判断——只有 checkstatus 是页面自己用的登录态接口。
    """
    r = _five_checkstatus(cookie)
    if r is not None:
        return r
    return {"ok": None, "username": ""}  # 接口不可达：无法判定（不当成未登录）


def _tcdoc(cookie: str) -> dict:
    """腾讯文档：user_info 接口的 login 字段（游客态也可能带 uid Cookie，不能只看名字）。"""
    import requests

    h = _headers(cookie)
    h["Referer"] = "https://docs.qq.com/desktop"
    d = requests.get("https://docs.qq.com/cgi-bin/online_docs/user_info?u=",
                     headers=h, timeout=10).json()
    if not isinstance(d, dict):
        return {"ok": None, "username": ""}
    if d.get("login") is True:
        nick = (d.get("nick") or d.get("wx_nick") or d.get("qq_nick") or "").strip()
        return {"ok": True, "username": nick}
    # 票失效时接口不带 login 字段，只回 12100 /「尚未登录」
    if d.get("login") is False or d.get("retcode") == 12100 or d.get("cgicode") == 12100:
        return {"ok": False, "username": ""}
    return {"ok": None, "username": ""}


def _quark(cookie: str) -> dict:
    """夸克网盘：account/info 返回昵称即已登录；票失效时 code 非 OK 且无昵称。"""
    from toolbox.netdisk_http import account_probe

    h = _headers(cookie)
    h["Referer"] = "https://pan.quark.cn/"
    d = account_probe('quark', cookie, headers=h)
    if not isinstance(d, dict):
        return {"ok": None, "username": ""}
    data = d.get("data") if isinstance(d.get("data"), dict) else {}
    value = data.get('nickname')
    nick = value.strip() if isinstance(value, str) else ''
    if d.get('code') == 'OK' and nick:
        return {"ok": True, "username": nick}
    # 未登录时接口 code 为 "KO"/非 OK，data 里没有 nickname
    if str(d.get("code") or "").upper() in ("KO", "ERROR", "401") or d.get("code") == 401:
        return {"ok": False, "username": ""}
    return {"ok": None, "username": ""}


def _yun139(cookie: str) -> dict:
    """移动云盘：用签名接口列一次根目录，能列通就算登录有效。

    它的用户信息接口同样要 mcloud-sign，所以拿「读一次目录」当探活；
    展示名用 Cookie 里已打码的账号（ORCHES-I-ACCOUNT-SIMPLIFY，形如 138****8113）。
    """
    from urllib.parse import unquote

    account = ""
    for part in (cookie or "").split(";"):
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        if key.strip() == "ORCHES-I-ACCOUNT-SIMPLIFY":
            account = unquote(value.strip())
            break
    try:
        from toolbox.yun139.api import Yun139Client, UA, ysign
        from toolbox.netdisk_http import account_probe
    except Exception:
        return {"ok": None, "username": account}
    try:
        body = ysign.json_body({'parentFileId': '/',
                               'pageInfo': {'pageSize': 1, 'pageCursor': None},
                               'orderBy': 'updated_at', 'orderDirection': 'DESC'})
        payload = account_probe('yun139', cookie, data=body.encode(),
            headers=Yun139Client.authentication_headers(cookie, UA, body))
        data = payload.get('data')
        if (payload.get('success') is True and isinstance(data, dict)
                and isinstance(data.get('items'), list) and len(data['items']) <= 1
                and all(isinstance(item, dict) for item in data['items'])):
            return {'ok': True, 'username': account}
        if str(payload.get('code')) in ('04000005', '401', '403'):
            return {'ok': False, 'username': ''}
        return {'ok': None, 'username': account}
    except Exception:
        return {"ok": None, "username": account}


def _baidu(cookie: str) -> dict:
    """百度网盘：gettemplatevariable 能拿到 bdstoken 即已登录（顺带取用户名）。

    抓不到 bdstoken 但也没明确报错时返回 ok=None，让界面显示「无法验证」而不是误判失败。
    """
    from toolbox.netdisk_http import account_probe

    h = _headers(cookie)
    h["Referer"] = "https://pan.baidu.com/disk/main"
    d = account_probe('baidu', cookie,
        params={"clienttype": 0, "app_id": 250528, "web": 1,
                "fields": '["bdstoken","username"]'},
        headers=h)
    if not isinstance(d, dict):
        return {"ok": None, "username": ""}
    result = d.get("result") if isinstance(d.get("result"), dict) else {}
    if type(d.get('errno')) is int and d['errno'] == 0 and isinstance(
            result.get('bdstoken'), str) and result['bdstoken']:
        username = result.get("username", "")
        if (not isinstance(username, str) or len(username) > 256
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in username)):
            return {"ok": None, "username": ""}
        return {"ok": True, "username": username}
    if d.get("errno") in (-6, 2, 111, 116, -3):
        return {"ok": False, "username": ""}
    return {"ok": None, "username": ""}


def _115(cookie: str) -> dict:
    """115 网盘：my.115.com 的 nav 接口能返回 uname 即已登录。

    未登录时接口回 state=false（errno 40101017 这类）且没有 data；
    接口不可达或结构不认识时返回 ok=None，让界面显示「无法验证」而不是误判。
    """
    from toolbox.netdisk_http import account_probe

    h = _headers(cookie)
    h["Referer"] = "https://115.com/"
    try:
        d = account_probe('115', cookie, headers=h)
    except Exception:
        return {"ok": None, "username": ""}
    if not isinstance(d, dict):
        return {"ok": None, "username": ""}
    # 明确 state=False 是平台拒绝，即使 data 缺失或非对象也应保留
    # “未登录”分类；只有 state=True 才要求完整账户结构。
    if d.get("state") is False:
        return {"ok": False, "username": ""}
    data = d.get("data")
    if not isinstance(data, dict):
        return {"ok": None, "username": ""}
    if d.get("state") is True:
        nick = data.get("uname", data.get("user_name", ""))
        if (not isinstance(nick, str) or len(nick) > 256
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in nick)):
            return {"ok": None, "username": ""}
        nick = nick.strip()
        return {"ok": True, "username": nick}
    return {"ok": None, "username": ""}


def kugou_nick_for(userid) -> str:
    """同 userid 的酷狗昵称（酷狗概念版没有可用的用户信息接口，借主账号 Cookie）。"""
    import auth

    try:
        kg = _kugoo_fields(auth.load_cookies().get("kugou", ""))
        if userid and str(kg.get("KugooID") or "") == str(userid):
            return _kugou_nick(kg.get("NickName") or "")
    except Exception:
        pass
    return ""


def _acfun(cookie: str) -> dict:
    from platforms.login_probe import verify_login

    return verify_login('acfun', cookie, user_agent=_headers(cookie)['User-Agent'])


def _qqgroup(cookie: str) -> dict:
    """QQ群会话自检；uin 仅作本地显示标签，不作为服务端主体证明。"""
    try:
        from platforms.fan_groups import qq_login_probe
        info = qq_login_probe(cookie) or {}
        return {"ok": info.get("ok"), "username": str(info.get("username") or "")}
    except Exception:
        return {"ok": None, "username": ""}


_VERIFIERS = {
    "bilibili": _bili, "douyin": _douyin, "weibo": _weibo, "acfun": _acfun,
    "netease": _netease, "netease_playlist": _netease, "qq": _qq,
    "kuaishou": _kuaishou,
    "kuwo": _kuwo, "kugou": _kugou, "xiaohongshu": _xiaohongshu,
    "taobao": _taobao, "5sing": _fivesing, "tcdoc": _tcdoc,
    "xianyu": _xianyu,
    "quark": _quark, "baidu": _baidu, "yun139": _yun139,
    "115": _115, "qqgroup": _qqgroup,
}
