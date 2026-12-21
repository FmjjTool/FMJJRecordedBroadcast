"""Douyin chat exporter via the unified headless browser layer and unified cookie.

Uses a temporary in-memory browser context (no persistent profile, no visible
browser window). Messages are fetched through the page's IM protobuf API; the
protocol scripts are bundled under toolbox/chat_export_assets and derived from
the migrated project implementation.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from toolbox.browser import launch as pw_launch
from toolbox.browser_process import sync_playwright
from toolbox.chat_export_common import (
    ChatExportError,
    MAX_MESSAGES_PER_CONV,
    begin_stage,
    check_host,
    ensure_within,
    finish_export,
    load_baseline,
    merge_messages_by_id,
    message_direction,
    platform_meta,
)
from .chat_export_http import cookie_pairs

CHAT_URL = "https://www.douyin.com/chat?isPopup=1"
CHAT_FALLBACK_URL = "https://www.douyin.com/chat"
SEL_CONV_ITEM = '[data-e2e="conversation-item"], div[class*="conversationConversationItemwrapper"]'
SEL_CONV_TITLE = 'div[class*="conversationConversationItemtitle"], [class*="ConversationItemtitle"]:not([class*="Wrapper"])'
USER_INFO_API = "https://www.douyin.com/aweme/v1/web/im/user/info/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
MEDIA_SUFFIXES = ("douyinpic.com", "byteimg.com", "douyin.com", "pstatp.com", "snssdk.com")
MAX_SINGLE_MEDIA = 25 * 1024 * 1024


def _pause(seconds: float, should_stop) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if should_stop and should_stop():
            raise ChatExportError("cancelled")
        time.sleep(min(0.05, max(0.0, end - time.monotonic())))


def _asset(name: str) -> str:
    path = Path(__file__).resolve().parents[1] / "toolbox" / "chat_export_assets" / name
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        raise ChatExportError("storage", detail="抖音聊天协议脚本不可用") from None


def _cookie_list(cookie: str) -> list[dict]:
    pairs = cookie_pairs(cookie)
    if not pairs:
        raise ChatExportError("auth")
    if not any(name in ("sessionid", "sessionid_ss", "sid_tt") and value for name, value in pairs):
        raise ChatExportError("auth")
    return [{
        "name": name, "value": value, "domain": ".douyin.com", "path": "/",
        "secure": True, "httpOnly": False, "sameSite": "Lax",
    } for name, value in pairs]


def login_info(context) -> bool:
    try:
        cookies = context.cookies("https://www.douyin.com/")
    except Exception:
        return False
    return any(item.get("name") in ("sessionid", "sessionid_ss", "sid_tt") and item.get("value")
               for item in cookies)


def _varint(data: bytes, pos: int):
    result, shift = 0, 0
    while pos < len(data) and shift <= 63:
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
    raise ValueError("bad varint")


def _field(data: bytes, target: int):
    pos = 0
    while pos < len(data):
        tag, pos = _varint(data, pos)
        field_no, wire = tag >> 3, tag & 7
        if field_no == 0:
            break
        if wire == 0:
            _, pos = _varint(data, pos)
        elif wire == 2:
            length, pos = _varint(data, pos)
            if pos + length > len(data):
                break
            if field_no == target:
                return data[pos:pos + length]
            pos += length
        elif wire == 1:
            pos += 8
        elif wire == 5:
            pos += 4
        else:
            break
    return None


def parse_conv_request(body: bytes):
    """Parse IM get_by_conversation protobuf body: f8 -> f301 -> {f1 conv_id, f3 short_id}."""
    try:
        outer = _field(bytes(body), 8)
        if not outer:
            return None
        inner = _field(outer, 301)
        if not inner:
            return None
        conv_raw = _field(inner, 1)
        conv_id = conv_raw.decode("utf-8", "ignore") if conv_raw else ""
        pos, short_id = 0, None
        while pos < len(inner):
            tag, pos = _varint(inner, pos)
            field_no, wire = tag >> 3, tag & 7
            if wire == 0:
                value, pos = _varint(inner, pos)
                if field_no == 3:
                    short_id = str(value)
            elif wire == 2:
                length, pos = _varint(inner, pos)
                pos += length
            elif wire == 1:
                pos += 8
            elif wire == 5:
                pos += 4
            else:
                break
        if conv_id and short_id and short_id != "0":
            return {"convId": conv_id, "cursor": short_id}
    except (ValueError, IndexError):
        return None
    return None


def _https(url: str) -> str:
    value = str(url or "").strip()
    if value.startswith("//"):
        value = "https:" + value
    return "https://" + value[7:] if value.startswith("http://") else value


def _downscale_avatar(context, out_dir: Path, url: str, cache: dict, should_stop, log) -> str:
    value = _https(url)
    if not value or not value.startswith("https://"):
        return value
    if value in cache:
        return cache[value]
    if should_stop and should_stop():
        raise ChatExportError("cancelled")
    try:
        check_host(value, schemes=("https",), suffixes=MEDIA_SUFFIXES)
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]
        directory = ensure_within(out_dir, out_dir / "avatars")
        existing = next((p for p in directory.glob(digest + ".*") if p.is_file()), None) if directory.is_dir() else None
        if existing:
            result = existing.relative_to(out_dir).as_posix()
            cache[value] = result
            return result
        response = context.request.get(value, timeout=20000, max_redirects=0)
        if not response.ok:
            raise RuntimeError("bad status")
        body = response.body()
        if not body or len(body) > MAX_SINGLE_MEDIA:
            raise RuntimeError("bad size")
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type.startswith("text/") or "json" in content_type:
            raise RuntimeError("not image")
        suffix = Path(urlparse(value).path).suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,5}", suffix):
            suffix = mimetypes.guess_extension(content_type) or ".jpg"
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
        log("  ! 头像下载失败，保留在线链接")
    cache[value] = value
    return value


def _parse_content(message: dict) -> dict:
    """Map Douyin content_json to viewer fields (text/pics/audio/recall)."""
    cj_str = message.get("content_json", "") or ""
    text = ""
    pics: list[str] = []
    audio = ""
    try:
        cj = json.loads(cj_str) if cj_str else {}
        if not isinstance(cj, dict):
            cj = {}
        awe_type = cj.get("aweType", -1)
        text = str(cj.get("text") or cj.get("description") or "")
        voice_resource = cj.get("resource_url")
        voice_duration = cj.get("duration")
        if isinstance(voice_resource, dict) and voice_duration in (None, ""):
            voice_duration = voice_resource.get("duration")
        is_video = isinstance(cj.get("video"), dict) and cj.get("video", {}).get("vid")
        if (isinstance(voice_resource, dict) and voice_duration not in (None, "")
                and not is_video and awe_type not in (2702, 2703, 2704, "2702", "2703", "2704")):
            try:
                dur_sec = round(float(voice_duration) / 1000)
            except (TypeError, ValueError):
                dur_sec = 0
            text = text or (f"[语音 {dur_sec}秒]" if dur_sec else "[语音]")
            urls = voice_resource.get("url_list") if isinstance(voice_resource, dict) else []
            if isinstance(urls, list) and urls and isinstance(urls[0], str):
                audio = urls[0]
        elif awe_type in (500, 501, 507, 508, 510, 514, 516):
            text = text or cj.get("display_name") or "[表情]"
            url_obj = cj.get("url")
            if isinstance(url_obj, dict):
                urls = url_obj.get("url_list") or []
                if urls and isinstance(urls[0], str):
                    pics.append(urls[0])
        elif awe_type in (2702, 2703, 2704):
            text = text or "[图片]"
            ru = cj.get("resource_url") or {}
            for key in ("large_url_list", "medium_url_list", "origin_url_list", "thumb_url_list"):
                urls = ru.get(key) if isinstance(ru, dict) else None
                if urls and isinstance(urls[0], str):
                    pics.append(urls[0])
                    break
        elif awe_type in (11054, 11055, 11063, 11066, 11067, 11069, 11070):
            text = text or cj.get("push_detail") or "[分享]"
            cover = cj.get("cover_url")
            if isinstance(cover, dict):
                urls = cover.get("url_list") or []
                if urls and isinstance(urls[0], str):
                    pics.append(urls[0])
        elif awe_type in (11029, 10500, 10401):
            comment = cj.get("comment", "")
            text = comment or text or cj.get("push_detail") or cj.get("aweme_title") or "[分享]"
        elif awe_type in (800, 801, 803):
            text = text or "[分享]"
        elif awe_type >= 100000:
            text = text or cj.get("push_detail") or "[系统消息]"
        elif is_video and isinstance(cj.get("poster"), dict) and cj.get("poster", {}).get("origin_url_list"):
            try:
                dur_sec = round(float(cj.get("duration") or 0))
            except (TypeError, ValueError):
                dur_sec = 0
            text = f"[视频 {dur_sec}秒]" if dur_sec else "[视频]"
            urls = cj.get("poster", {}).get("origin_url_list") or []
            if urls and isinstance(urls[0], str):
                pics.append(urls[0])
        elif text:
            pass
        else:
            text = cj.get("push_detail") or cj.get("display_name") or cj_str[:200]
    except (ValueError, TypeError, AttributeError):
        text = cj_str
    return {"text": text, "pics": pics, "audio": audio}


def _to_viewer(message: dict, conv: dict, me: dict, users: dict) -> dict:
    sender = str(message.get("sender_uid") or "")
    parsed = _parse_content(message)
    try:
        ts = (int(str(message.get("server_id") or "0")) >> 32) * 1000
    except (TypeError, ValueError):
        ts = 0
    info = users.get(sender) or {}
    is_self = bool(me.get("uid") and sender == me["uid"])
    name = (me.get("name") if is_self else (info.get("nickname") or
            ("" if conv.get("isGroup") else conv.get("name")) or ""))
    if not name:
        name = f"成员 {sender}" if conv.get("isGroup") and sender else (conv.get("name") or "")
    recall_raw = message.get("is_recalled") or 0
    try:
        recall = 1 if int(recall_raw) else 0
    except (TypeError, ValueError):
        recall = 1 if str(recall_raw).lower() in ("true", "yes") else 0
    return {
        "id": str(message.get("server_id") or ""),
        "text": parsed["text"],
        "ts": ts,
        "from": sender,
        "fromName": name,
        "direction": message_direction(sender, me.get("uid") or ""),
        "avatar": info.get("avatar_url") or (me.get("avatar") if is_self else ""),
        "pics": parsed["pics"],
        "audio": parsed["audio"],
        "recall": recall,
    }


_CONV_LIST_JS = r"""() => {
    const items = document.querySelectorAll('[data-e2e="conversation-item"], div[class*="conversationConversationItemwrapper"]');
    const convs = Array.from(items).map(el => {
        const titleEl = el.querySelector('div[class*="conversationConversationItemtitle"], [class*="ConversationItemtitle"]:not([class*="Wrapper"])');
        let nickname = '';
        if (titleEl) {
            const innerTitle = titleEl.querySelector('div[class*="conversationConversationItemtitle"], [class*="ConversationItemtitle"]:not([class*="Wrapper"])');
            nickname = (innerTitle && innerTitle !== titleEl)
                ? innerTitle.textContent.trim()
                : titleEl.childNodes[0]?.textContent?.trim() || '';
        }
        const titleWrap = el.querySelector('[class*="ConversationItemtitleWrapper"]');
        const img = el.querySelector('img');
        const fallback = (titleWrap?.getAttribute('title') || el.getAttribute('title')
            || (img && img.getAttribute('alt')) || '').replace(/\s+/g, ' ').trim();
        const cleanFallback = (fallback && fallback !== '头像' && fallback !== 'avatar' && fallback.length <= 40)
            ? fallback : '';
        const full = titleEl ? titleEl.textContent.trim() : '';
        return {
            name: full || cleanFallback,
            nickname: nickname || full || cleanFallback,
            avatar: img ? (img.src || '') : '',
        };
    });
    const findScroller = () => {
        let el = document.querySelector('[data-e2e="conversation-item"], div[class*="conversationConversationItemwrapper"]')
            || document.querySelector('div[class*="conversationConversationListwrapper"]');
        while (el && el !== document.body) {
            if (el.scrollHeight > el.clientHeight + 4) return el;
            el = el.parentElement;
        }
        return null;
    };
    const sc = findScroller();
    let atBottom = true, height = 0;
    if (sc) {
        height = sc.scrollHeight;
        sc.scrollTop += 400;
        atBottom = sc.scrollTop + sc.clientHeight >= sc.scrollHeight - 2;
    }
    return {convs, hasScroller: !!sc, atBottom, height};
}"""

_SCROLL_TOP_JS = """() => {
    let el = document.querySelector('[data-e2e="conversation-item"], div[class*="conversationConversationItemwrapper"]')
        || document.querySelector('div[class*="conversationConversationListwrapper"]');
    while (el && el !== document.body) {
        if (el.scrollHeight > el.clientHeight + 4) { el.scrollTop = 0; return; }
        el = el.parentElement;
    }
}"""

_FIND_CONV_JS = """(name) => {
    const normalize = s => (s || '').replace(/[\\s\\u00a0]+/g, ' ').trim();
    const target = normalize(name);
    const items = document.querySelectorAll('[data-e2e="conversation-item"], div[class*="conversationConversationItemwrapper"]');
    const names = [];
    for (let i = 0; i < items.length; i++) {
        const titleEl = items[i].querySelector('div[class*="conversationConversationItemtitle"], [class*="ConversationItemtitle"]:not([class*="Wrapper"])');
        let nickname = '';
        if (titleEl) {
            const inner = titleEl.querySelector('div[class*="conversationConversationItemtitle"], [class*="ConversationItemtitle"]:not([class*="Wrapper"])');
            if (inner && inner !== titleEl) nickname = normalize(inner.textContent);
            else {
                for (const node of titleEl.childNodes) {
                    const t = (node.textContent || '').trim();
                    if (t) { nickname = normalize(t); break; }
                }
            }
        }
        let full = titleEl ? normalize(titleEl.textContent) : '';
        if (!nickname && !full) {
            const wrap = items[i].querySelector('[class*="ConversationItemtitleWrapper"]');
            const img = items[i].querySelector('img[alt]');
            const fallback = normalize(wrap?.getAttribute('title') || items[i].getAttribute('title') || (img && img.getAttribute('alt')) || '');
            if (fallback && fallback !== '头像' && fallback !== 'avatar' && fallback.length <= 40) {
                nickname = full = fallback;
            }
        }
        if (!nickname) nickname = full.slice(0, 20);
        names.push(nickname || full.slice(0, 20));
        if (nickname === target || full === target) return {index: i, text: nickname || full, names};
    }
    return {index: -1, text: '', names};
}"""

_USER_INFO_JS = """() => {
    const result = {me: null, users: {}};
    try {
        const uis = window.userInfoStore;
        if (!uis) return result;
        const me = uis.curLoginUserInfo;
        if (me) result.me = {
            uid: String(me.uid || ''),
            nickname: me.nickname || '',
            avatar_url: me.avatarUrl || me.avatar300Url || '',
        };
        const uim = uis.usersInfoMap;
        if (uim && uim.data_) {
            for (const [k, v] of uim.data_.entries()) {
                const u = v.value_ || v;
                if (!u) continue;
                let avatarUrl = '';
                if (u.avatar_thumb && u.avatar_thumb.url_list && u.avatar_thumb.url_list.length > 0)
                    avatarUrl = u.avatar_thumb.url_list[0];
                result.users[String(u.uid || k)] = {
                    nickname: u.nickname || '',
                    avatar_url: avatarUrl,
                    unique_id: u.unique_id || '',
                };
            }
        }
    } catch (e) {}
    return result;
}"""


def _wait_conv_list(page, timeout: float, should_stop) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if should_stop and should_stop():
            raise ChatExportError("cancelled")
        try:
            if page.locator(SEL_CONV_ITEM).count() > 0:
                return True
        except Exception:
            pass
        _pause(0.4, should_stop)
    return False


def _load_all_conversations(page, should_stop, log) -> list[dict]:
    try:
        page.evaluate(_SCROLL_TOP_JS)
    except Exception:
        pass
    _pause(0.5, should_stop)
    seen: dict[str, dict] = {}
    stable_rounds, last_height = 0, -1
    for _ in range(150):
        if should_stop and should_stop():
            raise ChatExportError("cancelled")
        try:
            info = page.evaluate(_CONV_LIST_JS) or {}
        except Exception:
            raise ChatExportError("parse", detail="无法读取抖音会话列表") from None
        added = 0
        for conv in info.get("convs") or []:
            if not isinstance(conv, dict):
                continue
            name = str(conv.get("name") or "").replace("\xa0", " ").strip()
            nickname = str(conv.get("nickname") or "").replace("\xa0", " ").strip()
            key = nickname or name
            if key and key not in seen:
                conv = dict(conv)
                conv["name"] = name
                conv["nickname"] = nickname
                seen[key] = conv
                added += 1
        height = info.get("height") or 0
        height_stable = height == last_height
        last_height = height
        if added:
            stable_rounds = 0
            log(f"  已加载 {len(seen)} 个会话")
        else:
            stable_rounds += 1
        if info.get("atBottom") and height_stable and stable_rounds >= 5:
            break
        _pause(0.7, should_stop)
    try:
        page.evaluate(_SCROLL_TOP_JS)
    except Exception:
        pass
    _pause(0.4, should_stop)
    return list(seen.values())


def _find_and_click(page, target_name: str, should_stop) -> bool:
    for attempt in range(2):
        try:
            result = page.evaluate(_FIND_CONV_JS, target_name) or {}
        except Exception:
            return False
        index = result.get("index", -1)
        if index >= 0:
            items = page.query_selector_all(SEL_CONV_ITEM)
            if index < len(items):
                items[index].click()
                return True
        if attempt == 0:
            try:
                page.evaluate(_SCROLL_TOP_JS)
            except Exception:
                pass
            _pause(0.4, should_stop)
            for _ in range(20):
                if should_stop and should_stop():
                    raise ChatExportError("cancelled")
                result = page.evaluate(_FIND_CONV_JS, target_name) or {}
                index = result.get("index", -1)
                if index >= 0:
                    items = page.query_selector_all(SEL_CONV_ITEM)
                    if index < len(items):
                        items[index].click()
                        return True
                try:
                    page.evaluate("""() => {
                        let el = document.querySelector('div[class*="conversationConversationItemwrapper"]')
                            || document.querySelector('div[class*="conversationConversationListwrapper"]');
                        while (el && el !== document.body) {
                            if (el.scrollHeight > el.clientHeight + 4) { el.scrollTop += 400; return; }
                            el = el.parentElement;
                        }
                    }""")
                except Exception:
                    pass
                _pause(0.4, should_stop)
    return False


def _active_state(page) -> dict:
    try:
        return page.evaluate(f"""() => {{
            let active = null;
            for (const el of document.querySelectorAll('{SEL_CONV_ITEM}')) {{
                if (/curConversation/i.test(String(el.className || ''))
                    || el.querySelector('[class*="curConversation"]')) {{ active = el; break; }}
            }}
            let avatar = '';
            let title = '';
            if (active) {{
                const img = active.querySelector('img');
                avatar = img ? (img.src || '') : '';
                const t = active.querySelector('{SEL_CONV_TITLE}');
                title = t ? t.textContent.trim() : '';
            }}
            const cs = window.conversationStore;
            const convId = cs && cs.curConversationId ? String(cs.curConversationId) : '';
            return {{convId, avatar, title}};
        }}""") or {}
    except Exception:
        return {}


def _read_short_id(page, short_js: str, conv_id: str, target_name: str):
    try:
        data = page.evaluate(short_js, {"name": target_name, "conv_id": conv_id}) or {}
    except Exception:
        return None
    candidates = data.get("candidates") or {}
    values = {v for v in candidates.values() if v and v != "0"}
    if not values:
        return None
    if len(values) == 1:
        return next(iter(values))
    for key, value in candidates.items():
        if re.search(r"(conversationshortid|^row:shortid|shortid)", key, re.I):
            return value
    return None


def export(out_dir: Path, *, cookie: str, mode: str = "incremental", only: str = "",
           max_messages: int = 50000, remark: str = "", template_path: Path,
           should_stop=None, identity_check=None, log=None, progress=None) -> dict:
    if mode not in ("incremental", "full"):
        raise ChatExportError("input")
    if type(max_messages) is not int or not (1 <= max_messages <= MAX_MESSAGES_PER_CONV):
        raise ChatExportError("input")
    if type(only) is not str or len(only) > 300:
        raise ChatExportError("input")
    log = log or (lambda _message: None)
    progress = progress or (lambda _done, _total, _label: None)
    out_dir = Path(out_dir)
    platform_meta("douyin")
    api_js = _asset("douyin_im_api.js")
    short_js = _asset("douyin_short_id.js")
    cookies = _cookie_list(cookie)
    begin_stage(log, progress, "读取本地历史记录")
    baseline = load_baseline(out_dir, "douyin") if mode != "full" else {}
    previous = {str(item["uid"]): item for item in baseline.get("convs", [])
                if isinstance(item, dict) and item.get("uid") is not None} if baseline else {}
    use_previous = mode != "full" and bool(previous)
    conversations: dict[str, dict] = {}
    exported = 0
    last_error: ChatExportError | None = None

    def check_identity():
        if identity_check and not identity_check():
            raise ChatExportError("identity")

    check_identity()
    begin_stage(log, progress, "启动无头浏览器")
    with sync_playwright() as pw:
        browser = context = None
        try:
            try:
                browser = pw_launch(pw, headless=True, args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                ])
            except Exception:
                raise ChatExportError("unsupported", detail="当前环境缺少可用的无头浏览器组件") from None
            context = browser.new_context(viewport={"width": 1360, "height": 900}, locale="zh-CN",
                                          user_agent=UA)
            context.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
            context.add_cookies(cookies)
            page = context.new_page()
            captured: list[dict] = []

            def on_request(request):
                try:
                    if "get_by_conversation" in request.url and request.method == "POST":
                        body = request.post_data_buffer
                        if body and len(captured) < 400:
                            parsed = parse_conv_request(body)
                            if parsed:
                                captured.append(parsed)
                except Exception:
                    pass

            page.on("request", on_request)

            def route_handler(route, request):
                if request.is_navigation_request() and request.resource_type == "document":
                    host = (urlparse(request.url).hostname or "").lower()
                    if not (host == "douyin.com" or host.endswith(".douyin.com")):
                        route.abort()
                        return
                route.continue_()

            page.route("**/*", route_handler)
            begin_stage(log, progress, "打开聊天页面")
            if not login_info(context):
                raise ChatExportError("auth")
            try:
                page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=60000)
            except Exception as exc:
                if should_stop and should_stop():
                    raise ChatExportError("cancelled") from None
                text = str(exc).lower()
                if "timeout" not in text:
                    raise ChatExportError("network", detail="抖音聊天页面打开失败") from None
            loaded = _wait_conv_list(page, 18, should_stop)
            if not loaded:
                log("  ! 弹窗入口未加载会话列表，切换普通私信入口重试")
                try:
                    page.goto(CHAT_FALLBACK_URL, wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    if should_stop and should_stop():
                        raise ChatExportError("cancelled") from None
                loaded = _wait_conv_list(page, 20, should_stop)
            if not loaded:
                if not login_info(context):
                    raise ChatExportError("auth")
                raise ChatExportError("parse", detail="没有找到抖音会话列表，页面结构可能已变化")
            begin_stage(log, progress, "初始化聊天协议并读取账号信息")
            try:
                page.evaluate(api_js)
            except Exception:
                raise ChatExportError("parse", detail="抖音聊天协议脚本初始化失败") from None
            _pause(0.8, should_stop)
            try:
                info = page.evaluate(_USER_INFO_JS) or {}
            except Exception:
                raise ChatExportError("parse", detail="抖音账号信息读取失败") from None
            me_raw = info.get("me") or {}
            me = {
                "uid": str(me_raw.get("uid") or ""),
                "name": str(me_raw.get("nickname") or "我"),
                "avatar": str(me_raw.get("avatar_url") or ""),
            }
            users = info.get("users") if isinstance(info.get("users"), dict) else {}
            if me["uid"]:
                log(f"账号：{me['name']} ({me['uid']})")
            else:
                log("账号：已登录（未能读取昵称，继续导出）")
            only_names = [p.strip() for p in re.split(r"[,，]", only or "") if p.strip()]
            begin_stage(log, progress, "获取会话列表")
            if only_names:
                convs = [{"name": name, "nickname": name, "avatar": ""} for name in only_names]
            else:
                convs = _load_all_conversations(page, should_stop, log)
            if not convs:
                raise ChatExportError("empty")
            log(f"会话数：{len(convs)}；{'增量' if use_previous else '全量'}模式")
            begin_stage(log, progress, "导出会话消息")
            avatar_cache: dict[str, str] = {}
            sender_sec_by_uid: dict[str, str] = {}
            for index, conv in enumerate(convs, 1):
                if should_stop and should_stop():
                    raise ChatExportError("cancelled")
                check_identity()
                display = conv.get("nickname") or conv.get("name") or "会话"
                try:
                    if not _find_and_click(page, display, should_stop):
                        raise ChatExportError("parse", detail="会话列表中未找到这一项")
                    _pause(1.2, should_stop)
                    state = _active_state(page)
                    conv_id = str(state.get("convId") or "")
                    deadline = time.monotonic() + 3.0
                    while not conv_id and time.monotonic() < deadline:
                        _pause(0.3, should_stop)
                        state = _active_state(page)
                        conv_id = str(state.get("convId") or "")
                    if not conv_id:
                        raise ChatExportError("parse", detail="未能读取当前会话标识")
                    is_group = conv_id.isdigit()
                    if is_group:
                        short_id = conv_id
                    else:
                        short_id = _read_short_id(page, short_js, conv_id, display)
                        if not short_id:
                            deadline = time.monotonic() + 4.0
                            while time.monotonic() < deadline and not short_id:
                                for item in reversed(captured):
                                    if item.get("convId") == conv_id and item.get("cursor"):
                                        short_id = item["cursor"]
                                        break
                                if not short_id:
                                    _pause(0.3, should_stop)
                    if not short_id:
                        raise ChatExportError("parse", detail="未能获取会话分页标识")
                    old = previous.get(conv_id, {}).get("messages", []) if use_previous else []
                    known = {str(m.get("id")) for m in old if isinstance(m, dict)}
                    fetched: list[dict] = []
                    cursor_ts, has_more, hit_known = "9999999999999999", True, False
                    for _batch in range(200):
                        if should_stop and should_stop():
                            raise ChatExportError("cancelled")
                        check_identity()
                        if len(fetched) >= max_messages:
                            break
                        try:
                            result = page.evaluate("""async (args) => {
                                return await window.__imApi.fetchBatch(args[0], args[1], args[2], args[3]);
                            }""", [conv_id, short_id, cursor_ts, 5]) or {}
                        except Exception:
                            raise ChatExportError("parse", detail="抖音消息接口调用失败") from None
                        msgs = result.get("msgs") if isinstance(result, dict) else None
                        if not msgs:
                            break
                        new_count = 0
                        for message in msgs:
                            if not isinstance(message, dict):
                                continue
                            msg_conv = str(message.get("conv_id") or "")
                            if msg_conv and msg_conv != conv_id:
                                continue
                            msg_id = str(message.get("server_id") or "")
                            if not msg_id:
                                continue
                            if msg_id in known:
                                hit_known = True
                                continue
                            sec_uid = str(message.get("sender_sec_uid") or "")
                            sender_uid = str(message.get("sender_uid") or "")
                            if sec_uid and sender_uid:
                                sender_sec_by_uid.setdefault(sender_uid, sec_uid)
                            fetched.append(message)
                            known.add(msg_id)
                            new_count += 1
                            if len(fetched) >= max_messages:
                                break
                        next_ts = str(result.get("nextTs") or cursor_ts)
                        has_more = result.get("hasMore", 0) == 1
                        if hit_known or not has_more or next_ts == cursor_ts or new_count == 0:
                            break
                        cursor_ts = next_ts
                    conv_item = {
                        "uid": conv_id,
                        "name": display,
                        "isGroup": is_group,
                        "avatar": _https(conv.get("avatar") or state.get("avatar") or ""),
                        "messages": [],
                    }
                    normalized = [_to_viewer(m, conv_item, me, users) for m in fetched]
                    conv_item["messages"] = merge_messages_by_id(normalized, old)
                    conversations[conv_id] = conv_item
                    exported += 1
                    log(f"[{index}/{len(convs)}] {display} -> +{len(fetched)} 条（共 {len(conv_item['messages'])}）")
                except ChatExportError as exc:
                    if exc.code in ("cancelled", "identity"):
                        raise
                    last_error = exc
                    log(f"  ! 会话导出失败：{exc.public_message()}")
                except Exception:
                    last_error = ChatExportError("parse", detail="抖音聊天页面操作失败")
                    log("  ! 会话导出失败：抖音聊天页面操作失败")
                progress(index, len(convs), "导出会话消息")
            if exported == 0:
                if last_error and last_error.code in ("auth", "input", "empty"):
                    raise last_error
                raise ChatExportError("parse", detail="本次没有成功导出任何会话，原有导出文件未更改")
            # Resolve missing sender identities for group chats via the cookie-only IM user info API.
            begin_stage(log, progress, "补全群成员资料")
            missing_secs = [sec for uid, sec in sender_sec_by_uid.items()
                            if sec and uid != me.get("uid") and not (users.get(uid) or {}).get("nickname")]
            for start in range(0, len(missing_secs), 20):
                if should_stop and should_stop():
                    raise ChatExportError("cancelled")
                batch = missing_secs[start:start + 20]
                try:
                    rows = page.evaluate("""async (args) => {
                        const [api, secs] = args;
                        const r = await fetch(api, {
                            method: 'POST', credentials: 'include',
                            headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                            body: 'sec_user_ids=' + encodeURIComponent(JSON.stringify(secs)),
                        });
                        if (!r.ok) return [];
                        const j = await r.json();
                        return (j.data || []).map(u => ({
                            uid: String(u.uid || ''),
                            nickname: u.nickname || '',
                            avatar_url: (u.avatar_thumb && u.avatar_thumb.url_list && u.avatar_thumb.url_list[0]) || '',
                        })).filter(u => u.uid && u.nickname);
                    }""", [USER_INFO_API, batch]) or []
                    for row in rows:
                        if isinstance(row, dict) and row.get("uid"):
                            users[row["uid"]] = row
                except Exception:
                    log("  ! 部分群成员资料获取失败，使用成员 UID 占位")
                progress(min(start + 20, len(missing_secs)), len(missing_secs), "补全群成员资料")
                _pause(0.3, should_stop)
            # Localize avatars and fill group sender names/avatars.
            begin_stage(log, progress, "下载账号、会话与成员头像")
            avatar_total = 1 + len(conversations) + sum(
                len(item.get("messages", [])) for item in conversations.values())
            avatar_done = 0

            def report_avatar():
                nonlocal avatar_done
                avatar_done += 1
                if avatar_total and (avatar_done == avatar_total or avatar_done % 10 == 0):
                    progress(avatar_done, avatar_total, "下载账号、会话与成员头像")

            me["avatar"] = _downscale_avatar(context, out_dir, me.get("avatar") or "",
                                             avatar_cache, should_stop, log) if me.get("avatar") else ""
            report_avatar()
            for conv_item in conversations.values():
                conv_item["avatar"] = _downscale_avatar(context, out_dir, conv_item.get("avatar") or "",
                                                        avatar_cache, should_stop, log)
                report_avatar()
                for message in conv_item.get("messages", []):
                    sender = str(message.get("from") or "")
                    info_user = users.get(sender) or {}
                    if conv_item.get("isGroup"):
                        if sender == me.get("uid"):
                            message["fromName"] = me.get("name") or "我"
                            message["avatar"] = me.get("avatar") or ""
                        else:
                            message["fromName"] = info_user.get("nickname") or f"成员 {sender}" if sender else "系统"
                            avatar_url = info_user.get("avatar_url") or ""
                            message["avatar"] = (_downscale_avatar(context, out_dir, avatar_url, avatar_cache,
                                                                   should_stop, log) if avatar_url else "")
                    else:
                        if sender == me.get("uid"):
                            message["fromName"] = me.get("name") or "我"
                            message["avatar"] = me.get("avatar") or ""
                        else:
                            message["fromName"] = conv_item.get("name") or ""
                            message["avatar"] = conv_item.get("avatar") or ""
                    report_avatar()
            # For completeness, include previous conversations not touched in this run.
            if use_previous or only_names:
                for uid, item in previous.items():
                    if uid not in conversations:
                        conversations[uid] = item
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
    if not conversations:
        raise ChatExportError("parse", detail="本次没有成功导出任何会话，原有导出文件未更改")
    begin_stage(log, progress, "写入导出文件")
    return finish_export(out_dir, template_path, "douyin", me,
                         list(conversations.values()), remark=remark)