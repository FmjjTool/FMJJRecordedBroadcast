"""Offline conversation documents (Qt-free L3).

This module owns the derived v1 PDF/TXT/CSV files in chat_export/<platform>.
The primary store owns order and deduplication. One export preserves each
selected row, creates a new file and never replaces or prunes older copies.
Only the desktop renderer paints PDF pages from public rows and RGBA pixels.
"""

from __future__ import annotations

import csv
import os
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from io import TextIOWrapper
from pathlib import Path

from . import chat_export_store as store
from .chat_export_common import ChatExportError, legacy_conversation_avatars, normalize_avatar_rel, platform_name
from .chat_export_douyin_source import (
    SOURCE, STICKER_FILE, contains_private_text, decode_body, is_recalled, is_visible,
    recalled_message, unavailable_message,
)
from .output_privacy import clean_text

_VERSION = 1
_MAX_BYTES = 512 * 1024 * 1024
_MAX_DECODES = 2000
_IMAGE = re.compile(r"images/[A-Za-z0-9_-]{1,200}\.(?:jpg|jpeg|png|gif|webp)", re.I)
# Some Douyin and Taobao downloads use a 24-character hex stem and a CDN
# extension (e.g. .image). Actual image formats are checked by the worker.
_AVATAR = re.compile(r"avatars/(?:[\w-]{1,220}\.(?:jpg|jpeg|png|gif|webp)|[0-9a-f]{24}\.[a-z0-9]{1,5})", re.I)
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
_FORMULA = re.compile(r"^[\s\ufeff\u200b-\u200f\u2060]*[=+\-@＝＋－＠]")


@dataclass(frozen=True)
class Document:
    platform: str
    title: str
    total: int
    scope: str
    created: str
    version: int = _VERSION


@dataclass(frozen=True, slots=True)
class Row:
    when: str
    sender: str
    text: str
    status: str
    images: tuple[dict, ...]
    skipped: int = 0
    mine: bool = False
    avatar: dict | None = None


def _date_range(start, end):
    if start is None and end is None:
        return None, None, "本机全部消息"
    if (type(start) is not date or type(end) is not date or start > end
            or start.year < 1970 or end.year > 9998):
        raise ChatExportError("input", detail="请选择有效的起止日期")
    # Local midnights match the viewer, including days with a changed UTC offset.
    first = datetime.combine(start, datetime.min.time())
    after = datetime.combine(end + timedelta(days=1), datetime.min.time())
    try:
        return max(1, int(first.timestamp()) * 1000), int(after.timestamp()) * 1000, f"{start} 至 {end}"
    except (ValueError, OverflowError, OSError):
        raise ChatExportError("input", detail="系统不支持该日期，请调整日期范围") from None


def _text(value) -> str:
    if not isinstance(value, str):
        return ""
    value = clean_text(value)
    if contains_private_text(value):
        return "[已隐藏敏感信息]"
    return _CONTROLS.sub("", value).replace("\r\n", "\n").replace("\r", "\n")


def _name(value) -> str:
    return " ".join(_text(value).split())


def _restricted(item):
    if is_recalled(item):
        return recalled_message
    if not is_visible(item):
        return unavailable_message
    for key in ("content_json", "content", "refmsg_content"):
        body = decode_body(item.get(key))
        if isinstance(body, dict) and not is_visible(body):
            return unavailable_message
    return None


def _douyin_rows(messages, check):
    """Honor restrictions even on old rows with a stale cached quote/body."""
    from platforms.chat_export_douyin import local_message

    def unavailable_ids():
        # Only pay for the additional read when there is a linked quotation.
        for item in messages(entire_conversation=True):
            check()
            source = item.get(SOURCE)
            if (is_recalled(item) or not is_visible(item) or item.get("text") == "[消息不可见]"
                    or (isinstance(source, dict) and _restricted(source))):
                yield str(item.get("id") or "")

    unavailable = None
    for message in messages():
        check()
        source = message.get(SOURCE)
        if isinstance(source, dict):
            restricted = _restricted(source)
            if restricted:
                yield restricted(message)
                continue
            ref = source.get("_ref_msg")
            if isinstance(ref, dict):
                ref_id = str(ref.get("server_id") or "")
                if ref_id and unavailable is None:
                    unavailable = set(unavailable_ids())
                if _restricted(ref) or (ref_id and ref_id in unavailable):
                    # Rebuild the reply from its own body. A quote can itself
                    # contain line breaks so splitting cached text is unsafe.
                    message[SOURCE] = {k: v for k, v in source.items() if k != "_ref_msg"}
                    message["text"] = "[消息内容缺失]"
        yield local_message(message)


def _thumbnails(out_dir: Path, check, *, avatars=False):
    from .image_safety import ImageSafetyError, image_raster

    attempts = 0

    def load(relative):
        nonlocal attempts
        if attempts >= _MAX_DECODES:
            return None
        attempts += 1
        try:
            return image_raster(out_dir / relative, max_bytes=8 * 1024 * 1024,
                                max_pixels=16_000_000, max_side=4096, max_frames=256,
                                max_total_pixels=64_000_000, side=96 if avatars else 256, auto_orient=True,
                                allowed_formats=("JPEG", "PNG", "GIF", "WEBP"),
                                timeout=5, check=check)
        except ImageSafetyError as exc:
            check()
            if exc.reason in ("cleanup", "protocol"):
                raise ChatExportError("storage", detail="图片校验中断，请关闭图片选项后重试") from None
            return None

    if not avatars:
        return lru_cache(maxsize=128)(load)

    # Keep all attempted portraits, even failures. Once the independent
    # budget is exhausted, new paths must not evict a known sender's image.
    portraits = {}

    def portrait(relative):
        if relative not in portraits and attempts < _MAX_DECODES:
            portraits[relative] = load(relative)
        return portraits.get(relative)

    return portrait


def _mine(message, me_uid):
    direction = message.get("direction")
    return direction == "outgoing" or (
        direction != "incoming" and bool(me_uid) and str(message.get("from")) == me_uid)


def _avatars(out_dir, platform, conv, me_uid, messages, check):
    """Resolve portraits for this export only. Never give the renderer paths."""
    decode = _thumbnails(out_dir, check, avatars=True)
    group = conv["is_group"]
    legacy = legacy_conversation_avatars(platform, conv)
    group_icons = {s.casefold() for s in (normalize_avatar_rel(conv["avatar"]), *legacy)} if group else set()

    def local(value):
        rel = normalize_avatar_rel(value) if isinstance(value, str) else ""
        return rel if rel and rel.casefold() not in group_icons and _AVATAR.fullmatch(rel) else ""

    def member(item):
        sender = item.get("from")
        name = item.get("fromName")
        sender = str(sender) if type(sender) in (str, int) and sender else ""
        name = name if isinstance(name, str) and len(name) <= 256 else ""
        return (sender, name) if len(sender) <= 256 else ("", "")

    owner = local(conv["owner_avatar"])
    peer_files = tuple(filter(None, map(local, (conv["avatar"], *legacy))))

    @lru_cache(maxsize=1)
    def index():
        # A filtered export may need a portrait saved on another day. Scan
        # only this conversation, and only when a row needs a fallback.
        counts = defaultdict(Counter)
        names = {}
        for item in messages(entire_conversation=True):
            check()
            if is_recalled(item) or not is_visible(item) or item.get("text") == "[消息不可见]":
                continue
            source = item.get(SOURCE)
            if isinstance(source, dict) and _restricted(source):
                continue
            mine = _mine(item, me_uid)
            sender, name = member(item) if group and not mine else ("", "")
            if sender and name and names.setdefault(name, sender) != sender:
                names[name] = None  # different people with the same name
            rel = local(item.get("avatar"))
            if not rel:
                continue
            if mine or not group:
                counts[mine][rel] += 1
            elif sender:
                counts["id", sender][rel] += 1
            elif name:
                counts["name", name][rel] += 1
        return counts, names

    @lru_cache(maxsize=4096)
    def best(key):
        counts, _ = index()
        candidates = counts.get(key)
        if not candidates:
            return None
        # A display name alone cannot disambiguate multiple unassigned photos.
        if isinstance(key, tuple) and key[0] == "name" and len(candidates) != 1:
            return None
        for rel, _ in candidates.most_common():
            check()
            if pixels := decode(rel):
                return pixels
        return None

    def resolve(message, mine):
        rel = local(message.get("avatar"))
        if rel and (pixels := decode(rel)):
            return pixels
        if mine:
            return (decode(owner) if owner else None) or best(True)
        if not group:
            for rel in peer_files:
                if pixels := decode(rel):
                    return pixels
            return best(False)

        _, names = index()
        sender, name = member(message)
        if sender and (pixels := best(("id", sender))):
            return pixels
        if not name or names.get(name, "") is None:
            return None
        if not sender and name in names and (pixels := best(("id", names[name]))):
            return pixels
        return best(("name", name))

    return resolve


def _row(message, me_uid, fallback, thumbnail, avatar_for=None):
    try:
        ts = message["ts"]
        when = datetime.fromtimestamp(ts / 1000).isoformat(" ", "seconds") if ts else ""
    except (OSError, OverflowError, ValueError):
        when = ""
    mine = _mine(message, me_uid)
    sender = "我" if mine else _name(message.get("fromName")) or fallback
    if is_recalled(message):
        return Row(when, sender, "[消息已撤回]", "", (), mine=mine)
    if not is_visible(message) or message.get("text") == "[消息不可见]":
        return Row(when, sender, "[消息不可见]", "", (), mine=mine)
    text = _text(message.get("text"))
    status = message.get("readStatus")
    status = status if status in ("已读", "未读") else ""
    pics = message.get("pics")
    pictures = [p for p in pics if isinstance(p, str) and p] if isinstance(pics, list) else []
    images = []
    if thumbnail:
        for path in pictures[:6]:
            if STICKER_FILE.fullmatch(path) or _IMAGE.fullmatch(path):
                pixels = thumbnail(path)
                if pixels:
                    images.append(pixels)
    labels = []
    missing = len(pictures) - len(images)
    if missing and (missing > 1 or text.strip() not in ("[图片]", "[表情]", "[表情包]")):
        labels.append("[图片]" if missing == 1 else f"[图片 × {missing}]")
    for key, label in (("audio", "语音"), ("video", "视频")):
        if message.get(key) and not text.startswith("[" + label):
            labels.append(f"[{label}]")
    if labels:
        text += ("\n" if text else "") + " ".join(labels)
    if not text.strip() and not images:
        text = "[非文本消息]"
    avatar = avatar_for(message, mine) if avatar_for else None
    return Row(when, sender, text, status, tuple(images), missing, mine=mine, avatar=avatar)


def _csv_cell(value: str) -> str:
    # Keep user strings literal when opened in Excel/WPS, even after trimming.
    if _FORMULA.match(value):
        return "'" + value
    return value


def _write_text(stream, file_format, info, rows):
    output = TextIOWrapper(stream, encoding="utf-8-sig", newline="")
    try:
        if file_format == "csv":
            writer = csv.writer(output, quoting=csv.QUOTE_ALL)
            writer.writerow(("时间", "发送者", "正文", "已读状态", "平台", "会话", "格式版本"))
            for row in rows:
                writer.writerow((_csv_cell(row.when), _csv_cell(row.sender), _csv_cell(row.text),
                                 row.status, info.platform, _csv_cell(info.title), info.version))
        else:
            output.write(f"{info.platform}聊天记录 · {info.title}\r\n"
                         f"{info.scope} · 共 {info.total} 条 · 导出于 {info.created} · v{info.version}\r\n\r\n")
            for row in rows:
                status = f" · {row.status}" if row.status else ""
                output.write(f"{row.when or '时间未知'}  {row.sender}{status}\r\n")
                output.write(row.text.replace("\n", "\r\n") + "\r\n\r\n")
    finally:
        output.detach()


def write_document(directory, platform, conv_uid, file_format, *, start, end, include_images,
                   expected_owner, pdf_renderer, progress, cancel_event):
    """Called with the platform output lock held and its registered directory."""
    if (file_format not in ("pdf", "txt", "csv") or type(file_format) is not str
            or type(include_images) is not bool or (include_images and file_format != "pdf")):
        raise ChatExportError("input", detail="请选择支持的文件格式和图片选项")
    if file_format == "pdf" and not callable(pdf_renderer):
        raise ChatExportError("unsupported", detail="请在桌面聊天记录页导出 PDF")
    first, after, scope = _date_range(start, end)
    now = datetime.now(timezone(timedelta(hours=8)))
    done = embedded = skipped = with_avatar = 0
    deadline = time.monotonic() + 3600

    def check():
        if cancel_event is not None and cancel_event.is_set():
            raise ChatExportError("cancelled", detail=f"已处理 {done} 条，未生成文件")
        if time.monotonic() >= deadline:
            raise ChatExportError("limit", detail="导出时间过长，请缩小日期范围或关闭图片后重试")

    check()
    thumbnail = _thumbnails(directory.path, check) if include_images else None
    with store.document_messages(directory, platform, conv_uid, start_ms=first, end_ms=after) as snapshot:
        conv, me_uid, total, messages = snapshot
        if expected_owner is not None and expected_owner != me_uid:
            raise ChatExportError("storage", detail="本机记录所属账号已变化，请刷新记录后重新选择会话")
        if not total:
            raise ChatExportError("empty", detail="请调整日期范围或更新此会话后重试")
        title = _name(conv["name"]) or "未命名会话"
        info = Document(platform_name(platform), title, total, scope, now.strftime("%Y-%m-%d %H:%M 北京时间"))
        fallback = "群成员" if conv["is_group"] else title
        label = f"导出 {file_format.upper()}"
        if progress:
            progress(0, total, label)
        avatar_for = _avatars(directory.path, platform, conv, me_uid, messages, check) if include_images else None

        def rows(stream):
            nonlocal done, embedded, skipped, with_avatar
            last = time.monotonic()
            source = _douyin_rows(messages, check) if platform == "douyin" else messages()
            for message in source:
                check()
                row = _row(message, me_uid, fallback, thumbnail, avatar_for)
                yield row
                done += 1
                if include_images:
                    with_avatar += row.avatar is not None
                    embedded += len(row.images)
                    skipped += row.skipped
                if progress and (done == total or time.monotonic() - last >= 0.2):
                    progress(done, total, label)
                    last = time.monotonic()
                if done % 256 == 0 and stream.tell() > _MAX_BYTES:
                    raise ChatExportError("limit", detail="文件过大，请缩小日期范围后重试")

        safe = re.sub(r'[/\\:*?"<>|]', "_", title)[:48].strip(" .") or "会话"
        stem = f"{info.platform}聊天记录_{safe}_{now:%Y%m%d_%H%M%S}"
        with directory.temporary() as temp:
            with open(temp.path, "r+b") as stream:
                if file_format == "pdf":
                    pdf_renderer(stream.fileno(), info, rows(stream), check)
                else:
                    _write_text(stream, file_format, info, rows(stream))
                check()
                stream.flush()
                size = os.fstat(stream.fileno()).st_size
                if size > _MAX_BYTES:
                    raise ChatExportError("limit", detail="文件过大，请缩小日期范围后重试")
                if done != total or not size:
                    raise ChatExportError("storage", detail="会话文件不完整，请重试")
                if file_format == "pdf":
                    stream.seek(0)
                    if stream.read(5) != b"%PDF-":
                        raise ChatExportError("storage", detail="PDF 格式无效，请重新导出")
                    stream.seek(max(0, size - 64))
                    if not stream.read().rstrip().endswith(b"%%EOF"):
                        raise ChatExportError("storage", detail="PDF 写入不完整，请检查剩余空间后重试")
                os.fsync(stream.fileno())
            for index in range(1, 101):
                check()
                suffix = "" if index == 1 else f"_{index}"
                filename = f"{stem}{suffix}.{file_format}"
                try:
                    temp.publish(filename)
                    break
                except FileExistsError:
                    continue
            else:
                raise ChatExportError("storage", detail="同名文件过多，请稍后重试")
    result = {"filename": filename, "total": done, "embedded": embedded, "skipped": skipped}
    if include_images:
        result["with_avatar"] = with_avatar
    return result
