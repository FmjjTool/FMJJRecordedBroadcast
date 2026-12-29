"""Playwright storage_state 的加密持久化与登录态采集。

浏览器登录态除了 Cookie 还包含 localStorage；只保存扁平 Cookie 会丢失
origin/localStorage，重新注入后页面可能仍显示未登录。本模块把
storage_state 用与 cookies.json 相同的本机密钥加密后保存，供内部浏览器
重新打开时恢复。任何调用都不打印、复制或明文落盘登录数据。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from urllib.parse import urlsplit

from toolbox.config_manager import get_config_dir

MAX_STATE_BYTES = 4 * 1024 * 1024
MAX_COOKIES = 512
MAX_ORIGINS = 32
MAX_LOCAL_ITEMS = 512
MAX_LOCAL_VALUE = 256 * 1024
_platform_re = re.compile(r"[A-Za-z0-9_-]{1,64}")
_LOCK = threading.RLock()


def _state_path():
    return get_config_dir() / "browser_login_states.json"


def _read_all() -> dict:
    path = _state_path()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {"version": 1, "states": {}}
    except OSError:
        return {"version": 1, "states": {}}
    if len(raw) > MAX_STATE_BYTES:
        return {"version": 1, "states": {}}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return {"version": 1, "states": {}}
    if not isinstance(data, dict) or data.get("version") != 1:
        return {"version": 1, "states": {}}
    states = data.get("states")
    if not isinstance(states, dict):
        states = {}
    return {"version": 1, "states": {
        key: value for key, value in states.items()
        if isinstance(key, str) and isinstance(value, str)
    }}


def _write_all(data: dict) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_STATE_BYTES:
        raise ValueError("登录态快照超过安全大小限制")
    fd, temp_name = tempfile.mkstemp(
        prefix=".browser-login-state-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _clean_state(state) -> dict | None:
    if not isinstance(state, dict):
        return None
    cookies = state.get("cookies")
    origins = state.get("origins")
    if not isinstance(cookies, list) or len(cookies) > MAX_COOKIES:
        return None
    if not isinstance(origins, list) or len(origins) > MAX_ORIGINS:
        return None
    clean_cookies = []
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        name, value = cookie.get("name"), cookie.get("value")
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        if not name or len(name) > 256 or len(value) > 65536:
            continue
        row = {key: cookie[key] for key in (
            "name", "value", "domain", "path", "expires", "httpOnly",
            "secure", "sameSite") if key in cookie}
        clean_cookies.append(row)
    clean_origins = []
    for origin in origins:
        if not isinstance(origin, dict):
            continue
        url = str(origin.get("origin") or "")
        if not url.startswith("https://") or len(url) > 2048:
            continue
        items = []
        for item in origin.get("localStorage") or []:
            if not isinstance(item, dict):
                continue
            name, value = item.get("name"), item.get("value")
            if (isinstance(name, str) and isinstance(value, str)
                    and 0 < len(name) <= 512 and len(value) <= MAX_LOCAL_VALUE
                    and len(items) < MAX_LOCAL_ITEMS):
                items.append({"name": name, "value": value})
        clean_origins.append({"origin": url, "localStorage": items})
    if not clean_cookies and not clean_origins:
        return None
    return {"cookies": clean_cookies, "origins": clean_origins}


def save_state(platform: str, state: dict | None, *, expected_account=None) -> bool:
    """加密保存；空/非法状态或加密不可用时返回 False，不写明文。"""
    if not isinstance(platform, str) or not _platform_re.fullmatch(platform):
        raise ValueError("平台标识无效")
    clean = _clean_state(state)
    if clean is None:
        return False
    try:
        import auth
        account = expected_account or auth.cookie_account_ref(platform)
        if type(account) is not auth.CookieAccountRef or account.platform != platform:
            return False
        if account.managed:
            auth.save_account_browser_state(
                platform, json.dumps(clean, ensure_ascii=False), expected=account)
            return True
        encrypted = auth._encrypt_cookie(json.dumps(clean, ensure_ascii=False))
    except Exception:
        return False
    if not encrypted:
        return False
    with auth.cookie_identity_lease(platform):
        if auth.cookie_account_ref(platform).key != account.key:
            return False
        with _LOCK:
            data = _read_all()
            data["states"][platform] = encrypted
            _write_all(data)
    return True


def load_state(platform: str, *, expected_account=None) -> dict | None:
    if not isinstance(platform, str) or not _platform_re.fullmatch(platform):
        return None
    try:
        import auth
        account = expected_account or auth.cookie_account_ref(platform)
        if type(account) is not auth.CookieAccountRef or account.platform != platform:
            return None
        text = auth.load_account_browser_state(platform, expected=account)
        if text is not None:
            return _clean_state(json.loads(text)) if text else None
        with _LOCK:
            encrypted = _read_all()["states"].get(platform)
        if auth.cookie_account_ref(platform).key != account.key:
            return None
    except Exception:
        return None
    if not isinstance(encrypted, str) or not encrypted:
        return None
    try:
        import auth
        raw = auth._decrypt_cookie(encrypted)
        state = json.loads(raw)
    except Exception:
        return None
    return _clean_state(state)


def clear_state(platform: str, *, expected_account=None) -> bool:
    if not isinstance(platform, str) or not _platform_re.fullmatch(platform):
        return False
    try:
        import auth
        account = expected_account or auth.cookie_account_ref(platform)
        if type(account) is not auth.CookieAccountRef or account.platform != platform:
            return False
        if account.managed:
            auth.save_account_browser_state(platform, "", expected=account)
            return True
    except Exception:
        return False
    with auth.cookie_identity_lease(platform):
        if auth.cookie_account_ref(platform).key != account.key:
            return False
        with _LOCK:
            data = _read_all()
            if platform not in data["states"]:
                return True
            data["states"].pop(platform, None)
            _write_all(data)
    return True


def has_live_cookie(state, names, *, now: float | None = None) -> bool:
    """storage_state 中是否存在未过期的指定名称 Cookie（只判断，不返回值）。"""
    if not isinstance(state, dict):
        return False
    cookies = state.get("cookies")
    if not isinstance(cookies, list) or not isinstance(names, (set, frozenset, tuple, list)):
        return False
    wanted = {str(name) for name in names if name}
    if not wanted:
        return False
    moment = time.time() if now is None else now
    for cookie in cookies:
        if not isinstance(cookie, dict) or not cookie.get("value"):
            continue
        if str(cookie.get("name")) not in wanted:
            continue
        expires = cookie.get("expires")
        if isinstance(expires, (int, float)) and not isinstance(expires, bool) \
                and 0 < expires < moment:
            continue
        return True
    return False


def _allowed_origin(value, domains) -> str:
    try:
        url = urlsplit(str(value or ""))
        host = (url.hostname or "").lower()
        if (url.scheme != "https" or url.port not in (None, 443)
                or url.username or url.password):
            return ""
        for domain in domains:
            if host == domain or host.endswith("." + domain):
                return f"https://{host}"
    except (TypeError, ValueError):
        pass
    return ""


def capture_state(context, previous: dict | None = None, *,
                  cookies=None, domains=("kuaishou.com",)) -> dict:
    """被动读取当前页面/框架的 localStorage，不开新页、不导航。"""
    domains = tuple(str(d).lower() for d in domains if isinstance(d, str) and d)
    origins = {}
    for row in (previous or {}).get("origins") or []:
        if not isinstance(row, dict):
            continue
        origin = _allowed_origin(row.get("origin"), domains)
        if not origin:
            continue
        items = []
        for item in row.get("localStorage") or []:
            if (isinstance(item, dict) and isinstance(item.get("name"), str)
                    and isinstance(item.get("value"), str)
                    and len(items) < MAX_LOCAL_ITEMS):
                items.append({"name": item["name"], "value": item["value"]})
        origins[origin] = {"origin": origin, "localStorage": items}
    seen = set()
    for page in list(getattr(context, "pages", []) or []):
        for frame in list(getattr(page, "frames", []) or []):
            try:
                origin = _allowed_origin(frame.url, domains)
            except Exception:
                continue
            if not origin or origin in seen:
                continue
            try:
                snapshot = frame.evaluate(
                    "() => ({origin: location.origin, localStorage: "
                    "Object.keys(localStorage).map(name => ({name, value: localStorage.getItem(name)}))})")
            except Exception:
                continue
            if (not isinstance(snapshot, dict)
                    or _allowed_origin(snapshot.get("origin"), domains) != origin):
                continue
            items = []
            for item in snapshot.get("localStorage") or []:
                if (isinstance(item, dict) and isinstance(item.get("name"), str)
                        and isinstance(item.get("value"), str)
                        and len(item["value"]) <= MAX_LOCAL_VALUE
                        and len(items) < MAX_LOCAL_ITEMS):
                    items.append({"name": item["name"], "value": item["value"]})
            origins[origin] = {"origin": origin, "localStorage": items}
            seen.add(origin)
    rows = context.cookies() if cookies is None else cookies
    return _clean_state({"cookies": list(rows or []),
                         "origins": list(origins.values())}) or {"cookies": [], "origins": []}
