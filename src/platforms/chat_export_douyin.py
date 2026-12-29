"""Douyin chat export over bounded HTTP, with an isolated browser fallback.

Both transports use the existing IM protobuf contract. The browser is created
only when HTTP initialization lacks the fields required for safe export.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlparse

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
    normalize_only_ids,
    platform_meta,
)
from toolbox.chat_export_douyin_source import (
    SOURCE, contains_private_text, decode_body, display_message, is_recalled, is_visible,
    message_source, recalled_message, unavailable_message,
)
from .chat_export_http import SafeHTTP, cookie_pairs
from .chat_export_douyin_http import DouyinChatHTTP, MEDIA_SUFFIXES
from .chat_export_douyin_stickers import (
    STICKER_TYPES, StickerBatch, has_sticker_url, missing_sticker, sticker_body,
)
from .chat_export_douyin_videos import VideoBatch, is_video_message, missing_video, public_video_url

CHAT_URL = "https://www.douyin.com/chat?isPopup=1"
CHAT_FALLBACK_URL = "https://www.douyin.com/chat"
SEL_CONV_ITEM = '[data-e2e="conversation-item"], div[class*="conversationConversationItemwrapper"]'
SEL_CONV_TITLE = 'div[class*="conversationConversationItemtitle"], [class*="ConversationItemtitle"]:not([class*="Wrapper"])'
USER_INFO_API = "https://www.douyin.com/aweme/v1/web/im/user/info/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
MAX_SINGLE_MEDIA = 25 * 1024 * 1024
VOICE_HEADERS = {"User-Agent": UA, "Referer": "https://www.douyin.com/chat"}
_VOICE_EXT_RE = re.compile(r"\.[a-z0-9]{1,5}\Z")
_VOICE_ID_RE = re.compile(r"[0-9A-Za-z_-]{1,80}\Z")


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
        if isinstance(context, DouyinChatHTTP):
            suffix = Path(urlparse(value).path).suffix.lower()
            if not re.fullmatch(r"\.[a-z0-9]{1,5}", suffix):
                suffix = ".jpg"
            target = ensure_within(out_dir, directory / (digest + suffix))
            context.download(value, target, base_dir=out_dir, max_bytes=MAX_SINGLE_MEDIA)
            result = target.relative_to(out_dir).as_posix()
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
        if exc.code in ("cancelled", "identity", "auth", "rate", "blocked", "limit"):
            raise
    except Exception:
        pass
    if log:
        log("  ! 头像下载失败，保留在线链接")
    cache[value] = value
    return value


def _is_remote_url(value) -> bool:
    return type(value) is str and value.startswith(("https://", "http://"))


def _voice_relative_existing(out_dir: Path, msg_id: str) -> str:
    if not _VOICE_ID_RE.fullmatch(str(msg_id or "")):
        return ""
    directory = ensure_within(out_dir, out_dir / "voice")
    if not directory.is_dir():
        return ""
    for candidate in sorted(directory.glob(str(msg_id) + ".*")):
        if candidate.is_file() and candidate.stem == str(msg_id):
            return candidate.relative_to(out_dir).as_posix()
    return ""


def _voice_suffix(url: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower()
    return suffix if _VOICE_EXT_RE.fullmatch(suffix) else ".mpeg"


def _download_voice(context, out_dir: Path, url: str, msg_id: str, cache: dict,
                    should_stop, log) -> str:
    """Save one voice message under ``voice/<msg_id>.<ext>``; failures keep the URL."""
    value = _https(url)
    if not value.startswith("https://"):
        return value
    if not _VOICE_ID_RE.fullmatch(str(msg_id or "")):
        return value
    key = (str(msg_id), value)
    if key in cache:
        return cache[key]
    if should_stop and should_stop():
        raise ChatExportError("cancelled")
    try:
        existing = _voice_relative_existing(out_dir, str(msg_id))
        if existing:
            cache[key] = existing
            return existing
        check_host(value, schemes=("https",), suffixes=MEDIA_SUFFIXES)
        directory = ensure_within(out_dir, out_dir / "voice")
        target = ensure_within(out_dir, directory / (str(msg_id) + _voice_suffix(value)))
        if isinstance(context, SafeHTTP):
            context.download(value, target, base_dir=out_dir, max_bytes=MAX_SINGLE_MEDIA,
                             headers=VOICE_HEADERS)
        else:
            response = context.request.get(value, headers=VOICE_HEADERS,
                                           timeout=45000, max_redirects=0)
            if not response.ok:
                raise RuntimeError("bad status")
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if (content_type.startswith("text/") or "json" in content_type
                    or "xml" in content_type or "svg" in content_type):
                raise RuntimeError("not audio")
            body = response.body()
            if not body or len(body) > MAX_SINGLE_MEDIA:
                raise RuntimeError("bad size")
            directory.mkdir(parents=True, exist_ok=True)
            temp = target.with_name("." + target.name + ".tmp")
            try:
                temp.write_bytes(body)
                temp.replace(target)
            finally:
                if temp.exists():
                    try:
                        temp.unlink()
                    except OSError:
                        pass
        result = target.relative_to(out_dir).as_posix()
        cache[key] = result
        return result
    except ChatExportError as exc:
        if exc.code in ("cancelled", "identity"):
            raise
    except Exception:
        pass
    if log:
        log("  ! 语音下载失败，保留在线链接")
    cache[key] = value
    return value


_TEMPLATE_PLACEHOLDER_RE = re.compile(r"\{\{\s*([\w.-]+)\s*\}\}")
_PLACEHOLDER_RE = re.compile(r"\[(?:非文本消息|系统消息|消息内容缺失|消息不可见|消息类型\s*\d+)\]")
_LOCALE_SLOT_RE = re.compile(r"\{(\d+)\}")


def _placeholder(text: str) -> bool:
    if text.startswith("[引用] "):
        quoted, _, text = text.partition("\n")
        if _PLACEHOLDER_RE.fullmatch(quoted.removeprefix("[引用] ").rpartition("：")[2].strip()):
            return True
    return not text.strip() or bool(_PLACEHOLDER_RE.fullmatch(text.strip()))


def _localized_notice(obj: dict) -> str:
    """Group changes use localized single-brace slots, separate from tips."""
    locales = obj.get("locale_resources")
    if not isinstance(locales, list):
        return ""
    candidates = {}
    for entry in locales[:32]:
        if not isinstance(entry, dict) or not is_visible(entry) or is_recalled(entry):
            continue
        lang = str(entry.get("lang") or "").lower().replace("_", "-")
        text = _caption(entry, "text")
        if text and not _placeholder(text) and "{{" not in text and text.count("{") <= 64:
            candidates.setdefault(lang, text)
    if not candidates:
        return ""
    names = {}
    for slot, field in (("0", "active_users"), ("1", "passive_users")):
        people = obj.get(field)
        if isinstance(people, list):
            labels = [_caption(person, "nickname", "name")[:80] for person in people[:20]
                      if isinstance(person, dict) and is_visible(person) and not is_recalled(person)]
            names[slot] = "、".join(filter(None, labels))[:512]
    for lang in ("zh-hans", "zh-cn", "zh", *candidates):
        text = candidates.get(lang)
        if text and all(names.get(key) for key in _LOCALE_SLOT_RE.findall(text)):
            return _LOCALE_SLOT_RE.sub(lambda m: names[m[1]], text).strip()
    return ""


def _render_template_tips(obj: dict) -> str:
    """Render Douyin system tips templates such as ``{{1}}`` placeholders."""
    tips = _caption(obj, "tips", "hint", "title")
    if not tips or _placeholder(tips):
        return _localized_notice(obj)
    if tips.startswith(("{\"", "[{")):
        return ""
    names: dict[str, str] = {}
    template = decode_body(obj.get("template"))
    if isinstance(template, list):
        template = {str(item["key"]): item for item in template
                    if isinstance(item, dict) and item.get("key") is not None}
    if isinstance(template, dict):
        for key, item in template.items():
            if isinstance(item, dict):
                item = _caption(item, "name", "nickname", "text", "value")
            if isinstance(item, str):
                names[str(key)] = _caption({"name": item}, "name")[:256]
    # Bound the expansion even if a malformed template repeats the same key.
    if tips.count("{{") > 256:
        return ""
    return _TEMPLATE_PLACEHOLDER_RE.sub(lambda m: names.get(m[1], ""), tips).strip()


def _nested_object(value) -> dict:
    value = decode_body(value)
    return value if isinstance(value, dict) else {}


def _readable_text(value, depth: int = 0) -> str:
    """Read known body/fragment fields only, never stringify an unknown object."""
    if depth > 8 or not value:
        return ""
    value = decode_body(value)
    if isinstance(value, str):
        text = value.strip()
        if text.startswith(("{", "[{", '["')) or _placeholder(text) or _TEMPLATE_PLACEHOLDER_RE.fullmatch(text):
            return ""
        return value
    if isinstance(value, list):
        return "".join(_readable_text(segment, depth + 1) for segment in value[:512])
    if isinstance(value, dict):
        if value.get("tips") or value.get("template") or value.get("locale_resources"):
            rendered = _render_template_tips(value)
            if rendered and not _placeholder(rendered):
                return rendered
        for key in ("text", "description", "content", "msg_content", "message_content", "message",
                    "body", "rich_text", "segments", "elements", "content_list", "notice", "tips",
                    "im_dynamic_patch", "raw_data", "content_top", "push_detail", "display_name",
                    "content_title", "title", "hint", "aweme_title", "desc", "summary"):
            if key in value:
                text = _readable_text(value[key], depth + 1)
                if text:
                    return text
    return ""


def _product_share_text(cj: dict) -> str:
    patch = _nested_object(cj.get("im_dynamic_patch"))
    raw = _nested_object(patch.get("raw_data"))
    if not raw:
        return ""
    top = raw.get("content_top") if isinstance(raw.get("content_top"), dict) else {}
    content = top.get("content")
    title = _readable_text(content) or "商品"
    if patch.get("card_type") == "commodity_msg_shop_store":
        return "分享[店铺]:" + title
    actions = (raw.get("whole_card") or {}).get("action_info") if isinstance(raw.get("whole_card"), dict) else []
    schema = ""
    if isinstance(actions, list) and actions and isinstance(actions[0], dict):
        schema = _caption(_nested_object(actions[0].get("params")), "schema")
    match = re.search(r"commodity_id=(\d+)", schema)
    link = f" | https://www.douyin.com/product/{match[1]}" if match else ""
    return "[分享商品] " + title + link


def _caption(obj: dict, *keys: str) -> str:
    for key in keys:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            text = decode_body(value.strip())
            if isinstance(text, str) and not text.startswith(('{"', '[{', '["')):
                return text
    return ""


def _media_url(resource, *keys: str) -> str:
    if not isinstance(resource, dict) or not is_visible(resource) or is_recalled(resource):
        return ""
    for key in (*keys, "url_list", "urlList"):
        urls = resource.get(key)
        if not isinstance(urls, list):
            continue
        for url in urls[:8]:
            if (not isinstance(url, str) or len(url) > 4096 or "\\" in url
                    or contains_private_text(url)):
                continue
            url = _https(url)
            try:
                check_host(url, suffixes=MEDIA_SUFFIXES)
            except ChatExportError:
                continue
            return url
    return ""


def _parse_content(message: dict, media_message: dict | None = None) -> dict:
    """Both IM transports supply content_json and a separate type_code."""
    raw = message.get("content_json") or message.get("content") or ""
    text = audio = video = ""
    pics: list[str] = []
    media_kind = "text"
    awe_type = -1
    try:
        body = decode_body(raw)
        cj = body if isinstance(body, dict) else {}
        # Keep the existing media host checks and playable URLs. Only the
        # sanitized copy is used for captions, templates and local replay.
        media = cj
        if media_message and cj:
            media = _nested_object(media_message.get("content_json") or media_message.get("content"))
        for code in (cj.get("aweType"), cj.get("awe_type"), message.get("type_code")):
            if type(code) in (int, str) and re.fullmatch(r"[0-9]{1,10}", str(code)) and int(code):
                awe_type = int(code)
                break
        if not cj:
            text = _readable_text(body)
        if cj.get("locale_resources") and not cj.get("text"):
            notice = _localized_notice(cj)
            if notice:
                return {"text": f"[系统] {notice}", "pics": [], "audio": ""}
        if location := _caption(cj, "poi_name"):
            address = _caption(cj, "poi_address")
            text = "[位置] " + location + (" | " + address if address and address != location else "")
        elif song := _caption(cj, "music_name"):
            artist = _caption(cj, "music_author_name")
            text = "[音乐] " + song + (" - " + artist if artist else "")
        user_id = cj.get("secUID") or cj.get("sec_uid") or cj.get("uid")
        name = _caption(cj, "name")
        if name and user_id and re.fullmatch(r"[\w.-]{1,256}", str(user_id)):
            parts = ["[用户名片] " + name]
            if desc := _caption(cj, "desc"):
                parts.append(desc)
            parts.append("https://www.douyin.com/user/" + quote(str(user_id), safe=""))
            return {"text": " | ".join(parts), "pics": [], "audio": ""}
        if str(awe_type) == "11029":
            product_text = _product_share_text(cj)
            if product_text:
                return {"text": product_text, "pics": [], "audio": ""}
        if str(awe_type) == "9000":
            title = _caption(cj, "title")
            return {"text": f"[一起看视频] {title}".strip() if title else "[一起看视频]", "pics": [], "audio": ""}
        plain_system = (
            cj.get("tips")
            or (not cj.get("text") and not cj.get("description") and not cj.get("resource_url")
                and str(awe_type) == "193")
            or (not cj.get("text") and not cj.get("description") and not cj.get("resource_url")
                and ("看视频" in str(cj.get("title") or "") or "通话邀请" in str(cj.get("hint") or "")
                     or "通话邀请" in str(cj.get("title") or "")))
        )
        if plain_system:
            if str(awe_type) == "193" or cj.get("tips") == "通话成功":
                return {"text": "[通话成功]", "pics": [], "audio": ""}
            title = str(cj.get("title") or "")
            hint = str(cj.get("hint") or "")
            if "看视频" in title or "通话邀请" in hint or "通话邀请" in title:
                return {"text": "[视频通话邀请]", "pics": [], "audio": ""}
            rendered = _render_template_tips(cj)
            if rendered and not _placeholder(rendered):
                return {"text": f"[系统] {rendered}", "pics": [], "audio": ""}
        text = text or _readable_text(cj.get("text")) or _readable_text(cj.get("description"))
        patch = _nested_object(cj.get("im_dynamic_patch"))
        if patch.get("card_type") == "commodity_msg_shop_store" and not text:
            text = _product_share_text(cj) or "分享[店铺]"
        voice_resource = media.get("resource_url")
        voice_duration = cj.get("duration")
        if isinstance(voice_resource, dict) and voice_duration in (None, ""):
            voice_duration = voice_resource.get("duration")
        is_video = isinstance(cj.get("video"), dict) and (awe_type == 30 or cj["video"].get("vid"))
        sticker = _nested_object(media.get("sticker") or media.get("emoji"))
        if sticker and (not is_visible(sticker) or is_recalled(sticker)):
            sticker = {}
        image = _nested_object(media.get("image"))
        file_name = _caption(cj, "file_name", "fileName") or _caption(_nested_object(cj.get("file")), "name", "file_name")
        if not file_name and awe_type == 15001 and cj.get("format"):
            file_name = _caption(cj, "name")
        if sticker or awe_type in STICKER_TYPES or (awe_type == 5 and sticker_body(message)):
            media_kind = "emoji"
            caption = _nested_object(cj.get("sticker") or cj.get("emoji"))
            text = text or _caption(cj, "display_name") or _caption(caption, "display_name", "name") or "[表情]"
            url = (_media_url(media.get("url")) or _media_url(sticker.get("url"))
                   or _media_url(sticker) or _media_url(voice_resource))
            if url:
                pics.append(url)
        elif image or awe_type in (2702, 2703, 2704) or (not is_video and isinstance(voice_resource, dict)
                and any(k in voice_resource for k in ("large_url_list", "origin_url_list", "thumb_url_list"))):
            media_kind = "image"
            text = text or "[图片]"
            for resource in (voice_resource, image, media.get("url")):
                url = _media_url(resource, "large_url_list", "medium_url_list", "origin_url_list", "thumb_url_list")
                if url:
                    pics.append(url)
                    break
        elif file_name:
            text = text or f"[文件] {file_name}"
        elif isinstance(voice_resource, dict) and voice_duration not in (None, "") and not is_video:
            media_kind = "voice"
            try:
                dur_sec = round(float(voice_duration) / 1000)
            except (TypeError, ValueError, OverflowError):
                dur_sec = 0
            text = text or (f"[语音 {dur_sec}秒]" if dur_sec > 0 else "[语音]")
            audio = _media_url(voice_resource)
        elif awe_type in (11054, 11055, 11063, 11066, 11067, 11069, 11070):
            media_kind = "share"
            text = text or _caption(cj, "push_detail", "title") or "[分享]"
            cover = _media_url(media.get("cover_url"))
            if cover:
                pics.append(cover)
        elif awe_type in (11029, 10500, 10401):
            text = _readable_text(cj.get("comment")) or text or _readable_text(cj) or "[分享]"
        elif awe_type in (800, 801, 803):
            media_kind = "share"
            text = text or _caption(cj, "title", "push_detail") or "[分享]"
        elif awe_type >= 100000 and not is_video:
            text = text or _readable_text(cj)
        elif is_video:
            media_kind = "video"
            video = public_video_url(media_message or message)
            try:
                dur_sec = round(float(cj.get("duration") or 0))
            except (TypeError, ValueError, OverflowError):
                dur_sec = 0
            text = text or (f"[视频 {dur_sec}秒]" if dur_sec > 0 else "[视频]")
            poster = _media_url(media.get("poster"), "origin_url_list")
            if poster:
                pics.append(poster)
        elif not text:
            text = _readable_text(cj) or _caption(cj, "msgHint")
        item_id = str(cj.get("itemId") or "").strip()
        if re.fullmatch(r"[0-9]{1,30}", item_id) and media_kind not in ("voice", "image", "emoji", "video"):
            parts = []
            title = _caption(cj, "content_title")
            author = _caption(cj, "content_name")
            if title:
                parts.append(title)
            if author:
                parts.append("@" + author)
            parts.append("https://www.douyin.com/video/" + item_id)
            text = "[分享视频] " + " | ".join(parts)
            if comment := _readable_text(cj.get("comment")):
                text += "\n" + _caption(cj, "comment_user_name") + ": " + comment
        related = cj.get("related_share_video")
        if isinstance(related, dict) and re.fullmatch(r"[0-9]{1,30}", str(related.get("itemId"))):
            related_link = "https://www.douyin.com/video/" + str(related["itemId"])
            if related_link not in text:
                base = (_readable_text(cj.get("text")) or _readable_text(cj.get("description")) or text).strip()
                text = (base + "\n" if base else "") + "[引用视频] " + related_link
        if not isinstance(text, str) or not text.strip():
            text = _readable_text(message.get("content"))
        if not text and (plain_system or awe_type >= 100000):
            text = "[系统消息]"
    except (ValueError, TypeError, AttributeError, RecursionError, OverflowError):
        text = ""
    if not text:
        text = f"[消息类型 {awe_type}]" if awe_type > 0 else "[消息内容缺失]"
    return {"text": text, "pics": pics, "audio": audio, "video": video}


def _viewer_content(source: dict, media_message: dict | None = None) -> dict:
    parsed = _parse_content(source, media_message)
    ref = source.get("_ref_msg")
    if isinstance(ref, dict):
        for field in ("refmsg_content", "content"):
            if not ref.get(field):
                continue
            quoted = _parse_content({"content_json": ref[field], "type_code": ref.get("type_code")})["text"]
            if _placeholder(quoted):
                continue
            author = _caption(ref, "nickname")[:80]
            prefix = f"{author}：" if author else ""
            reply = parsed["text"] if parsed["text"] != "[消息内容缺失]" else ""
            parsed["text"] = f"[引用] {prefix}{quoted[:500]}\n{reply}".rstrip()
            break
    return parsed


def _to_viewer(message: dict, conv: dict, me: dict, users: dict) -> dict:
    sender = str(message.get("sender_uid") or "")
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
    result = {
        "id": str(message.get("server_id") or ""),
        "ts": ts,
        "from": sender,
        "fromName": name,
        "direction": message_direction(sender, me.get("uid") or ""),
        "avatar": info.get("avatar_url") or (me.get("avatar") if is_self else ""),
    }
    source = message_source(message, envelope=True)
    if not source:
        return recalled_message(result) if is_recalled(message) else unavailable_message(result)
    if any(key in message and key not in source for key in ("content_json", "content")):
        raise ChatExportError("limit", detail="抖音消息原文超出安全处理范围，已保留原有记录")
    return {**result, **_viewer_content(source, message), "recall": 0, SOURCE: source}


def _needs_content(message: dict) -> bool:
    if is_recalled(message):
        return False
    text = str(message.get("text") or "")
    if not text.strip() and any(message.get(k) for k in ("pics", "audio", "video")):
        return False
    return _placeholder(text)


def _has_body(source) -> bool:
    return isinstance(source, dict) and any(decode_body(source.get(k)) for k in ("content_json", "content"))


def _pending_history(old: list[dict], limit: int, stickers: StickerBatch, out_dir: Path) -> set[str]:
    """Repair the accidental redactions first, without paging a whole large
    group for unrelated empty events. Every fetched row can still fill a gap.
    """
    missing, other = set(), set()
    recent = old if limit <= 0 else old[-limit:]
    for message in recent:
        if not message.get("id"):
            continue
        if not _needs_content(message):
            continue
        if message.get("text") == "[消息不可见]":
            if _needs_content(_replay(message)):
                missing.add(str(message["id"]))
        elif not _has_body(message.get(SOURCE)):
            other.add(str(message["id"]))
    videos = {str(m["id"]) for m in recent if m.get("id") and missing_video(m, out_dir)}
    return missing or (stickers.pending(recent, out_dir, _replay) | videos) or other


def _fill_content(original: dict, parsed: dict) -> dict:
    """Upgrade a placeholder without replacing a good text or local media."""
    result = dict(original)
    if _needs_content(original) and not _placeholder(parsed["text"]):
        result["text"] = parsed["text"]
    for key in ("pics", "audio", "video"):
        if not original.get(key) and parsed.get(key):
            result[key] = parsed[key]
    return result


def _replay(message: dict) -> dict:
    source = message.get(SOURCE)
    if is_recalled(message):
        return recalled_message(message)
    if not isinstance(source, dict) or source.get("version", 1) != 1:
        return message
    if not _needs_content(message):
        # A redacted signed URL has no local replay value. Check for a
        # remaining public URL before sanitizing a complete historic body.
        raw = source.get("content_json") or source.get("content")
        if (isinstance(raw, str) and "//" not in raw) or not (
                missing_sticker(message) or (not message.get("video") and is_video_message(message))):
            return message
    checked = message_source(source)
    if not checked:
        return recalled_message(message) if is_recalled(source) else unavailable_message(message)
    return _fill_content(message, _viewer_content(checked))


def local_message(message: dict) -> dict:
    """Reparse a page from the local database without network or disk writes."""
    return display_message(_replay(message))


def _hidden_reference(raw: dict) -> bool:
    ref = raw.get("_ref_msg")
    return isinstance(ref, dict) and (not is_visible(ref) or is_recalled(ref))


def _update_existing(original: dict, current: dict, raw: dict) -> dict:
    if is_recalled(original) or current["recall"]:
        return recalled_message(original)
    if raw.get("visible") is False:
        return unavailable_message(original)
    merged = _fill_content(original, current)
    previous = original.get(SOURCE)
    source = current[SOURCE]
    if isinstance(previous, dict):
        # A partial response must not discard an earlier body or the ID
        # needed to remove a quote if its original is later withdrawn.
        if not _has_body(source) or (_has_body(previous) and not _needs_content(original)):
            source = dict(previous)
            if current[SOURCE].get("_ref_msg") and not previous.get("_ref_msg"):
                source["_ref_msg"] = current[SOURCE]["_ref_msg"]
            if "type_code" not in source and "type_code" in current[SOURCE]:
                source["type_code"] = current[SOURCE]["type_code"]
        if "_ref_msg" not in raw and previous.get("_ref_msg"):
            source = {**source, "_ref_msg": previous["_ref_msg"]}
    if _hidden_reference(raw):
        source = {k: v for k, v in source.items() if k != "_ref_msg"}
        if str(merged.get("text") or "").startswith("[引用] "):
            merged["text"] = _parse_content(source)["text"]
    merged[SOURCE] = source
    return merged


def _merge_history(old: list[dict], fetched: dict[str, dict], hidden: set[str],
                   conv: dict, me: dict, users: dict, *,
                   max_total: int = MAX_MESSAGES_PER_CONV) -> tuple[list[dict], int, int, int]:
    by_id = {str(m.get("id")): _replay(m) for m in old if isinstance(m, dict)}
    gaps = {str(m["id"]) for m in old if m.get("id") and _needs_content(m)}
    changed = []
    preserved = 0
    for msg_id, raw in fetched.items():
        original = by_id.get(msg_id)
        current = _to_viewer(raw, conv, me, users)
        if (original and is_visible(raw, envelope=True) and not is_recalled(original)
                and not _needs_content(original) and _needs_content(current)):
            preserved += 1
        changed.append(_update_existing(original, current, raw) if original else current)
    # Missing or ambiguous rows never replace previously delivered content.
    preserved += sum(not is_recalled(by_id[k]) and k not in gaps for k in hidden & by_id.keys())
    # Resolve backwards and forwards references after all pages are merged.
    messages = merge_messages_by_id(changed, list(by_id.values()))
    if max_total > 0 and len(messages) > max_total:
        raise ChatExportError("limit", detail="会话超过本地消息数量上限，已保留原有记录")
    unavailable = hidden | {str(m["id"]) for m in messages if m.get("id") and (
        is_recalled(m) or m.get("text") == "[消息不可见]")}
    repaired = unresolved = 0
    for message in messages:
        source = message.get(SOURCE)
        ref = source.get("_ref_msg") if isinstance(source, dict) else None
        if isinstance(ref, dict) and str(ref.get("server_id")) in unavailable:
            message[SOURCE] = {k: v for k, v in source.items() if k != "_ref_msg"}
            message["text"] = _parse_content(message[SOURCE])["text"]
        msg_id = str(message.get("id"))
        if not is_recalled(message):
            if _needs_content(message):
                unresolved += 1
            elif msg_id in gaps:
                repaired += 1
    return messages, repaired, unresolved, preserved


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

_STORE_CONV_COUNT_JS = """() => {
    try {
        const cs = window.conversationStore;
        if (!cs) return 0;
        if (cs.conversationMap && typeof cs.conversationMap.size === 'number')
            return cs.conversationMap.size;
        if (Array.isArray(cs.converSationListOrigin)) return cs.converSationListOrigin.length;
    } catch (e) {}
    return 0;
}"""

_STORE_CONVS_JS = r"""() => {
    try {
        const cs = window.conversationStore;
        if (!cs) return [];
        const uis = window.userInfoStore;
        const users = [];
        try {
            if (uis && uis.usersInfoMap && typeof uis.usersInfoMap.forEach === 'function')
                uis.usersInfoMap.forEach(v => users.push(v));
        } catch (e) {}
        const findUser = (conv) => {
            const uid = String(conv.toParticipantUserId || '');
            const sec = String(conv.toParticipantSecUserId || '');
            for (const u of users) {
                if (!u) continue;
                if (uid && String(u.uid || '') === uid) return u;
            }
            for (const u of users) {
                if (!u) continue;
                if (sec && String(u.sec_uid || '') === sec) return u;
            }
            try {
                if (sec && uis && uis.secUidToUidMap && uis.usersInfoMap) {
                    const mapped = uis.secUidToUidMap.get(sec);
                    if (mapped) {
                        const u = uis.usersInfoMap.get(mapped);
                        if (u) return u;
                    }
                }
            } catch (e) {}
            return null;
        };
        const avatarOf = (u) => {
            if (!u) return '';
            for (const k of ['avatar_300x300', 'avatar_168x168', 'avatar_small',
                             'avatar_medium', 'avatar_thumb', 'avatar_larger']) {
                const v = u[k];
                if (v && Array.isArray(v.url_list) && v.url_list.length) return v.url_list[0];
            }
            return '';
        };
        let list = [];
        try {
            const order = cs.displayConversationIdList || cs.sortedConversationIdList || [];
            if (Array.isArray(order) && order.length && cs.conversationMap) {
                for (const cid of order) {
                    const conv = cs.conversationMap.get(cid);
                    if (conv) list.push(conv);
                }
            }
        } catch (e) {}
        if (!list.length) {
            try {
                if (cs.conversationMap && typeof cs.conversationMap.values === 'function')
                    list = Array.from(cs.conversationMap.values());
                else if (Array.isArray(cs.converSationListOrigin))
                    list = cs.converSationListOrigin.slice();
            } catch (e) {}
        }
        const out = [];
        for (const conv of list) {
            if (!conv) continue;
            const id = String(conv.id || conv.conversationId || conv.conversation_id || '');
            if (!id) continue;
            const rawShort = (conv.shortId !== undefined && conv.shortId !== null)
                ? conv.shortId : (conv.short_id !== undefined ? conv.short_id : '');
            let shortId = '';
            try { shortId = rawShort === '' ? '' : String(rawShort); } catch (e) {}
            if (shortId === '0') shortId = '';
            const isGroup = !id.includes(':');
            const user = isGroup ? null : findUser(conv);
            const core = conv.coreInfo || {};
            const groupName = String(core.name || core.title || conv.name || '');
            const name = isGroup
                ? (groupName || id)
                : String((user && (user.remark_name || user.nickname)) ||
                         conv.toParticipantUserId || conv.name || id);
            out.push({
                id, shortId, isGroup, name, nickname: name,
                avatar: avatarOf(user) || String(conv.avatar || ''),
            });
        }
        return out;
    } catch (e) {
        return [];
    }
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
            avatar_url: me.avatarUrl || me.avatar300Url || me.avatar_300x300?.url_list?.[0]
                || me.avatar_thumb?.url_list?.[0] || '',
        };
        const addUser = (u, key) => {
            if (!u) return;
            let avatarUrl = '';
            for (const k of ['avatar_300x300', 'avatar_168x168', 'avatar_small',
                             'avatar_medium', 'avatar_thumb', 'avatar_larger']) {
                const v = u[k];
                if (v && v.url_list && v.url_list.length) { avatarUrl = v.url_list[0]; break; }
            }
            result.users[String(u.uid || key)] = {
                nickname: u.remark_name || u.nickname || '',
                avatar_url: avatarUrl,
                unique_id: u.unique_id || '',
            };
        };
        const uim = uis.usersInfoMap;
        if (uim) {
            if (typeof uim.forEach === 'function')
                uim.forEach((v, k) => addUser(v && (v.value_ || v), k));
            else if (uim.data_)
                for (const [k, v] of uim.data_.entries()) addUser(v && (v.value_ || v), k);
        }
    } catch (e) {}
    return result;
}"""


_USER_INFO_BY_SECS_JS = """async (args) => {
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
        sec_uid: String(u.sec_uid || ''),
        nickname: u.nickname || '',
        avatar_url: (u.avatar_thumb && u.avatar_thumb.url_list && u.avatar_thumb.url_list[0])
            || (u.avatar_medium && u.avatar_medium.url_list && u.avatar_medium.url_list[0])
            || (u.avatar_larger && u.avatar_larger.url_list && u.avatar_larger.url_list[0]) || '',
        unique_id: u.unique_id || '',
    })).filter(u => u.uid && u.nickname);
}"""


def _fetch_user_profiles_by_secs(page, secs: list[str]) -> dict:
    if not secs:
        return {}
    try:
        rows = (page.profiles(list(secs)) if isinstance(page, DouyinChatHTTP) else
                page.evaluate(_USER_INFO_BY_SECS_JS, [USER_INFO_API, list(secs)])) or []
    except ChatExportError:
        raise
    except Exception:
        return {}
    profiles: dict = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        uid = str(row.get("uid") or "").strip()
        sec = str(row.get("sec_uid") or "").strip()
        nickname = _clean_conv_name(row.get("nickname"))
        if not uid or not nickname:
            continue
        item = {
            "nickname": nickname,
            "avatar_url": str(row.get("avatar_url") or ""),
            "unique_id": str(row.get("unique_id") or ""),
        }
        profiles[("uid", uid)] = item
        if sec:
            profiles[("sec", sec)] = item
    return profiles


def _resolve_direct_peer_names(page, direct_payload: dict, me: dict, users: dict,
                               should_stop, log) -> int:
    raw_list = direct_payload.get("list") if isinstance(direct_payload, dict) else None
    if not isinstance(raw_list, list) or not isinstance(users, dict):
        return 0
    me_uid = str(me.get("uid") or "")
    pending: list[tuple[str, str]] = []
    seen_secs: set[str] = set()
    for raw in raw_list:
        if not isinstance(raw, dict):
            continue
        conv_id = str(raw.get("id") or "").strip()
        if not conv_id or ":" not in conv_id:
            continue
        try:
            conv_type = int(raw.get("type") or 0)
        except (TypeError, ValueError):
            conv_type = 0
        if conv_type == 2:
            continue
        raw_parts = raw.get("participants") if isinstance(raw.get("participants"), list) else []
        peer = None
        for part in raw_parts:
            if not isinstance(part, dict):
                continue
            uid = str(part.get("uid") or "").strip()
            if uid and uid != me_uid:
                peer = part
                break
        if peer is None:
            peer = next((part for part in raw_parts if isinstance(part, dict)), None)
        if peer is None:
            continue
        uid = str(peer.get("uid") or "").strip()
        if not uid or uid == me_uid:
            continue
        if _clean_conv_name(peer.get("alias")):
            continue
        known = users.get(uid) if isinstance(users.get(uid), dict) else {}
        known_name = _clean_conv_name(known.get("nickname"))
        if known_name and known_name != uid:
            continue
        sec = str(peer.get("secUid") or "").strip()
        if sec and sec not in seen_secs:
            seen_secs.add(sec)
            pending.append((uid, sec))
    if not pending:
        return 0
    resolved = 0
    for start in range(0, len(pending), 20):
        if should_stop and should_stop():
            raise ChatExportError("cancelled")
        batch = pending[start:start + 20]
        profiles = _fetch_user_profiles_by_secs(page, [sec for _uid, sec in batch])
        for uid, sec in batch:
            item = profiles.get(("sec", sec)) or profiles.get(("uid", uid))
            if not item:
                continue
            known = users.get(uid) if isinstance(users.get(uid), dict) else {}
            merged = dict(known)
            merged["nickname"] = item["nickname"]
            if not merged.get("avatar_url"):
                merged["avatar_url"] = item.get("avatar_url", "")
            if not merged.get("unique_id"):
                merged["unique_id"] = item.get("unique_id", "")
            users[uid] = merged
            resolved += 1
        _pause(0.2, should_stop)
    if log:
        tail = f"（{len(pending) - resolved} 个未返回）" if resolved < len(pending) else ""
        log(f"  · 单聊昵称已补全：{resolved}/{len(pending)}{tail}")
    return resolved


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
        try:
            if int(page.evaluate(_STORE_CONV_COUNT_JS) or 0) > 0:
                return True
        except Exception:
            pass
        _pause(0.4, should_stop)
    return False


def _page_diagnostics(page) -> dict:
    try:
        value = page.evaluate(r"""() => {
            const visibleAny = (sel) => {
                for (const el of document.querySelectorAll(sel)) {
                    const r = el.getBoundingClientRect();
                    const s = getComputedStyle(el);
                    if (r.width > 0 && r.height > 0 && s.display !== 'none'
                        && s.visibility !== 'hidden' && s.opacity !== '0') return true;
                }
                return false;
            };
            const cs = window.conversationStore || null;
            const uis = window.userInfoStore || null;
            const me = uis && uis.curLoginUserInfo ? uis.curLoginUserInfo : null;
            let convCount = 0, loading = false, hasMore = false;
            try { if (cs && cs.conversationMap) convCount = Number(cs.conversationMap.size) || 0; } catch (e) {}
            try { if (cs && !convCount && Array.isArray(cs.converSationListOrigin))
                convCount = cs.converSationListOrigin.length; } catch (e) {}
            try { loading = !!(cs && (cs.isLoading || cs.isShowGetConversaionListLoading)); } catch (e) {}
            try { hasMore = !!(cs && cs.hasMore); } catch (e) {}
            let userCount = 0;
            try { if (uis && uis.usersInfoMap && typeof uis.usersInfoMap.size === 'number')
                userCount = uis.usersInfoMap.size; } catch (e) {}
            const body = String(document.body && document.body.innerText || '');
            const hints = [];
            for (const [flag, word] of [
                ['登录', '登录'], ['扫码', '扫码'], ['验证码', '验证码'],
                ['会话', '会话'], ['私信', '私信'], ['暂无', '暂无'],
                ['加载失败', '加载失败'], ['网络异常', '网络异常'],
            ]) if (body.includes(word)) hints.push(flag);
            return {
                path: location.pathname + location.search || '/',
                dataRows: document.querySelectorAll('[data-e2e="conversation-item"]').length,
                oldRows: document.querySelectorAll('div[class*="conversationConversationItemwrapper"]').length,
                listWrappers: document.querySelectorAll('div[class*="conversationConversationListwrapper"]').length,
                hasStore: !!cs,
                convCount,
                loading,
                hasMore,
                hasUserStore: !!uis,
                hasMe: !!(me && (me.uid || me.nickname)),
                userCount,
                loginPanel: visibleAny('#douyin_login_comp_flat_panel'),
                qrcode: visibleAny('img[src*="qrcode"], canvas[class*="qrcode"], div[class*="qrcode"], div[class*="QrCode"]'),
                captcha: visibleAny('iframe[src*="captcha"], div[class*="captcha"], div[class*="verify"]'),
                hints,
            };
        }""") or {}
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _log_page_diagnostics(page, log, label: str) -> dict:
    info = _page_diagnostics(page)
    if not info:
        log(f"  ! {label}未能读取页面状态")
        return {"login_required": False, "captcha": False, "has_conversations": False}
    flags = []
    if info.get("loginPanel") or info.get("qrcode"):
        flags.append("登录提示")
    if info.get("captcha"):
        flags.append("验证码")
    if info.get("hasStore"):
        flags.append("聊天协议已加载")
    if info.get("hasMe"):
        flags.append("账号信息已加载")
    if info.get("loading"):
        flags.append("列表加载中")
    else:
        flags.append("列表已结束加载")
    hints = [str(x) for x in (info.get("hints") or []) if x]
    log(f"  · {label}页面状态：路径 {info.get('path') or '/'}，"
        f"会话行 {int(info.get('dataRows') or 0)}/{int(info.get('oldRows') or 0)}，"
        f"列表容器 {int(info.get('listWrappers') or 0)}，"
        f"会话数据 {int(info.get('convCount') or 0)}（更多: {'是' if info.get('hasMore') else '否'}），"
        f"用户资料 {int(info.get('userCount') or 0)}，"
        f"{'、'.join(flags) if flags else '未见登录或验证提示'}"
        + (f"；页面关键词：{'、'.join(hints)}" if hints else ""))
    return {
        "login_required": bool(info.get("loginPanel") or info.get("qrcode")),
        "captcha": bool(info.get("captcha")),
        "has_conversations": bool(int(info.get("convCount") or 0) > 0)
                              or bool(int(info.get("dataRows") or 0) > 0)
                              or bool(int(info.get("oldRows") or 0) > 0),
        "has_me": bool(info.get("hasMe")),
        "has_store": bool(info.get("hasStore")),
    }


def _clean_conv_name(value) -> str:
    return str(value or "").replace("\xa0", " ").replace("\u200b", "").strip()


def _load_all_conversations(page, should_stop, log) -> list[dict]:
    try:
        page.evaluate(_SCROLL_TOP_JS)
    except Exception:
        pass
    _pause(0.5, should_stop)
    store_convs: dict[str, dict] = {}
    dom_convs: dict[str, dict] = {}
    stable_rounds, last_height = 0, -1
    for _ in range(150):
        if should_stop and should_stop():
            raise ChatExportError("cancelled")
        try:
            info = page.evaluate(_CONV_LIST_JS) or {}
        except Exception:
            info = {}
        added = 0
        for conv in info.get("convs") or []:
            if not isinstance(conv, dict):
                continue
            name = _clean_conv_name(conv.get("name"))
            nickname = _clean_conv_name(conv.get("nickname"))
            key = nickname or name
            if key and key not in dom_convs:
                item = dict(conv)
                item["name"] = name
                item["nickname"] = nickname
                dom_convs[key] = item
                added += 1
        try:
            stored = page.evaluate(_STORE_CONVS_JS) or []
        except Exception:
            stored = []
        if isinstance(stored, list):
            for conv in stored:
                if not isinstance(conv, dict):
                    continue
                cid = str(conv.get("id") or "")
                name = _clean_conv_name(conv.get("name"))
                nickname = _clean_conv_name(conv.get("nickname")) or name
                if not cid or not (name or nickname):
                    continue
                if cid not in store_convs:
                    item = dict(conv)
                    item["id"] = cid
                    item["shortId"] = str(conv.get("shortId") or "")
                    item["isGroup"] = bool(conv.get("isGroup"))
                    item["name"] = name or nickname
                    item["nickname"] = nickname or name
                    store_convs[cid] = item
                    added += 1
        height = info.get("height") or 0
        height_stable = height == last_height
        last_height = height
        if added:
            stable_rounds = 0
            if store_convs or dom_convs:
                log(f"  已加载 {len(store_convs) or len(dom_convs)} 个会话")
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
    result = list(store_convs.values())
    store_names = {conv.get("nickname") or conv.get("name") for conv in result}
    for key, conv in dom_convs.items():
        if key not in store_names:
            result.append(conv)
    return result


def _fetch_direct_conversations(page, should_stop) -> dict:
    """Fetch conversations through the new IM HTTP endpoint inside the page.

    This bypasses the page's conversationStore/IndexedDB warm-up path which
    stays empty in a fresh headless context. Cookies are sent by the browser
    (withCredentials), never read or logged by Python.
    """
    if should_stop and should_stop():
        raise ChatExportError("cancelled")
    try:
        payload = page.evaluate(
            "async () => await window.__imApi.fetchAllConversations('0')"
        )
    except Exception:
        return {"list": [], "errors": [{"error": "script failed"}]}
    if not isinstance(payload, dict):
        return {"list": [], "errors": [{"error": "bad script result"}]}
    return payload


def _direct_error_kind(payload: dict) -> str:
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if not isinstance(errors, list) or not errors:
        return ""
    text = " ".join(str(e.get("error") or "") for e in errors if isinstance(e, dict)).lower()
    if any(word in text for word in ("session", "login", "auth", "token", "cookie")):
        return "auth"
    for item in errors:
        if not isinstance(item, dict):
            continue
        try:
            if int(item.get("httpStatus") or 200) in (401, 403):
                return "auth"
        except (TypeError, ValueError):
            pass
    return "other"


def _direct_error_summary(payload: dict) -> str:
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if not isinstance(errors, list) or not errors:
        return ""
    parts = []
    for item in errors[:4]:
        if not isinstance(item, dict):
            continue
        source = str(item.get("source") or "")
        if source == "init":
            part = f"初始化同步第{int(item.get('page') or 0) + 1}页"
        elif source == "list":
            part = f"列表类型{item.get('conType', '?')}"
        else:
            part = f"类型{item.get('conType', '?')}"
        http_status = item.get("httpStatus")
        status_code = item.get("statusCode")
        if http_status is not None and http_status != 200:
            part += f" HTTP {http_status}"
        elif status_code is not None:
            part += f" 状态 {status_code}"
        elif source:
            part += f" 响应异常（{item.get('bytes', 0)} 字节）"
        else:
            part += " 请求异常"
        parts.append(part)
    return "，".join(parts)


def _normalize_direct_conversations(payload: dict, me: dict, users: dict) -> list[dict]:
    raw_list = payload.get("list") if isinstance(payload, dict) else None
    if not isinstance(raw_list, list):
        return []
    me_uid = str(me.get("uid") or "")
    result: list[dict] = []
    seen: set[str] = set()
    for raw in raw_list:
        if not isinstance(raw, dict):
            continue
        conv_id = str(raw.get("id") or "").strip()
        if not conv_id or conv_id in seen:
            continue
        try:
            conv_type = int(raw.get("type") or 0)
        except (TypeError, ValueError):
            conv_type = 0
        is_group = conv_type == 2 if conv_type in (1, 2) else ":" not in conv_id
        core_name = _clean_conv_name(raw.get("name"))
        core_icon = str(raw.get("icon") or "")
        participants = []
        raw_parts = raw.get("participants")
        if isinstance(raw_parts, list):
            for part in raw_parts:
                if not isinstance(part, dict):
                    continue
                uid = str(part.get("uid") or "")
                alias = _clean_conv_name(part.get("alias"))
                sec_uid = str(part.get("secUid") or "")
                avatar = str(part.get("avatar") or "")
                if not (uid or sec_uid or alias):
                    continue
                participants.append({"uid": uid, "alias": alias, "secUid": sec_uid, "avatar": avatar})
                if uid and uid != me_uid and (alias or avatar) and isinstance(users, dict):
                    known = users.get(uid) if isinstance(users.get(uid), dict) else {}
                    if not (known.get("nickname") or known.get("avatar_url")):
                        users[uid] = {
                            "nickname": alias or known.get("nickname", ""),
                            "avatar_url": avatar or known.get("avatar_url", ""),
                            "unique_id": sec_uid or known.get("unique_id", ""),
                        }
        peer = None
        if not is_group:
            for part in participants:
                if part.get("uid") and part.get("uid") != me_uid:
                    peer = part
                    break
            if peer is None and participants:
                peer = participants[0]
        peer_user = {}
        if isinstance(users, dict):
            for candidate in (peer or {},):
                uid = str(candidate.get("uid") or "")
                if uid and isinstance(users.get(uid), dict):
                    peer_user = users[uid]
                    break
        if is_group:
            name = core_name or conv_id
            avatar = core_icon
        else:
            name = ((peer or {}).get("alias") or peer_user.get("nickname")
                    or core_name or (peer or {}).get("uid") or conv_id)
            avatar = ((peer or {}).get("avatar") or peer_user.get("avatar_url") or core_icon)
        short_id = str(raw.get("shortId") or "")
        if short_id == "0":
            short_id = ""
        try:
            inbox_type = int(raw.get("inboxType")) if raw.get("inboxType") is not None else 1
        except (TypeError, ValueError):
            inbox_type = 1
        seen.add(conv_id)
        result.append({
            "id": conv_id,
            "shortId": short_id,
            "isGroup": is_group,
            "inboxType": inbox_type,
            "name": name,
            "nickname": name,
            "avatar": avatar,
            "direct": True,
        })
    return result


def _find_and_click(page, target_name: str, should_stop, conv_id: str = "") -> bool:
    for attempt in range(2):
        try:
            result = page.evaluate(_FIND_CONV_JS, target_name) or {}
        except Exception:
            result = {}
        index = result.get("index", -1)
        if index >= 0:
            try:
                items = page.query_selector_all(SEL_CONV_ITEM)
                if index < len(items):
                    items[index].click()
                    return True
            except Exception:
                pass
        if conv_id:
            try:
                clicked = page.evaluate(r"""(cid) => {
                    const cs = window.conversationStore;
                    if (!cs || !cs.conversationMap) return false;
                    const conv = cs.conversationMap.get(cid);
                    if (!conv || typeof cs.setCurConversation !== 'function') return false;
                    try { cs.setCurConversation(conv, 'chat_panel'); } catch (e) { return false; }
                    return true;
                }""", conv_id)
                if clicked:
                    _pause(0.2, should_stop)
                    state = _active_state(page)
                    if str(state.get("convId") or "") == conv_id:
                        return True
            except Exception:
                pass
        if attempt == 0:
            try:
                page.evaluate(_SCROLL_TOP_JS)
            except Exception:
                pass
            _pause(0.4, should_stop)
            for _ in range(20):
                if should_stop and should_stop():
                    raise ChatExportError("cancelled")
                try:
                    result = page.evaluate(_FIND_CONV_JS, target_name) or {}
                except Exception:
                    result = {}
                index = result.get("index", -1)
                if index >= 0:
                    try:
                        items = page.query_selector_all(SEL_CONV_ITEM)
                        if index < len(items):
                            items[index].click()
                            return True
                    except Exception:
                        pass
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
            const cur = cs && cs.curConversation;
            const convId = cs && cs.curConversationId
                ? String(cs.curConversationId)
                : (cur && cur.id ? String(cur.id) : '');
            if (!title && cur) {{
                const core = cur.coreInfo || {{}};
                if (cur.id && !String(cur.id).includes(':')) {{
                    title = String(core.name || core.title || cur.name || '');
                }} else {{
                    const uis = window.userInfoStore;
                    const sec = String(cur.toParticipantSecUserId || '');
                    let u = null;
                    try {{
                        if (uis && sec && uis.secUidToUidMap && uis.usersInfoMap) {{
                            const mapped = uis.secUidToUidMap.get(sec);
                            if (mapped) u = uis.usersInfoMap.get(mapped);
                        }}
                    }} catch (e) {{}}
                    title = String((u && (u.remark_name || u.nickname)) || cur.toParticipantUserId || '');
                }}
            }}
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


def _discover_conversations(page, context, api_js: str, log, progress, should_stop) -> dict:
    begin_stage(log, progress, "打开聊天页面")
    if not login_info(context):
        raise ChatExportError("auth")
    attempts = [
        (CHAT_FALLBACK_URL, 25, "普通私信入口"),
        (CHAT_URL, 20, "弹窗入口"),
        (CHAT_FALLBACK_URL, 20, "普通私信入口重试"),
    ]
    loaded = False
    opened_any = False
    last_goto_error = None
    last_direct_payload: dict = {}
    direct_loaded = False
    direct_payload: dict = {}
    last_diag = {"login_required": False, "captcha": False,
                 "has_conversations": False, "has_me": False, "has_store": False}
    for attempt_index, (url, wait_seconds, label) in enumerate(attempts):
        if attempt_index:
            previous_label = attempts[attempt_index - 1][2]
            log(f"  ! {previous_label}未加载会话列表，切换{label}重试")
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            opened_any = True
        except Exception as exc:
            if should_stop and should_stop():
                raise ChatExportError("cancelled") from None
            if "timeout" in str(exc).lower():
                last_goto_error = exc
                log(f"  ! {label}打开超时，继续尝试后续入口")
                continue
            raise ChatExportError("network", detail="抖音聊天页面打开失败") from None
        _pause(1.0, should_stop)
        try:
            page.evaluate(api_js)
            direct_payload = _fetch_direct_conversations(page, should_stop)
        except Exception:
            direct_payload = {"list": [], "errors": [{"error": "script failed"}]}
        last_direct_payload = direct_payload
        raw_direct = direct_payload.get("list") if isinstance(direct_payload, dict) else None
        if isinstance(raw_direct, list) and any(
                isinstance(item, dict) and str(item.get("id") or "") for item in raw_direct):
            direct_loaded = True
            loaded = True
            log(f"  · 直连会话接口已返回 {len(raw_direct)} 条会话记录")
            break
        summary = _direct_error_summary(direct_payload)
        log(f"  · 直连会话接口暂未返回会话{('（' + summary + '）') if summary else ''}")
        if _wait_conv_list(page, min(wait_seconds, 6), should_stop):
            loaded = True
            break
        last_diag = _log_page_diagnostics(page, log, label)
        direct_errors = (direct_payload.get("errors")
                         if isinstance(direct_payload, dict) else None)
        if (isinstance(raw_direct, list) and not raw_direct and not direct_errors
                and last_diag.get("has_me") and not last_diag.get("login_required")
                and not last_diag.get("captcha")):
            log("  ! 直连接口与页面均显示当前登录账号暂无会话，停止切换入口")
            break
    if not loaded:
        if last_diag.get("login_required"):
            raise ChatExportError("auth", detail="抖音聊天页要求重新登录，请先到账号与登录处理")
        if last_diag.get("captcha"):
            raise ChatExportError("blocked", detail="抖音聊天页出现验证码验证，请稍后重试")
        if not opened_any and last_goto_error is not None:
            raise ChatExportError("network", detail="抖音聊天页面打开超时") from None
        if not login_info(context):
            raise ChatExportError("auth")
        if _direct_error_kind(last_direct_payload) == "auth":
            raise ChatExportError("auth", detail="抖音聊天接口未识别登录态，请到账号与登录重新登录")
        if not last_diag.get("has_me") and not last_diag.get("has_store"):
            raise ChatExportError("auth", detail="抖音聊天页未建立登录态，请到账号与登录重新登录")
        direct_errors = (last_direct_payload.get("errors")
                         if isinstance(last_direct_payload, dict) else None)
        direct_list = (last_direct_payload.get("list")
                       if isinstance(last_direct_payload, dict) else None)
        if isinstance(direct_list, list) and not direct_list and not direct_errors:
            nickname = ""
            try:
                info = page.evaluate(_USER_INFO_JS) or {}
                nickname = str((info.get("me") or {}).get("nickname") or "").strip()
                nickname = "".join(ch for ch in nickname if ch.isprintable())[:30]
            except Exception:
                nickname = ""
            if nickname:
                detail = f"当前登录的抖音账号「{nickname}」暂无会话，请确认账号与登录里登录的是要导出的账号"
            else:
                detail = "当前登录的抖音账号暂无会话，请确认账号与登录里登录的是要导出的抖音账号"
            raise ChatExportError("empty", detail=detail)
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
    if direct_loaded:
        _resolve_direct_peer_names(page, direct_payload, me, users, should_stop, log)
    direct_convs = _normalize_direct_conversations(direct_payload, me, users) if direct_loaded else []
    if direct_loaded:
        direct_groups = sum(1 for item in direct_convs if item.get("isGroup"))
        log(f"  · 直连会话接口解析完成：单聊 {len(direct_convs) - direct_groups}，"
            f"群聊 {direct_groups}")
    if me["uid"]:
        log(f"账号：{me['name']} ({me['uid']})")
    else:
        log("账号：已登录（未能读取昵称，继续导出）")
    begin_stage(log, progress, "获取会话列表")
    convs = direct_convs if direct_convs else _load_all_conversations(page, should_stop, log)
    if not convs:
        raise ChatExportError("empty")
    return {"me": me, "users": users, "convs": convs, "direct_convs": direct_convs}


@contextmanager
def _chat_session(cookie: str, api_js: str, log, progress, should_stop, identity_check,
                  selected_ids=None):
    """Prefer HTTP; only incomplete initialization falls back before any export."""
    cookies = _cookie_list(cookie)
    with DouyinChatHTTP(cookie, user_agent=UA, should_stop=should_stop,
                        identity_check=identity_check) as http:
        try:
            begin_stage(log, progress, "通过 HTTP 读取账号信息")
            me = http.self_info()
            begin_stage(log, progress, "通过 HTTP 获取会话列表")
            payload = http.conversations()
            users = {}
            names_payload = payload
            selected = set(selected_ids or ())
            if selected_ids:
                names_payload = {"list": [item for item in payload["list"] if item["id"] in selected]}
            _resolve_direct_peer_names(http, names_payload, me, users, should_stop, log)
            convs = _normalize_direct_conversations(payload, me, users)
            if not convs:
                raise ChatExportError("empty")
            required = [item for item in convs if not selected or item["id"] in selected]
            if any(not str(item.get("shortId") or "").isdigit()
                   or str(item["shortId"]) == "0" for item in required):
                raise ChatExportError("parse", detail="HTTP 初始化缺少会话分页标识")
            prepared = {"me": me, "users": users, "convs": convs, "direct_convs": convs}
            http.check()
        except ChatExportError as exc:
            if exc.code != "parse":
                raise
            log("  · HTTP 初始化资料不完整，切换无头浏览器补全")
        else:
            log(f"  · HTTP 会话接口解析完成：{len(convs)} 个会话，无需启动浏览器")
            log(f"账号：{me['name']} ({me['uid']})")
            yield http, http, prepared, []
            return
    begin_stage(log, progress, "启动无头浏览器")
    from toolbox.browser import launch as pw_launch
    from toolbox.browser_process import sync_playwright
    with sync_playwright() as pw:
        browser = context = None
        try:
            try:
                browser = pw_launch(pw, headless=True, args=[
                    "--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"])
            except Exception:
                raise ChatExportError("unsupported", detail="当前环境缺少可用的无头浏览器组件") from None
            context = browser.new_context(viewport={"width": 1360, "height": 900},
                                          locale="zh-CN", user_agent=UA)
            context.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
            context.add_cookies(cookies)
            page = context.new_page()
            captured = []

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

            def route_handler(route, request):
                if request.is_navigation_request() and request.resource_type == "document":
                    host = (urlparse(request.url).hostname or "").lower()
                    if not (host == "douyin.com" or host.endswith(".douyin.com")):
                        route.abort()
                        return
                route.continue_()

            page.on("request", on_request)
            page.route("**/*", route_handler)
            prepared = _discover_conversations(page, context, api_js, log, progress, should_stop)
            if identity_check and not identity_check():
                raise ChatExportError("identity")
            yield page, context, prepared, captured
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


def _fetch_message_batch(page, conv_id, short_id, timestamp, max_pages, conv_type, inbox_type):
    if isinstance(page, DouyinChatHTTP):
        return page.fetch_batch(conv_id, short_id, timestamp, max_pages, conv_type, inbox_type)
    try:
        return page.evaluate("""async (args) => {
            return await window.__imApi.fetchBatch(...args);
        }""", [conv_id, short_id, timestamp, max_pages, conv_type, inbox_type]) or {}
    except Exception:
        raise ChatExportError("parse", detail="抖音消息接口调用失败") from None


def fetch_conversations(cookie: str, *, should_stop=None, identity_check=None,
                        log=None, progress=None) -> list[dict]:
    log = log or (lambda _message: None)
    progress = progress or (lambda _done, _total, _label: None)
    api_js = _asset("douyin_im_api.js")
    with _chat_session(cookie, api_js, log, progress, should_stop, identity_check) as session:
        page, _context, prepared, _captured = session
        items = []
        for conv in prepared["convs"]:
            conv_id = str(conv.get("id") or "").strip()
            if conv_id:
                items.append({"id": conv_id,
                    "name": conv.get("nickname") or conv.get("name") or conv_id,
                    "is_group": bool(conv.get("isGroup"))})
        if not items:
            raise ChatExportError("parse", detail="未能读取抖音会话 ID")
        if isinstance(page, DouyinChatHTTP) and page.self_info()["uid"] != prepared["me"]["uid"]:
            raise ChatExportError("identity")
        if identity_check and not identity_check():
            raise ChatExportError("identity")
        log(f"会话数：{len(items)}")
        progress(len(items), len(items), "获取会话列表")
        return items


def localize_profile_voices(out_dir: Path, payload: dict, *, should_stop=None,
                            log=None, progress=None) -> dict:
    """Save voice messages still pointing at remote URLs in an existing payload."""
    log = log or (lambda _message: None)
    progress = progress or (lambda _done, _total, _label: None)
    out_dir = Path(out_dir)
    jobs: list[dict] = []
    for conv in payload.get("convs") or []:
        if not isinstance(conv, dict):
            continue
        for message in conv.get("messages") or []:
            if isinstance(message, dict) and _is_remote_url(message.get("audio")):
                jobs.append(message)
    if not jobs:
        log("语音均已保存在本地，无需导出")
        return {"total": 0, "downloaded": 0, "failed": 0, "remaining": 0}
    log(f"待导出语音：{len(jobs)} 条")
    begin_stage(log, progress, "导出消息语音")
    cache: dict[tuple[str, str], str] = {}
    downloaded = failed = 0
    with SafeHTTP("", hosts=(), suffixes=MEDIA_SUFFIXES, should_stop=should_stop) as http:
        for index, message in enumerate(jobs, 1):
            if should_stop and should_stop():
                raise ChatExportError("cancelled")
            relative = _download_voice(http, out_dir, str(message.get("audio") or ""),
                                       str(message.get("id") or ""), cache, should_stop, log)
            if _is_remote_url(relative):
                failed += 1
            else:
                message["audio"] = relative
                downloaded += 1
            progress(index, len(jobs), "导出消息语音")
    return {"total": len(jobs), "downloaded": downloaded, "failed": failed,
            "remaining": failed}


def export(out_dir: Path, *, cookie: str, mode: str = "incremental", only: str = "",
           only_ids: list[str] | None = None, max_messages: int = 50000,
           remark: str = "", template_path: Path,
           should_stop=None, identity_check=None, log=None, progress=None) -> dict:
    if mode not in ("incremental", "full"):
        raise ChatExportError("input")
    if type(max_messages) is not int or not (0 <= max_messages <= MAX_MESSAGES_PER_CONV):
        raise ChatExportError("input")
    if type(only) is not str or len(only) > 300:
        raise ChatExportError("input")
    selected_ids = normalize_only_ids(only_ids)
    log = log or (lambda _message: None)
    progress = progress or (lambda _done, _total, _label: None)
    out_dir = Path(out_dir)
    platform_meta("douyin")
    api_js = _asset("douyin_im_api.js")
    short_js = _asset("douyin_short_id.js")
    _cookie_list(cookie)
    begin_stage(log, progress, "读取本地历史记录")
    baseline = load_baseline(out_dir, "douyin") if mode != "full" else {}
    previous = {str(item["uid"]): item for item in baseline.get("convs", [])
                if isinstance(item, dict) and item.get("uid") is not None} if baseline else {}
    use_previous = mode != "full" and bool(previous)
    conversations: dict[str, dict] = {}
    exported = 0
    stickers = StickerBatch()
    videos = VideoBatch()
    repaired_total = unresolved_total = preserved_total = 0
    last_error: ChatExportError | None = None

    def check_identity():
        if identity_check and not identity_check():
            raise ChatExportError("identity")

    check_identity()
    with _chat_session(cookie, api_js, log, progress, should_stop, identity_check, selected_ids) as session:
        page, context, prepared, captured = session
        me = prepared["me"]
        users = prepared["users"]
        direct_convs = prepared["direct_convs"]
        convs = prepared["convs"]
        only_names = [p.strip() for p in re.split(r"[,，]", only or "") if p.strip()]
        if selected_ids:
            wanted_ids = set(selected_ids)
            convs = [c for c in convs if str(c.get("id") or "") in wanted_ids]
            found = {str(c.get("id") or "") for c in convs}
            for uid in selected_ids:
                if uid in found:
                    continue
                old = previous.get(uid)
                if not isinstance(old, dict):
                    continue
                is_group = bool(old.get("isGroup")) or ":" not in uid
                old_name = str(old.get("name") or uid)
                convs.append({
                    "id": uid,
                    "name": old_name,
                    "nickname": old_name,
                    "isGroup": is_group,
                    "shortId": uid if is_group else "",
                    "avatar": str(old.get("avatar") or ""),
                    "direct": is_group,
                    "inboxType": 1,
                    "localFallback": True,
                })
                found.add(uid)
            if not convs:
                raise ChatExportError("empty", detail="未找到填写的会话 ID")
        elif only_names:
            if direct_convs:
                wanted = set(only_names)
                convs = [c for c in direct_convs
                         if (c.get("nickname") or c.get("name")) in wanted
                         or c.get("name") in wanted]
                if not convs:
                    raise ChatExportError("empty", detail="未找到填写的会话名称")
            else:
                convs = [{"name": name, "nickname": name, "avatar": ""} for name in only_names]
        if not convs:
            raise ChatExportError("empty")
        log(f"会话数：{len(convs)}；{'增量' if use_previous else '全量'}模式")
        begin_stage(log, progress, "导出会话消息")
        avatar_cache: dict[str, str] = {}
        sender_sec_by_uid: dict[str, str] = {}
        # Only discovery of an unselected browser conversation may be skipped
        # during an incremental run. Never commit a partially read IM response.
        require_all = isinstance(page, DouyinChatHTTP) or mode == "full" or bool(selected_ids or only_names)
        for index, conv in enumerate(convs, 1):
            if should_stop and should_stop():
                raise ChatExportError("cancelled")
            check_identity()
            display = conv.get("nickname") or conv.get("name") or "会话"
            reading_messages = False
            try:
                state = {}
                direct = bool(conv.get("direct"))
                if direct:
                    conv_id = str(conv.get("id") or "")
                    is_group = bool(conv.get("isGroup"))
                    short_id = str(conv.get("shortId") or "")
                    if not conv_id:
                        raise ChatExportError("parse", detail="未能读取当前会话标识")
                    if not short_id:
                        if is_group:
                            tail = conv_id.rsplit(":", 1)[-1]
                            if tail.isdigit():
                                short_id = tail
                        if not short_id:
                            short_id = _read_short_id(page, short_js, conv_id, display) or ""
                    if not short_id:
                        raise ChatExportError("parse", detail="未能获取会话分页标识")
                else:
                    if isinstance(page, DouyinChatHTTP):
                        raise ChatExportError("empty", detail="该会话不在当前平台会话列表中，无法获取更新")
                    if not _find_and_click(page, display, should_stop, str(conv.get("id") or "")):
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
                    is_group = (bool(conv.get("isGroup"))
                                if isinstance(conv.get("isGroup"), bool)
                                else ":" not in conv_id)
                    if is_group:
                        short_id = conv_id
                    else:
                        short_id = conv.get("shortId") or _read_short_id(page, short_js, conv_id, display)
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
                reading_messages = True
                old_conv = previous.get(conv_id) if use_previous else {}
                old = old_conv.get("messages", []) if isinstance(old_conv, dict) else []
                old_name = str(old_conv.get("name") or "") if isinstance(old_conv, dict) else ""
                if old_name and (not display or display == conv_id
                                 or display == str(conv.get("id") or "")
                                 or display.isdigit()):
                    display = old_name
                # Try stored bodies first. Only a targeted incremental export
                # pages past known IDs for missing bodies or sticker images.
                known = {str(m.get("id")) for m in old}
                pending = _pending_history(old, max_messages, stickers, out_dir) if selected_ids else set()
                scanning_history = bool(pending)
                scanned = 0
                fetched: dict[str, dict] = {}
                hidden: set[str] = set()
                cursor_ts, has_more, hit_known = "9999999999999999", True, False
                raw_msgs_seen = False
                # Each incremental HTTP call reads a single 50-message page.
                # 0 表示不设数量上限，一直翻页到没有更多历史或补全项已处理完。
                pages = 1 if use_previous and isinstance(page, DouyinChatHTTP) else 5
                batch_index = 0
                while True:
                    if should_stop and should_stop():
                        raise ChatExportError("cancelled")
                    check_identity()
                    if max_messages > 0 and scanned >= max_messages:
                        break
                    result = _fetch_message_batch(page, conv_id, short_id, cursor_ts, pages,
                        2 if is_group else 1, conv.get("inboxType", 1) if direct else 1)
                    if should_stop and should_stop():
                        raise ChatExportError("cancelled")
                    if not isinstance(result, dict) or not isinstance(result.get("msgs"), list):
                        raise ChatExportError("parse")
                    if result.get("error"):
                        code = result["error"]
                        raise ChatExportError(code if code in ("rate", "auth", "blocked", "network", "limit") else "parse")
                    msgs = result["msgs"]
                    if not msgs:
                        if result.get("hasMore"):
                            raise ChatExportError("parse")
                        break
                    raw_msgs_seen = True
                    before_scan = scanned
                    for message in msgs:
                        if not isinstance(message, dict):
                            continue
                        msg_conv = str(message.get("conv_id") or "")
                        if msg_conv and msg_conv != conv_id:
                            continue
                        msg_id = str(message.get("server_id") or "")
                        if not msg_id:
                            continue
                        if msg_id in hidden and not is_recalled(message):
                            continue
                        if msg_id not in fetched and msg_id not in hidden and (scanning_history or msg_id not in known):
                            if max_messages > 0 and scanned >= max_messages:
                                continue
                            scanned += 1
                        pending.discard(msg_id)
                        if msg_id in known:
                            hit_known = True
                        if msg_id in fetched and is_recalled(fetched[msg_id]):
                            continue
                        if not is_visible(message, envelope=True) and not is_recalled(message):
                            # Explicit JSON denial is distinct from old numeric IM
                            # metadata. Never ingest the denied body itself.
                            if message.get("visible") is False and msg_id in known:
                                fetched[msg_id] = {"server_id": msg_id, "visible": False}
                                continue
                            hidden.add(msg_id)
                            fetched.pop(msg_id, None)
                            continue
                        if msg_id in fetched and not is_recalled(message):
                            earlier = fetched[msg_id]
                            if earlier.get("visible") is False:
                                continue
                            # Prefer a delivered body over an empty duplicate,
                            # keeping any withdrawal of the reference in force.
                            if ((_has_body(earlier) or not _has_body(message))
                                    and not (has_sticker_url(message) and not has_sticker_url(earlier))):
                                if not _hidden_reference(message):
                                    continue
                                message = {**earlier, "_ref_msg": message["_ref_msg"]}
                            elif _hidden_reference(earlier):
                                message = {**message, "_ref_msg": earlier["_ref_msg"]}
                        hidden.discard(msg_id)
                        fetched[msg_id] = message
                        if msg_id in known:
                            continue
                        sec_uid = str(message.get("sender_sec_uid") or "")
                        sender_uid = str(message.get("sender_uid") or "")
                        if sec_uid and sender_uid:
                            sender_sec_by_uid.setdefault(sender_uid, sec_uid)
                    next_ts = str(result.get("nextTs") or cursor_ts)
                    has_more = result.get("hasMore", 0) == 1
                    if scanning_history and batch_index % 20 == 0:
                        progress(scanned, max_messages if max_messages > 0 else 0,
                                 "按消息 ID 补全历史记录")
                    batch_index += 1
                    if ((hit_known and not pending) or not has_more
                            or (max_messages > 0 and scanned >= max_messages)):
                        break
                    if (not re.fullmatch(r"[0-9]{1,20}", next_ts) or int(next_ts) >= int(cursor_ts)
                            or scanned == before_scan):
                        raise ChatExportError("parse", detail="抖音消息分页未前进，已保留原有记录")
                    cursor_ts = next_ts
                if conv.get("localFallback") and not raw_msgs_seen:
                    raise ChatExportError("empty", detail="该会话不在当前平台会话列表中，无法获取更新")
                conv_item = {
                    "uid": conv_id,
                    "name": display,
                    "isGroup": is_group,
                    "avatar": _https(conv.get("avatar") or state.get("avatar") or ""),
                    "messages": [],
                }
                messages, repaired, unresolved, preserved = _merge_history(
                    old, fetched, hidden, conv_item, me, users,
                    max_total=MAX_MESSAGES_PER_CONV if max_messages > 0 else 0)
                stickers.collect(messages, fetched, hidden)
                videos.collect(messages, fetched, out_dir)
                conv_item["messages"] = messages
                repaired_total += repaired
                unresolved_total += unresolved
                preserved_total += preserved
                if repaired:
                    log(f"已补全 {repaired} 条历史消息")
                if preserved:
                    log(f"本次返回内容不完整，已保留 {preserved} 条原有消息")
                if unresolved:
                    log(f"仍有 {unresolved} 条消息仅显示占位，暂未取得可解析的正文")
                conversations[conv_id] = conv_item
                exported += 1
                log(f"[{index}/{len(convs)}] {display} -> +{len(fetched.keys() - known)} 条（共 {len(messages)}）")
            except ChatExportError as exc:
                if require_all or reading_messages or exc.code in (
                        "cancelled", "identity", "auth", "rate", "blocked", "limit"):
                    raise
                last_error = exc
                log(f"  ! 会话导出失败：{exc.public_message()}")
            except Exception:
                if require_all or reading_messages:
                    raise ChatExportError("parse", detail="抖音消息处理失败，原有导出文件未更改") from None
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
                profiles = _fetch_user_profiles_by_secs(page, batch)
                for key, row in profiles.items():
                    if key[0] == "uid":
                        users[key[1]] = row
            except ChatExportError as exc:
                if exc.code in ("cancelled", "identity", "auth", "rate", "blocked", "limit"):
                    raise
                log("  ! 部分群成员资料获取失败，使用成员 UID 占位")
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
                        message["fromName"] = (info_user.get("nickname") or message.get("fromName")
                                               or (f"成员 {sender}" if sender else "系统"))
                        avatar_url = info_user.get("avatar_url") or ""
                        if avatar_url:
                            message["avatar"] = _downscale_avatar(context, out_dir, avatar_url, avatar_cache,
                                                                  should_stop, log)
                else:
                    if sender == me.get("uid"):
                        message["fromName"] = me.get("name") or "我"
                        message["avatar"] = me.get("avatar") or ""
                    else:
                        message["fromName"] = conv_item.get("name") or ""
                        message["avatar"] = conv_item.get("avatar") or ""
                report_avatar()
        begin_stage(log, progress, "下载消息语音")
        voice_jobs = [
            message for conv_item in conversations.values()
            for message in conv_item.get("messages", [])
            if isinstance(message, dict) and _is_remote_url(message.get("audio"))
        ]
        voice_cache: dict[tuple[str, str], str] = {}
        for index, message in enumerate(voice_jobs, 1):
            if should_stop and should_stop():
                raise ChatExportError("cancelled")
            check_identity()
            message["audio"] = _download_voice(
                context, out_dir, str(message.get("audio") or ""),
                str(message.get("id") or ""), voice_cache, should_stop, log)
            if index == len(voice_jobs) or index % 5 == 0:
                progress(index, len(voice_jobs), "下载消息语音")
        if voice_jobs:
            log(f"消息语音：{len(voice_jobs)} 条")
        # Untouched conversations do not participate in this run's media jobs.
        for uid, item in previous.items():
            conversations.setdefault(uid, item)
        if isinstance(page, DouyinChatHTTP) and page.self_info()["uid"] != me["uid"]:
            raise ChatExportError("identity")
        check_identity()
    if not conversations:
        raise ChatExportError("parse", detail="本次没有成功导出任何会话，原有导出文件未更改")
    if videos.jobs:
        with DouyinChatHTTP(cookie, user_agent=UA, should_stop=should_stop,
                            identity_check=identity_check) as media_api:
            videos.download(out_dir, media_api.video_urls, should_stop=should_stop,
                            identity_check=identity_check, log=log, progress=progress)
    stickers.download(out_dir, should_stop, check_identity, log, progress)
    if (stickers.missing and selected_ids and use_previous and max_messages > 0
            and any(len(conversations[uid]["messages"]) > max_messages for uid in selected_ids if uid in conversations)):
        log(f"本轮最多回查最近 {max_messages} 条消息。要补更早的表情，请调高「消息上限」后点击「更新此会话」。")
    begin_stage(log, progress, "写入导出文件")
    if should_stop and should_stop():
        raise ChatExportError("cancelled")
    payload = finish_export(out_dir, template_path, "douyin", me,
                            list(conversations.values()), remark=remark,
                            should_stop=should_stop, identity_check=identity_check,
                            max_messages=MAX_MESSAGES_PER_CONV if max_messages > 0 else 0)
    payload["repaired"] = repaired_total
    payload["unresolved"] = unresolved_total
    payload["preserved"] = preserved_total
    payload["stickers_saved"] = stickers.saved
    payload["stickers_missing"] = stickers.missing
    payload["videos_saved"] = videos.saved
    payload["videos_missing"] = videos.missing
    return payload
