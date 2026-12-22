"""Taobao chat exporter using the unified headless browser layer and unified cookie.

The system browser is never shown: the shared ``toolbox.browser.launch`` helper
starts Edge/Chrome headless in Playwright's temporary context, and only the
unified cookie is injected in memory (no personal browser profile is read).
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from toolbox.browser import launch as pw_launch
from toolbox.browser_process import sync_playwright
from toolbox.chat_export_common import (
    ChatExportError,
    begin_stage,
    check_host,
    ensure_within,
    finish_export,
    load_baseline,
    normalize_only_ids,
    platform_meta,
)
from .chat_export_http import cookie_pairs

CHAT_ENTRY = "https://market.m.taobao.com/app/im/chat/index.html?type=web"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
SCROLL_JS = """
() => {
  const list = document.querySelector('.ww_conversation_list') || document.querySelector('.ww_conversation');
  if (!list) return {moved: 0, atBottom: true};
  let sc = null, best = 0;
  for (const node of [list, ...list.querySelectorAll('*')]) {
    const over = node.scrollHeight - node.clientHeight;
    if (/(auto|scroll)/.test(getComputedStyle(node).overflowY) && over > best) { sc = node; best = over; }
  }
  sc = sc || list;
  const before = sc.scrollTop;
  sc.scrollTop += Math.max(100, sc.clientHeight * 0.6);
  return {moved: sc.scrollTop - before, atBottom: sc.scrollTop + sc.clientHeight >= sc.scrollHeight - 2};
}
"""
MEDIA_SUFFIXES = ("taobao.com", "alicdn.com", "tmall.com", "taobaocdn.com")
MAX_SINGLE_MEDIA = 25 * 1024 * 1024


def _pause(seconds: float, should_stop) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if should_stop and should_stop():
            raise ChatExportError("cancelled")
        time.sleep(min(0.05, max(0.0, end - time.monotonic())))


def _validate_chat_url(url: str) -> str:
    value = str(url or "").strip()
    if not value or len(value) > 4096:
        raise ChatExportError("input")
    try:
        parsed = urlparse(value)
    except ValueError:
        raise ChatExportError("input") from None
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        raise ChatExportError("input") from None
    if (parsed.scheme != "https" or not host or parsed.username or parsed.password
            or port not in (None, 443)
            or not (host == "taobao.com" or host.endswith(".taobao.com"))):
        raise ChatExportError("input")
    return value


def _uid_from_url(url: str) -> str:
    try:
        value = parse_qs(urlparse(url).query).get("uid", [""])[0]
        return re.sub(r"^cntaobao", "", value)
    except ValueError:
        return ""


def _cookie_list(cookie: str) -> list[dict]:
    pairs = cookie_pairs(cookie)
    if not pairs:
        raise ChatExportError("auth")
    if not any(name == "unb" and value for name, value in pairs):
        raise ChatExportError("auth")
    cookies = []
    for name, value in pairs:
        cookies.append({
            "name": name, "value": value, "domain": ".taobao.com", "path": "/",
            "secure": True, "httpOnly": False, "sameSite": "Lax",
        })
    return cookies


def login_info(context) -> bool:
    try:
        cookies = context.cookies("https://market.m.taobao.com/")
    except Exception:
        return False
    for item in cookies:
        if (item.get("name") == "unb" and item.get("value")
                and re.search(r"(^|\.)taobao\.com$", str(item.get("domain") or ""))):
            return True
    return False


def wait_for_frame(page, selector: str, timeout: float, should_stop):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if should_stop and should_stop():
            raise ChatExportError("cancelled")
        for frame in page.frames:
            try:
                if frame.locator(selector).count():
                    return frame
            except Exception:
                continue
        _pause(0.4, should_stop)
    return None


def _goto(page, url: str, should_stop):
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception as exc:
        if should_stop and should_stop():
            raise ChatExportError("cancelled") from None
        text = str(exc).lower()
        if "net::err_blocked" in text or "aborted" in text:
            raise ChatExportError("input") from None
        # Long-polling pages can time out on load while the chat DOM is usable.
        if "timeout" not in text:
            raise ChatExportError("network", detail="聊天页面打开失败") from None


_DATE_LINE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_READ_LINE = re.compile(r"^(?:已读|未读)$")


def clean_message_text(text: str) -> tuple[str, str]:
    """Split Taobao UI date/read markers from the message body.

    The web chat DOM renders the date at the top and the read receipt at the
    bottom inside the same bubble text node.  Dates are shown by the viewer's
    day divider; the read receipt is stored separately so viewers can render
    it beside the bubble instead of leaking it into the message text.
    """
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    while lines and _DATE_LINE.fullmatch(lines[0].strip()):
        lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)
    read_status = ""
    if lines and _READ_LINE.fullmatch(lines[-1].strip()):
        read_status = lines.pop().strip()
        while lines and not lines[-1].strip():
            lines.pop()
    return "\n".join(lines).strip(), read_status


def to_viewer_message(raw: dict, context: dict) -> dict:
    date = raw.get("date") or context.get("lastDate") or datetime.now().strftime("%Y-%m-%d")
    if raw.get("date"):
        context["lastDate"] = date
    stamp = 0
    if raw.get("time"):
        try:
            stamp = int(datetime.fromisoformat(f"{date} {raw['time']}").timestamp() * 1000)
        except ValueError:
            stamp = 0
    if not stamp:
        stamp = (context.get("lastTs", 0) + 1) if context.get("lastTs") else int(time.time() * 1000)
    context["lastTs"] = stamp
    body, read_status = clean_message_text(raw.get("text") or "")
    if not read_status and isinstance(raw.get("readStatus"), str):
        candidate = raw.get("readStatus").strip()
        if _READ_LINE.fullmatch(candidate):
            read_status = candidate
    audio, video, kept = "", "", []
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("[视频] "):
            video = stripped[5:].strip()
        elif stripped.startswith("[语音] "):
            audio = stripped[5:].strip()
        else:
            kept.append(line)
    mine = raw.get("self") is True
    direction = ("outgoing" if mine else "incoming") if isinstance(raw.get("self"), bool) else ""
    if raw.get("sender") == "系统":
        direction = ""
    return {
        "from": "me" if mine else context["convId"],
        "fromName": raw.get("sender") or ("我" if mine else context["partner"]),
        "direction": direction,
        "avatar": "" if mine else context.get("avatar", ""),
        "text": "\n".join(kept).strip(),
        "readStatus": read_status,
        "ts": stamp,
        "pics": [raw["imgUrl"]] if raw.get("imgUrl") else [],
        "audio": audio, "audioRaw": audio,
        "video": video,
        "recall": False,
    }


def message_key(message: dict):
    text, _status = clean_message_text(message.get("text") or "")
    return (message.get("ts", 0), message.get("from", ""), text,
            tuple(message.get("sourcePics", message.get("pics", [])) or []),
            message.get("audioRaw", message.get("audio", "")),
            message.get("videoRaw", message.get("video", "")))


def merge_conv(conversations: list[dict], conversation: dict) -> dict:
    existing = next((c for c in conversations if c.get("id") == conversation.get("id")), None)
    if existing is None:
        existing = next((c for c in conversations if c.get("name") == conversation.get("name")), None)
    if existing is None:
        conversations.append(conversation)
        return conversation
    by_key = {message_key(m): m for m in existing.get("messages", [])}
    for message in conversation.get("messages", []):
        key = message_key(message)
        if key in by_key:
            old = by_key[key]
            status = str(message.get("readStatus") or "").strip()
            if status and old.get("readStatus") != status:
                old["readStatus"] = status
            continue
        existing["messages"].append(message)
        by_key[key] = message
    existing["messages"].sort(key=lambda m: m.get("ts", 0))
    existing["count"] = len(existing["messages"])
    if not existing.get("avatar"):
        existing["avatar"] = conversation.get("avatar", "")
    return existing


def discover_conversations(frame, should_stop) -> list[dict]:
    seen = {}
    for _ in range(100):
        if should_stop and should_stop():
            raise ChatExportError("cancelled")
        try:
            items = frame.evaluate("""() => [...document.querySelectorAll('.conversation-item')].map(el => ({
                rawId: el.id || '',
                name: (el.querySelector('.name')?.innerText || '').trim(),
                avatar: el.querySelector('.avatar-img')?.getAttribute('src') || ''
            })).filter(x => x.name)""")
        except Exception:
            raise ChatExportError("parse", detail="无法读取淘宝会话列表") from None
        added = 0
        for item in items or []:
            if isinstance(item, dict) and item.get("name") and item["name"] not in seen:
                seen[item["name"]] = item
                added += 1
        try:
            moved = frame.evaluate(SCROLL_JS) or {}
        except Exception:
            moved = {"moved": 0, "atBottom": True}
        _pause(0.35, should_stop)
        if not added and moved.get("atBottom", True):
            break
    return list(seen.values())


def _stable_from_item(item: dict) -> str:
    raw_id = str(item.get("rawId") or "")
    match = re.search(r"-(\d+)\.\d+#", raw_id)
    if match:
        return match.group(1)
    return hashlib.md5((raw_id or str(item.get("name") or "")).encode("utf-8")).hexdigest()[:12]


def _id_from_item(item: dict) -> str:
    return "tb:" + _stable_from_item(item)


def _target_uid_from_item(item: dict, wanted: set[str]) -> str:
    current = _id_from_item(item)
    if not wanted or current in wanted:
        return current
    legacy = "tb:" + str(item.get("name") or "")
    return legacy if legacy in wanted else current


def fetch_conversations(cookie: str, *, should_stop=None, identity_check=None,
                        log=None, progress=None) -> list[dict]:
    log = log or (lambda _message: None)
    progress = progress or (lambda _done, _total, _label: None)
    platform_meta("taobao")
    cookies = _cookie_list(cookie)
    with sync_playwright() as pw:
        browser = context = None
        try:
            begin_stage(log, progress, "检查统一登录态")
            if identity_check and not identity_check():
                raise ChatExportError("identity")
            begin_stage(log, progress, "启动无头浏览器")
            try:
                browser = pw_launch(pw, headless=True, args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                ])
            except Exception:
                raise ChatExportError("unsupported", detail="当前环境缺少可用的无头浏览器组件") from None
            context = browser.new_context(viewport={"width": 1280, "height": 880}, locale="zh-CN",
                                          user_agent=UA)
            context.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
            context.add_cookies(cookies)
            page = context.new_page()

            def route_handler(route, request):
                if request.is_navigation_request() and request.resource_type == "document":
                    host = (urlparse(request.url).hostname or "").lower()
                    if not (host == "taobao.com" or host.endswith(".taobao.com")):
                        route.abort()
                        return
                route.continue_()

            page.route("**/*", route_handler)
            begin_stage(log, progress, "检查平台登录状态")
            if not login_info(context):
                raise ChatExportError("auth")
            begin_stage(log, progress, "获取会话列表")
            _goto(page, CHAT_ENTRY, should_stop)
            frame = wait_for_frame(page, ".conversation-item", 25, should_stop)
            if frame is None:
                if not login_info(context):
                    raise ChatExportError("auth")
                raise ChatExportError("parse", detail="没有找到淘宝会话列表，页面结构可能已变化")
            items = discover_conversations(frame, should_stop)
            result = [{
                "id": _id_from_item(item),
                "name": item.get("name") or "",
                "is_group": False,
            } for item in items]
            if not result:
                raise ChatExportError("empty", detail="当前账号没有可选择的淘宝会话")
            log(f"会话数：{len(result)}")
            progress(len(result), len(result), "获取会话列表")
            return result
        finally:
            try:
                if context is not None:
                    context.close()
            except Exception:
                pass
            try:
                if browser is not None:
                    browser.close()
            except Exception:
                pass


def open_conversation(frame, conversation: dict, should_stop) -> bool:
    search = frame.locator('input[placeholder*="搜索"]').first
    used = False
    try:
        if search.count():
            search.fill(conversation["name"])
            _pause(0.6, should_stop)
            used = True
        item = frame.locator(".conversation-item").filter(has_text=conversation["name"]).first
        if not item.count():
            if used:
                search.fill("")
            frame.evaluate("""() => {
              const list = document.querySelector('.ww_conversation_list') || document.querySelector('.ww_conversation');
              if (list) for (const node of [list, ...list.querySelectorAll('*')])
                if (/(auto|scroll)/.test(getComputedStyle(node).overflowY)) node.scrollTop = 0;
            }""")
            for _ in range(40):
                _pause(0.3, should_stop)
                if item.count():
                    break
                if not (frame.evaluate(SCROLL_JS) or {}).get("moved"):
                    break
        if not item.count():
            return False
        item.click()
        _pause(1.4, should_stop)
        return True
    except ChatExportError:
        raise
    except Exception:
        return False
    finally:
        if used:
            try:
                search.fill("")
            except Exception:
                pass


def add_extracted(conversations: list[dict], result: dict, stable: str, name: str = "",
                  avatar: str = "", log=None) -> None:
    rows = result.get("messages") if isinstance(result, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ChatExportError("parse", detail="没有解析到消息")
    conv_id = "tb:" + stable
    context = {"convId": conv_id, "partner": name or result.get("partner") or "淘宝卖家",
               "avatar": result.get("avatar") or avatar}
    messages = [to_viewer_message(row, context) for row in rows if isinstance(row, dict)]
    if not messages:
        raise ChatExportError("parse", detail="没有解析到消息")
    messages.sort(key=lambda m: m["ts"])
    merged = merge_conv(conversations, {
        "id": conv_id, "uid": conv_id, "name": context["partner"], "avatar": context["avatar"],
        "isGroup": False, "count": len(messages), "messages": messages,
    })
    if log:
        log(f"  [+] 已合并进「{merged['name']}」，当前共 {merged['count']} 条消息")


def _download_media(context, out_dir: Path, url: str, folder: str, cache: dict,
                    should_stop, log) -> str:
    if not url or not isinstance(url, str):
        return ""
    value = str(url).strip()
    if value.startswith("//"):
        value = "https:" + value
    if not value.startswith(("http://", "https://")):
        return value
    if value.startswith("http://"):
        value = "https://" + value[7:]
    if value in cache:
        return cache[value]
    if should_stop and should_stop():
        raise ChatExportError("cancelled")
    try:
        check_host(value, schemes=("https",), suffixes=MEDIA_SUFFIXES)
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]
        directory = ensure_within(out_dir, out_dir / folder)
        existing = next((p for p in directory.glob(digest + ".*") if p.is_file()), None) if directory.is_dir() else None
        if existing:
            result = existing.relative_to(out_dir).as_posix()
            cache[value] = result
            return result
        response = context.request.get(value, timeout=30000, max_redirects=0)
        if not response.ok:
            raise RuntimeError("bad status")
        declared = response.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > MAX_SINGLE_MEDIA:
            raise RuntimeError("too large")
        body = response.body()
        if not body or len(body) > MAX_SINGLE_MEDIA:
            raise RuntimeError("bad size")
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type.startswith("text/") or "json" in content_type or "xml" in content_type:
            raise RuntimeError("not media")
        suffix = Path(urlparse(value).path).suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,5}", suffix):
            suffix = mimetypes.guess_extension(content_type) or ".bin"
        directory.mkdir(parents=True, exist_ok=True)
        target = ensure_within(out_dir, directory / (digest + suffix))
        temp = target.with_name("." + target.name + ".tmp")
        temp.write_bytes(body)
        temp.replace(target)
        result = target.relative_to(out_dir).as_posix()
        cache[value] = result
        return result
    except ChatExportError as exc:
        if exc.code in ("cancelled", "identity"):
            raise
    except Exception:
        pass
    if log:
        log("  ! 媒体下载失败，保留在线链接")
    cache[value] = value
    return value


def localize_media(context, out_dir: Path, conversations: list[dict], should_stop, log,
                   progress=None) -> None:
    progress = progress or (lambda _done, _total, _label: None)
    cache: dict[str, str] = {}
    begin_stage(log, progress, "下载会话与消息头像")
    avatar_total = len(conversations) + sum(len(conversation.get("messages", []))
                                            for conversation in conversations)
    avatar_done = 0

    def report_avatar():
        nonlocal avatar_done
        avatar_done += 1
        if progress and avatar_total and (avatar_done == avatar_total or avatar_done % 10 == 0):
            progress(avatar_done, avatar_total, "下载会话与消息头像")

    for conversation in conversations:
        conversation["avatar"] = _download_media(context, out_dir, conversation.get("avatar", ""),
                                                 "avatars", cache, should_stop, log)
        report_avatar()
        for message in conversation.get("messages", []):
            message["avatar"] = _download_media(context, out_dir, message.get("avatar", ""),
                                                "avatars", cache, should_stop, log)
            report_avatar()
    begin_stage(log, progress, "下载消息图片、语音与视频")
    media_total = 0
    for conversation in conversations:
        for message in conversation.get("messages", []):
            media_total += sum(1 for url in (message.get("pics") or []) if url)
            media_total += 1 if message.get("audio") else 0
            media_total += 1 if message.get("video") else 0
    media_done = 0

    def report_media():
        nonlocal media_done
        media_done += 1
        if progress and media_total and (media_done == media_total or media_done % 5 == 0):
            progress(media_done, media_total, "下载消息图片、语音与视频")

    for conversation in conversations:
        for message in conversation.get("messages", []):
            message.setdefault("sourcePics", list(message.get("pics", [])))
            message.setdefault("audioRaw", message.get("audio", ""))
            message.setdefault("videoRaw", message.get("video", ""))
            downloaded_pics = []
            for url in message.get("pics", []):
                if url:
                    downloaded_pics.append(_download_media(
                        context, out_dir, url, "images", cache, should_stop, log))
                    report_media()
                else:
                    downloaded_pics.append("")
            message["pics"] = downloaded_pics
            if message.get("audio"):
                message["audio"] = _download_media(context, out_dir, message.get("audio", ""),
                                                   "audio", cache, should_stop, log)
                report_media()
            else:
                message["audio"] = _download_media(context, out_dir, message.get("audio", ""),
                                                   "audio", cache, should_stop, log)
            if message.get("video"):
                message["video"] = _download_media(context, out_dir, message.get("video", ""),
                                                   "videos", cache, should_stop, log)
                report_media()
            else:
                message["video"] = _download_media(context, out_dir, message.get("video", ""),
                                                   "videos", cache, should_stop, log)


def export(out_dir: Path, *, cookie: str, mode: str = "incremental", urls: list[str] | None = None,
           only: str = "", only_ids: list[str] | None = None, remark: str = "",
           template_path: Path, should_stop=None,
           identity_check=None, log=None, progress=None) -> dict:
    if mode not in ("incremental", "full"):
        raise ChatExportError("input")
    if type(only) is not str or len(only) > 120:
        raise ChatExportError("input")
    wanted = set(normalize_only_ids(only_ids))
    log = log or (lambda _message: None)
    progress = progress or (lambda _done, _total, _label: None)
    out_dir = Path(out_dir)
    platform_meta("taobao")
    url_list = [_validate_chat_url(item) for item in (urls or []) if str(item or "").strip()]
    url_list = list(dict.fromkeys(url_list))[:50]
    asset = Path(__file__).resolve().parents[1] / "toolbox" / "chat_export_assets" / "taobao_extract.js"
    try:
        frame_js = asset.read_text(encoding="utf-8")
    except OSError:
        raise ChatExportError("storage", detail="淘宝聊天提取脚本不可用") from None
    cookies = _cookie_list(cookie)
    begin_stage(log, progress, "读取本地历史记录")
    baseline = load_baseline(out_dir, "taobao") if mode != "full" else {}
    previous = baseline.get("convs", []) if isinstance(baseline, dict) else []
    conversations = list(previous)
    exported = 0
    last_error: ChatExportError | None = None

    def check_identity():
        if identity_check and not identity_check():
            raise ChatExportError("identity")

    begin_stage(log, progress, "检查统一登录态")
    check_identity()
    begin_stage(log, progress, "启动无头浏览器")
    with sync_playwright() as pw:
        browser = None
        context = None
        try:
            try:
                browser = pw_launch(pw, headless=True, args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                ])
            except Exception:
                raise ChatExportError("unsupported", detail="当前环境缺少可用的无头浏览器组件") from None
            context = browser.new_context(viewport={"width": 1280, "height": 880}, locale="zh-CN",
                                          user_agent=UA)
            context.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
            context.add_cookies(cookies)
            page = context.new_page()

            def route_handler(route, request):
                if request.is_navigation_request() and request.resource_type == "document":
                    host = (urlparse(request.url).hostname or "").lower()
                    if not (host == "taobao.com" or host.endswith(".taobao.com")):
                        route.abort()
                        return
                route.continue_()

            page.route("**/*", route_handler)
            begin_stage(log, progress, "检查平台登录状态")
            if not login_info(context):
                raise ChatExportError("auth")
            log("使用统一账号登录态（无头模式，不弹出窗口）")
            if url_list:
                begin_stage(log, progress, "导出链接会话")
                for index, url in enumerate(url_list, 1):
                    if should_stop and should_stop():
                        raise ChatExportError("cancelled")
                    check_identity()
                    log(f"[{index}/{len(url_list)}] 开始导出聊天链接")
                    try:
                        _goto(page, url, should_stop)
                        frame = wait_for_frame(page, ".message-list", 20, should_stop)
                        if frame is None:
                            raise ChatExportError("parse", detail="没找到聊天窗口，请确认链接属于已登录账号的具体聊天")
                        result = frame.evaluate(frame_js) or {}
                        stable = _uid_from_url(url) or hashlib.md5(
                            str(result.get("partner") or url).encode("utf-8")).hexdigest()[:12]
                        if wanted and ("tb:" + stable) not in wanted:
                            progress(index, len(url_list), "导出链接会话")
                            continue
                        add_extracted(conversations, result, stable, log=log)
                        exported += 1
                    except ChatExportError as exc:
                        if exc.code in ("cancelled", "identity"):
                            raise
                        last_error = exc
                        log(f"  ! 本条链接导出失败：{exc.public_message()}")
                    except Exception:
                        last_error = ChatExportError("parse")
                        log("  ! 本条链接导出失败：淘宝聊天页面操作失败")
                    progress(index, len(url_list), "导出链接会话")
            else:
                begin_stage(log, progress, "获取会话列表")
                _goto(page, CHAT_ENTRY, should_stop)
                frame = wait_for_frame(page, ".conversation-item", 25, should_stop)
                if frame is None:
                    if not login_info(context):
                        raise ChatExportError("auth")
                    raise ChatExportError("parse", detail="没有找到淘宝会话列表，页面结构可能已变化")
                items = discover_conversations(frame, should_stop)
                if wanted:
                    matched = [(item, _target_uid_from_item(item, wanted)) for item in items]
                    matched = [(item, uid) for item, uid in matched if uid in wanted]
                    found = {uid for _item, uid in matched}
                    for uid in wanted:
                        if uid in found:
                            continue
                        old = next((c for c in conversations
                                    if isinstance(c, dict) and str(c.get("uid")) == uid), None)
                        if isinstance(old, dict) and old.get("name"):
                            matched.append(({
                                "name": str(old["name"]),
                                "rawId": "",
                                "avatar": str(old.get("avatar") or ""),
                                "_target_uid": uid,
                            }, uid))
                    items = [item for item, _uid in matched]
                    targets = {id(item): uid for item, uid in matched}
                elif only.strip():
                    items = [{"name": only.strip(), "rawId": ""}]
                    targets = {}
                else:
                    targets = {}
                if not items:
                    if wanted:
                        raise ChatExportError("input", detail="未找到填写的会话 ID")
                    raise ChatExportError("empty")
                begin_stage(log, progress, "导出会话消息")
                for index, item in enumerate(items, 1):
                    if should_stop and should_stop():
                        raise ChatExportError("cancelled")
                    check_identity()
                    log(f"[{index}/{len(items)}] {item.get('name') or '会话'}")
                    try:
                        if not open_conversation(frame, item, should_stop):
                            raise ChatExportError("parse", detail="会话列表中未找到这一项")
                        frame.wait_for_selector(".message-list", timeout=15000)
                        result = frame.evaluate(frame_js) or {}
                        target_uid = targets.get(id(item)) or (
                            item.get("_target_uid") or _target_uid_from_item(item, wanted))
                        stable = target_uid[3:] if target_uid.startswith("tb:") else _stable_from_item(item)
                        add_extracted(conversations, result, stable, item.get("name", ""),
                                      item.get("avatar", ""), log=log)
                        exported += 1
                    except ChatExportError as exc:
                        if exc.code in ("cancelled", "identity"):
                            raise
                        last_error = exc
                        log(f"  ! 导出失败：{exc.public_message()}")
                    except Exception:
                        last_error = ChatExportError("parse", detail="淘宝聊天页面操作失败")
                        log("  ! 导出失败：淘宝聊天页面操作失败")
                    progress(index, len(items), "导出会话消息")
            if exported == 0:
                if wanted:
                    raise ChatExportError("input", detail="未找到填写会话 ID 对应的聊天")
                if last_error and last_error.code in ("auth", "input"):
                    raise last_error
                raise ChatExportError("parse", detail="本次没有成功导出任何会话，原有导出文件未更改")
            conversations.sort(
                key=lambda c: max((m.get("ts", 0) for m in c.get("messages", [])), default=0),
                reverse=True,
            )
            localize_media(context, out_dir, conversations, should_stop, log, progress=progress)
        finally:
            try:
                if context is not None:
                    context.close()
            except Exception:
                pass
            try:
                if browser is not None:
                    browser.close()
            except Exception:
                pass
    me = {"uid": "me", "name": "我", "avatar": ""}
    begin_stage(log, progress, "写入导出文件")
    return finish_export(out_dir, template_path, "taobao", me, conversations, remark=remark)