"""Weibo chat exporter using the unified account cookie over HTTPS (no browser)."""

from __future__ import annotations

import email.utils
import io
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlencode

from toolbox.chat_export_common import (
    ChatExportError,
    MAX_MESSAGES_PER_CONV,
    atomic_write_bytes,
    begin_stage,
    finish_export,
    load_baseline,
    merge_messages_by_id,
    message_direction,
    normalize_only_ids,
    platform_meta,
    safe_name,
)
from toolbox.utils import find_ffmpeg_exe
from .chat_export_http import MediaStore, SafeHTTP

API_HOST = "api.weibo.com"
API_BASE = "https://api.weibo.com"
MEDIA_HOST = "upload.api.weibo.com"
HEADERS = {
    "Referer": "https://api.weibo.com/chat",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "X-Requested-With": "XMLHttpRequest",
}
ALLOWED_PATHS = {
    "/webim/query_primary_info.json",
    "/webim/2/direct_messages/contacts.json",
    "/webim/groupchat/query_messages.json",
    "/webim/2/direct_messages/conversation.json",
    "/webim/2/direct_messages/show_batch.json",
}
_AUTH_CODES = {21301, 21315, 21327, 21332, 21326, 10006}
_AUTH_HINTS = ("登录", "login", "cookie", "passport", "auth")
_RATE_CODES = {10016, 10017, 10023}
_RATE_HINTS = ("频繁", "频率", "过多", "限流", "rate", "quota", "too many")


def _pause(seconds: float, should_stop) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if should_stop and should_stop():
            raise ChatExportError("cancelled")
        time.sleep(min(0.05, max(0.0, end - time.monotonic())))


def _check_payload(value: dict, stage: str) -> dict:
    if not isinstance(value, dict):
        raise ChatExportError("parse", stage=stage)
    if value.get("error_code") not in (None, 0, "0") or value.get("errno") not in (None, 0, "0", 100000, "100000"):
        code = value.get("error_code") or value.get("errno")
        try:
            code_int = int(code)
        except (TypeError, ValueError):
            code_int = None
        text = str(value.get("error") or value.get("msg") or "").lower()
        if code_int in _AUTH_CODES or any(hint in text for hint in _AUTH_HINTS):
            raise ChatExportError("auth", stage=stage)
        if code_int in _RATE_CODES or any(hint in text for hint in _RATE_HINTS):
            raise ChatExportError("rate", stage=stage)
        raise ChatExportError("parse", stage=stage)
    return value


def _api(http: SafeHTTP, path: str, parameters: dict | None = None, *, log=None) -> dict:
    if path not in ALLOWED_PATHS:
        raise ChatExportError("input")
    values = {"source": "209678993", "t": int(time.time() * 1000)}
    if parameters:
        values.update(parameters)
    last_error: ChatExportError | None = None
    for attempt in range(3):
        try:
            value = http.get_json(API_BASE + path, params=values, headers=HEADERS, stage=path)
            return _check_payload(value, path)
        except ChatExportError as exc:
            if exc.code not in ("rate", "network") or attempt == 2:
                raise
            last_error = exc
            delay = 1.5 * (attempt + 1)
            if log:
                reason = "请求受限" if exc.code == "rate" else "网络异常"
                log(f"  ! {reason}，{delay:.1f} 秒后重试（第 {attempt + 1}/3 次）")
            _pause(delay, http.should_stop)
    raise last_error or ChatExportError("network")


def _show_batch(http: SafeHTTP, dmids: str) -> list:
    path = "/webim/2/direct_messages/show_batch.json"
    values = {"source": "209678993", "t": int(time.time() * 1000),
              "is_complete": 1, "is_encoded": 0, "dmids": dmids}
    value = http.get_json(API_BASE + path, params=values, headers=HEADERS, stage=path)
    if isinstance(value, list):
        return value
    payload = _check_payload(value, path)
    for key in ("messages", "direct_messages", "dm_list", "list", "data"):
        if isinstance(payload.get(key), list):
            return payload[key]
    return []


def _identity(http: SafeHTTP) -> dict:
    profile = _api(http, "/webim/query_primary_info.json").get("profile") or {}
    if not isinstance(profile, dict) or not profile.get("id"):
        raise ChatExportError("auth", stage="identity")
    return {
        "uid": str(profile["id"]),
        "name": profile.get("screen_name") or "",
        "avatar": profile.get("profile_image_url") or profile.get("avatar_large") or "",
    }


def _contacts(http: SafeHTTP, *, log=None) -> list[dict]:
    payload = _api(http, "/webim/2/direct_messages/contacts.json", {
        "special_source": 3, "add_virtual_user": "3,4", "is_include_group": 1,
        "need_back": "0,0", "is_include_folder": 1, "count": 200,
    }, log=log)
    return [item for item in payload.get("contacts") or []
            if isinstance(item, dict) and isinstance(item.get("user"), dict) and item["user"].get("id")]


def fetch_conversations(cookie: str, *, should_stop=None, identity_check=None,
                        log=None, progress=None) -> list[dict]:
    log = log or (lambda _message: None)
    progress = progress or (lambda _done, _total, _label: None)
    with SafeHTTP(cookie, hosts=(API_HOST, MEDIA_HOST),
                  suffixes=("sinaimg.cn",), cookie_hosts=(API_HOST, MEDIA_HOST),
                  should_stop=should_stop, identity_check=identity_check) as http:
        http.check()
        begin_stage(log, progress, "读取账号信息")
        me = _identity(http)
        log(f"账号：{me['name']} ({me['uid']})")
        begin_stage(log, progress, "获取会话列表")
        contacts = _contacts(http, log=log)
        items = []
        for contact in contacts:
            user = contact["user"]
            uid = str(user["id"])
            group = user.get("type") == 2 or user.get("group_type") == 1
            items.append({
                "id": uid,
                "name": user.get("remark") or user.get("name") or uid,
                "is_group": group,
            })
        log(f"会话数：{len(items)}")
        progress(len(items), len(items), "获取会话列表")
        return items


def _timestamp(value) -> int:
    try:
        return int(email.utils.parsedate_to_datetime(str(value or "")).timestamp() * 1000)
    except (ValueError, TypeError, OverflowError):
        return 0


def normalize(message: dict, group: bool, me_uid: str = "") -> dict:
    sender = message.get("from_user") if group else message.get("sender")
    sender = sender or {}
    sender_uid = str(message.get("from_uid" if group else "sender_id") or "")
    try:
        ts = (int(message.get("time") or 0) * 1000) if group else _timestamp(message.get("created_at"))
    except (TypeError, ValueError):
        ts = 0
    return {
        "id": str(message.get("id")),
        "text": (message.get("content") if group else message.get("text")) or "",
        "ts": ts,
        "from": sender_uid,
        "direction": message_direction(sender_uid, me_uid),
        "fromName": (sender.get("screen_name") if group
                     else (message.get("sender_screen_name") or sender.get("screen_name"))) or "",
        "avatar": sender.get("profile_image_url") or sender.get("avatar_large") or "",
        "media": message.get("media_type") or 0,
        "fids": message.get("att_ids") or [],
        "recall": message.get("recall_status") or 0,
        "large": not group and message.get("isLargeDm") is True,
    }


def _media_ext(content_type: str, fallback: str) -> str:
    table = {
        "image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp",
        "image/heic": "heic", "image/heif": "heif",
        "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/mp4": "m4a", "audio/amr": "amr",
        "audio/aac": "aac", "audio/ogg": "ogg",
        "video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm",
    }
    return table.get((content_type or "").split(";", 1)[0].strip().lower(), fallback)


def _convert_audio(out_dir: Path, relative: str) -> str:
    if not relative or relative.lower().endswith(".mp3"):
        return relative
    source = (Path(out_dir) / relative).resolve()
    if Path(out_dir).resolve() not in source.parents or not source.is_file():
        return relative
    ffmpeg = find_ffmpeg_exe(strict=False)
    if not ffmpeg:
        return relative
    target_rel = str(Path(relative).with_suffix(".mp3")).replace("\\", "/")
    target = (Path(out_dir) / target_rel).resolve()
    if Path(out_dir).resolve() not in target.parents:
        return relative
    try:
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", str(source),
             "-codec:a", "libmp3lame", "-q:a", "5", str(target)],
            capture_output=True, check=True, timeout=90,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        return target_rel if target.is_file() else relative
    except (OSError, subprocess.SubprocessError):
        return relative


def _maybe_convert_heic(out_dir: Path, relative: str, safe: str) -> str:
    if not relative:
        return relative
    try:
        body = (Path(out_dir) / relative).read_bytes()
    except OSError:
        return relative
    if not (b"ftypheic" in body[4:20] or b"ftypheif" in body[4:20]):
        return relative
    try:
        from PIL import Image
        from pillow_heif import register_heif_opener
        register_heif_opener()
        with Image.open(io.BytesIO(body)) as image:
            output = io.BytesIO()
            image.convert("RGB").save(output, format="JPEG")
        target = f"images/{safe}.jpg"
        atomic_write_bytes(Path(out_dir) / target, output.getvalue())
        return target
    except (ImportError, OSError, ValueError):
        return relative


def _localize(http: SafeHTTP, out_dir: Path, convs: list[dict], me: dict, *,
              log, progress) -> str:
    store = MediaStore(http, out_dir, headers={"Referer": "https://api.weibo.com/chat"},
                       warn=lambda msg: log(f"  ! {msg}"))
    jobs = {}
    for conv in convs:
        for message in conv.get("messages", []):
            kind = "audio" if message.get("media") == 4 else "video" if message.get("media") == 10 else "image"
            for fid in message.get("fids") or []:
                jobs[(kind, str(fid))] = None
    if jobs:
        log(f"待处理媒体：{len(jobs)}")
    begin_stage(log, progress, "下载图片、语音与视频")
    media: dict[tuple, str] = {}
    remote: dict[tuple, str] = {}
    total = len(jobs)
    for index, (kind, fid) in enumerate(jobs, 1):
        http.check()
        safe = safe_name(fid)
        if kind == "image":
            url = f"https://{MEDIA_HOST}/2/mss/msget_thumbnail?" + urlencode({
                "fid": fid, "high": 600, "width": 600, "size": "600,600",
                "source": "209678993", "imageType": "origin",
            })
            remote[(kind, fid)] = url
            relative = store.download(url, f"images/{safe}",
                                      extensions=("jpg", "png", "gif", "webp", "heic", "heif"))
            if relative:
                relative = _maybe_convert_heic(out_dir, relative, safe)
            media[(kind, fid)] = relative
        else:
            url = f"https://{MEDIA_HOST}/2/mss/msget?" + urlencode({"source": "209678993", "fid": fid})
            remote[(kind, fid)] = url
            folder, extensions = (("videos", ("mp4", "mov", "webm")) if kind == "video"
                                  else ("audio", ("amr", "mp3", "m4a", "aac", "ogg")))
            relative = store.download(url, f"{folder}/{safe}", extensions=extensions)
            media[(kind, fid)] = relative
            if kind == "audio" and relative:
                media[("raw", fid)] = relative
                media[("audio", fid)] = _convert_audio(out_dir, relative)
        if progress and total and (index == total or index % 5 == 0):
            progress(index, total, "下载图片、语音与视频")
        if index < total:
            _pause(0.03, http.should_stop)
    begin_stage(log, progress, "下载账号、会话与消息头像")
    avatar_total = 1 + len(convs) + sum(len(conv.get("messages", [])) for conv in convs)
    avatar_done = 0

    def report_avatar():
        nonlocal avatar_done
        avatar_done += 1
        if progress and avatar_total and (avatar_done == avatar_total or avatar_done % 10 == 0):
            progress(avatar_done, avatar_total, "下载账号、会话与消息头像")

    me_avatar = store.image(me.get("avatar") or "", "avatars") or (me.get("avatar") or "")
    report_avatar()
    for conv in convs:
        avatar = conv.get("avatar") or ""
        if not str(avatar).startswith("avatars/"):
            conv["avatar"] = store.image(avatar, "avatars") or avatar
        report_avatar()
        for message in conv.get("messages", []):
            fids = [str(fid) for fid in message.get("fids") or []]
            if fids:
                if message.get("media") == 4:
                    message["audio"] = (media.get(("audio", fids[0])) or remote.get(("audio", fids[0]))
                                        or message.get("audio") or "")
                    message["audioRaw"] = (media.get(("raw", fids[0]))
                                           or message.get("audioRaw") or "")
                elif message.get("media") == 10:
                    message["video"] = (media.get(("video", fids[0])) or remote.get(("video", fids[0]))
                                        or message.get("video") or "")
                else:
                    localized = [media.get(("image", fid)) for fid in fids if media.get(("image", fid))]
                    fallback = [remote[("image", fid)] for fid in fids
                                if not media.get(("image", fid)) and ("image", fid) in remote]
                    message["pics"] = localized + fallback or message.get("pics") or []
            message.setdefault("pics", [])
            avatar = message.get("avatar") or ""
            if not str(avatar).startswith("avatars/"):
                message["avatar"] = store.image(avatar, "avatars") or avatar
            report_avatar()
            complete = (bool(media.get(("audio", fids[0]))) if message.get("media") == 4 and fids else
                        bool(media.get(("video", fids[0]))) if message.get("media") == 10 and fids else
                        all(media.get(("image", fid)) for fid in fids))
            if fids and complete:
                message.pop("fids", None)
            if not message.get("large"):
                message.pop("large", None)
    return me_avatar


def export(out_dir: Path, *, cookie: str, mode: str = "incremental", max_dm: int = MAX_MESSAGES_PER_CONV,
           max_group: int = 3000, only_uid: str = "", only_ids: list[str] | None = None,
           remark: str = "", template_path: Path,
           should_stop=None, identity_check=None, log=None, progress=None) -> dict:
    meta = platform_meta("weibo")
    log = log or (lambda _message: None)
    progress = progress or (lambda _done, _total, _label: None)
    if mode not in ("incremental", "full"):
        raise ChatExportError("input")
    if type(max_dm) is not int or type(max_group) is not int or not (1 <= max_dm <= MAX_MESSAGES_PER_CONV) \
            or not (1 <= max_group <= MAX_MESSAGES_PER_CONV):
        raise ChatExportError("input")
    wanted = normalize_only_ids(only_ids, legacy=only_uid)
    if any(not re.fullmatch(r"-?\d{1,32}", item) for item in wanted):
        raise ChatExportError("input", detail="微博会话 ID 只能填写数字")
    out_dir = Path(out_dir)
    with SafeHTTP(cookie, hosts=(API_HOST, MEDIA_HOST),
                  suffixes=("sinaimg.cn",), cookie_hosts=(API_HOST, MEDIA_HOST),
                  should_stop=should_stop, identity_check=identity_check) as http:
        http.check()
        begin_stage(log, progress, "读取账号信息")
        me = _identity(http)
        log(f"账号：{me['name']} ({me['uid']})")
        begin_stage(log, progress, "获取会话列表")
        contacts = _contacts(http, log=log)
        begin_stage(log, progress, "读取本地历史记录")
        baseline = load_baseline(out_dir, "weibo")
        previous = {str(item["uid"]): item for item in baseline.get("convs", [])
                    if isinstance(item, dict) and item.get("uid") is not None} if baseline else {}
        if wanted:
            wanted_set = set(wanted)
            contacts = [item for item in contacts if str(item["user"]["id"]) in wanted_set]
            found = {str(item["user"]["id"]) for item in contacts}
            for uid in wanted:
                if uid in found:
                    continue
                old = previous.get(uid)
                if isinstance(old, dict):
                    contacts.append({"user": {
                        "id": uid,
                        "name": old.get("name") or uid,
                        "type": 2 if old.get("isGroup") else 0,
                        "avatar_large": old.get("avatar") or "",
                        "profile_image_url": old.get("avatar") or "",
                    }})
            if not contacts:
                raise ChatExportError("input", detail="未找到填写的会话 ID")
        incremental = mode != "full"
        use_previous = incremental and bool(previous)
        log(f"会话数：{len(contacts)}；{'增量' if use_previous else '全量'}模式")
        begin_stage(log, progress, "导出会话消息")
        total_convs = len(contacts)
        if total_convs:
            progress(0, total_convs, "导出会话消息：准备读取会话")
        convs = []
        skipped_error = None
        for index, contact in enumerate(contacts, 1):
            http.check()
            user = contact["user"]
            uid = str(user["id"])
            group = user.get("type") == 2 or user.get("group_type") == 1
            name = user.get("remark") or user.get("name") or uid
            kind = "群聊" if group else "私信"
            log(f"[{index}/{total_convs}] 开始：{name}（{kind}）")
            progress(index - 1, total_convs, f"导出会话消息：{name} 准备读取")
            old = previous.get(uid, {}).get("messages", []) if use_previous else []
            known = {str(message.get("id")) for message in old if isinstance(message, dict)}
            seen = set(known)
            messages, cursor, hit = [], "0", False
            limit = max_group if group else max_dm
            pages = 0
            try:
                while len(messages) < limit:
                    pages += 1
                    http.check()
                    progress(index - 1, total_convs,
                             f"导出会话消息：{name} 第 {pages} 页（已取 {len(messages)} 条）")
                    if group:
                        data = _api(http, "/webim/groupchat/query_messages.json", {
                            "convert_emoji": 1, "query_sender": 1, "count": 20, "id": uid, "max_mid": cursor,
                        }, log=log)
                    else:
                        data = _api(http, "/webim/2/direct_messages/conversation.json", {
                            "convert_emoji": 1, "count": 100, "max_id": cursor, "uid": uid,
                            "is_include_group": 0, "from_contacts": 1,
                        }, log=log)
                    items = data.get("messages" if group else "direct_messages") or []
                    if not isinstance(items, list) or not items:
                        break
                    new_ids = []
                    for message in items:
                        if not isinstance(message, dict):
                            continue
                        mid = str(message.get("id") or "")
                        if not mid:
                            continue
                        if mid in known:
                            hit = True
                            continue
                        if mid in seen:
                            continue
                        if len(messages) >= limit:
                            break
                        messages.append(normalize(message, group, me["uid"]))
                        seen.add(mid)
                        new_ids.append(mid)
                    if pages == 1 or pages % 5 == 0:
                        log(f"  [{index}/{total_convs}] {name}：第 {pages} 页，已取 {len(messages)} 条")
                    progress(index - 1, total_convs,
                             f"导出会话消息：{name} 第 {pages} 页（已取 {len(messages)} 条）")
                    if len(messages) >= limit:
                        break
                    # 群聊与私信接口的排序方向不同；下一页应使用本页新增消息里
                    # 最旧（数值最小）的 ID 作为 max_mid / max_id 游标。
                    numeric = [int(mid) for mid in new_ids if mid.isdigit()]
                    if numeric:
                        next_cursor = str(min(numeric))
                    else:
                        last = items[-1] if isinstance(items[-1], dict) else {}
                        next_cursor = str(last.get("id") or "0")
                    if hit or not new_ids or next_cursor == cursor or next_cursor == "0":
                        break
                    if (cursor.isdigit() and cursor != "0" and next_cursor.isdigit()
                            and int(next_cursor) >= int(cursor)):
                        break
                    cursor = next_cursor
                    _pause(0.35, should_stop)
            except ChatExportError as exc:
                if exc.code != "parse":
                    raise
                skipped_error = exc
                old_conv = previous.get(uid)
                if isinstance(old_conv, dict):
                    kept = dict(old_conv)
                    kept.update({"uid": uid, "name": name, "isGroup": group})
                    convs.append(kept)
                log(f"  ! [{index}/{total_convs}] {name} 返回结构异常，已跳过（第 {pages} 页）")
                progress(index, total_convs, f"导出会话消息：{name} 已跳过")
                continue
            merged = merge_messages_by_id(messages, old)
            convs.append({
                "uid": uid, "name": name, "isGroup": group,
                "avatar": user.get("profile_image_url") or user.get("avatar_large") or "",
                "messages": merged,
            })
            log(f"[{index}/{total_convs}] {name} -> +{len(messages)} 条（共 {len(merged)}）")
            progress(index, total_convs, f"导出会话消息：{name} 完成")
        if wanted or use_previous:
            updated = {item["uid"] for item in convs}
            convs.extend(item for uid, item in previous.items() if uid not in updated)
        if not convs and skipped_error is not None:
            raise skipped_error
        large = [message for conv in convs for message in conv.get("messages", [])
                 if isinstance(message, dict) and message.get("large")]
        begin_stage(log, progress, "补全长消息正文")
        for start in range(0, len(large), 20):
            http.check()
            batch = large[start:start + 20]
            try:
                values = _show_batch(http, ",".join(str(item.get("id")) for item in batch))
                full = {str(item.get("id")): item.get("text") for item in values
                        if isinstance(item, dict)}
                for message in batch:
                    text = full.get(str(message.get("id")))
                    if isinstance(text, str) and len(text) >= len(str(message.get("text") or "")):
                        message["text"] = text
                        message.pop("large", None)
            except ChatExportError as exc:
                if exc.code in ("cancelled", "identity", "auth", "limit"):
                    raise
                log("  ! 部分长消息暂未补全，下次增量导出会重试")
            progress(min(start + 20, len(large)), len(large), "补全长消息正文")
            _pause(0.2, should_stop)
        avatar = _localize(http, out_dir, convs, me, log=log, progress=progress)
        begin_stage(log, progress, "写入导出文件")
        return finish_export(
            out_dir, template_path, "weibo",
            {"uid": me["uid"], "name": me["name"], "avatar": avatar},
            convs, remark=remark,
        )