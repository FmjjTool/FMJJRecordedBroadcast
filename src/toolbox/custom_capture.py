# -*- coding: utf-8 -*-
"""自定义直播源辅助窗口：可见浏览器登录/播放，关闭窗口后返回捕获的直播流。

安全边界：
- 只打开经 live_stream 校验的 http/https 公网地址；
- 使用 Playwright 临时上下文，不读取、不保存 Cookie/登录快照；
- 仅记录媒体请求地址与 Referer 头，不抓取页面正文或响应体；
- 用户关闭辅助窗口或取消时立即收尾浏览器。
"""
from __future__ import annotations

import threading
import time
from urllib.parse import urlsplit


class CustomCaptureError(RuntimeError):
    """辅助窗口抓流失败原因（面向用户的固定短提示）。"""


def capture_stream(page_url, *, cancel=None, timeout=300.0, on_status=None, headless=False):
    """打开辅助浏览器窗口；关闭后返回 {'url','referer','is_hls'}。"""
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

    def add(url, referer, score):
        url = str(url or "").strip()
        low = url.lower()
        if not url.startswith(("http://", "https://")):
            return
        if ".m3u8" not in low and ".flv" not in low:
            return
        referer = str(referer or "").strip()[:2048]
        with lock:
            for item in candidates:
                if item["url"] == url:
                    if referer and not item["referer"]:
                        item["referer"] = referer
                    item["score"] = max(item["score"], score)
                    return
            candidates.append({"url": url, "referer": referer, "score": score})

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
                add(url, ref, 6 if ".m3u8" in low else 4)
        except Exception:  # noqa: BLE001
            pass

    def on_response(resp):
        try:
            url = resp.url or ""
            low = url.lower()
            ctype = (resp.headers.get("content-type") or "").lower()
            if not (".m3u8" in low or ".flv" in low or "mpegurl" in ctype or "flv" in ctype):
                return
            ref = ""
            try:
                headers = resp.request.headers or {}
                ref = headers.get("referer") or headers.get("Referer") or ""
            except Exception:  # noqa: BLE001
                pass
            ok = resp.status in (200, 206)
            if ".m3u8" in low or "mpegurl" in ctype:
                score = 10 if ok else 7
            else:
                score = 5 if ok else 3
            add(url, ref, score)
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
            while time.monotonic() < deadline:
                if cancel is not None and cancel.is_set():
                    break
                try:
                    if not browser.is_connected():
                        break
                    pages = [p for p in context.pages if not p.is_closed()]
                    if not pages:
                        break
                    pages[-1].wait_for_timeout(300)
                except Exception:  # noqa: BLE001 - 用户关闭窗口或上下文结束
                    break
        finally:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass

    if cancel is not None and cancel.is_set():
        raise CustomCaptureError("已取消辅助窗口抓流")
    if not candidates:
        raise CustomCaptureError("辅助窗口关闭时未捕获到直播流地址；请登录并点击播放后再关闭窗口")
    with lock:
        ordered = sorted(enumerate(candidates),
                         key=lambda item: (item[1]["score"], item[0]), reverse=True)
    chosen = ordered[0][1]
    return {
        "url": chosen["url"],
        "referer": chosen["referer"] or clean,
        "is_hls": ".m3u8" in chosen["url"].lower(),
    }
