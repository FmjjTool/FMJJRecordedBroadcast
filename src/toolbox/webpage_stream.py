# -*- coding: utf-8 -*-
"""网页取流：从公开网页里识别可录制的直播流（自定义直播源的网页地址模式）。

用户往「自定义直播源」粘贴一个 http/https 公网网页地址时，先按直链探测
HLS/FLV/TS；不是直链就用无头浏览器打开页面，捕获页面实际发出的
.m3u8 / .flv 请求，连同 Referer / Origin / User-Agent 请求头交给现有
FFmpeg 录制内核（不改输出目录、分段、续录与修复流程）。

安全边界（写入 / 取流执行边界，不依赖界面校验）：
- 只接受 http/https、无账号口令、长度与非 ASCII / 控制字符受限的地址；
- 浏览器每次新建隔离上下文，不读取统一账户 Cookie、不加载用户 profile；
  捕获的请求头只保留 Referer / Origin / User-Agent / Accept-Language，
  不转发 Cookie / Authorization；
- 初始地址、浏览器内每个请求、候选流及每一跳重定向都校验为公网主机，
  拒绝本机、内网、链路本地与保留地址；限制重定向次数、请求数与总耗时；
- 读到的 HLS 清单含 Widevine / PlayReady / FairPlay / SAMPLE-AES 等 DRM
  标记时拒绝录制，不绕过加密或付费墙；
- 页面内 WebSocket 在初始化脚本中禁用，避免绕开请求路由访问其它服务；
- 封面下载同样逐跳校验公网主机、限重定向、限体积并校验图片魔数。
"""

from __future__ import annotations

import re
import secrets
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urljoin, urlsplit

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")

# 浏览器等待与总预算（取流在后台线程执行，不阻塞界面；仍须有界）
NAV_TIMEOUT_MS = 15000
WAIT_SECONDS = 12.0
TOTAL_BUDGET_SECONDS = 32.0
MAX_REQUESTS = 1500
MAX_HOST_CACHE = 512
MAX_CANDIDATES = 60
MAX_PROBE_CANDIDATES = 4

MAX_URL_LEN = 2048
MAX_MEDIA_URL_LEN = 4096
MAX_HEADER_LEN = 1024
MAX_PROBE_BYTES = 64 * 1024
MAX_COVER_BYTES = 10 * 1024 * 1024

_MEDIA_URL_RE = re.compile(r"\.(?:m3u8|flv)(?:$|[?#])", re.I)
_MEDIA_PATH_RE = re.compile(r"\.(?:m3u8|flv|ts)(?:$|[?#])", re.I)
_MEDIA_CT = ("mpegurl", "x-mpegurl", "x-flv", "flv")
_DRM_MARKERS = (
    "widevine", "playready", "fairplay",
    "com.apple.streamingkeydelivery",
    "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",
    "9a04f079-9840-4286-ab92-e65be0885f95",
    "94ce86fb-07ff-4f43-adb8-93d2fa968ca2",
)
_SAMPLE_AES_RE = re.compile(
    r"#EXT-X-(?:SESSION-)?KEY:[^\r\n]*METHOD=SAMPLE-AES", re.I)
_ALLOWED_HEADERS = {
    "referer": "Referer",
    "origin": "Origin",
    "user-agent": "User-Agent",
    "accept-language": "Accept-Language",
}

_BLOCK_WS_SCRIPT = r"""
(() => {
  try {
    const Blocked = function () { throw new Error('blocked'); };
    Blocked.CONNECTING = 0; Blocked.OPEN = 1; Blocked.CLOSING = 2; Blocked.CLOSED = 3;
    Blocked.prototype = { send() {}, close() {}, addEventListener() {}, removeEventListener() {} };
    Object.defineProperty(window, 'WebSocket', { value: Blocked, configurable: false, writable: false });
  } catch (e) {}
})();
"""

_COLLECT_JS = r"""
() => {
  const out = [];
  try {
    document.querySelectorAll('video,audio,source').forEach(el => {
      const src = el.currentSrc || el.src || '';
      if (src) out.push(String(src));
    });
  } catch (e) {}
  try {
    performance.getEntriesByType('resource').forEach(entry => {
      if (entry && entry.name) out.push(String(entry.name));
    });
  } catch (e) {}
  return out.slice(0, 400);
}
"""

_PLAY_JS = r"""
() => {
  document.querySelectorAll('video,audio').forEach(el => {
    try {
      el.muted = true;
      if (el.paused) {
        const p = el.play();
        if (p && typeof p.catch === 'function') p.catch(() => {});
      }
    } catch (e) {}
  });
}
"""

_PLAY_SELECTORS = (
    ".vjs-big-play-button", ".xgplayer-start", ".dplayer-play-icon",
    ".prism-play-btn", ".play-button", "[aria-label*='播放']",
)
_PLAY_LABELS = ("进入直播间", "继续观看", "点击观看")


# ==================== 地址与请求头 ====================

def parse_url(text):
    """从文本里提取并校验一个 http/https 地址（纯语法校验，不做 DNS 查询）。"""
    s = str(text or "").strip()
    if not s:
        return ""
    m = re.search(r"https?://[^\s\"'<>]+", s, re.I)
    if not m:
        return ""
    url = m.group(0).rstrip("，。；;,)")
    if "#" in url:
        url = url.split("#", 1)[0]
    if (not url or len(url) > MAX_URL_LEN
            or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in url)
            or "\\" in url):
        return ""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if (parts.scheme.lower() not in ("http", "https") or not host
            or parts.username is not None or parts.password is not None
            or (port is not None and not (1 <= port <= 65535))):
        return ""
    return url


def _media_url(url, limit=MAX_MEDIA_URL_LEN):
    """候选流 / 重定向目标地址校验：http/https、无凭据、无控制字符。"""
    s = str(url or "").strip()
    if "#" in s:
        s = s.split("#", 1)[0]
    if (not s or len(s) > limit
            or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in s)
            or "\\" in s):
        return ""
    try:
        parts = urlsplit(s)
        port = parts.port
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if (parts.scheme.lower() not in ("http", "https") or not host
            or parts.username is not None or parts.password is not None
            or (port is not None and not (1 <= port <= 65535))):
        return ""
    return s


def _valid_header_url(value):
    s = str(value or "").strip()
    if not s or len(s) > MAX_URL_LEN or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in s):
        return False
    try:
        parts = urlsplit(s)
    except ValueError:
        return False
    return bool(parts.scheme.lower() in ("http", "https") and parts.hostname
                and parts.username is None and parts.password is None)


def _clean_header_value(value):
    if not isinstance(value, str):
        return ""
    v = value.strip()
    if not v or len(v) > MAX_HEADER_LEN:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in v):
        return ""
    return v


def sanitize_headers(raw, *, referer_fallback=""):
    """只保留白名单请求头（Referer/Origin/User-Agent/Accept-Language）。

    Cookie、Authorization 等凭据头一律丢弃；值含控制字符 / 过长直接丢弃，
    不会带着换行进入 FFmpeg 的 -headers 参数。
    """
    out = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if not isinstance(key, str):
                continue
            canon = _ALLOWED_HEADERS.get(key.strip().lower())
            if not canon or canon in out:
                continue
            v = _clean_header_value(value)
            if not v:
                continue
            if canon in ("Referer", "Origin"):
                if not _valid_header_url(v):
                    continue
            elif canon == "User-Agent":
                if any(ord(ch) > 126 for ch in v):
                    continue
            elif canon == "Accept-Language":
                if not re.fullmatch(r"[A-Za-z0-9,;=._\- ]{1,128}", v):
                    continue
            out[canon] = v[:512]
    if "Referer" not in out and referer_fallback:
        v = _clean_header_value(referer_fallback)
        if v and _valid_header_url(v):
            out["Referer"] = v[:512]
    return out


def recording_headers(raw, *, referer_fallback=""):
    """录制进程可用的请求头：仅白名单键，值已清洗；不含任何 Cookie。"""
    return sanitize_headers(raw, referer_fallback=referer_fallback)


# ==================== 公网目标与请求路由 ====================

def _default_host_ok(host, port):
    from toolbox import live_stream
    return live_stream._custom_host_ok(host, port)


def _host_allowed(host, port, host_ok, cache):
    key = (host, port)
    if key in cache:
        return cache[key]
    if len(cache) >= MAX_HOST_CACHE:
        return False
    try:
        ok = bool(host and host_ok(host, port))
    except Exception:  # noqa: BLE001 - 校验失败按拒绝处理
        ok = False
    cache[key] = ok
    return ok


def _request_allowed(url, host_cache, host_ok):
    """浏览器请求放行判定：只放行公网 http/https（data/blob 本地资源放行）。"""
    try:
        s = str(url or "").strip()
        if not s or len(s) > 8192:
            return False
        parts = urlsplit(s)
        scheme = (parts.scheme or "").lower()
        if scheme in ("data", "blob"):
            return True
        if scheme not in ("http", "https"):
            return False
        host = (parts.hostname or "").lower()
        port = parts.port
        if (not host or parts.username is not None or parts.password is not None
                or (port is not None and not (1 <= port <= 65535))):
            return False
        return _host_allowed(host, port, host_ok, host_cache)
    except Exception:  # noqa: BLE001 - 地址异常按拒绝处理
        return False


# ==================== 候选识别与 DRM 拒绝 ====================

def _media_content_type(ctype):
    low = str(ctype or "").lower()
    return any(marker in low for marker in _MEDIA_CT)


def _record_candidate(store, url, headers=None, *, hls_hint=False, media_ct=False):
    if len(store) >= MAX_CANDIDATES or not isinstance(url, str):
        return
    clean = _media_url(url)
    if not clean:
        return
    entry = store.get(clean)
    if entry is None:
        entry = {"url": clean, "headers": {}, "hls_hint": False, "media_ct": False}
        store[clean] = entry
    if isinstance(headers, dict) and headers:
        merged = dict(entry["headers"])
        merged.update(headers)
        entry["headers"] = merged
    entry["hls_hint"] = bool(entry["hls_hint"] or hls_hint or ".m3u8" in clean.lower())
    entry["media_ct"] = bool(entry["media_ct"] or media_ct)


def _candidate_score(entry, quality=""):
    low = entry["url"].lower()
    value = 0
    if ".m3u8" in low or entry.get("hls_hint"):
        value += 100
    elif ".flv" in low:
        value += 50
    if entry.get("media_ct"):
        value += 15
    if "master" in low or "playlist" in low:
        value += 12
    if any(bad in low for bad in ("/ad/", "ads", "preview", "cover")):
        value -= 60
    q = str(quality or "")
    for token in ("1080", "720", "480"):
        if token in low:
            value += {"1080": 6, "720": 4, "480": 2}[token]
            if token == q:
                value += 20
    if not q:
        for token, bonus in (("uhd", 5), ("bd", 3), ("hd", 2), ("sd", 1)):
            if re.search(r"(?<![a-z])%s(?![a-z])" % token, low):
                value += bonus
    return value


def rank_candidates(store, quality=""):
    indexed = list(enumerate(store.values()))
    indexed.sort(key=lambda pair: (-_candidate_score(pair[1], quality), pair[0]))
    return [entry for _index, entry in indexed]


def drm_protected(text):
    """HLS 清单是否带 DRM 标记（Widevine/PlayReady/FairPlay/SAMPLE-AES）。"""
    raw = str(text or "")
    low = raw.lower()
    if any(marker in low for marker in _DRM_MARKERS):
        return True
    return bool(_SAMPLE_AES_RE.search(raw))


def validate_candidate(url, headers=None, *, host_ok=None, transport=None, timeout=6.0):
    """校验候选流是否可用。

    返回 (verdict, final_url, is_hls)：verdict 为 "ok" / "drm" / "fail"。
    每一跳都校验公网主机，最多 3 次重定向；读取上限 64 KiB 判定 HLS/FLV。
    """
    host_ok = host_ok or _default_host_ok
    current = _media_url(url)
    if not current:
        return "fail", "", False
    req_headers = sanitize_headers(headers or {})
    if not req_headers.get("User-Agent"):
        req_headers["User-Agent"] = UA
    try:
        import httpx
    except Exception:  # noqa: BLE001 - 依赖不可用按失败处理
        return "fail", "", False
    host_cache = {}
    try:
        client_kwargs = {"trust_env": False, "timeout": timeout, "follow_redirects": False}
        if transport is not None:
            client_kwargs["transport"] = transport
        with httpx.Client(**client_kwargs) as client:
            origin_host = (urlsplit(current).hostname or "").lower()
            for hop in range(4):
                parts = urlsplit(current)
                host = (parts.hostname or "").lower()
                if not _host_allowed(host, parts.port, host_ok, host_cache):
                    return "fail", "", False
                hdrs = dict(req_headers)
                if host != origin_host:
                    hdrs.pop("Origin", None)
                try:
                    with client.stream("GET", current, headers=hdrs) as resp:
                        status = resp.status_code
                        if status in (301, 302, 303, 307, 308):
                            loc = resp.headers.get("location") or ""
                            if not loc or hop >= 3:
                                return "fail", "", False
                            nxt = urljoin(current, loc.strip())
                            if _media_url(nxt) != nxt:
                                return "fail", "", False
                            current = nxt
                            continue
                        if status != 200:
                            return "fail", "", False
                        ctype = str(resp.headers.get("content-type") or "").lower()
                        chunk = bytearray()
                        for part in resp.iter_bytes(8192):
                            chunk.extend(part)
                            if len(chunk) >= MAX_PROBE_BYTES:
                                break
                            if chunk[:1] == b"\x47" or chunk.startswith(b"FLV"):
                                break
                            if (len(chunk) >= 4096
                                    and ("video/" in ctype or "flv" in ctype
                                         or "octet-stream" in ctype)):
                                break
                        data = bytes(chunk[:MAX_PROBE_BYTES])
                except Exception:  # noqa: BLE001 - 单跳网络/读取失败按失败处理
                    return "fail", "", False
                if not data:
                    return "fail", "", False
                text = data.decode("utf-8", "replace").lstrip("\ufeff").strip()
                if text.startswith("#EXTM3U"):
                    if drm_protected(text):
                        return "drm", "", False
                    return "ok", current, True
                head = text[:200].lower()
                looks_html = ctype.startswith("text/html") or head.startswith(("<!doctype", "<html"))
                if looks_html:
                    return "fail", "", False
                video_ct = any(marker in ctype for marker in ("video/", "x-flv", "flv"))
                if data.startswith(b"FLV") or video_ct:
                    return "ok", current, False
                return "fail", "", False
    except Exception:  # noqa: BLE001 - 客户端或传输异常按失败处理
        return "fail", "", False
    return "fail", "", False


# ==================== 浏览器嗅探 ====================

@contextmanager
def _browser_session():
    from toolbox.browser_process import sync_playwright
    from toolbox.browser import launch as pw_launch
    with sync_playwright() as pw:
        browser = pw_launch(
            pw, headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox",
                  "--disable-dev-shm-usage", "--mute-audio", "--disable-notifications"])
        try:
            yield browser
        finally:
            try:
                browser.close()
            except Exception:  # noqa: BLE001 - 收尾异常不覆盖主流程结果
                pass


def _request_headers(request):
    try:
        raw = getattr(request, "headers", None)
        if isinstance(raw, dict):
            return raw
    except Exception:  # noqa: BLE001 - 请求头读取失败按空处理
        pass
    return {}


def _abs_url(base, value):
    try:
        return urljoin(base, str(value or "").strip())
    except Exception:  # noqa: BLE001
        return ""


def _read_page(page):
    title = ""
    body = ""
    cover = ""
    urls = []
    try:
        title = page.title() or ""
    except Exception:  # noqa: BLE001
        pass
    try:
        body = page.evaluate(
            "() => document.body ? document.body.innerText.slice(0, 4000) : ''") or ""
    except Exception:  # noqa: BLE001
        pass
    try:
        cover = page.eval_on_selector("meta[property='og:image']", "el => el.content") or ""
    except Exception:  # noqa: BLE001
        cover = ""
    frames = list(getattr(page, "frames", None) or [])
    if not frames:
        frames = [page]
    for frame in frames:
        try:
            values = frame.evaluate(_COLLECT_JS)
        except Exception:  # noqa: BLE001 - 单帧读取失败不影响其它帧
            continue
        if not isinstance(values, list):
            continue
        for value in values:
            if isinstance(value, str) and value:
                urls.append(value)
    return str(title), str(body), str(cover), urls


def _poke_playback(page, elapsed):
    try:
        page.evaluate(_PLAY_JS)
    except Exception:  # noqa: BLE001
        pass
    frames = list(getattr(page, "frames", None) or [])
    for frame in frames[1:]:
        try:
            frame.evaluate(_PLAY_JS)
        except Exception:  # noqa: BLE001
            continue
    if elapsed >= 7.0:
        return
    for label in _PLAY_LABELS:
        try:
            loc = page.get_by_text(label, exact=False).first
            if loc.is_visible(timeout=150):
                loc.click(timeout=300)
                return
        except Exception:  # noqa: BLE001
            continue
    for selector in _PLAY_SELECTORS:
        try:
            loc = page.locator(selector).first
            if loc.is_visible(timeout=150):
                loc.click(timeout=300)
                return
        except Exception:  # noqa: BLE001
            continue


def _sniff_browser(url, quality=""):
    from toolbox import live_stream
    try:
        from toolbox.browser_process import sync_playwright as _sync_playwright  # noqa: F401
        from toolbox.browser import launch as _pw_launch  # noqa: F401
    except Exception:  # noqa: BLE001
        return live_stream._info(status=None, error="浏览器组件不可用，请检查依赖后重试")
    session_factory = _browser_session
    deadline = time.monotonic() + float(TOTAL_BUDGET_SECONDS)
    candidates = {}
    host_cache = {}
    count = {"requests": 0}
    page_error = False

    def host_ok(host, port):
        try:
            return live_stream._custom_host_ok(host, port)
        except Exception:  # noqa: BLE001
            return False

    def route_handler(route, request):
        try:
            allowed = False
            if count["requests"] < MAX_REQUESTS:
                count["requests"] += 1
                allowed = _request_allowed(request.url, host_cache, host_ok)
            if allowed:
                route.continue_()
            else:
                route.abort()
        except Exception:  # noqa: BLE001
            try:
                route.abort()
            except Exception:  # noqa: BLE001
                pass

    def on_request(request):
        try:
            target = str(request.url or "")
            if _MEDIA_URL_RE.search(target):
                hdrs = sanitize_headers(_request_headers(request))
                _record_candidate(candidates, target, hdrs)
        except Exception:  # noqa: BLE001
            pass

    def on_response(response):
        try:
            target = str(response.url or "")
            ctype = ""
            try:
                headers = response.headers or {}
                ctype = str(headers.get("content-type") or "")
            except Exception:  # noqa: BLE001
                ctype = ""
            media_ct = _media_content_type(ctype)
            if _MEDIA_URL_RE.search(target) or media_ct:
                hdrs = sanitize_headers(_request_headers(getattr(response, "request", None)))
                _record_candidate(
                    candidates, target, hdrs,
                    hls_hint=("mpegurl" in ctype.lower() or ".m3u8" in target.lower()),
                    media_ct=media_ct)
        except Exception:  # noqa: BLE001
            pass

    page_title = ""
    page_body = ""
    page_cover = ""
    dom_urls = []
    abort_wait = False
    try:
        with session_factory() as browser:
            context = browser.new_context(
                user_agent=UA, locale="zh-CN",
                viewport={"width": 1280, "height": 800}, service_workers="block")
            try:
                context.add_init_script(_BLOCK_WS_SCRIPT)
            except Exception:  # noqa: BLE001
                pass
            try:
                context.route("**/*", route_handler)
            except Exception:  # noqa: BLE001
                pass
            page = context.new_page()
            page.on("request", on_request)
            page.on("response", on_response)
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            except Exception as exc:  # noqa: BLE001 - 超时仍读取已渲染内容与已捕获请求
                page_error = True
                # 导航超时可能已渲染部分页面，继续等待；DNS/连接等立即失败不空等
                abort_wait = "timeout" not in str(exc).lower()
            started = time.monotonic()
            first_seen = 0.0
            while (not abort_wait and time.monotonic() - started < float(WAIT_SECONDS)
                   and time.monotonic() < deadline):
                now = time.monotonic()
                if candidates:
                    if not first_seen:
                        first_seen = now
                    if now - first_seen >= 1.5:
                        break
                elapsed = now - started
                if elapsed > 1.2:
                    _poke_playback(page, elapsed)
                try:
                    page.wait_for_timeout(300)
                except Exception:  # noqa: BLE001
                    break
            page_title, page_body, page_cover, dom_urls = _read_page(page)
            try:
                context.close()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001 - 浏览器启动 / 驱动异常统一按失败返回
        return live_stream._info(status=None, error="打开网页失败，请检查网址或稍后重试")

    for value in dom_urls:
        if not isinstance(value, str):
            continue
        if value.startswith(("blob:", "data:")):
            continue
        target = _abs_url(url, value)
        if target and _MEDIA_URL_RE.search(target):
            _record_candidate(candidates, target, None, hls_hint=".m3u8" in target.lower())

    try:
        meta = live_stream.parse_page_text(page_title, page_body)
    except Exception:  # noqa: BLE001
        meta = {"name": "", "online": 0, "ended": False, "live_hint": False,
                "title": str(page_title or "")[:120]}
    base = {
        "title": meta.get("title") or str(page_title or "")[:120],
        "name": meta.get("name") or "",
        "online": meta.get("online") or 0,
        "cover": str(page_cover or ""),
    }
    ranked = rank_candidates(candidates, quality)
    saw_drm = False
    for entry in ranked[:MAX_PROBE_CANDIDATES]:
        if time.monotonic() >= deadline - 1.0:
            break
        hdrs = sanitize_headers(entry.get("headers") or {}, referer_fallback=url)
        if not hdrs.get("User-Agent"):
            hdrs["User-Agent"] = UA
        verdict, final_url, is_hls = validate_candidate(entry["url"], hdrs)
        if verdict == "drm":
            saw_drm = True
            continue
        if verdict != "ok":
            continue
        host = (urlsplit(final_url).hostname or "").lower()
        extra = dict(base)
        extra["name"] = base["name"] or host
        return live_stream._info(
            live=True, status=1, **extra,
            stream=final_url, quality="网页取流", quality_key="webpage",
            qualities={}, is_hls=bool(is_hls),
            headers=recording_headers(hdrs, referer_fallback=url),
        )

    if saw_drm:
        return live_stream._info(status=None, error="该直播流受 DRM 保护，无法录制")
    if candidates:
        return live_stream._info(
            live=False, status=0, **base,
            error="捕获到的直播流无法访问或不受支持")
    if page_error and not page_body:
        return live_stream._info(status=None, error="打开网页失败，请检查网址或稍后重试")
    if meta.get("ended"):
        return live_stream._info(live=False, status=0, **base)
    if meta.get("live_hint"):
        return live_stream._info(
            live=False, status=0, **base,
            error="页面显示直播中，但未捕获到可录制流（可能需要点击播放、登录或受保护）")
    return live_stream._info(live=False, status=0, **base,
                             error="未捕获到可录制直播流")


def resolve_page(url, quality=""):
    """网页地址 → 直播流信息（与 live_stream.fetch 返回结构一致）。"""
    from toolbox import live_stream
    clean = parse_url(url)
    if not clean:
        return live_stream._info(
            status=None, error="无法识别直播源链接（请输入 http/https 网页地址或 HLS/FLV/TS 直链）")
    parts = urlsplit(clean)
    if not _host_allowed((parts.hostname or "").lower(), parts.port,
                         _default_host_ok, {}):
        return live_stream._info(status=None, error="仅支持公网 http/https 网页地址")
    return _sniff_browser(clean, quality)


# ==================== 签名 HLS 清单中继 ====================
#
# 部分站点（如四川卫视 scgczm.com）的 m3u8 地址带 auth_key，但清单里的
# 分片是相对路径且不带该参数；直接交给 FFmpeg 时播放列表能读、分片全部
# 403。这里在本地生成一份重写过的实时清单：每个分片/密钥 URI 补上父级
# 签名参数，并由后台线程按 target duration 持续刷新，FFmpeg 通过本机回环 HTTP 读取。
# 只在父级 query 含签名参数且子 URI 确实缺失时才启用，不影响普通 HLS。

_SIGNED_QUERY_KEYS = frozenset({
    "auth_key", "authkey", "authtoken", "auth_token", "token",
    "sign", "signature", "sig", "expires", "expire",
})
_MAX_PLAYLIST_BYTES = 2 * 1024 * 1024
_MAX_PLAYLIST_URIS = 2000
_MAX_PLAYLIST_DEPTH = 2
_RELAY_REFRESH_FLOOR = 1.0
_RELAY_REFRESH_CEIL = 5.0
_RELAY_MAX_FAILURES = 3


class HlsRelayError(Exception):
    """签名 HLS 中继失败（固定用户提示，不携带地址、query 或签名）。"""


def _signed_query_parts(query):
    parts = []
    for part in str(query or "").split("&"):
        if not part:
            continue
        name = part.split("=", 1)[0].strip().lower()
        if name in _SIGNED_QUERY_KEYS:
            parts.append(part)
    return parts


def _append_signed_query(url, signed_parts):
    """把父级签名参数补到子 URI；已有同名参数不覆盖（保留子级自己的签名）。"""
    if not signed_parts:
        return url
    parsed = urlsplit(url)
    existing = {name.lower() for name, _value in
                parse_qsl(parsed.query, keep_blank_values=True)}
    extra = []
    for part in signed_parts:
        name = part.split("=", 1)[0].strip().lower()
        if name not in existing:
            extra.append(part)
    if not extra:
        return url
    sep = "&" if "?" in url else "?"
    return url + sep + "&".join(extra)


def _rewrite_playlist_uri(uri, base_url, signed_parts, host_ok=None):
    absolute = _media_url(urljoin(base_url, str(uri or "").strip()))
    if not absolute:
        return ""
    if host_ok is not None:
        parts = urlsplit(absolute)
        if not _host_allowed((parts.hostname or "").lower(), parts.port,
                             host_ok, {}):
            return ""
    if ((urlsplit(absolute).hostname or "").lower()
            != (urlsplit(base_url).hostname or "").lower()):
        # 跨域子资源不继承父级签名，避免把签名发送给无关 CDN。
        return absolute
    return _append_signed_query(absolute, signed_parts)


def _rewrite_playlist(text, base_url, signed_parts, host_ok=None):
    """重写清单内全部分片与 URI="..." 属性，返回 (text, uris, target_seconds)。"""
    uris = []
    target = 6.0
    out = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line:
            out.append(raw)
            continue
        if line.startswith("#"):
            m = re.match(r"#EXT-X-TARGETDURATION:\s*([0-9.]+)", line, re.I)
            if m:
                try:
                    target = float(m.group(1))
                except ValueError:
                    pass

            def repl(match):
                new = _rewrite_playlist_uri(
                    match.group(1), base_url, signed_parts, host_ok=host_ok)
                return 'URI="%s"' % new if new else match.group(0)

            out.append(re.sub(r'URI="([^"]+)"', repl, line))
            continue
        if len(uris) >= _MAX_PLAYLIST_URIS:
            raise HlsRelayError("直播清单条目过多，已停止取流")
        new = _rewrite_playlist_uri(line, base_url, signed_parts)
        if not new:
            raise HlsRelayError("直播清单包含无效地址")
        uris.append(new)
        out.append(new)
    return "\n".join(out) + ("\n" if out else ""), uris, max(1.0, target)


def _missing_signed_param(uri, base_url, signed_parts):
    absolute = _media_url(urljoin(base_url, str(uri or "").strip()))
    if not absolute:
        return False
    if ((urlsplit(absolute).hostname or "").lower()
            != (urlsplit(base_url).hostname or "").lower()):
        return False
    existing = {name.lower() for name, _value in
                parse_qsl(urlsplit(absolute).query, keep_blank_values=True)}
    return any(part.split("=", 1)[0].strip().lower() not in existing
               for part in signed_parts)


def _playlist_variant(text, base_url, signed_parts):
    """主清单选最高分辨率/带宽变体，返回补好签名参数的绝对地址。"""
    best = None
    lines = [line.strip() for line in str(text or "").splitlines()]
    for index, line in enumerate(lines):
        if not line.upper().startswith("#EXT-X-STREAM-INF:"):
            continue
        attrs = {key.upper(): value.strip().strip('"') for key, value in
                 re.findall(r"([A-Z0-9-]+)=([^,]+)", line.split(":", 1)[1])}
        variant = ""
        for nxt in lines[index + 1:]:
            if nxt and not nxt.startswith("#"):
                variant = nxt
                break
        if not variant:
            continue
        bandwidth = int(attrs.get("BANDWIDTH") or 0)
        pixels = 0
        match = re.match(r"(\d+)[xX](\d+)", attrs.get("RESOLUTION") or "")
        if match:
            pixels = int(match.group(1)) * int(match.group(2))
        key = (pixels, bandwidth)
        if best is None or key > best[0]:
            best = (key, variant)
    if best is None:
        return ""
    return _rewrite_playlist_uri(best[1], base_url, signed_parts)


def _fetch_playlist(url, headers=None, *, transport=None, host_ok=None, timeout=8.0):
    """受控读取 HLS 清单：逐跳公网、最多 3 次重定向、2 MiB 上限。"""
    import httpx

    host_ok = host_ok or _default_host_ok
    req_headers = sanitize_headers(headers or {}, referer_fallback=url)
    if not req_headers.get("User-Agent"):
        req_headers["User-Agent"] = UA
    current = _media_url(url)
    if not current:
        raise HlsRelayError("直播地址不可用")
    host_cache = {}
    origin_host = (urlsplit(current).hostname or "").lower()
    kwargs = {"trust_env": False, "timeout": timeout, "follow_redirects": False}
    if transport is not None:
        kwargs["transport"] = transport
    try:
        with httpx.Client(**kwargs) as client:
            for hop in range(4):
                parts = urlsplit(current)
                if not _host_allowed((parts.hostname or "").lower(), parts.port,
                                     host_ok, host_cache):
                    raise HlsRelayError("直播地址不是公网地址")
                hdrs = dict(req_headers)
                if (parts.hostname or "").lower() != origin_host:
                    hdrs.pop("Origin", None)
                with client.stream("GET", current, headers=hdrs) as resp:
                    status = resp.status_code
                    if status in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location") or ""
                        if not location or hop >= 3:
                            raise HlsRelayError("直播清单重定向异常")
                        nxt = _media_url(urljoin(current, location.strip()))
                        if not nxt:
                            raise HlsRelayError("直播清单重定向异常")
                        current = nxt
                        continue
                    if status in (401, 403):
                        raise HlsRelayError(
                            "直播源拒绝访问（HTTP %d），签名可能已过期" % status)
                    if status != 200:
                        raise HlsRelayError("直播源返回 HTTP %d" % status)
                    buf = bytearray()
                    for part in resp.iter_bytes(64 * 1024):
                        buf.extend(part)
                        if len(buf) > _MAX_PLAYLIST_BYTES:
                            raise HlsRelayError("直播清单过大，已停止取流")
                    text = bytes(buf).decode("utf-8-sig", "replace")
                    if not text.lstrip().startswith("#EXTM3U"):
                        raise HlsRelayError("返回内容不是 HLS 直播清单")
                    return current, text
    except HlsRelayError:
        raise
    except Exception:  # noqa: BLE001 - 网络/解析失败统一固定提示
        raise HlsRelayError("直播清单读取失败") from None
    raise HlsRelayError("直播清单重定向次数过多")


class HlsPlaylistRelay:
    """把带签名 query 的 HLS 直播清单转成本机回环 HTTP 清单供 FFmpeg 读取。

    使用 HTTP 而不是本地文件：FFmpeg 会按 target duration 重新请求
    播放列表；Windows 下若用本地文件，FFmpeg 读取期间 os.replace 会被
    文件锁拒绝，刷新几次后中继停更，录制只剩最初几段。
    """

    def __init__(self, headers, base_url, signed_parts, text, *, transport=None,
                 host_ok=None):
        self._headers = dict(headers or {})
        self._base_url = base_url
        self._signed = list(signed_parts)
        self._transport = transport
        self._host_ok = host_ok or _default_host_ok
        self._stop_event = threading.Event()
        self._thread = None
        self._server = None
        self._server_thread = None
        self._port = 0
        self._target = 6.0
        self._lock = threading.Lock()
        self._token = secrets.token_urlsafe(24)
        self._text = ""
        self.error = ""
        self.path = ""
        self._write(text)

    def _write(self, text):
        rewritten, _uris, target = _rewrite_playlist(
            text, self._base_url, self._signed, host_ok=self._host_ok)
        with self._lock:
            self._target = max(_RELAY_REFRESH_FLOOR,
                               min(_RELAY_REFRESH_CEIL, target))
            self._text = rewritten

    def _start_server(self):
        relay = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _matches(self):
                return (urlsplit(self.path).path
                        == "/%s/playlist.m3u8" % relay._token)

            def _headers_ok(self):
                host = (self.headers.get("Host") or "").lower()
                allowed = {"127.0.0.1:%d" % relay._port,
                           "localhost:%d" % relay._port}
                return not host or host in allowed

            def _send_playlist(self, body=True):
                if (not self._matches() or not self._headers_ok()
                        or relay._server is None):
                    self.send_error(404)
                    return
                with relay._lock:
                    data = relay._text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                if body:
                    try:
                        self.wfile.write(data)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

            def do_GET(self):
                self._send_playlist(True)

            def do_HEAD(self):
                self._send_playlist(False)

        try:
            self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        except OSError:
            raise HlsRelayError("本地直播清单服务启动失败") from None
        self._server.daemon_threads = True
        self._port = int(self._server.server_address[1])
        self.path = "http://127.0.0.1:%d/%s/playlist.m3u8" % (
            self._port, self._token)
        self._server_thread = threading.Thread(
            target=self._server.serve_forever, daemon=True,
            name="hls-relay-http")
        self._server_thread.start()

    def _refresh_once(self):
        _final, text = _fetch_playlist(
            self._base_url, self._headers,
            transport=self._transport, host_ok=self._host_ok)
        depth = 0
        while ("#EXT-X-STREAM-INF" in text.upper()
               and depth < _MAX_PLAYLIST_DEPTH):
            variant = _playlist_variant(text, self._base_url, self._signed)
            if not variant:
                raise HlsRelayError("直播清单不可用")
            self._base_url = variant
            _final, text = _fetch_playlist(
                variant, self._headers,
                transport=self._transport, host_ok=self._host_ok)
            depth += 1
        if drm_protected(text):
            raise HlsRelayError("该直播流受 DRM 保护，无法录制")
        self._write(text)

    def _loop(self):
        failures = 0
        while True:
            with self._lock:
                interval = max(_RELAY_REFRESH_FLOOR, self._target / 2.0)
            if self._stop_event.wait(interval):
                return
            try:
                self._refresh_once()
                failures = 0
                self.error = ""
            except Exception:  # noqa: BLE001 - 单次失败下一轮重试
                failures += 1
                if failures >= _RELAY_MAX_FAILURES:
                    self.error = "直播清单刷新失败"
                    return

    def start(self):
        self._start_server()
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="hls-relay")
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3)
        server, self._server = self._server, None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:  # noqa: BLE001 - 收尾失败不影响录制结束
                pass
        with self._lock:
            self._text = ""


def prepare_hls_relay(url, headers=None, *, transport=None, host_ok=None):
    """签名 HLS URL → 本地实时清单中继；无需中继时返回 None。

    仅当父 URL query 含 auth_key/token/sign 等签名参数，且清单中的分片
    URI 确实缺少该参数时才创建。清单含 DRM 标记时拒绝，不做绕过。
    """
    clean = _media_url(url)
    if not clean:
        return None
    signed = _signed_query_parts(urlsplit(clean).query)
    if not signed:
        return None
    base_url, text = _fetch_playlist(
        clean, headers, transport=transport, host_ok=host_ok)
    depth = 0
    while ("#EXT-X-STREAM-INF" in text.upper()
           and depth < _MAX_PLAYLIST_DEPTH):
        variant = _playlist_variant(text, base_url, signed)
        if not variant:
            return None
        base_url, text = _fetch_playlist(
            variant, headers, transport=transport, host_ok=host_ok)
        depth += 1
    if drm_protected(text):
        raise HlsRelayError("该直播流受 DRM 保护，无法录制")
    child_lines = [line.strip() for line in text.splitlines()
                   if line.strip() and not line.startswith("#")]
    uri_attrs = re.findall(r'URI="([^"]+)"', text)
    if not child_lines and not uri_attrs:
        return None
    needs = any(_missing_signed_param(line, base_url, signed)
                for line in child_lines)
    needs = needs or any(_missing_signed_param(uri, base_url, signed)
                         for uri in uri_attrs)
    if not needs:
        return None
    relay = HlsPlaylistRelay(
        headers, base_url, signed, text,
        transport=transport, host_ok=host_ok)
    relay.start()
    return relay


# ==================== 封面受控下载 ====================

def _image_magic(data):
    if not data:
        return False
    if data.startswith(b"\xff\xd8\xff") or data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    return bool(data[:4] == b"RIFF" and data[8:12] == b"WEBP")


def download_cover(url, dest, *, host_ok=None, transport=None):
    """受控下载网页封面：仅图片、限 10 MiB、逐跳校验公网主机、最多 3 次重定向。"""
    host_ok = host_ok or _default_host_ok
    current = _media_url(url, limit=MAX_URL_LEN)
    if not current:
        return False
    try:
        import httpx
    except Exception:  # noqa: BLE001
        return False
    host_cache = {}
    try:
        kwargs = {"trust_env": False, "timeout": 10.0, "follow_redirects": False}
        if transport is not None:
            kwargs["transport"] = transport
        with httpx.Client(**kwargs) as client:
            for hop in range(4):
                parts = urlsplit(current)
                host = (parts.hostname or "").lower()
                if not _host_allowed(host, parts.port, host_ok, host_cache):
                    return False
                try:
                    with client.stream("GET", current, headers={"User-Agent": UA}) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            loc = resp.headers.get("location") or ""
                            if not loc or hop >= 3:
                                return False
                            nxt = urljoin(current, loc.strip())
                            if _media_url(nxt, limit=MAX_URL_LEN) != nxt:
                                return False
                            current = nxt
                            continue
                        if resp.status_code != 200:
                            return False
                        ctype = str(resp.headers.get("content-type") or "").lower()
                        if ctype and not ctype.startswith("image/"):
                            return False
                        buf = bytearray()
                        for part in resp.iter_bytes(64 * 1024):
                            buf.extend(part)
                            if len(buf) > MAX_COVER_BYTES:
                                return False
                        if not _image_magic(bytes(buf[:16])):
                            return False
                        with open(dest, "wb") as handle:
                            handle.write(bytes(buf))
                        return True
                except Exception:  # noqa: BLE001
                    return False
    except Exception:  # noqa: BLE001
        return False
    return False
