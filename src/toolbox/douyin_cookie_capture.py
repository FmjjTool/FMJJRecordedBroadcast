"""Pure helpers for safely capturing a fresh Douyin browser login."""

import re


DOUYIN_LOGIN_COOKIE_NAMES = frozenset({"sessionid", "sessionid_ss"})
_COOKIE_NAME = re.compile(r"^[!#$%&'*+\-.^_\x60|~0-9A-Za-z]+$")


def browser_seed_cookie(platform: str, load_stored_cookie) -> str:
    """Avoid even loading a stored Douyin session into a fresh login context."""
    if str(platform or "").lower() == "douyin":
        return ""
    if not callable(load_stored_cookie):
        raise TypeError("账号读取接口不可用")
    return str(load_stored_cookie() or "")


def should_import_legacy_profile(platform: str) -> bool:
    """Legacy Chromium profiles must not silently restore a Douyin session."""
    return str(platform or "").lower() != "douyin"


def has_login_cookie(cookie_jar: dict) -> bool:
    return any(cookie_jar.get(name) for name in DOUYIN_LOGIN_COOKIE_NAMES)


def capture_douyin_cookies(cookies) -> dict[str, str]:
    """Keep only Douyin-domain cookies and discard ambiguous duplicate names.

    The auth store intentionally uses a flat Cookie header. If same-name
    cookies from different domains or paths carry different values, there is
    no safe way to preserve browser scoping in that format, so omit that name.
    """
    values: dict[str, set[str]] = {}
    for cookie in cookies or ():
        if not isinstance(cookie, dict):
            continue
        domain = str(cookie.get("domain") or "").strip().lower().lstrip(".")
        if domain != "douyin.com" and not domain.endswith(".douyin.com"):
            continue
        name = cookie.get("name")
        value = cookie.get("value")
        if (not isinstance(name, str) or not _COOKIE_NAME.fullmatch(name)
                or not isinstance(value, str) or not value
                or any(ch in value for ch in ";\r\n")):
            continue
        values.setdefault(name, set()).add(value)
    return {name: next(iter(cookie_values))
            for name, cookie_values in values.items() if len(cookie_values) == 1}


def serialize_cookie_jar(cookie_jar: dict) -> str:
    """Serialize validated cookie pairs without exposing values to logs."""
    pairs = []
    for name, value in sorted((cookie_jar or {}).items()):
        if (isinstance(name, str) and _COOKIE_NAME.fullmatch(name)
                and isinstance(value, str) and value
                and not any(ch in value for ch in ";\r\n")):
            pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def save_cookie_capture(cookie_jar: dict, writer) -> None:
    """Send a sanitized capture through the injected account-store writer."""
    if not callable(writer):
        raise TypeError("账号保存接口不可用")
    cookie_string = serialize_cookie_jar(cookie_jar)
    if not cookie_string:
        raise ValueError("没有可保存的抖音登录数据")
    writer("douyin", cookie_string)
