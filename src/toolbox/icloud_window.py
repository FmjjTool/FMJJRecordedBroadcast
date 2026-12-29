"""专用 Edge 普通窗口。仅在已核对的独立配置中处理当前平台登录。"""
from __future__ import annotations

import re
import sys
import threading
import time

from .icloud_profile import ICloudLoginError
from .login_state_store import MAX_COOKIES, MAX_STATE_BYTES


# 限制到登录入口与对应平台实际使用的站点。用户打开的其它网站不扩大范围。
_HOSTS = {
    "acfun": ("www.acfun.cn",),
    "bilibili": ("www.bilibili.com", "passport.bilibili.com"),
    "douyin": ("www.douyin.com",),
    "weibo": ("passport.weibo.com", "weibo.com", "www.weibo.com", "m.weibo.cn"),
    "kuaishou": ("www.kuaishou.com",),
    "xiaohongshu": ("www.xiaohongshu.com",),
    "qq": ("y.qq.com",),
    "kugou": ("www.kugou.com",),
    "kuwo": ("www.kuwo.cn",),
    "taobao": ("www.taobao.com", "login.taobao.com"),
    "xianyu": ("www.goofish.com",),
    "tcdoc": ("docs.qq.com",),
    "qqgroup": ("qun.qq.com",),
    "quark": ("pan.quark.cn", "drive-pc.quark.cn"),
    "yun139": ("yun.139.com",),
    "baidu": ("pan.baidu.com",),
    "115": ("115.com", "webapi.115.com"),
}
_SNAPSHOT_KEYS = {
    "weibo": {"SUB"},
}
_WINDOW_ERROR = "无法确认专用 Edge 普通窗口，已停止登录。请检查系统是否强制使用隐私浏览。"
_SITE_INVALID = "浏览器返回的网站登录信息格式异常。"
_SITE_LIMIT = "浏览器返回的网站登录信息过多。"
_STORED_INVALID = "已保存的登录记录格式异常，无法恢复。"
_STORED_CONFLICT = "旧登录记录中有同名字段冲突，无法恢复。"
_STORED_LIMIT = "旧登录记录条目过多或内容过长，无法恢复。"
_RESTORE_CHANGED = "恢复时登录页面或窗口发生变化，已停止登录。请重新打开浏览器登录。"
_RESTORE_TIMEOUT = "恢复网站登录快照超时，请重新打开浏览器登录。"


class LoginDataError(ICloudLoginError):
    """本次登录数据不可用，停止依赖该数据的操作。"""


def login_hosts(platform):
    if type(platform) is not str or platform not in _HOSTS:
        raise ICloudLoginError("此平台不支持专用 Edge 登录。")
    return _HOSTS[platform]


def _context_id(session):
    result = session.send("Target.getTargetInfo")
    target = result.get("targetInfo") if isinstance(result, dict) else None
    if not isinstance(target, dict):
        raise ICloudLoginError(_WINDOW_ERROR)
    value = target.get("browserContextId")
    if target.get("type") != "page" or not isinstance(value, str) or not value:
        raise ICloudLoginError(_WINDOW_ERROR)
    return value


def _valid_pair(name, value):
    return (isinstance(name, str) and re.fullmatch(r"[!#$%&'*+.^_\x60|~0-9A-Za-z-]{1,256}", name)
            and isinstance(value, str) and len(value) <= 65536
            and not re.search(r"[;\x00-\x1f\x7f]", value))


def checked_login_row(item, *, browser=False):
    """校验单项数据。浏览器中无法导出为请求头的名称仅跳过，不改浏览器。"""
    if type(browser) is not bool or not isinstance(item, dict):
        raise LoginDataError(_SITE_INVALID)
    expires = item.get("expires", -1)
    name, value = item.get("name"), item.get("value")
    if (not isinstance(name, str) or len(name) > 256 or re.search(r"[;=\x00-\x1f\x7f]", name)
            or not isinstance(value, str) or len(value) > 65536
            or re.search(r"[;\x00-\x1f\x7f]", value)
            or not isinstance(item.get("path"), str) or not item["path"].startswith("/")
            or len(item["path"]) > 2048 or re.search(r"[;\x00-\x1f\x7f]", item["path"])
            or type(expires) not in (int, float)
            or not (expires == -1 or 0 <= expires <= sys.float_info.max)
            or any(type(item.get(k, False)) is not bool for k in ("secure", "httpOnly"))
            or item.get("sameSite", "Lax") not in ("Strict", "Lax", "None")):
        raise LoginDataError(_SITE_INVALID)
    if not _valid_pair(name, value):
        if browser:
            return None
        raise LoginDataError(_SITE_INVALID)
    return {k: item[k] for k in ("name", "value", "domain", "path", "expires", "secure",
                                "httpOnly", "sameSite") if k in item}


def _matches_account(rows, keys, current):
    # 一个字段相同不足以证明是同一份登录，例如换号后仍保留旧的短期票据。
    identities = [r for r in rows if r["name"] in keys]
    if not identities or {r["name"] for r in identities} != set(keys).intersection(current):
        return False
    now = time.time()
    return all(r["value"] == current[r["name"]]
               and (r.get("expires", -1) == -1 or r["expires"] > now) for r in identities)


def _cookie_scope(row):
    return row["domain"], row["path"], row["name"]


class LoginWindow:
    def __init__(self, base, platform, stop, *, restore=True):
        if type(restore) is not bool or not isinstance(stop, threading.Event):
            raise ICloudLoginError(_WINDOW_ERROR)
        self._base = base
        self._platform = platform
        self._hosts = login_hosts(platform)
        self._stop = stop
        self._origins = tuple("https://" + host for host in self._hosts)
        self._urls = tuple(origin + "/" for origin in self._origins)
        self._roots = {".".join(host.split(".")[-2:]) for host in self._hosts}
        self._domains = self._roots.union(self._hosts)
        self.seeded = {}
        if (base.browser.contexts != [base] or len(base.pages) != 1
                or base.pages[0].url != "about:blank"):
            raise ICloudLoginError(_WINDOW_ERROR)
        self._initial = page = base.pages[0]
        self._check_open()
        self._id = self._page_id(page)
        session = base.browser.new_browser_cdp_session()
        try:
            contexts = session.send("Target.getBrowserContexts")
            default = contexts.get("defaultBrowserContextId")
            # 必须是专用配置的默认上下文。拒绝强制隐私浏览或额外的临时上下文。
            if (not isinstance(default, str) or not default or self._id != default
                    or contexts.get("browserContextIds") != []):
                raise ICloudLoginError(_WINDOW_ERROR)
            processes = session.send("SystemInfo.getProcessInfo")["processInfo"]
            pids = [item.get("id") for item in processes if item.get("type") == "browser"]
            if len(pids) != 1 or type(pids[0]) is not int or not 0 < pids[0] <= 0xffffffff:
                raise ICloudLoginError(_WINDOW_ERROR)
            self.pid = pids[0]
        finally:
            session.detach()
        # 抖音票据可能尚未过期却已被网站撤销，不能凭名称阻止恢复。
        existing = self.cookies()
        current = {row["name"]: row["value"] for row in existing}
        if restore and (not existing or (platform == "douyin"
                                        and self._douyin_restore_required(existing))):
            self._restore(page, existing=existing)
        if not self.seeded:
            self.seeded = current

    def _douyin_restore_required(self, existing):
        from .douyin_cookie_capture import has_login_cookie

        current = {}
        for row in existing:
            name, value = row["name"], row["value"]
            if name in current and current[name] != value:
                return False  # 同名不同域的数据不能猜成一份会话。
            current[name] = value
        if not has_login_cookie(current):
            return True
        try:
            from tracker.whoami import verify

            # 复用统一管理器的有界只读探针，不取历史状态、不保存响应票据。
            result = verify("douyin", "; ".join(f"{k}={v}" for k, v in current.items()))
        except Exception:
            result = None
        self._check_open()
        page = self._initial
        if (page.url != "about:blank" or self._base.pages != [page]
                or sorted(self.cookies(), key=_cookie_scope) != sorted(existing, key=_cookie_scope)):
            raise ICloudLoginError(_RESTORE_CHANGED)
        # 有效或无法确认时保留网站数据。只有明确失效才允许恢复管理器记录。
        return type(result) is dict and result.get("ok") is False

    def _check_open(self):
        if getattr(self._base, "_fmjj_icloud_login_page", None) is not self._initial:
            raise ICloudLoginError(_WINDOW_ERROR)
        if self._stop.is_set() or not self._base.browser.is_connected():
            raise ICloudLoginError("专用 Edge 已关闭，请重新打开浏览器登录。")

    def _page_id(self, page):
        session = self._base.new_cdp_session(page)
        try:
            return _context_id(session)
        finally:
            session.detach()

    @property
    def pages(self):
        self._check_open()
        pages = []
        for page in self._base.pages:
            if page.is_closed():
                continue
            try:
                if self._page_id(page) == self._id:
                    pages.append(page)
            except Exception:
                # 返回主站时，第三方登录弹窗可能恰好在查询期间自行关闭。
                if not page.is_closed():
                    raise ICloudLoginError(_WINDOW_ERROR) from None
        return pages

    @property
    def page(self):
        # 跟随网站新开的登录页，不能把用户新开的空白标签当成登录页。
        pages = self.pages
        for page in reversed(pages):
            if self.is_platform_url(page.url):
                return page
        if self._initial in pages and self._initial.url == "about:blank":
            return self._initial
        raise ICloudLoginError("未找到当前平台的登录页，请返回网站后再刷新。")

    def is_platform_url(self, url):
        return url.startswith(self._urls)

    def _rows(self, rows, *, browser=False):
        if not isinstance(rows, list):
            raise LoginDataError(_SITE_INVALID)
        if len(rows) > MAX_COOKIES:
            raise LoginDataError(_SITE_LIMIT)
        for item in rows:
            if not isinstance(item, dict):
                raise LoginDataError(_SITE_INVALID)
            domain = item.get("domain")
            if (not isinstance(domain, str) or domain.lower().removeprefix(".") not in self._domains
                    or item.get("partitionKey") or item.get("partitionKeyOpaque")):
                continue
            row = checked_login_row(item, browser=browser)
            if row is not None:
                yield row

    def _stored_rows(self, rows):
        """复用站点校验，明确指出异常来自旧记录。整份通过后才交给浏览器。"""
        try:
            return list(self._rows(rows))
        except LoginDataError:
            oversized = isinstance(rows, list) and len(rows) > MAX_COOKIES
            raise LoginDataError(_STORED_LIMIT if oversized else _STORED_INVALID) from None

    def cookies(self):
        pages = self.pages
        if not pages:
            raise ICloudLoginError("专用 Edge 已关闭，请重新打开浏览器登录。")
        session = self._base.new_cdp_session(pages[0])
        try:
            if _context_id(session) != self._id:
                raise ICloudLoginError(_WINDOW_ERROR)
            self._check_open()
            data = session.send("Network.getCookies", {"urls": list(self._urls)})
            return list(self._rows(data.get("cookies") if isinstance(data, dict) else None, browser=True))
        finally:
            session.detach()

    def _restore(self, page, *, existing=None):
        import auth
        from . import douyin_cookie_capture as douyin
        from .login_state_store import load_state

        platform = self._platform
        self._check_open()
        # 腾讯文档不注入扁平记录。总开关关闭、已清除或过期时不查旧快照。
        raw = "" if platform == "tcdoc" else auth.get_cookie(platform)
        if raw is None or raw == "":
            return
        if not isinstance(raw, str):
            raise LoginDataError(_STORED_INVALID)
        if len(raw) > MAX_STATE_BYTES:
            raise LoginDataError(_STORED_LIMIT)
        if platform != "kuaishou":  # 快手由 restore_data 整份检查，无效时直接空白登录。
            if raw.count(";") > MAX_COOKIES:
                raise LoginDataError(_STORED_LIMIT)
            if re.search(r"[\x00-\x1f\x7f]", raw):
                raise LoginDataError(_STORED_INVALID)
        if platform == "douyin":
            try:
                rows = douyin.browser_cookie_items(raw)
            except douyin.ConflictingLoginValue:
                raise LoginDataError(_STORED_CONFLICT) from None
            except douyin.LoginRecordLimit:
                raise LoginDataError(_STORED_LIMIT) from None
            except ValueError:
                raise LoginDataError(_STORED_INVALID) from None
            self.seeded = {r["name"]: r["value"] for r in rows}
            # 扁平记录默认恢复到根域。已有主机域的同名旧值也须在原作用域更新，
            # 否则网站会收到新旧两份票据。其它名称与其它站点的数据保持不动。
            if existing is not None:
                existing = self._stored_rows(existing)
                known = {_cookie_scope(row) for row in rows}
                for row in existing:
                    if row["name"] in self.seeded and _cookie_scope(row) not in known:
                        replacement = dict(row, value=self.seeded[row["name"]])
                        replacement.pop("expires", None)
                        rows.append(replacement)
                        known.add(_cookie_scope(row))
            origins = []
        elif platform == "kuaishou":
            from .kuaishou_login import restore_data
            snapshot, extra = restore_data(raw)
            rows = (snapshot or {}).get("cookies", []) + extra
            if not rows:
                return
            self.seeded = {r["name"]: r["value"] for r in rows}
            origins = (snapshot or {}).get("origins", [])
        else:
            for part in raw.split(";"):
                pair = part.strip()
                name, sep, value = pair.partition("=")
                if not pair or (sep and not value):
                    continue
                if len(name) > 256 or len(value) > 65536:
                    raise LoginDataError(_STORED_LIMIT)
                if not sep or not _valid_pair(name, value):
                    raise LoginDataError(_STORED_INVALID)
                if self.seeded.get(name, value) != value:
                    raise LoginDataError(_STORED_CONFLICT)
                self.seeded[name] = value
            keys = _SNAPSHOT_KEYS.get(platform, ())
            state = (load_state(platform) or {}) if keys else {}
            rows = self._stored_rows(state.get("cookies", []))
            if not _matches_account(rows, keys, self.seeded):
                rows = []
            origins = state.get("origins", []) if rows else []
            known = {r["name"] for r in rows}
            for name, value in self.seeded.items():
                if name not in known:
                    # 不同 QQ 业务共用根域。没有域信息时只恢复到当前业务站点。
                    domains = (self._hosts[:1] if platform in ("qq", "qqgroup") or name.startswith("__Host-")
                               else ("." + root for root in self._roots))
                    rows.extend(dict(name=name, value=value, domain=d, path="/", secure=True) for d in domains)
        rows = self._stored_rows(rows)
        session = self._base.new_cdp_session(page)
        try:
            self._check_open()
            if (_context_id(session) != self._id or page.url != "about:blank"
                    or self._base.pages != [page]):
                raise ICloudLoginError(_RESTORE_CHANGED)
            if auth.get_cookie(platform) != raw:
                raise ICloudLoginError("恢复时账号或登录设置发生变化，已停止登录。请核对后重试。")
            if (platform == "douyin" and existing is not None
                    and sorted(self.cookies(), key=_cookie_scope) != sorted(existing, key=_cookie_scope)):
                raise ICloudLoginError(_RESTORE_CHANGED)
            if rows:
                session.send("Network.setCookies", {"cookies": rows})
            if origins:
                self._restore_origins(page, session, origins)
        finally:
            session.detach()

    def _restore_origins(self, page, session, origins):
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        # 只为已核对的站点建立临时空文档。禁用外部加载，数据不经页面脚本或 URL。
        def blank(route):
            if route.request.url == target and route.request.is_navigation_request():
                route.fulfill(status=200, content_type="text/html", body="<!doctype html>",
                              headers={"Content-Security-Policy": "default-src 'none'", "Cache-Control": "no-store"})
            else:
                route.abort()

        deadline = time.monotonic() + 12
        target = ""
        page.route("**/*", blank)
        try:
            for row in origins:
                origin = row["origin"]
                if origin not in self._origins or not row["localStorage"]:
                    continue
                self._check_open()
                if time.monotonic() >= deadline:
                    raise ICloudLoginError(_RESTORE_TIMEOUT)
                target = origin + "/"
                page.goto(target, timeout=4000)
                if page.url != target or self._base.pages != [page] or _context_id(session) != self._id:
                    raise ICloudLoginError(_RESTORE_CHANGED)
                store = {"securityOrigin": origin, "isLocalStorage": True}
                for item in row["localStorage"]:
                    self._check_open()
                    if time.monotonic() >= deadline:
                        raise ICloudLoginError(_RESTORE_TIMEOUT)
                    if page.url != target or self._base.pages != [page]:
                        raise ICloudLoginError(_RESTORE_CHANGED)
                    session.send("DOMStorage.setDOMStorageItem", {
                        "storageId": store, "key": item["name"], "value": item["value"]})
            self._check_open()
            if time.monotonic() >= deadline:
                raise ICloudLoginError(_RESTORE_TIMEOUT)
            page.goto("about:blank", timeout=4000)
            if page.url != "about:blank" or self._base.pages != [page] or _context_id(session) != self._id:
                raise ICloudLoginError(_RESTORE_CHANGED)
        except (TimeoutError, PlaywrightTimeout):
            raise ICloudLoginError(_RESTORE_TIMEOUT) from None
        finally:
            page.unroute("**/*", blank)
