"""桌面快登。仅导航到固定官网，必要时展开一次站内登录框。"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from types import MappingProxyType

from .icloud_window import checked_login_row, login_hosts
from .login_state_store import MAX_COOKIES, MAX_STATE_BYTES


@dataclass(frozen=True)
class _Route:
    url: str
    entry: str = ""
    selector: str = ""


# 使用网站公开入口，不固定跳转后带版本号的地址或第三方授权框地址。
_ROUTES = MappingProxyType({
    "bilibili": _Route("https://passport.bilibili.com/login"),
    "acfun": _Route("https://www.acfun.cn/login/"),
    "weibo": _Route("https://passport.weibo.com/sso/signin?entry=wapsso&source=wapsso"
                    "&url=https%3A%2F%2Fm.weibo.cn%2F"),
    "qq": _Route("https://y.qq.com/n/ryqq_v2/profile", "立即登录",
                 ".mod_profile_unlogin a.profile_unlogin__btn:not([href])"),
    "kugou": _Route("https://www.kugou.com/", "登录", ".cmhead1_d4 > div._login"),
    "kuwo": _Route("https://www.kuwo.cn/", "登录 / 注册", ".head .nav_r > div.reg_text"),
    "5sing": _Route("https://5sing.kugou.com/login/"),
    # 窄窗时快手右上角的登录按钮在可视区外。「我的关注」也会打开官方登录框。
    "kuaishou": _Route("https://www.kuaishou.com/brilliant", "我的关注",
                       "a.nav-link:not([href]) .item-info > span.item-text"),
    "taobao": _Route("https://login.taobao.com/member/login.jhtml"),
    "tcdoc": _Route("https://docs.qq.com/desktop"),
    "qqgroup": _Route("https://qun.qq.com/"),
    "quark": _Route("https://pan.quark.cn/"),
    "baidu": _Route("https://pan.baidu.com/login", "去登录",
                    ".bd-login-content__login > button.bd-login-button__wrapper[type=button] > span"),
    "yun139": _Route("https://yun.139.com/"),
    "115": _Route("https://115.com/?ct=file&ac=file&mode=wangpan"),
})


def supports(platform: str) -> bool:
    return type(platform) is str and platform in _ROUTES


def route_for(platform: str) -> _Route:
    if not supports(platform):
        raise ValueError("该平台暂不支持快登。")
    return _ROUTES[platform]


def _hosts(platform):
    route_for(platform)
    if platform == "5sing":
        # 5sing 官方入口当前会转至酷狗的账号页，该平台只用独立系统浏览器。
        return ("5sing.kugou.com", "activity.kugou.com")
    return login_hosts(platform)


def site_urls(platform: str) -> list[str]:
    """临时浏览器与专用 Edge 采用相同的业务站点范围。"""
    return ["https://" + host + "/" for host in _hosts(platform)]


def current_page(platform, ctx, page) -> bool:
    """扫码可能临时打开授权页。返回原标签且只剩本平台后才允许确认。"""
    urls = tuple(site_urls(platform))
    return (not page.is_closed() and ctx.pages == [page] and page.context.pages == [page]
            and page.url.startswith(urls))


def check_rows(platform, rows):
    """快登只接受对应业务站点当前可用的记录，拒绝把其它页面的数据写入账号。"""
    hosts = _hosts(platform)
    domains = set(hosts) | {".".join(host.split(".")[-2:]) for host in hosts}
    if type(rows) is not list or len(rows) > MAX_COOKIES:
        raise ValueError("登录信息不完整。")
    now = time.time()
    remaining = MAX_STATE_BYTES
    valid = []
    for item in rows:
        if type(item) is not dict:
            raise ValueError("登录信息不完整。")
        domain = item.get("domain")
        if (type(domain) is not str or domain.lower().removeprefix(".") not in domains
                or item.get("partitionKey") or item.get("partitionKeyOpaque")
                or item.get("path") != "/" or item.get("value") == ""):
            continue
        row = checked_login_row(item, browser=True)
        if row is None:
            continue
        if row.get("expires", -1) != -1 and row["expires"] <= now:
            continue
        remaining -= len(row["name"]) + len(row["value"].encode("utf-8")) + 3
        if remaining < 0:
            raise ValueError("登录信息过大。")
        valid.append(row)
    return valid


def can_confirm(platform, fields, auth_keys) -> bool:
    """只判断是否可供用户核对，账号的有效性仍由管理器验证。"""
    route_for(platform)
    names = set(fields)
    # 共享的 QQ 号码、淘宝游客记录或单独的用户编号不能证明当前业务已登录。
    if platform == "qq":
        return bool(names & {"uin", "qqmusic_uin", "wxuin"}
                    and names & {"qm_keyst", "qqmusic_key", "music_key", "musickey"})
    if platform == "qqgroup":
        return bool(names & {"skey", "p_skey"})
    if platform == "taobao":
        return "unb" in names and bool(names & {"cookie2", "sg"})
    if platform == "kuwo":
        return {"userid", "websid"} <= names or "kw_token" in names
    if platform == "tcdoc":
        return bool(names & {"uid_key", "DOC_SID", "SID"})
    if platform == "115":
        return {"UID", "SEID"} <= names
    if platform == "kuaishou":
        return bool(names & {"userId", "userid"} and names.intersection(auth_keys))
    if platform == "yun139" and "authorization" in names:
        return True
    return bool(names.intersection(auth_keys))


_BUSY = (
    'dialog[open], [role="dialog"], [aria-modal="true"], .yqq-dialog, '
    'input[type="password"], input[type="tel"], input[autocomplete="one-time-code"], '
    'input[placeholder*="验证码"], iframe[src*="login" i], iframe[src*="captcha" i], '
    'iframe[src*="verify" i], [id*="captcha" i], [class*="captcha" i]'
)
_UNSAFE = ('xpath=ancestor-or-self::*[self::form or @href or @form or @formaction or '
           '@disabled or @inert or @contenteditable or @aria-hidden="true" or '
           '@aria-disabled="true" or (self::button and not(@type="button"))]')
_PROMPT = re.compile(r"^(?:手机号登录|手机扫码|扫码登录|短信登录|密码登录|安全验证|安全限制|请完成安全验证|"
                     r"请完成下列验证后继续|请先完成验证|请完成验证|滑块验证|获取验证码)$")


def _expand(platform, ctx, page, response, stop):
    """只操作本次初始标签的官网入口。页面改版、状态不明或用户已操作时交还网页。"""
    route = route_for(platform)
    if not route.entry or stop.is_set() or not response or not response.ok:
        return
    if (response.url != route.url or response.frame != page.main_frame
            or response.request.redirected_from is not None
            or (response.header_value("content-type") or "").split(";")[0].strip().lower() != "text/html"):
        return
    from playwright.sync_api import Error as PlaywrightError
    try:
        entry = page.locator(route.selector).and_(page.get_by_text(route.entry, exact=True)).filter(visible=True)
        entry.wait_for(state="visible", timeout=4500)
        if stop.is_set() or page.url != route.url or entry.count() != 1:
            return
        if platform == "kuaishou":
            # 已登录时「我的关注」是业务导航，不可点击。必须同时看到未登录标识。
            signed_out = page.locator(".toolbar-item.user-info-item .user p.user-default")
            if signed_out.and_(page.get_by_text("登录", exact=True)).filter(visible=True).count() != 1:
                return
        if (page.locator(_BUSY).filter(visible=True).count()
                or page.get_by_text(_PROMPT).filter(visible=True).count()):
            return
        # 固定已核对的元素，避免网页重绘时自动重选另一个同名控件。禁用强制点击。
        element = entry.element_handle(timeout=500)
        if (not element or element.query_selector(_UNSAFE) or not element.is_visible()
                or not current_page(platform, ctx, page) or page.url != route.url or stop.is_set()):
            return
        element.click(timeout=900)
    except PlaywrightError:
        # 超时、节点被替换或被其它弹窗遮住时不重试，不中断手动登录。
        return


def navigate(platform, ctx, page, stop: threading.Event, *, refresh=False):
    """首次从空白标签出发。刷新只限本次官网，绝不自动追随新标签进行点击。"""
    route = route_for(platform)
    if platform == "5sing" or type(refresh) is not bool or not isinstance(stop, threading.Event):
        raise ValueError("快登窗口不可用。")
    if stop.is_set() or page.is_closed() or ctx.pages != [page] or page.context.pages != [page]:
        return
    if page.url == "about:blank":
        response = page.goto(route.url, wait_until="commit", timeout=45000)
    elif refresh and page.url.startswith(tuple(site_urls(platform))):
        response = page.reload(wait_until="commit", timeout=45000)
    else:
        return
    _expand(platform, ctx, page, response, stop)
