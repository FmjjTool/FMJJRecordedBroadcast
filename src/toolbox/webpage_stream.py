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
import time
from contextlib import contextmanager
from urllib.parse import urljoin, urlsplit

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
