"""快手网页登录。仅使用统一管理器和本次浏览器，短信验证由网站处理。"""
from __future__ import annotations

import math
import re
import time
from types import SimpleNamespace

import auth
from . import login_state_store as states


LOGIN_URL = "https://www.kuaishou.com/new-reco"
TICKETS = ("kuaishou.server.web_st", "kuaishou.server.webday7_st", "passToken")
_HOSTS = ("kuaishou.com", "www.kuaishou.com")
_ORIGINS = {"https://" + host for host in _HOSTS}
_PAGE_PREFIXES = tuple(origin + "/" for origin in _ORIGINS)
_NAME = re.compile(r"[!#$%&'*+.^_\x60|~0-9A-Za-z-]{1,256}")


def _valid_pair(name, value):
    return (isinstance(name, str) and _NAME.fullmatch(name)
            and isinstance(value, str) and 0 < len(value) <= 65536
            and not re.search(r"[;\x00-\x1f\x7f]", value))


def _site_rows(rows, *, expired=None):
    """只接受主页可用的本站记录，绝不把第三方或分区数据拼入账号。"""
    if not isinstance(rows, list) or len(rows) > states.MAX_COOKIES:
        raise ValueError("快手登录数据不完整")
    now = time.time()
    remaining = states.MAX_STATE_BYTES
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("快手登录数据不完整")
        domain = row.get("domain")
        if (not isinstance(domain, str) or domain.lower().removeprefix(".") not in _HOSTS
                or row.get("partitionKey") or row.get("partitionKeyOpaque")
                or row.get("path") != "/" or row.get("value") == ""):
            continue
        expires = row.get("expires", -1)
        if (not _valid_pair(row.get("name"), row.get("value"))
                or type(expires) not in (int, float) or not math.isfinite(expires)
                or (expires < 0 and expires != -1)
                or any(type(row.get(k, False)) is not bool for k in ("secure", "httpOnly"))
                or row.get("sameSite", "Lax") not in ("Strict", "Lax", "None")):
            raise ValueError("快手登录数据格式不正确")
        if expires != -1 and expires <= now:
            if expired is not None:
                expired.add((row["name"], row["value"]))
            continue
        remaining -= len(row["name"]) + len(row["value"].encode("utf-8")) + 3
        if remaining < 0:
            raise ValueError("快手登录数据过大")
        result.append({k: row[k] for k in ("name", "value", "domain", "path", "expires",
                                          "secure", "httpOnly", "sameSite") if k in row})
    return result


def _identity(rows):
    """检查账号与登录字段是否齐全、一致。仅用于匹配，不宣称服务端已验证。"""
    fields = {}
    for row in rows:
        name = row["name"]
        if name in ("userId", "userid"):
            name = "userId"
        elif name not in TICKETS:
            continue
        if fields.setdefault(name, row["value"]) != row["value"]:
            return None
    if len(fields) > 1 and re.fullmatch(r"[0-9]{1,32}", fields.get("userId", "")):
        return fields
    return None


def _stored_rows(raw):
    if (not isinstance(raw, str) or len(raw) > states.MAX_STATE_BYTES
            or raw.count(";") > states.MAX_COOKIES or re.search(r"[\x00-\x1f\x7f]", raw)):
        return []
    values = {}
    for part in raw.split(";"):
        if not part.strip():
            continue
        name, _, value = part.strip().partition("=")
        if not _valid_pair(name, value) or values.setdefault(name, value) != value:
            return []
    if len(values) > states.MAX_COOKIES:
        return []
    return [dict(name=name, value=value, path="/", secure=True,
                 domain="www.kuaishou.com" if name.startswith("__Host-") else ".kuaishou.com")
            for name, value in values.items()]


def _snapshot(rows, state):
    items = state.get("origins", [])
    if not isinstance(items, list) or len(items) > states.MAX_ORIGINS:
        raise ValueError("快手登录快照不完整")
    origins = [item for item in items if isinstance(item, dict) and item.get("origin") in _ORIGINS]
    return {"cookies": rows, "origins": origins}


def restore_data(raw):
    """普通窗口与空的专用 Edge 共用恢复规则。返回匹配快照和待补的本站记录。"""
    rows = _stored_rows(raw)
    if not _identity(rows):
        return None, []
    try:
        state = states.load_state("kuaishou") or {}
        expired = set()
        saved = _site_rows(state.get("cookies", []), expired=expired)
        # 扁平串没有期限。不能把快照中确定已过期的同名同值记录重新设为会话记录。
        rows = [r for r in rows if (r["name"], r["value"]) not in expired]
        identity = _identity(rows)
        if not identity:
            return None, []
        if _identity(saved) != identity:
            return None, rows
        names = {r["name"] for r in saved}
        extra = [r for r in rows if r["name"] not in names]
        if len(saved) + len(extra) > states.MAX_COOKIES:
            return None, []
        return _snapshot(saved, state), extra
    except (ValueError, TypeError, OverflowError, OSError):
        # 快照异常时仍允许用户在新的临时窗口重新登录。
        return None, []


def open_context(browser):
    """临时浏览器沿用系统版本与窗口尺寸。登录开关或账号变化时不用旧快照。"""
    options = dict(no_viewport=True, locale="zh-CN")
    raw = auth.get_cookie("kuaishou")
    snapshot, rows = restore_data(raw)
    if not (snapshot or rows) or auth.get_cookie("kuaishou") != raw:
        return browser.new_context(**options)
    ctx = browser.new_context(**options, storage_state=snapshot) if snapshot else browser.new_context(**options)
    if rows:
        ctx.add_cookies(rows)
    if auth.get_cookie("kuaishou") != raw:
        ctx.close()
        return browser.new_context(**options)
    return ctx


def browser_pid(browser):
    """只允许贴合本次临时浏览器的窗口。无法确认归属时保留独立窗口。"""
    try:
        session = browser.new_browser_cdp_session()
        try:
            processes = session.send("SystemInfo.getProcessInfo")["processInfo"]
            pids = [item["id"] for item in processes if item.get("type") == "browser"]
            if len(pids) == 1 and type(pids[0]) is int and 0 < pids[0] <= 0xffffffff:
                return pids[0]
        finally:
            session.detach()
    except Exception:
        return None


def read_rows(context, *, dedicated=False):
    """轮询只读取浏览器内存，不在快手页面内另发资料请求。"""
    # 专用 Edge 的 LoginWindow 已在底层限定本次平台的主页。
    return _site_rows(context.cookies() if dedicated else context.cookies([LOGIN_URL]))


def capture(context, rows, *, dedicated=False):
    """仅用户点击保存时读取当前页，禁止将上一次账号的本地存储补入新账号。"""
    identity = _identity(rows)
    if not identity:
        return None
    page = next((p for p in reversed(context.pages)
                 if not p.is_closed() and p.url.startswith(_PAGE_PREFIXES)), None)
    if page is None:
        return None
    # 只向共享采集器提供本站页面和框架。跨站跳转、关闭或换号须重新确认。
    frames = [frame for frame in page.frames if frame.url.startswith(_PAGE_PREFIXES)]
    view = SimpleNamespace(pages=[SimpleNamespace(frames=frames)])
    state = states.capture_state(view, cookies=rows, domains=_HOSTS)
    latest = read_rows(context, dedicated=dedicated)
    if page.is_closed() or not page.url.startswith(_PAGE_PREFIXES) or _identity(latest) != identity:
        return None
    return _snapshot(latest, state)


def save_capture(state, *, expected_account=None):
    """只接受本次读取的快手账号。主记录与快照仍由原有的两个存储接口负责。"""
    rows = _site_rows(state["cookies"])
    if not _identity(rows):
        raise ValueError("快手尚未完成验证，请在网页确认登录后重试")
    snapshot = _snapshot(rows, state)
    # 保持原有的根域优先规则。不同域上的同名登录字段冲突已在上面拒绝。
    values = {}
    for row in rows:
        if row["name"] not in values or row["domain"].lower().removeprefix(".") == "kuaishou.com":
            values[row["name"]] = row["value"]
    auth.set_cookie("kuaishou", "; ".join(f"{k}={v}" for k, v in values.items()),
                    expected_account=expected_account)
    try:
        return bool(states.save_state("kuaishou", snapshot, expected_account=expected_account))
    except Exception:
        # 账号已由管理器写入。单独报告快照失败，不能把这次写入误报为未保存。
        return False
