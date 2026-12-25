"""微信公开图文与历史列表适配；不获取、刷新或保存任何登录信息。

历史列表使用未公开的 profile_ext 接口，只消费统一管理层短期阅读会话；
正文可只读复用同公众号长链对应的固定会话，图片始终匿名。
访问控制、限流、失效和响应变化均明确停止，不自动切换账号或绕过验证。
"""
from __future__ import annotations

import hashlib
import html as html_lib
import io
import json
import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from threading import get_ident
from typing import Callable, List, Optional, Tuple
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup, Comment

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
WX_URL_RE = re.compile(r"https?://mp\.weixin\.qq\.com/[^\s<>\"']+", re.I)
_IMAGE_HOSTS = {"mmbiz.qpic.cn", "mmbiz.qlogo.cn", "wx.qlogo.cn"}
_VIDEO_HOSTS = {"mpvideo.qpic.cn"}
_MPVIDEO_RE = re.compile(r"(?:https?:)?//mpvideo\.qpic\.cn/[^\"'\s<>]+?\.mp4(?:\?[^\"'\s<>]+)?", re.I)
_SECRET_NAMES = {"key", "uin", "pass_ticket", "appmsg_token", "wxtoken", "token", "chksm"}
_ARTICLE_FIELDS = ("__biz", "mid", "idx", "sn")
_MAX_HTML, _MAX_IMAGE, _MAX_PIXELS = 8 * 1024 * 1024, 20 * 1024 * 1024, 20_000_000
_MAX_VIDEO, _MAX_VIDEOS = 200 * 1024 * 1024, 5
_IMG_MIN_SIDE, _IMG_MIN_AREA = 200, 80000
_IMG_MAX_ASPECT, _IMG_MIN_STD, _IMG_MAX_TRANSPARENT = 12.0, 4.0, 0.9


class WechatAdapterError(ValueError):
    code = "WechatAdapterError"
    platform = "wechat"

    def __init__(self, message="微信公众号访问失败", *, phase="", http_status=None, reason=""):
        super().__init__(message)
        self.phase, self.http_status = phase, http_status
        self.reason = reason


class AuthRequired(WechatAdapterError):
    code = "AuthRequired"


class RateLimited(WechatAdapterError):
    code = "RateLimited"


class NotFound(WechatAdapterError):
    code = "NotFound"


class ParseChanged(WechatAdapterError):
    code = "ParseChanged"


class NetworkError(WechatAdapterError):
    code = "NetworkError"


class Blocked(WechatAdapterError):
    code = "Blocked"


class Unsupported(WechatAdapterError):
    code = "Unsupported"


def _parts(url):
    try:
        value = html_lib.unescape(str(url or "").strip())
        if len(value) > 32768 or any(ord(c) < 32 for c in value):
            raise ValueError
        parts = urlsplit(value)
        if (parts.scheme != "https" or parts.username or parts.password
                or parts.port not in (None, 443) or not parts.hostname):
            raise ValueError
        return parts
    except (ValueError, TypeError):
        raise Unsupported("链接格式不受支持", phase="url") from None


def _upgrade_article_input(url: str) -> str:
    """仅对输入的精确微信域升级协议，重定向和网络层仍须 HTTPS。"""
    value = str(url or "").strip()
    if value.lower().startswith("http://mp.weixin.qq.com/"):
        return "https://" + value[7:]
    return value


def _article_urls(url: str, *, for_request: bool) -> tuple[str, str]:
    """返回归档地址与正文请求地址。身份比对不依赖可选的分享校验参数。"""
    parts = _parts(url)
    if parts.hostname != "mp.weixin.qq.com" or parts.username is not None:
        raise Unsupported("只支持微信公众平台文章链接", phase="url")
    if re.fullmatch(r"/s/[A-Za-z0-9_-]{1,128}", parts.path):
        short = "https://mp.weixin.qq.com" + parts.path
        return short, short
    if parts.path != "/s":
        raise Unsupported("只支持微信公众平台图文链接", phase="url")
    try:
        pairs = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=80)
    except ValueError:
        raise Unsupported("文章链接参数不正确", phase="url") from None
    values = {}
    for key, value in pairs:
        if key in _ARTICLE_FIELDS or (for_request and key == "chksm"):
            if key in values:
                raise Unsupported("文章链接参数重复", phase="url")
            values[key] = value
    if (not re.fullmatch(r"[A-Za-z0-9_+/=-]{4,256}", values.get("__biz", ""))
            or not re.fullmatch(r"[0-9]{1,24}", values.get("mid", ""))
            or not re.fullmatch(r"[0-9]{1,3}", values.get("idx", ""))
            or not re.fullmatch(r"[A-Fa-f0-9]{16,64}", values.get("sn", ""))):
        raise Unsupported("文章链接缺少有效公开参数", phase="url")
    public = "https://mp.weixin.qq.com/s?" + urlencode({k: values[k] for k in _ARTICLE_FIELDS})
    if "chksm" not in values:
        return public, public
    checksum = values["chksm"]
    if not re.fullmatch(r"(?:[a-fA-F0-9]{2}){16,64}", checksum):
        raise Unsupported("文章链接校验参数不正确", phase="url")
    return public, public + "&chksm=" + checksum


def canonical_article_url(url: str) -> str:
    """归档、页面身份比对和成品链接均不包含请求专用参数。"""
    return _article_urls(url, for_request=False)[0]


def extract_article_links(text: str) -> dict[str, str]:
    """按输入顺序返回归档地址到本次请求地址的映射，只有键可持久化。"""
    # 同一文章仅请求一次，简版在前时用后续的完整分享链接补齐校验参数。
    selected = {}
    for match in WX_URL_RE.finditer(html_lib.unescape(text or "")):
        try:
            value = match.group(0).rstrip("），。；;])！!、")
            # 从 Markdown 粘贴时，参数名和分隔符可能带有转义符。
            value = value.replace(r"\&", "&").replace(r"\_", "_")
            public, request = _article_urls(_upgrade_article_input(value), for_request=True)
        except WechatAdapterError:
            continue
        if public not in selected or selected[public] == public:
            selected[public] = request
    return selected


def extract_urls(text: str) -> List[str]:
    """供链接输入框预检与传递，不能用作归档地址。"""
    return list(extract_article_links(text).values())


def _redact_text(value):
    names = r"(?:key|uin|pass_ticket|appmsg_token|wxtoken|token|chksm)"
    return re.sub(r"(?i)(?:\b|%26|%3f)" + names + r"(?:=|%3d|%253d)[^\s&<>\"']*",
                  "[已移除阅读信息]", str(value or ""))


def _clean_url(value, *, image=False):
    try:
        value = html_lib.unescape(str(value or ""))
        if value.startswith("//"):
            value = "https:" + value
        if image and value.startswith("http://"):
            value = "https://" + value[7:]
        parts = _parts(value)
        if image and parts.hostname not in _IMAGE_HOSTS:
            return ""
        if parts.hostname == "mp.weixin.qq.com" and parts.path.startswith("/s"):
            return canonical_article_url(value)
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True, max_num_fields=80)
                 if k.lower() not in _SECRET_NAMES]
        return urlunsplit(("https", parts.hostname, parts.path, urlencode(query), ""))
    except (WechatAdapterError, ValueError):
        return ""


@dataclass
class WechatImage:
    url: str
    fmt: str = "jpeg"
    data: bytes = b""
    width: int = 0
    height: int = 0
    filtered: str = ""


@dataclass
class WechatVideo:
    url: str
    data: bytes = b""
    fmt: str = "mp4"
    error: str = ""


@dataclass
class WechatArticle:
    url: str
    title: str = ""
    account: str = ""
    author: str = ""
    publish_time: str = ""
    content_html: str = ""
    images: List[WechatImage] = field(default_factory=list)
    videos: List[WechatVideo] = field(default_factory=list)
    biz: str = ""
    avatar: str = ""

    def image_by_url(self, url: str) -> Optional[WechatImage]:
        return next((image for image in self.images if image.url == url), None)

    def video_by_index(self, index: int) -> Optional[WechatVideo]:
        return self.videos[index] if isinstance(index, int) and 0 <= index < len(self.videos) else None


def _make_session():
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    return session


class _PublicOnlyAuth(requests.auth.AuthBase):
    def __call__(self, request):
        # 覆盖调用方 session.auth / netrc；图片与公开请求不夹带长期登录信息。
        request.headers.pop("Authorization", None)
        request.headers.pop("Cookie", None)
        return request


def _upstream_article_url(value):
    # 历史与页面元数据只参与身份比对和归档。
    return canonical_article_url(_upgrade_article_input(html_lib.unescape(str(value or ""))))


@contextmanager
def _private_article_request():
    # urllib3 可能单独记录相对请求路径，通用的完整 URL 脱敏无法识别。
    # 仅在正文请求期间过滤当前线程，保留其它请求的日志与原有日志级别。
    pool = logging.getLogger("urllib3.connectionpool")
    owner = get_ident()

    def allow_other_threads(record):
        return get_ident() != owner

    pool.addFilter(allow_other_threads)
    try:
        yield
    finally:
        pool.removeFilter(allow_other_threads)


def _read_url(session, url, *, kind="html", params=None, authenticated=False):
    """逐跳验证目标、限制响应；异常不含请求地址或服务端原文。"""
    limit = {"image": _MAX_IMAGE, "video": _MAX_VIDEO}.get(kind, _MAX_HTML)
    for hop in range(4):
        allowed = ({"mp.weixin.qq.com"} if kind == "html"
                   else _IMAGE_HOSTS if kind == "image" else _VIDEO_HOSTS)
        if _parts(url).hostname not in allowed:
            raise Blocked("平台返回了不受支持的目标", phase=kind, reason="untrusted_target")
        response = None
        try:
            # 覆盖 requests.Session 的默认 query，缺省票据也不能从调用方悄悄混入。
            request_params = dict.fromkeys(dict(getattr(session, "params", {}) or {}))
            request_params.update(params or {})
            response = session.get(
                url, params=request_params, timeout=(5, 20), allow_redirects=False, stream=True,
                headers={"User-Agent": UA, "Cookie": None, "Authorization": None, "Referer": None},
                auth=_PublicOnlyAuth())
            status = int(response.status_code)
            if status in (301, 302, 303, 307, 308):
                if authenticated or hop == 3:
                    raise Blocked("平台要求重新验证，已停止访问", phase=kind, http_status=status,
                                  reason="redirect" if authenticated else "redirect_limit")
                try:
                    location = response.headers.get("Location", "").strip()
                    target = urljoin(url, location)
                    if kind == "image":
                        target = _clean_url(target, image=True)
                    elif kind == "video":
                        target = _clean_video_url(target)
                    else:
                        # 只采用新目标自身的合法参数，不跨文章转交校验信息。
                        if not location or location.startswith("#"):
                            raise ValueError
                        parts = _parts(target)
                        if (parts.hostname == "mp.weixin.qq.com"
                                and parts.path == "/mp/wappoc_appmsgcaptcha"):
                            raise Blocked("平台要求验证，已停止访问", phase=kind,
                                          http_status=status, reason="verification")
                        _, target = _article_urls(target, for_request=True)
                except Blocked:
                    raise
                except (Unsupported, ValueError):
                    # 验证页和非文章目标均拒绝跟随；不能误当单篇类型不支持后继续整批。
                    raise Blocked("平台返回了验证或不受支持的跳转，已停止访问",
                                  phase=kind, http_status=status, reason="untrusted_target") from None
                if not target:
                    raise Blocked("平台返回了不受支持的目标", phase=kind, reason="untrusted_target")
                url, params = target, None
                continue
            if status == 429:
                raise RateLimited("请求过于频繁，请稍后再试", phase=kind, http_status=status)
            if status == 401:
                raise AuthRequired("需要有效阅读会话", phase=kind, http_status=status)
            if status in (403, 451):
                raise Blocked("平台暂时拒绝访问", phase=kind, http_status=status, reason="http_denied")
            if status in (404, 410):
                raise NotFound("内容不存在或已删除", phase=kind, http_status=status)
            if not 200 <= status < 300:
                raise NetworkError("平台请求失败，请稍后再试", phase=kind, http_status=status)
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
            expected = {"html": ("text/html", "application/xhtml+xml"),
                        "json": ("application/json", "text/javascript", "text/plain"),
                        "image": ("image/",),
                        "video": ("video/mp4", "application/octet-stream")}[kind]
            if kind == "json" and content_type in ("text/html", "application/xhtml+xml"):
                raise Blocked("平台要求验证，已停止访问", phase=kind, reason="verification")
            if not any(content_type.startswith(item) for item in expected):
                raise ParseChanged("平台响应格式发生变化", phase=kind)
            try:
                content_length = int(response.headers.get("Content-Length", 0))
            except (TypeError, ValueError):
                raise ParseChanged("平台响应长度不正确", phase=kind) from None
            if content_length > limit:
                raise ParseChanged("平台响应超过安全大小限制", phase=kind)
            chunks, size = [], 0
            for chunk in response.iter_content(65536):
                size += len(chunk)
                if size > limit:
                    raise ParseChanged("平台响应超过安全大小限制", phase=kind)
                chunks.append(chunk)
            return b"".join(chunks)
        except requests.RequestException:
            raise NetworkError("网络异常，请稍后再试", phase=kind) from None
        finally:
            if response is not None:
                response.close()
    raise Blocked("平台跳转次数过多", phase=kind, reason="redirect_limit")


_JS_QUOTED = r'''(?:"(?:\\[^\r\n]|[^"\\\r\n])*"|'(?:\\[^\r\n]|[^'\\\r\n])*')'''
_JS_PUBLIC_LITERAL = re.compile(
    r"\s*(?:htmlDecode\s*\(\s*(?P<decoded>" + _JS_QUOTED
    + r")\s*\)|(?P<literal>" + _JS_QUOTED + r"|[0-9]{1,24}))")


def _js_literal(token):
    if not token.startswith(("'", '"')):
        return token
    escapes = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
               "\\": "\\", "/": "/", "'": "'", '"': '"'}
    def decode(match):
        value = match.group(1)
        if value.startswith(("u", "x")):
            return chr(int(value[1:], 16))
        if value not in escapes:
            raise ValueError
        return escapes[value]
    try:
        value = re.sub(r"\\(u[0-9A-Fa-f]{4}|x[0-9A-Fa-f]{2}|.)", decode, token[1:-1])
        value = value.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le")
        return html_lib.unescape(value)
    except (ValueError, UnicodeError):
        return ""


def _js_string(scripts, name):
    """只解析公开元数据的字面量、空值回退与 htmlDecode，不执行页面脚本。"""
    assignment = re.compile(_JS_QUOTED + r"|//[^\r\n]*|/\*[\s\S]*?\*/|"
                            r"(?P<assignment>(?<![\w$.])" + re.escape(name) + r"\s*=(?!=))")
    for match in assignment.finditer(scripts):
        if match.group("assignment") is None:
            continue
        expression = scripts[match.end():match.end() + 4096]
        position, result = 0, ""
        for _ in range(8):
            literal = _JS_PUBLIC_LITERAL.match(expression, position)
            if literal is None:
                break
            token = literal.group("decoded") or literal.group("literal")
            value = _js_literal(token)
            if not result and value:
                result = value
            position = literal.end()
            if re.match(r"[ \t]*(?:[;,}\r\n]|$)", expression[position:]):
                return result
            fallback = re.match(r"\s*\|\|", expression[position:])
            if fallback is None:
                break
            position += fallback.end()
    return ""


def _article_session_parameters(snapshot):
    """只使用管理层当前值；调用方同 identity 的伪造字段不能覆盖请求信息。"""
    from wechat_session import get_session
    current = get_session()
    if (current is None or current.identity != snapshot.identity or current.biz != snapshot.biz):
        raise AuthRequired("阅读信息已变化或过期，本次导出已停止", phase="article")
    return current._request_parameters()


def _check_article_reflection(article, parameters):
    """清洗后的公开 DTO 仍反射本次阅读信息时拒绝，不让它进入归档或成品。"""
    values = [getattr(article, name) for name in (
        "url", "title", "account", "author", "publish_time", "biz", "avatar", "content_html")]
    values.extend(image.url for image in article.images)
    values.extend(video.url for video in article.videos)
    for value in values:
        for _ in range(4):
            if any(secret and secret in value for secret in parameters.values()):
                raise Blocked("平台响应包含非公开阅读信息，已停止归档", phase="article",
                              reason="private_reflection")
            decoded = html_lib.unescape(unquote(value))
            if decoded == value:
                break
            value = decoded


def _fetch_article_html_browser(url, *, should_cancel=None, timeout_ms=30000):
    """公开正文被平台风控拦截时的无头浏览器兜底；仅当次使用、显式有界。"""
    cancel = should_cancel or (lambda: False)
    if cancel():
        raise NetworkError("操作已取消", phase="article", reason="cancelled")
    try:
        from toolbox.browser_process import sync_playwright
        from toolbox.browser import launch as browser_launch
    except Exception:
        raise NetworkError("浏览器渲染组件不可用", phase="article",
                           reason="browser_unavailable") from None
    try:
        with sync_playwright() as playwright:
            browser = browser_launch(
                playwright, headless=True,
                args=["--disable-blink-features=AutomationControlled"], timeout=30000)
            try:
                context = browser.new_context(
                    user_agent=UA, viewport={"width": 414, "height": 896},
                    extra_http_headers={"X-Requested-With": "com.tencent.mm"})
                context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
                page = context.new_page()
                page.set_default_timeout(timeout_ms)
                if cancel():
                    raise NetworkError("操作已取消", phase="article", reason="cancelled")
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                try:
                    page.wait_for_selector("#js_content, #js_article, .rich_media_content",
                                           timeout=8000)
                except Exception:
                    pass
                if cancel():
                    raise NetworkError("操作已取消", phase="article", reason="cancelled")
                try:
                    page.evaluate("() => window.scrollTo(0, document.body.scrollHeight / 3)")
                    page.wait_for_timeout(600)
                except Exception:
                    pass
                html = page.content()
                if not isinstance(html, str) or len(html.encode("utf-8", "ignore")) > _MAX_HTML:
                    raise ParseChanged("渲染页面超过安全大小限制", phase="article")
                return html
            finally:
                browser.close()
    except NetworkError:
        raise
    except Exception:
        raise NetworkError("浏览器渲染失败，请稍后再试", phase="article",
                           reason="browser_failed") from None


def fetch_article(url: str, session: Optional[requests.Session] = None, *,
                  session_snapshot=None, should_cancel: Optional[Callable[[], bool]] = None) -> WechatArticle:
    """默认公开读取；仅明确同公众号长链复用既有会话，认证拒绝不回退。"""
    public_url, request_url = _article_urls(_upgrade_article_input(url), for_request=True)
    query = dict(parse_qsl(urlsplit(request_url).query))
    biz = query.get("__biz", "")
    authenticated = bool(session_snapshot is not None and biz and biz == session_snapshot.biz)
    parameters = _article_session_parameters(session_snapshot) if authenticated else {}
    owned, session = session is None, session or _make_session()
    try:
        try:
            with _private_article_request():
                page = _read_url(session, request_url, params=parameters, authenticated=authenticated)
            page = page.decode("utf-8", errors="replace")
        except (Blocked, ParseChanged) as exc:
            # 已拒绝的跳转不得交给会自动跟随跳转的浏览器再次访问。
            if authenticated or exc.reason in ("untrusted_target", "redirect_limit", "verification"):
                raise
            try:
                page = _fetch_article_html_browser(request_url, should_cancel=should_cancel)
            except NetworkError:
                raise exc
        if authenticated:
            _article_session_parameters(session_snapshot)
    finally:
        if owned:
            session.close()
    soup = BeautifulSoup(page, "html.parser")
    content = soup.find(id="js_content")
    if content is None:
        if "操作频繁" in page:
            raise RateLimited("请求过于频繁，请稍后再试", phase="article")
        if any(item in page for item in ("环境异常", "访问过于频繁", "验证后继续")):
            raise Blocked("平台要求验证，已停止访问", phase="article", reason="verification")
        if any(item in page for item in ("内容已被发布者删除", "该内容已被删除")):
            raise NotFound("内容不存在或已删除", phase="article")
        raise ParseChanged("未找到图文正文，页面可能已变化", phase="article")
    art = WechatArticle(url=public_url)
    scripts = "\n".join(tag.get_text() for tag in soup.find_all("script") if not tag.get("src"))
    og_url = soup.find("meta", property="og:url")
    candidates = [og_url.get("content", "") if og_url else ""]
    biz = _js_string(scripts, "biz")
    mid = _js_string(scripts, "mid") or _js_string(scripts, "appmsgid")
    idx, sn = _js_string(scripts, "idx"), _js_string(scripts, "sn")
    if biz and mid and idx and sn:
        candidates.insert(0, "https://mp.weixin.qq.com/s?" + urlencode(
            {"__biz": biz, "mid": mid, "idx": idx, "sn": sn}))
    identities = [public_url] if "?" in public_url else []
    for candidate in candidates:
        try:
            canonical = _upstream_article_url(candidate)
            if "?" in canonical:
                identities.append(canonical)
        except WechatAdapterError:
            continue
    if identities:
        identity = dict(parse_qsl(urlsplit(identities[0]).query))
        if any(dict(parse_qsl(urlsplit(value).query)) != identity for value in identities[1:]):
            raise ParseChanged("文章链接与页面身份不一致，已停止归档", phase="article")
        if biz and biz != identity["__biz"]:
            raise ParseChanged("文章链接与所属公众号不一致，已停止归档", phase="article")
        art.url = identities[0]
    art.biz = dict(parse_qsl(urlsplit(art.url).query)).get("__biz", "")
    if not art.biz and re.fullmatch(r"[A-Za-z0-9_+/=-]{4,256}", biz):
        art.biz = biz
    title, og_title = soup.find(id="activity-name"), soup.find("meta", property="og:title")
    art.title = _redact_text(title.get_text(strip=True) if title else
                             (og_title.get("content", "") if og_title else "未命名文章"))
    account, author = soup.find(id="js_name"), soup.find("meta", attrs={"name": "author"})
    art.account = _redact_text((account.get_text(strip=True) if account else "")
                               or _js_string(scripts, "nickname")
                               or _js_string(scripts, "account_name"))
    art.author = _redact_text(author.get("content", "") if author else "")
    published = soup.find(id="publish_time")
    art.publish_time = _redact_text(published.get_text(strip=True) if published else "")
    if not art.publish_time:
        stamp = re.search(r"\b(?:var\s+)?ct\s*=\s*[\"']?(\d{10})", scripts)
        if stamp:
            art.publish_time = datetime.fromtimestamp(int(stamp.group(1))).strftime("%Y-%m-%d %H:%M")
    for name in ("hd_head_img", "head_img", "ori_head_img", "round_head_img"):
        art.avatar = _clean_url(_js_string(scripts, name), image=True)
        if art.avatar:
            break
    _clean_content(soup, content, art)
    art.content_html = content.decode_contents()
    if authenticated:
        _article_session_parameters(session_snapshot)
    if parameters or "chksm" in query:
        _check_article_reflection(art, {**parameters, "chksm": query.get("chksm", "")})
    return art


_CSS_LENGTH = r"(?:0|[0-9]{1,4}(?:\.[0-9]{1,3})?(?:px|pt|em|rem|%))"
_CSS_COLOR = r"(?:#[0-9a-f]{3,8}|[a-z]{1,24}|rgba?\([0-9.,% ]+\))"


def _clean_style(style):
    """保留有限的正文排版属性；拒绝 CSS 转义、外部资源与动态表达式。"""
    result = []
    for declaration in str(style or "")[:8192].split(";"):
        if ":" not in declaration:
            continue
        prop, value = (part.strip() for part in declaration.split(":", 1))
        prop = prop.lower()
        if (not re.fullmatch(r"[a-z-]+", prop)
                or re.search(r"[\\<>@]|/\*|\*/|url|expression|behavior|binding", value, re.I)):
            continue
        value = re.sub(r"\s*!important\s*$", "", value, flags=re.I).strip()
        lower = value.lower()
        valid = False
        if prop in ("color", "background-color") or re.fullmatch(r"border(?:-(?:top|right|bottom|left))?-color", prop):
            valid = bool(re.fullmatch(_CSS_COLOR, lower))
        elif prop == "font-family":
            valid = bool(re.fullmatch(r"[A-Za-z0-9_\u3400-\u9fff, \"'-]{1,200}", value))
        elif prop == "font-weight":
            valid = lower in ("normal", "bold", "bolder", "lighter") or bool(re.fullmatch(r"[1-9]00", lower))
        elif prop == "font-style":
            valid = lower in ("normal", "italic", "oblique")
        elif prop in ("font-size", "text-indent", "letter-spacing", "word-spacing",
                      "width", "height", "min-width", "max-width", "min-height", "max-height"):
            valid = lower in ("normal", "auto") or bool(re.fullmatch(_CSS_LENGTH, lower))
        elif prop == "line-height":
            valid = lower == "normal" or bool(re.fullmatch(r"[0-9]{1,2}(?:\.[0-9]{1,3})?|" + _CSS_LENGTH, lower))
        elif re.fullmatch(r"(?:margin|padding)(?:-(?:top|right|bottom|left))?|border(?:-(?:top|right|bottom|left))?-(?:width|radius)|border-radius", prop):
            valid = bool(re.fullmatch(_CSS_LENGTH + r"(?: +" + _CSS_LENGTH + r"){0,3}", lower))
        elif re.fullmatch(r"border(?:-(?:top|right|bottom|left))?", prop):
            valid = lower in ("none", "0") or bool(re.fullmatch(
                _CSS_LENGTH + r" +(?:solid|dashed|dotted|double) +" + _CSS_COLOR, lower))
        else:
            choices = {
                "text-align": {"left", "right", "center", "justify", "start", "end"},
                "text-decoration": {"none", "underline", "line-through", "overline"},
                "text-transform": {"none", "uppercase", "lowercase", "capitalize"},
                "white-space": {"normal", "pre", "pre-wrap", "pre-line", "nowrap"},
                "word-break": {"normal", "break-all", "keep-all", "break-word"},
                "overflow-wrap": {"normal", "break-word", "anywhere"},
                "vertical-align": {"baseline", "sub", "super", "top", "text-top", "middle", "bottom", "text-bottom"},
                "display": {"block", "inline", "inline-block", "table", "table-row", "table-cell"},
                "list-style-type": {"none", "disc", "circle", "square", "decimal", "lower-alpha", "upper-alpha", "lower-roman", "upper-roman"},
                "list-style-position": {"inside", "outside"},
                "box-sizing": {"border-box", "content-box"},
                "float": {"none", "left", "right"},
                "clear": {"none", "left", "right", "both"},
            }
            valid = lower in choices.get(prop, set())
        if valid:
            result.append(prop + ":" + value)
    return ";".join(result)


def _clean_video_url(value):
    """只接受公众号视频 CDN 的 mp4 直链，其余一律丢弃。"""
    try:
        value = html_lib.unescape(str(value or ""))
        if value.startswith("//"):
            value = "https:" + value
        match = _MPVIDEO_RE.match(value)
        if match is None:
            return ""
        parts = _parts(match.group(0))
        if parts.hostname not in _VIDEO_HOSTS:
            return ""
        return urlunsplit(("https", parts.hostname, parts.path, parts.query, ""))
    except (WechatAdapterError, ValueError):
        return ""


def _video_source_from_tag(tag):
    candidates = []
    if tag.name == "iframe":
        candidates = [tag.get("data-src"), tag.get("src")]
    elif tag.name == "video":
        candidates = [tag.get("src"), tag.get("data-src")]
        candidates.extend(source.get("src") for source in tag.find_all("source"))
    for value in candidates:
        url = _clean_video_url(value)
        if url:
            return url
    return ""


def _clean_content(soup, content, art):
    for node in content.find_all(string=lambda value: isinstance(value, Comment)):
        node.extract()
    for tag in content.find_all(["script", "style", "object", "embed", "form", "input",
                                 "svg", "math", "link", "meta", "base", "source",
                                 "track", "frame", "frameset", "applet", "portal"]):
        tag.decompose()
    for selector in (".qr_code_pc", ".qr_code_pc_outer", "mp-common-profile",
                     "mp-common-product", ".reward_area", "#js_sponsor_ad_area"):
        for tag in content.select(selector):
            tag.decompose()
    for tag in content.find_all(["iframe", "video"]):
        source = _video_source_from_tag(tag)
        paragraph = soup.new_tag("p")
        if source and len(art.videos) < _MAX_VIDEOS:
            index = len(art.videos)
            art.videos.append(WechatVideo(url=source))
            paragraph["data-wechat-video"] = str(index)
            paragraph.string = "视频内容"
        else:
            paragraph.string = "视频内容"
        tag.replace_with(paragraph)
    for tag_name in ("audio", "mpvoice"):
        for tag in content.find_all(tag_name):
            paragraph = soup.new_tag("p")
            paragraph.string = "语音消息"
            tag.replace_with(paragraph)
    seen = set()
    for image in content.find_all("img"):
        source = _clean_url(image.get("data-src") or image.get("src") or "", image=True)
        if not source:
            image.decompose()
            continue
        image["src"] = source
        if source not in seen:
            seen.add(source)
            art.images.append(WechatImage(url=source))
    base_allowed = {"href", "src", "alt", "title", "style", "class", "id", "width",
                    "height", "colspan", "rowspan", "align"}
    for tag in content.find_all(True):
        allowed = base_allowed | ({"data-wechat-video"} if tag.name == "p" else set())
        for attr in list(tag.attrs):
            if attr not in allowed:
                del tag[attr]
                continue
            if (attr == "src" and tag.name != "img") or (attr == "href" and tag.name != "a"):
                del tag[attr]
                continue
            value = tag[attr]
            if isinstance(value, list):
                value = " ".join(value)
            if attr == "href":
                value = _clean_url(urljoin(art.url, value))
                if not value:
                    del tag[attr]
                    continue
            if attr == "style":
                value = _clean_style(value)
                if not value:
                    del tag[attr]
                    continue
            tag[attr] = _redact_text(value)
    for node in list(content.find_all(string=True)):
        cleaned = _redact_text(str(node))
        if cleaned != str(node):
            node.replace_with(cleaned)


def fetch_history_page(biz, offset, session_snapshot) -> dict:
    """只读单页（最多10组图文），不写业务库、不重试、不刷新会话。"""
    from wechat_session import is_current
    if not session_snapshot or not is_current(session_snapshot):
        raise AuthRequired("阅读会话已失效，需要重新提供", phase="history")
    if not isinstance(biz, str) or not re.fullmatch(r"[A-Za-z0-9_+/=-]{4,256}", biz):
        raise Unsupported("公众号标识不正确", phase="history")
    if biz != session_snapshot.biz:
        raise AuthRequired("当前阅读会话与目标公众号不一致", phase="history")
    try:
        offset = int(offset)
        if not 0 <= offset <= 10_000_000:
            raise ValueError
    except (TypeError, ValueError):
        raise Unsupported("历史列表位置不正确", phase="history") from None
    params = {"action": "getmsg", "__biz": biz, "f": "json", "offset": offset,
              "count": 10, "is_ok": 1, "scene": 124, **session_snapshot._request_parameters()}
    session = _make_session()
    try:
        raw = _read_url(session, "https://mp.weixin.qq.com/mp/profile_ext",
                        kind="json", params=params, authenticated=True)
    finally:
        session.close()
    if not is_current(session_snapshot):
        raise AuthRequired("阅读会话已变化，任务已停止", phase="history")
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError
        ret = int(payload.get("ret", -99999))
    except (TypeError, ValueError):
        raise ParseChanged("历史列表响应格式发生变化", phase="history") from None
    if ret in (-3, -6, -8, -13, 200003):
        raise AuthRequired("阅读会话已失效，需要重新提供", phase="history")
    if ret in (-2, -4, 200013):
        raise RateLimited("请求过于频繁，请稍后再试", phase="history")
    if ret != 0:
        raise Blocked("平台暂时拒绝读取历史列表", phase="history")
    try:
        general = payload["general_msg_list"]
        general = json.loads(general) if isinstance(general, str) else general
        messages = general["list"]
        if not isinstance(messages, list):
            raise ValueError
        continuation, next_offset = int(payload["can_msg_continue"]), int(payload["next_offset"])
        if continuation not in (0, 1) or not 0 <= next_offset <= 10_000_000:
            raise ValueError
        if continuation and next_offset <= offset:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ParseChanged("历史列表结构或分页位置发生变化", phase="history") from None
    articles, seen = [], set()
    for message in messages:
        if not isinstance(message, dict):
            raise ParseChanged("历史消息结构发生变化", phase="history")
        common, item = message.get("comm_msg_info") or {}, message.get("app_msg_ext_info")
        if item is None:
            continue  # 历史也可能包含纯文字/图片等非图文消息。
        if not isinstance(common, dict) or not isinstance(item, dict):
            raise ParseChanged("历史图文结构发生变化", phase="history")
        children = item.get("multi_app_msg_item_list") or []
        if not isinstance(children, list):
            raise ParseChanged("历史多图文结构发生变化", phase="history")
        for record in [item, *children]:
            if not isinstance(record, dict):
                raise ParseChanged("历史图文条目发生变化", phase="history")
            link = record.get("content_url")
            if not link:
                continue  # 删除、视频等记录没有公开图文地址。
            try:
                link = _upstream_article_url(urljoin("https://mp.weixin.qq.com", link))
            except WechatAdapterError:
                raise ParseChanged("历史图文地址格式发生变化", phase="history") from None
            link_biz = dict(parse_qsl(urlsplit(link).query)).get("__biz")
            if link_biz and link_biz != biz:
                raise ParseChanged("历史列表返回了其他公众号的图文，已停止", phase="history")
            if link in seen:
                continue
            seen.add(link)
            try:
                stamp = int(common.get("datetime", 0))
                published = datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M") if stamp else ""
            except (TypeError, ValueError, OverflowError, OSError):
                raise ParseChanged("历史图文时间格式发生变化", phase="history") from None
            articles.append({"url": link, "title": _redact_text(record.get("title", "")),
                             "account": _redact_text(record.get("nickname") or item.get("nickname") or ""),
                             "biz": biz, "publish_time": published, "author": _redact_text(record.get("author", "")),
                             "avatar": _clean_url(item.get("head_img", ""), image=True)})
    return {"articles": articles, "next_offset": next_offset, "has_more": bool(continuation)}


def _image_data(data):
    from PIL import Image, ImageStat
    with Image.open(io.BytesIO(data)) as image:
        width, height = image.size
        if width <= 0 or height <= 0 or width * height > _MAX_PIXELS:
            raise ValueError("图片尺寸超过安全限制")
        fmt = str(image.format or "").lower()
        if fmt not in ("jpeg", "png", "gif", "webp"):
            raise ValueError("图片格式不受支持")
        image.load()
        std = float(ImageStat.Stat(image.convert("L")).stddev[0])
        transparent_ratio = 0.0
        if "A" in image.getbands() or image.mode == "P":
            alpha = image.convert("RGBA").getchannel("A")
            histogram = alpha.histogram()
            total = sum(histogram) or 1
            transparent_ratio = sum(histogram[:16]) / total
        if fmt == "webp":
            if image.mode in ("RGBA", "P", "LA"):
                foreground = image.convert("RGBA")
                background = Image.new("RGB", image.size, (255, 255, 255))
                background.paste(foreground, mask=foreground.getchannel("A"))
                image = background
            else:
                image = image.convert("RGB")
            output = io.BytesIO()
            image.save(output, "JPEG", quality=92)
            return output.getvalue(), "jpeg", width, height, std, transparent_ratio

        return data, fmt, width, height, std, transparent_ratio


def judge_image(width: int, height: int, std: float, transparent_ratio: float) -> str:
    """保守质量筛选：只过滤形态上确定无用的图，避免误杀正文配图。"""
    if min(width, height) < _IMG_MIN_SIDE or width * height < _IMG_MIN_AREA:
        return "tiny"
    if max(width, height) / max(1, min(width, height)) > _IMG_MAX_ASPECT:
        return "strip"
    if std < _IMG_MIN_STD:
        return "flat"
    if transparent_ratio > _IMG_MAX_TRANSPARENT:
        return "transparent"
    return ""


def _is_mp4(data):
    return bool(data) and b"ftyp" in data[:64]


def download_videos(art: WechatArticle, session: Optional[requests.Session] = None,
                    progress: Optional[Callable[[int, int, str], None]] = None,
                    should_cancel: Optional[Callable[[], bool]] = None,
                    *, raise_errors: bool = False) -> Tuple[int, int]:
    """下载正文内嵌视频；单条失败保留原始 URL 供导出回退，不阻断整篇。"""
    if len(art.videos) > _MAX_VIDEOS:
        raise Unsupported("单篇视频数量超过限制", phase="video")
    total, cancel = len(art.videos), should_cancel or (lambda: False)
    ok = fail = 0
    own, use_session = session is None, session or _make_session()
    try:
        for index, video in enumerate(art.videos, 1):
            if cancel():
                break
            url = _clean_video_url(video.url)
            if not url:
                video.error = "unsupported"
                fail += 1
                continue
            try:
                data = _read_url(use_session, url, kind="video")
                if not _is_mp4(data):
                    raise ValueError("视频格式不正确")
                video.url, video.data, video.fmt, video.error = url, data, "mp4", ""
                ok += 1
            except WechatAdapterError:
                if raise_errors:
                    raise
                video.error = "download_failed"
                fail += 1
            except (ValueError, OSError):
                video.error = "invalid"
                fail += 1
            if progress:
                progress(index, total, art.title)
    finally:
        if own:
            use_session.close()
    return ok, fail


def download_images(art: WechatArticle, session: Optional[requests.Session] = None,
                    progress: Optional[Callable[[int, int, str], None]] = None,
                    should_cancel: Optional[Callable[[], bool]] = None,
                    threads: int = 1, *, raise_errors: bool = False) -> Tuple[int, int]:
    """默认返回成功/失败数；导出编排可保留类型化网络错误以停止受限批次。"""
    from threading import Event, Lock
    aborted = Event()
    seen_digests, seen_lock = set(), Lock()
    total, cancel = len(art.images), should_cancel or (lambda: False)

    def fetch(image, supplied=None):
        if cancel() or aborted.is_set():
            return False
        url = _clean_url(image.url, image=True)
        if not url:
            return False
        own, use_session = supplied is None, supplied or _make_session()
        try:
            data = _read_url(use_session, url, kind="image")
            if cancel():
                return False
            data, fmt, width, height, std, transparent_ratio = _image_data(data)
            if cancel():
                return False
            reason = judge_image(width, height, std, transparent_ratio)
            if not reason:
                digest = hashlib.sha256(data).hexdigest()
                with seen_lock:
                    if digest in seen_digests:
                        reason = "dup"
                    else:
                        seen_digests.add(digest)
            image.url, image.fmt = url, fmt
            image.width, image.height = width, height
            if reason:
                image.filtered = reason
                image.data = b""
                return True
            image.data = data
            return True
        except WechatAdapterError:
            if raise_errors:
                aborted.set()
                raise
            return False
        except (ValueError, OSError):
            return False
        finally:
            if own:
                use_session.close()

    ok = fail = 0
    if threads > 1 and total > 1:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=min(8, max(1, int(threads)))) as executor:
            futures = []
            for image in art.images:
                if cancel() or aborted.is_set():
                    break
                futures.append(executor.submit(fetch, image))
            for index, future in enumerate(as_completed(futures), 1):
                try:
                    success = future.result()
                except WechatAdapterError:
                    for pending in futures:
                        pending.cancel()
                    raise
                if success:
                    ok += 1
                else:
                    fail += 1
                if progress:
                    progress(index, total, art.title)
        return ok, fail
    for index, image in enumerate(art.images, 1):
        if cancel():
            break
        if fetch(image, session):
            ok += 1
        else:
            fail += 1
        if progress:
            progress(index, total, art.title)
    return ok, fail
