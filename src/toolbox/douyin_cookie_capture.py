"""Pure helpers for safely capturing a fresh Douyin browser login."""

import hashlib
import re


DOUYIN_LOGIN_COOKIE_NAMES = frozenset({"sessionid", "sessionid_ss"})
_COOKIE_NAME = re.compile(r"^[!#$%&'*+\-.^_\x60|~0-9A-Za-z]+$")


def browser_seed_cookie(platform: str, load_stored_cookie) -> str:
    """Read the current managed session for one ephemeral browser context.

    The browser context is created in memory by the caller and is never reused
    as a persistent profile.  Keeping the legacy-profile migration disabled for
    Douyin avoids an unbounded side channel while still allowing an existing
    managed account to render as logged in when the login window is reopened.
    """
    if not callable(load_stored_cookie):
        raise TypeError("账号读取接口不可用")
    return str(load_stored_cookie() or "")


def should_import_legacy_profile(platform: str) -> bool:
    """Legacy Chromium profiles must not silently restore a Douyin session."""
    return str(platform or "").lower() != "douyin"


def has_login_cookie(cookie_jar: dict) -> bool:
    return isinstance(cookie_jar, dict) and any(
        cookie_jar.get(name) for name in DOUYIN_LOGIN_COOKIE_NAMES)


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


def replace_douyin_capture_jar(cookie_jar: dict[str, str], cookies) -> list[dict[str, str]]:
    """Replace, rather than merge, the current Douyin capture snapshot.

    A seeded old value must not survive when the browser snapshot omits or
    ambiguously reports that cookie name.
    """
    if not isinstance(cookie_jar, dict):
        raise TypeError("登录捕获状态不可用")
    captured = capture_douyin_cookies(cookies)
    cookie_jar.clear()
    cookie_jar.update(captured)
    return [{"name": name, "value": value}
            for name, value in captured.items()]


class ConflictingLoginValue(ValueError):
    """同一名称出现了不同的值。"""


class LoginRecordLimit(ValueError):
    """旧记录超过浏览器恢复限额。"""


def browser_cookie_items(cookie_header: str) -> list[dict[str, str]]:
    """Parse one managed cookie header into bounded Douyin-only Playwright items."""
    if not isinstance(cookie_header, str):
        raise ValueError("登录数据格式不正确")
    if len(cookie_header) > 4 * 1024 * 1024:
        raise LoginRecordLimit("登录数据超出安全限额")
    values: dict[str, str] = {}
    for raw_pair in cookie_header.split(";"):
        pair = raw_pair.strip()
        if not pair:
            continue
        name, sep, value = pair.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not _COOKIE_NAME.fullmatch(name) or re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError("登录数据格式不正确")
        if len(name) > 256 or len(value) > 8192:
            raise LoginRecordLimit("登录数据超出安全限额")
        previous = values.get(name)
        if previous is not None and previous != value:
            raise ConflictingLoginValue("登录数据存在冲突，已停止验证")
        values[name] = value
        if len(values) > 500:
            raise LoginRecordLimit("登录数据超出安全限额")
    if not values:
        raise ValueError("登录数据格式不正确")
    return [{"name": name, "value": value, "domain": ".douyin.com", "path": "/"}
            for name, value in values.items()]


def serialize_cookie_jar(cookie_jar: dict) -> str:
    """Serialize validated cookie pairs without exposing values to logs."""
    pairs = []
    for name, value in sorted((cookie_jar or {}).items()):
        if (isinstance(name, str) and _COOKIE_NAME.fullmatch(name)
                and isinstance(value, str) and value
                and not any(ch in value for ch in ";\r\n")):
            pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def cookie_capture_signature(cookie_jar: dict) -> bytes:
    """Return a process-local comparison token without retaining raw cookie text."""
    if not isinstance(cookie_jar, dict):
        raise TypeError("登录捕获状态不可用")
    serialized = serialize_cookie_jar(cookie_jar)
    return hashlib.sha256(serialized.encode("utf-8")).digest()


def is_verified_douyin_capture(cookie_jar: dict, verification_ok,
                               verification_signature) -> bool:
    """Require a positive server check for this exact current capture."""
    return (verification_ok is True and has_login_cookie(cookie_jar)
            and verification_signature == cookie_capture_signature(cookie_jar))


def save_cookie_capture(cookie_jar: dict, writer, *, verification_ok=False,
                        verification_signature=None, initial_cookie_jar=None) -> None:
    """Save only a verified, newly captured Douyin session."""
    if not callable(writer):
        raise TypeError("账号保存接口不可用")
    if not isinstance(cookie_jar, dict):
        raise TypeError("登录捕获状态不可用")
    capture_snapshot = dict(cookie_jar)
    if not is_verified_douyin_capture(
            capture_snapshot, verification_ok, verification_signature):
        raise ValueError("抖音登录态尚未通过站内验证")
    if not isinstance(initial_cookie_jar, dict):
        raise ValueError("缺少本次登录前状态，已停止保存")
    seed_snapshot = dict(initial_cookie_jar)
    cookie_string = serialize_cookie_jar(capture_snapshot)
    if not cookie_string:
        raise ValueError("没有可保存的抖音登录数据")
    if cookie_string == serialize_cookie_jar(seed_snapshot):
        raise ValueError("本次没有捕获到新的抖音登录数据")
    writer("douyin", cookie_string)
