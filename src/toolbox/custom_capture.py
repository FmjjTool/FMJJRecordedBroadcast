# -*- coding: utf-8 -*-
"""自定义直播源辅助窗口：可见浏览器登录/播放，捕获到直播流后短暂停留并自动关闭。

安全边界：
- 只打开经 live_stream 校验的 http/https 公网地址；
- 使用 Playwright 临时上下文，不读取、不保存 Cookie/登录快照；
- 仅记录媒体请求地址与 Referer 头；关闭后只为判断清晰度读取少量候选 HLS 清单
  （逐跳公网校验、限重定向 / 大小 / 时间），不读取其它页面正文；
- 用户关闭辅助窗口、自动收尾或取消时立即收尾浏览器。
"""
from __future__ import annotations

import re
import threading
import time
from urllib.parse import urljoin, urlsplit


class CustomCaptureError(RuntimeError):
    """辅助窗口抓流失败原因（面向用户的固定短提示）。"""


_MAX_PLAYLIST_BYTES = 64 * 1024
_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_QUALITY_TOKENS = (
    (re.compile(r"(?<![a-z0-9])(?:2160p?|4k|uhd)(?![a-z0-9])"), 3840 * 2160),
    (re.compile(r"(?<![a-z0-9])(?:1440p?|2k)(?![a-z0-9])"), 2560 * 1440),
    (re.compile(r"(?<![a-z0-9])(?:1080p?|fhd)(?![a-z0-9])"), 1920 * 1080),
    (re.compile(r"(?<![a-z0-9])(?:720p?|hd)(?![a-z0-9])"), 1280 * 720),
    (re.compile(r"(?<![a-z0-9])480p?(?![a-z0-9])"), 854 * 480),
    (re.compile(r"(?<![a-z0-9])360p?(?![a-z0-9])"), 640 * 360),
)
_AD_PATH_HINTS = ("/ad/", "/ads/", "advert", "preview", "cover")


def _is_ad_url(url):
    try:
        path = (urlsplit(str(url or "").strip()).path or "").lower()
    except ValueError:
        return False
    return any(token in path for token in _AD_PATH_HINTS)


def _url_pixels(url):
    low = str(url or "").lower()
    for pattern, pixels in _QUALITY_TOKENS:
        if pattern.search(low):
            return pixels
    return 0


def _parse_attrs(text):
    attrs = {}
    for key, value in _ATTR_RE.findall(str(text or "")):
        attrs[key.upper()] = value.strip().strip('"')
    return attrs


def _parse_master(text):
    """解析 HLS 主清单，返回最高变体 (pixels, bandwidth, fps)；非主清单返回 None。"""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    best = None
    for index, line in enumerate(lines):
        if not line.upper().startswith("#EXT-X-STREAM-INF:"):
            continue
        attrs = _parse_attrs(line.split(":", 1)[1])
        if not any(nxt and not nxt.startswith("#") for nxt in lines[index + 1:]):
            continue
        try:
            bandwidth = int(attrs.get("BANDWIDTH") or attrs.get("AVERAGE-BANDWIDTH") or 0)
        except ValueError:
            bandwidth = 0
        pixels = 0
        match = re.match(r"^(\d+)x(\d+)$", (attrs.get("RESOLUTION") or "").lower())
        if match:
            pixels = int(match.group(1)) * int(match.group(2))
        try:
            fps = float(attrs.get("FRAME-RATE") or 0)
        except ValueError:
            fps = 0.0
        key = (pixels, bandwidth, fps)
        if best is None or key > best:
            best = key
    return best


def _fetch_playlist(url, referer, *, timeout=4.0, host_ok=None):
    """读取候选 HLS 清单（逐跳公网校验、限重定向 / 大小 / 时间）；失败返回 None。"""
    from toolbox import live_stream
    import httpx
    check = host_ok or live_stream._custom_host_ok
    current = live_stream._custom_url(url)
    if not current:
        return None
    ref = live_stream._custom_referer(
        referer, "%s://%s/" % (urlsplit(current).scheme, urlsplit(current).netloc))
    headers = {"User-Agent": live_stream.UA}
    if ref:
        headers["Referer"] = ref
    try:
        with httpx.Client(trust_env=False, timeout=timeout, follow_redirects=False) as client:
            for hop in range(4):
                parts = urlsplit(current)
                if not check((parts.hostname or "").lower(), parts.port):
                    return None
                with client.stream("GET", current, headers=headers) as resp:
                    status = resp.status_code
                    if status in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("location") or ""
                        nxt = live_stream._custom_url(urljoin(current, loc)) if loc else ""
                        if not nxt or nxt == current or hop >= 3:
                            return None
                        current = nxt
                        continue
                    if status != 200:
                        return None
                    buf = bytearray()
                    for part in resp.iter_bytes(8192):
                        buf.extend(part)
                        if len(buf) >= _MAX_PLAYLIST_BYTES:
                            break
                    text = bytes(buf[:_MAX_PLAYLIST_BYTES]).decode("utf-8", "replace")
                    if text.lstrip("\ufeff").strip().startswith("#EXTM3U"):
                        return current, text
                    return None
    except Exception:  # noqa: BLE001 - 清单读取失败不影响已捕获候选
        return None
    return None


def _rank_candidates(items):
    """按确认状态、分辨率、主清单、码率、HLS 与抓取顺序排序（高者优先）。"""
    ranked = []
    for order, item in enumerate(items):
        meta = item.get("meta") or {}
        pixels = meta.get("pixels") or _url_pixels(item.get("url", ""))
        key = (
            1 if item.get("ok") else 0,
            pixels,
            1 if meta.get("master") else 0,
            meta.get("bandwidth") or 0,
            meta.get("fps") or 0.0,
            1 if item.get("hls") else 0,
            item.get("score") or 0,
            order,
        )
        ranked.append((key, item))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _key, item in ranked]


def capture_stream(page_url, *, cancel=None, timeout=300.0, on_status=None,
                   headless=False, settle_seconds=2.0):
    """打开辅助浏览器窗口；捕获到直播流后停留 settle_seconds 自动关闭，返回抓流结果。"""
    from toolbox import live_stream
    from toolbox.browser_process import sync_playwright
    from toolbox.browser import launch as pw_launch

    clean = live_stream._custom_url(page_url)
    if not clean:
        raise CustomCaptureError("无法识别页面地址（仅支持 http/https 公网地址）")
    parts = urlsplit(clean)
    if not live_stream._custom_host_ok((parts.hostname or "").lower(), parts.port):
        raise CustomCaptureError("辅助窗口地址不是公网地址")

    candidates: list[dict] = []
    lock = threading.Lock()

    def add(url, referer, score, *, ok=False, hls=False):
        url = str(url or "").strip()
        low = url.lower()
        if not url.startswith(("http://", "https://")):
            return
        is_hls = bool(hls or ".m3u8" in low)
        if not is_hls and ".flv" not in low:
            return
        referer = str(referer or "").strip()[:2048]
        with lock:
            for item in candidates:
                if item["url"] == url:
                    if referer and not item["referer"]:
                        item["referer"] = referer
                    item["score"] = max(item["score"], score)
                    item["ok"] = bool(item.get("ok") or ok)
                    item["hls"] = bool(item.get("hls") or is_hls)
                    return
            candidates.append({"url": url, "referer": referer, "score": score,
                               "ok": bool(ok), "hls": is_hls})

    def request_headers(req):
        try:
            headers = req.all_headers()
        except Exception:  # noqa: BLE001
            headers = req.headers or {}
        return headers or {}

    def on_request(req):
        try:
            url = req.url or ""
            low = url.lower()
            if ".m3u8" in low or ".flv" in low:
                headers = request_headers(req)
                ref = headers.get("referer") or headers.get("Referer") or ""
                add(url, ref, 6 if ".m3u8" in low else 4, hls=".m3u8" in low)
        except Exception:  # noqa: BLE001
            pass

    def on_response(resp):
        try:
            url = resp.url or ""
            low = url.lower()
            ctype = (resp.headers.get("content-type") or "").lower()
            hls = ".m3u8" in low or "mpegurl" in ctype
            flv = ".flv" in low or "flv" in ctype
            if not (hls or flv):
                return
            ref = ""
            try:
                headers = resp.request.headers or {}
                ref = headers.get("referer") or headers.get("Referer") or ""
            except Exception:  # noqa: BLE001
                pass
            ok = resp.status in (200, 206)
            if hls:
                score = 10 if ok else 7
            else:
                score = 5 if ok else 3
            add(url, ref, score, ok=ok, hls=hls)
        except Exception:  # noqa: BLE001
            pass

    with sync_playwright() as pw:
        browser = pw_launch(
            pw, headless=bool(headless),
            args=["--disable-blink-features=AutomationControlled", "--disable-notifications",
                  "--no-sandbox", "--disable-dev-shm-usage", "--mute-audio"])
        try:
            context = browser.new_context(
                user_agent=live_stream.UA, locale="zh-CN",
                viewport={"width": 1366, "height": 900})
            context.on("request", on_request)
            context.on("response", on_response)
            page = context.new_page()
            try:
                page.goto(clean, wait_until="domcontentloaded", timeout=30000)
            except Exception:  # noqa: BLE001 - 页面超时仍允许用户继续操作
                pass
            if on_status is not None:
                try:
                    on_status("ready")
                except Exception:  # noqa: BLE001
                    pass
            deadline = time.monotonic() + max(1.0, float(timeout))
            settle = max(0.0, float(settle_seconds))
            settle_deadline = None
            while time.monotonic() < deadline:
                if cancel is not None and cancel.is_set():
                    break
                try:
                    if not browser.is_connected():
                        break
                    pages = [p for p in context.pages if not p.is_closed()]
                    if not pages:
                        break
                    with lock:
                        confirmed = any(item.get("ok") and not _is_ad_url(item["url"])
                                        for item in candidates)
                    if confirmed:
                        if settle_deadline is None:
                            settle_deadline = time.monotonic() + settle
                            if on_status is not None:
                                try:
                                    on_status("captured")
                                except Exception:  # noqa: BLE001
                                    pass
                        if time.monotonic() >= settle_deadline:
                            if on_status is not None:
                                try:
                                    on_status("closing")
                                except Exception:  # noqa: BLE001
                                    pass
                            break
                    pages[-1].wait_for_timeout(200)
                except Exception:  # noqa: BLE001 - 用户关闭窗口或上下文结束
                    break
        finally:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass

    if cancel is not None and cancel.is_set():
        raise CustomCaptureError("已取消辅助窗口抓流")
    with lock:
        snapshot = [dict(item) for item in candidates]
    if not snapshot:
        raise CustomCaptureError("辅助窗口关闭时未捕获到直播流地址；请登录并点击播放后再关闭窗口")
    host_cache = {}

    def host_ok(host, port):
        key = (host, port)
        if key not in host_cache:
            host_cache[key] = live_stream._custom_host_ok(host, port)
        return host_cache[key]

    # 读取少量候选 HLS 清单，识别主清单及其最高变体，避免选中低清子清单。
    inspect = [item for item in snapshot
               if item.get("hls") or ".m3u8" in item["url"].lower()]
    inspect.sort(key=lambda item: (item.get("ok"), item.get("score", 0)), reverse=True)
    for item in inspect[:4]:
        fetched = _fetch_playlist(item["url"], item.get("referer") or clean, host_ok=host_ok)
        if not fetched:
            continue
        _final_url, text = fetched
        master = _parse_master(text)
        if master is not None:
            pixels, bandwidth, fps = master
            item["meta"] = {"master": True, "pixels": pixels,
                            "bandwidth": bandwidth, "fps": fps}
    chosen = _rank_candidates(snapshot)[0]
    return {
        "url": chosen["url"],
        "referer": chosen["referer"] or clean,
        "is_hls": bool(chosen.get("hls") or ".m3u8" in chosen["url"].lower()),
    }
