"""腾讯文档登录态 · 统一由 Cookie 管理器持有。

唯一授权来源是 auth.get_cookie("tcdoc")，遵守管理器开关与有效期。
业务只在全新内存上下文中使用当前票据，不加载或更新未绑定账号的旧快照。
旧快照保存/补登记接口保留为返回 False 的兼容入口，不读写现有凭据。
Cookie 不能保证重建站点的 localStorage，缺失时应明确失败，不回退旧身份。
"""

from __future__ import annotations

import re
import sys
import hmac
import json
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from . import config as cfg_mod

PLATFORM = "tcdoc"
# 登录后才有的票据（用于判断「抓到了登录态」）
LOGIN_COOKIES = ("uid", "uid_key", "DOC_SID", "SID")
# 回种 cookie 时统一用的域：.qq.com 覆盖 docs.qq.com（Playwright 按后缀匹配）
COOKIE_DOMAIN = ".qq.com"
MAX_COOKIE_TEXT = 64 * 1024
MAX_COOKIES = 256
_COOKIE_NAME = re.compile(r"[!#$%&'*+.^_\x60|~0-9A-Za-z-]{1,256}\Z")
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_LOGIN_UNAVAILABLE = "登录状态不可用，请稍后重试"


class IdentityUnavailable(RuntimeError):
    """严格身份读取或租约不可用，不能退化成匿名。"""


class IdentitySnapshot:
    """不显示票据的不可变管理器快照。"""

    __slots__ = ("_manager", "_value", "_token")

    def __init__(self, manager):
        object.__setattr__(self, "_manager", manager)
        object.__setattr__(self, "_value", manager.value)
        object.__setattr__(self, "_token", manager.token)

    def __setattr__(self, name, value):
        raise AttributeError("身份快照不可修改")

    def __repr__(self):
        return "IdentitySnapshot(<protected>)"

    @property
    def value(self):
        return self._value

    @property
    def token(self):
        return self._token


def identity_snapshot() -> IdentitySnapshot:
    """单次严格读取开关、票据、时间和持久版本，错误不当作未登录。"""
    try:
        mod = _auth()
        if mod is None:
            raise ValueError
        snapshot = IdentitySnapshot(mod.cookie_identity_snapshot(PLATFORM))
        parsed = parse_cookie_string(snapshot.value)
        if snapshot.value and not parsed:
            raise ValueError
        return snapshot
    except Exception:
        raise IdentityUnavailable(_LOGIN_UNAVAILABLE) from None


def _identity_token_wire(token) -> dict:
    """固定schema的进程内传输值；不包含票据，不落盘/日志或命令行。"""
    if type(token) is not tuple or len(token) != 2:
        raise IdentityUnavailable(_LOGIN_UNAVAILABLE)
    epoch, version = token
    if epoch is not None and (type(epoch) is not int or not 1 <= epoch <= 2 ** 63 - 1):
        raise IdentityUnavailable(_LOGIN_UNAVAILABLE)
    file = None
    if version is not None:
        if type(version) is not tuple or len(version) != 2:
            raise IdentityUnavailable(_LOGIN_UNAVAILABLE)
        stamp, digest = version
        if (type(stamp) is not tuple or len(stamp) != 4
                or any(type(item) is not int or not 0 <= item < 2 ** 128 for item in stamp)
                or type(digest) is not bytes or len(digest) != 32):
            raise IdentityUnavailable(_LOGIN_UNAVAILABLE)
        # 文件戳的 st_dev 等是无符号 64 位（Windows 上常大于 2^63-1），
        # 直接作为整数会超出受控 IPC 的 ±(2^63-1) 装载范围，导致每个受监督
        # 任务在编码请求时就按 protocol 拒绝。这里固定用十进制字符串传输，
        # 不改变比较精度，也不放宽通用整数边界。
        file = {"stamp": [str(item) for item in stamp], "digest": digest.hex()}
    return {"schema": 1, "epoch": epoch, "file": file}


def _validate_identity_token_wire(value) -> dict:
    if (type(value) is not dict or set(value) != {"schema", "epoch", "file"}
            or type(value["schema"]) is not int or value["schema"] != 1):
        raise IdentityUnavailable(_LOGIN_UNAVAILABLE)
    epoch, file = value["epoch"], value["file"]
    if epoch is not None and (type(epoch) is not int or not 1 <= epoch <= 2 ** 63 - 1):
        raise IdentityUnavailable(_LOGIN_UNAVAILABLE)
    if file is not None:
        if (type(file) is not dict or set(file) != {"stamp", "digest"}
                or type(file["stamp"]) is not list or len(file["stamp"]) != 4
                or any(type(item) is not str
                       or re.fullmatch(r"0|[1-9][0-9]{0,38}", item) is None
                       or not int(item) < 2 ** 128 for item in file["stamp"])
                or type(file["digest"]) is not str
                or re.fullmatch(r"[0-9a-f]{64}", file["digest"]) is None):
            raise IdentityUnavailable(_LOGIN_UNAVAILABLE)
    # 重建，调用方随后修改其字典不会改变已比较的值。
    return {"schema": 1, "epoch": epoch, "file": None if file is None else {
        "stamp": list(file["stamp"]), "digest": file["digest"]}}


def export_identity_token(snapshot: IdentitySnapshot) -> dict:
    """仅供受控worker的stdin；不能用它覆盖管理器身份或恢复票据。"""
    if type(snapshot) is not IdentitySnapshot:
        raise IdentityUnavailable(_LOGIN_UNAVAILABLE)
    return _identity_token_wire(snapshot.token)


def identity_stamp_unchanged(snapshot: IdentitySnapshot) -> bool:
    """高频协作检查点的轻量比对：仅看凭据文件戳是否与快照完全一致。

    只做一次 lstat，不读内容、不解密、不加锁、不解析票据。文件戳（含
    内容 SHA-256 覆盖的 size/mtime 与文件身份）一致即视为期间没有写入；
    任一不一致、文件消失或探针不可用时返回 False，调用方必须退回全量
    严格核对。真正产生副作用的边界仍走 identity_lease 全量复核。
    """
    if type(snapshot) is not IdentitySnapshot:
        return False
    token = snapshot.token
    if type(token) is not tuple or len(token) != 2:
        return False
    version = token[1]
    if type(version) is not tuple or len(version) != 2:
        return False
    stamp = version[0]
    if type(stamp) is not tuple or len(stamp) != 4:
        return False
    mod = _auth()
    if mod is None:
        return False
    probe = getattr(mod, "cookie_file_stamp", None)
    if probe is None:
        return False
    try:
        current = probe()
    except Exception:  # noqa: BLE001 - 探针失败一律退回全量
        return False
    return current is not None and current == stamp


def verify_identity_token(snapshot: IdentitySnapshot, value) -> None:
    if type(snapshot) is not IdentitySnapshot:
        raise IdentityUnavailable(_LOGIN_UNAVAILABLE)
    expected = _validate_identity_token_wire(value)
    actual = _identity_token_wire(snapshot.token)
    encode = lambda item: json.dumps(item, ensure_ascii=True, sort_keys=True,
                                    separators=(",", ":")).encode("ascii")
    if not hmac.compare_digest(encode(expected), encode(actual)):
        raise IdentityUnavailable(_LOGIN_UNAVAILABLE)


@contextmanager
def identity_lease(expected: IdentitySnapshot):
    """与协作管理器写入互斥；副作用自身的异常保留原类型。"""
    entered = False
    try:
        if type(expected) is not IdentitySnapshot:
            raise ValueError
        mod = _auth()
        if mod is None:
            raise ValueError
        lease = mod.cookie_identity_lease(PLATFORM, expected._manager)
        current = lease.__enter__()
        entered = True
        if current.value != expected.value or current.token != expected.token:
            raise ValueError
    except Exception:
        if entered:
            lease.__exit__(*sys.exc_info())
        raise IdentityUnavailable(_LOGIN_UNAVAILABLE) from None
    try:
        yield expected
    except BaseException:
        lease.__exit__(*sys.exc_info())
        raise
    else:
        try:
            lease.__exit__(None, None, None)
        except Exception:
            raise IdentityUnavailable(_LOGIN_UNAVAILABLE) from None


def _auth():
    """延迟取 auth 模块：toolbox 在 src 下，靠 sys.path 找到；找不到时降级不崩。"""
    try:
        import auth
        return auth
    except Exception:  # noqa: BLE001 - 认证模块缺席时按「未登录」处理
        return None


# ==================== 读写 ====================

def cookie_string() -> str:
    """当前生效的登录 Cookie（受 Cookie 管理器总开关 / 有效期控制）。"""
    mod = _auth()
    if mod is None:
        return ""
    try:
        text = mod.get_cookie(PLATFORM) or ""
        return text if parse_cookie_string(text) else ""
    except Exception:  # noqa: BLE001 - 认证模块异常不应打断采集
        return ""


def stored_cookie_string() -> str:
    """已存储的登录 Cookie（不看总开关，仅供 UI 展示登录态）。"""
    mod = _auth()
    if mod is None:
        return ""
    try:
        return mod.load_cookies().get(PLATFORM, "") or ""
    except Exception:  # noqa: BLE001
        return ""


def state_path() -> Path:
    """旧快照位置，仅保留给管理器的显式清除能力。"""
    return cfg_mod.state_path()


def has_login() -> bool:
    """只由管理器当前有效票据判定；文件存在不构成授权。"""
    return bool(cookie_string())


def login_source() -> str:
    """给 UI 看的一句话：登录态从哪来。"""
    if cookie_string():
        return "Cookie 管理器"
    return ""


# ==================== Cookie ↔ 上下文 ====================

def parse_cookie_string(text: str) -> dict[str, str]:
    """`name=value; name2=value2` → dict（忽略空项与无 `=` 的碎片）。"""
    if (type(text) is not str or len(text) > MAX_COOKIE_TEXT
            or any(ord(char) < 32 or ord(char) == 127 for char in text)):
        raise ValueError(_LOGIN_UNAVAILABLE)
    try:
        if len(text.encode("utf-8")) > MAX_COOKIE_TEXT:
            raise ValueError
    except ValueError:
        raise ValueError(_LOGIN_UNAVAILABLE) from None
    jar: dict[str, str] = {}
    for chunk in text.split(";"):
        name, sep, value = chunk.strip().partition("=")
        name = name.strip()
        if name and sep:
            if not _COOKIE_NAME.fullmatch(name) or len(value) > 16 * 1024:
                raise ValueError(_LOGIN_UNAVAILABLE)
            jar[name] = value.strip()
            if len(jar) > MAX_COOKIES:
                raise ValueError(_LOGIN_UNAVAILABLE)
    return jar


def _trusted_cookie_domain(value) -> str:
    """只接受真正的 QQ 主机名，拒绝 URL、端口、伪后缀和异常标签。"""
    if type(value) is not str or len(value) > 254:
        return ""
    domain = value.lower()
    host = domain[1:] if domain.startswith(".") else domain
    if (len(host) > 253 or not (host == "qq.com" or host.endswith(".qq.com"))
            or not all(_HOST_LABEL.fullmatch(label) for label in host.split("."))):
        return ""
    return domain


def cookie_list(text: str | None = None, domain: str = COOKIE_DOMAIN) -> list[dict]:
    """Cookie 字符串 → Playwright `context.add_cookies` 需要的结构。"""
    domain = _trusted_cookie_domain(domain)
    if not domain:
        raise ValueError(_LOGIN_UNAVAILABLE)
    jar = parse_cookie_string(text if text is not None else cookie_string())
    return [{"name": n, "value": v, "domain": domain, "path": "/",
             "secure": True} for n, v in jar.items()]


def apply_to_context(context, text: str | None = None) -> int:
    """把登录 Cookie 注进已建好的浏览器上下文，返回注入条数。

    调用方须提供全新上下文，失败后关闭它。显式 text 只能匹配当前票据，
    不能绕过关闭/清除/失效；注入前后账号变化或浏览器失败均明确拒绝。
    """
    from .http_api import _JOB_IDENTITY

    scope = _JOB_IDENTITY.get()
    if scope is not None:
        scope.check()
        snapshot = scope._snapshot
    else:
        snapshot = identity_snapshot()
    current = snapshot.value
    if text is not None and (not current or type(text) is not str or text != current):
        raise RuntimeError(_LOGIN_UNAVAILABLE)
    if not current:
        return 0
    try:
        jar = parse_cookie_string(current)
    except ValueError:
        raise RuntimeError(_LOGIN_UNAVAILABLE) from None
    if not jar:
        raise RuntimeError(_LOGIN_UNAVAILABLE)
    domains: dict[str, str] = {}
    values: dict[str, str] = {}
    try:
        existing = context.cookies()
        if type(existing) is not list or len(existing) > MAX_COOKIES:
            raise ValueError
        for cookie in existing:
            if type(cookie) is not dict:
                raise ValueError
            name = cookie.get("name")
            if name not in jar:
                if name in LOGIN_COOKIES:
                    raise ValueError
                continue
            domain = _trusted_cookie_domain(cookie.get("domain"))
            value = cookie.get("value")
            if not domain or value != jar[name]:
                raise ValueError
            if name not in domains:
                domains[name] = domain
                values[name] = value
    except Exception:  # noqa: BLE001 - 不在未知上下文上叠加账号
        raise RuntimeError(_LOGIN_UNAVAILABLE) from None
    observed = identity_snapshot()
    if observed.token != snapshot.token or observed.value != current:
        raise RuntimeError(_LOGIN_UNAVAILABLE)
    cookies = []
    for name, value in jar.items():
        # 值都一样就别再注一次：host-only 与 `.qq.com` 在 Chromium 里是两个槽位，
        # 重复注入会变成同一条 cookie 存两份
        if values.get(name) == value:
            continue
        cookies.append({"name": name, "value": value,
                        "domain": domains.get(name, COOKIE_DOMAIN), "path": "/",
                        "secure": True})
    if not cookies:
        return 0
    try:
        with scope.effect() if scope is not None else identity_lease(snapshot):
            context.add_cookies(cookies)
        return len(cookies)
    except Exception:  # noqa: BLE001 - 注入失败不能继续业务
        raise RuntimeError(_LOGIN_UNAVAILABLE) from None


def build_state_dict(text: str | None = None) -> dict:
    """仅用 Cookie 造一份最小 storage_state（无 localStorage 时的兜底）。"""
    return {"cookies": [dict(c, expires=-1, httpOnly=False, secure=True,
                             sameSite="Lax") for c in cookie_list(text)],
            "origins": []}


def capture_login_state(context, previous: dict | None = None, *, cookies=None) -> dict:
    """被动采集登录窗内存状态，不开新页、不导航、不读取或写入已存凭据。

    Playwright 的完整 storage_state 会为已访问但不在当前顶层页的来源创建
    临时页面。扫码跨域期间无需反复开关这些辅助页面。这里只读现有
    腾讯域页面/框架，暂时跳转或框架销毁时沿用本窗口上次成功的来源快照。
    """
    def allowed_origin(value):
        try:
            url = urlsplit(str(value or ""))
            host = (url.hostname or "").lower()
            if (url.scheme == "https" and url.port in (None, 443)
                    and not url.username and not url.password
                    and (host == "qq.com" or host.endswith(".qq.com"))):
                return f"https://{host}"
        except ValueError:
            pass
        return ""

    origins = {}
    for row in (previous or {}).get("origins") or []:
        if isinstance(row, dict) and (origin := allowed_origin(row.get("origin"))):
            origins[origin] = {"origin": origin, "localStorage": [
                dict(item) for item in row.get("localStorage") or []
                if isinstance(item, dict)]}
    captured = set()
    for page in context.pages:
        for frame in page.frames:
            origin = allowed_origin(frame.url)
            if not origin or origin in captured:
                continue
            try:
                snapshot = frame.evaluate("""() => ({
                    origin: location.origin,
                    localStorage: Object.keys(localStorage).map(name =>
                        ({name, value: localStorage.getItem(name)}))
                })""")
                if (not isinstance(snapshot, dict)
                        or allowed_origin(snapshot.get("origin")) != origin):
                    continue
                entries = snapshot.get("localStorage")
                if not isinstance(entries, list):
                    continue
                origins[origin] = {"origin": origin, "localStorage": [
                    {"name": item["name"], "value": item["value"]}
                    for item in entries if isinstance(item, dict)
                    and isinstance(item.get("name"), str)
                    and isinstance(item.get("value"), str)]}
                captured.add(origin)
            except Exception:  # 导航或框架销毁不打断扫码，也不另开页面补采
                continue
    rows = context.cookies() if cookies is None else cookies
    return {"cookies": [dict(row) for row in rows], "origins": list(origins.values())}


# ==================== 旧接口兼容（不再持久化第二份身份） ====================

def save_from_context(context, state: dict | None = None) -> bool:
    """已停用：业务浏览器无权刷新管理器或保存登录快照。"""
    return False


def save_state_snapshot(state: dict | None) -> bool:
    """已停用：账号已由管理器保存，不再保存无业务消费者的明文快照。"""
    return False


def read_state() -> dict:
    """已停用：旧快照不再作为业务身份来源，也不自动清理存量文件。"""
    return {}


def cookie_string_from_state(state: dict | None = None) -> str:
    """从 storage_state 里提取 `name=value; ...`（只取 qq.com 域的 cookie）。"""
    if type(state) is not dict:
        return ""
    rows = state.get("cookies", [])
    if rows is None:
        rows = []
    if type(rows) is not list or len(rows) > MAX_COOKIES:
        raise ValueError(_LOGIN_UNAVAILABLE)
    pairs: list[str] = []
    seen: set[str] = set()
    for cookie in rows:
        if type(cookie) is not dict:
            continue
        name = cookie.get("name")
        value = cookie.get("value")
        domain = _trusted_cookie_domain(cookie.get("domain"))
        if not domain:
            continue
        if (type(name) is not str or type(value) is not str
                or not _COOKIE_NAME.fullmatch(name) or ";" in value
                or len(value) > 16 * 1024
                or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ValueError(_LOGIN_UNAVAILABLE)
        if name in seen:
            continue
        seen.add(name)
        pairs.append(f"{name}={value}")
    result = "; ".join(pairs)
    parse_cookie_string(result)
    return result


def sync_from_state() -> bool:
    """已停用：旧快照不得自动补登记或复活已关闭/清除的账号。"""
    return False


def clear() -> None:
    """清除登录态：Cookie 管理器里的票 + 本地快照一起删。"""
    mod = _auth()
    if mod is not None:
        try:
            mod.clear_cookie(PLATFORM)
        except Exception:  # noqa: BLE001
            pass
    try:
        path = state_path()
        if path.exists():
            path.unlink()
    except OSError:
        pass
