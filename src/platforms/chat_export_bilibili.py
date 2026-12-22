"""Bilibili private/group chat exporter using the unified cookie over HTTPS (no browser)."""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from toolbox.chat_export_common import (
    ChatExportError,
    MAX_MESSAGES_PER_CONV,
    begin_stage,
    finish_export,
    load_baseline,
    merge_messages_by_id,
    message_direction,
    normalize_only_ids,
    platform_meta,
)
from .chat_export_http import MediaStore, SafeHTTP

NAV_API = "https://api.bilibili.com/x/web-interface/nav"
VC_BASE = "https://api.vc.bilibili.com"
SESSIONS_API = VC_BASE + "/session_svr/v1/session_svr/get_sessions"
MESSAGES_API = VC_BASE + "/svr_sync/v1/svr_sync/fetch_session_msgs"
GROUPS_API = VC_BASE + "/link_group/v1/member/my_groups"
CARDS_API = VC_BASE + "/account/v1/user/cards"
HEADERS = {
    "Referer": "https://message.bilibili.com/",
    "Origin": "https://message.bilibili.com",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
}
_API_HOSTS = ("api.bilibili.com", "api.vc.bilibili.com")


def _pause(seconds: float, should_stop) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if should_stop and should_stop():
            raise ChatExportError("cancelled")
        time.sleep(min(0.05, max(0.0, end - time.monotonic())))


def _https(url: str) -> str:
    value = str(url or "").strip()
    return "https://" + value[7:] if value.startswith("http://") else value


def _api(http: SafeHTTP, url: str, params: dict | None = None, *, stage: str = ""):
    value = http.get_json(url, params=params, headers=HEADERS, stage=stage)
    if not isinstance(value, dict):
        raise ChatExportError("parse", stage=stage)
    code = value.get("code")
    if code != 0:
        if code in (-101, -111):
            raise ChatExportError("auth", stage=stage)
        if code == -412:
            raise ChatExportError("blocked", stage=stage)
        if code == -509:
            raise ChatExportError("rate", stage=stage)
        raise ChatExportError("parse", stage=stage)
    data = value.get("data")
    return data if data is not None else {}


def _identity(http: SafeHTTP) -> dict:
    value = http.get_json(NAV_API, headers=HEADERS, stage="identity")
    if not isinstance(value, dict):
        raise ChatExportError("parse", stage="identity")
    data = value.get("data") or {}
    if value.get("code") == 0 and isinstance(data, dict) and data.get("isLogin") and data.get("mid"):
        return {"uid": str(data["mid"]), "name": data.get("uname") or "", "avatar": data.get("face") or ""}
    raise ChatExportError("auth", stage="identity")


def json_to_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(str(item.get("text") or item.get("content") or "")
                       for item in value if isinstance(item, dict))
    if not isinstance(value, dict):
        return ""
    parts = [str(value[key]) for key in ("title", "text", "desc") if value.get(key) and value[key] != "-"]
    inner = value.get("content")
    if isinstance(inner, str):
        try:
            inner = json_to_text(json.loads(inner)) if inner.strip().startswith(("{", "[")) else inner
        except ValueError:
            pass
        parts.append(inner)
    for module in value.get("modules") or []:
        if isinstance(module, dict):
            parts.append("：".join(str(module[key]) for key in ("title", "detail") if module.get(key)))
    return "\n".join(filter(None, parts))


def parse_content(message: dict) -> dict:
    result = {"text": "", "pic": "", "audio": "", "recall": False}
    if message.get("msg_status") in (2, 4):
        result["recall"] = True
        return result
    raw = message.get("content", message.get("msg_content")) or {}
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        value = raw
    if isinstance(value, str):
        value = {"content": value}
    if isinstance(value, list):
        result["text"] = json_to_text(value) or "[非文本消息]"
        return result
    if not isinstance(value, dict):
        value = {"content": str(value or "")}
    text = value.get("content") if isinstance(value.get("content"), str) else ""
    url = value.get("url") if isinstance(value.get("url"), str) else ""
    kind = message.get("msg_type")
    if kind == 2 or (url and (value.get("width") or value.get("height") or value.get("imageType"))):
        result["pic"] = url or (text if text.startswith(("http://", "https://")) else "")
    elif kind == 3 or (text.startswith(("http://", "https://"))
                       and re.search(r"\.(m4a|mp3|aac|amr)", text, re.I)):
        result.update(text="[语音消息]", audio=url or text)
    elif kind == 11:
        result["text"] = "\n".join(filter(None, [
            "【分享】" + str(value.get("title") or "卡片内容"),
            str(value.get("desc") or "") if value.get("desc") != "-" else "",
            "https://www.bilibili.com/video/" + str(value["bvid"]) if value.get("bvid") else "",
        ]))
        result["pic"] = value.get("cover") or ""
    elif kind == 10:
        result["text"] = "\n".join(str(item) for item in [
            "【通知】" + str(value.get("title") or "系统通知"),
            value.get("text"), value.get("jump_uri"),
        ] if item)
    else:
        text = json_to_text(value).strip()
        result["text"] = text if text and not re.fullmatch(r"\d{10,}", text) else (
            "[系统消息]" if kind == 5 else "[非文本消息]")
    return result


def _cards(http: SafeHTTP, uids: list[str], log, should_stop, *,
           progress=None, label: str = "补全会话资料") -> dict:
    result = {}
    for start in range(0, len(uids), 50):
        http.check()
        try:
            values = _api(http, CARDS_API, {"uids": ",".join(uids[start:start + 50])}, stage="cards")
            for card in values if isinstance(values, list) else []:
                if isinstance(card, dict) and card.get("mid"):
                    result[str(card["mid"])] = card
        except ChatExportError as exc:
            if exc.code in ("cancelled", "identity", "auth"):
                raise
            log("  ! 部分用户名片获取失败，使用会话名称或 UID 占位")
        if progress:
            progress(min(start + 50, len(uids)), len(uids), label)
        _pause(0.2, should_stop)
    return result


def _collect_conversations(http: SafeHTTP, log, progress, should_stop) -> dict[str, dict]:
    sessions = {}
    for session_type in (1, 2):
        cursor = 0
        for _ in range(200):
            http.check()
            try:
                data = _api(http, SESSIONS_API, {
                    "session_type": session_type, "begin_ts": 0, "end_ts": cursor,
                    "page_size": 20, "build": 0, "mobi_app": "web",
                }, stage="sessions")
            except ChatExportError as exc:
                if exc.code in ("cancelled", "identity", "auth"):
                    raise
                if session_type == 1:
                    raise
                log("  ! 群会话列表暂不可用，继续处理私信列表中的群聊")
                break
            items = data.get("session_list") or [] if isinstance(data, dict) else []
            if not items:
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                uid = str(item.get("talker_id") or (item.get("account_info") or {}).get("mid") or "")
                if uid:
                    item = dict(item)
                    item.setdefault("session_type", session_type)
                    sessions[(uid, item.get("session_type"))] = item
            timestamps = []
            for item in items:
                if isinstance(item, dict):
                    timestamp = item.get("session_ts") or (item.get("last_msg") or {}).get("timestamp") or 0
                    if isinstance(timestamp, (int, float)) and timestamp > 0:
                        timestamps.append(int(timestamp))
            next_cursor = min(timestamps, default=0)
            if not data.get("has_more") or not next_cursor or (cursor and next_cursor >= cursor):
                break
            cursor = next_cursor
            _pause(0.2, should_stop)
    convs = {}
    for (uid, _), item in sessions.items():
        if re.fullmatch(r"8444249301319\d+", uid):
            continue
        info = item.get("account_info") if isinstance(item.get("account_info"), dict) else {}
        group = item.get("session_type") == 2 or item.get("group_type") == 1 or bool(item.get("group_name"))
        convs[uid] = {
            "uid": uid,
            "name": (item.get("group_name") if group else (info.get("name") or info.get("username")
                                                           or info.get("nickname") or "")) or "",
            "isGroup": group,
            "avatar": (item.get("group_cover") if group else (info.get("pic_url") or info.get("face"))) or "",
        }
    begin_stage(log, progress, "补全会话资料")
    try:
        groups = _api(http, GROUPS_API, stage="groups")
        for group in (groups.get("list") if isinstance(groups, dict) else []) or []:
            if not isinstance(group, dict):
                continue
            uid = str(group.get("group_id") or "")
            if uid in convs:
                convs[uid].update(isGroup=True, name=group.get("group_name") or f"群 {uid}",
                                  avatar=group.get("group_cover") or "")
    except ChatExportError as exc:
        if exc.code in ("cancelled", "identity", "auth"):
            raise
        log("  ! 群资料暂不可用，尝试使用会话列表信息")
    need_cards = [item["uid"] for item in convs.values()
                  if not item["isGroup"] and (not item["name"] or not item["avatar"])]
    profiles = (_cards(http, need_cards, log, should_stop, progress=progress,
                       label="补全会话资料") if need_cards else {})
    for uid, item in convs.items():
        card = profiles.get(uid) or {}
        item["name"] = item["name"] or card.get("name") or (f"群 {uid}" if item["isGroup"] else f"UID {uid}")
        item["avatar"] = item["avatar"] or card.get("face") or ""
    return convs


def fetch_conversations(cookie: str, *, should_stop=None, identity_check=None,
                        log=None, progress=None) -> list[dict]:
    log = log or (lambda _message: None)
    progress = progress or (lambda _done, _total, _label: None)
    with SafeHTTP(cookie, hosts=_API_HOSTS, suffixes=("hdslb.com", "biliimg.com"),
                  cookie_hosts=_API_HOSTS, should_stop=should_stop, identity_check=identity_check) as http:
        http.check()
        begin_stage(log, progress, "读取账号信息")
        me = _identity(http)
        log(f"账号：{me['name']} ({me['uid']})")
        begin_stage(log, progress, "获取会话列表")
        convs = _collect_conversations(http, log, progress, should_stop)
        items = [{
            "id": uid,
            "name": item.get("name") or uid,
            "is_group": bool(item.get("isGroup")),
        } for uid, item in convs.items()]
        log(f"会话数：{len(items)}")
        progress(len(items), len(items), "获取会话列表")
        return items


def export(out_dir: Path, *, cookie: str, mode: str = "incremental", max_dm: int = MAX_MESSAGES_PER_CONV,
           max_group: int = 3000, only_uid: str = "", only_ids: list[str] | None = None,
           remark: str = "", template_path: Path,
           should_stop=None, identity_check=None, log=None, progress=None) -> dict:
    if mode not in ("incremental", "full"):
        raise ChatExportError("input")
    if type(max_dm) is not int or type(max_group) is not int or not (1 <= max_dm <= MAX_MESSAGES_PER_CONV) \
            or not (1 <= max_group <= MAX_MESSAGES_PER_CONV):
        raise ChatExportError("input")
    wanted = normalize_only_ids(only_ids, legacy=only_uid)
    if any(not item.isdigit() or len(item) > 32 for item in wanted):
        raise ChatExportError("input", detail="B站会话 ID 只能填写数字")
    platform_meta("bilibili")
    log = log or (lambda _message: None)
    progress = progress or (lambda _done, _total, _label: None)
    out_dir = Path(out_dir)
    with SafeHTTP(cookie, hosts=_API_HOSTS, suffixes=("hdslb.com", "biliimg.com"),
                  cookie_hosts=_API_HOSTS, should_stop=should_stop, identity_check=identity_check) as http:
        http.check()
        begin_stage(log, progress, "读取账号信息")
        me = _identity(http)
        log(f"账号：{me['name']} ({me['uid']})")
        begin_stage(log, progress, "获取会话列表")
        convs = _collect_conversations(http, log, progress, should_stop)
        begin_stage(log, progress, "读取本地历史记录")
        baseline = load_baseline(out_dir, "bilibili")
        previous = {str(item["uid"]): item for item in baseline.get("convs", [])
                    if isinstance(item, dict) and item.get("uid") is not None} if baseline else {}
        if wanted:
            wanted_set = set(wanted)
            convs = {uid: item for uid, item in convs.items() if uid in wanted_set}
            for uid in wanted:
                if uid in convs:
                    continue
                old = previous.get(uid)
                if isinstance(old, dict):
                    convs[uid] = {
                        "uid": uid,
                        "name": old.get("name") or uid,
                        "isGroup": bool(old.get("isGroup")),
                        "avatar": old.get("avatar") or "",
                    }
            if not convs:
                raise ChatExportError("input", detail="未找到填写的会话 ID")
        incremental = mode != "full"
        use_previous = incremental and bool(previous)
        log(f"会话数：{len(convs)}；{'增量' if use_previous else '全量'}模式")
        begin_stage(log, progress, "导出会话消息")
        results = []
        for index, (uid, conv) in enumerate(convs.items(), 1):
            http.check()
            conv = dict(conv)
            old = previous.get(uid, {}).get("messages", []) if use_previous else []
            known = {str(item.get("id")) for item in old if isinstance(item, dict)}
            messages, cursor, hit = [], 0, False
            limit = max_group if conv["isGroup"] else max_dm
            for _ in range(3000):
                http.check()
                data = _api(http, MESSAGES_API, {
                    "talker_id": uid, "session_type": 2 if conv["isGroup"] else 1,
                    "begin_seqno": 0, "end_seqno": cursor, "size": 40, "build": 0, "mobi_app": "web",
                }, stage="messages")
                items = data.get("messages") or [] if isinstance(data, dict) else []
                if not items:
                    break
                for message in items:
                    if not isinstance(message, dict):
                        continue
                    if str(message.get("msg_seqno")) in known:
                        hit = True
                        break
                    if len(messages) >= limit:
                        break
                    messages.append(message)
                seqnos = []
                for item in items:
                    if isinstance(item, dict):
                        try:
                            seqnos.append(int(item.get("msg_seqno") or 0))
                        except (TypeError, ValueError):
                            pass
                try:
                    next_cursor = int(data.get("min_seqno") or min(seqnos, default=0))
                except (TypeError, ValueError):
                    next_cursor = min(seqnos, default=0)
                if hit or len(messages) >= limit or not data.get("has_more") or next_cursor <= 0 \
                        or (cursor and next_cursor >= cursor):
                    break
                cursor = next_cursor
                _pause(0.2, should_stop)
            normalized = []
            for message in messages:
                parsed = parse_content(message)
                sender = str(message.get("sender_uid") or "")
                try:
                    timestamp = int(message.get("timestamp") or 0) * 1000
                except (TypeError, ValueError):
                    timestamp = 0
                normalized.append({
                    "id": str(message.get("msg_seqno")), "text": parsed["text"], "ts": timestamp,
                    "from": sender,
                    "fromName": me["name"] if sender == me["uid"] else ("" if conv["isGroup"] else conv["name"]),
                    "direction": message_direction(sender, me["uid"]),
                    "avatar": "", "recall": int(parsed["recall"]),
                    "picUrl": parsed["pic"], "audioUrl": parsed["audio"],
                })
            conv["messages"] = merge_messages_by_id(normalized, old)
            results.append(conv)
            log(f"[{index}/{len(convs)}] {conv['name']} -> +{len(normalized)} 条（共 {len(conv['messages'])}）")
            progress(index, len(convs), "导出会话消息")
        if wanted or use_previous:
            results.extend(item for uid, item in previous.items() if uid not in convs)
        group_uids = sorted({
            item["from"] for conv in results if conv["isGroup"]
            for item in conv.get("messages", [])
            if isinstance(item, dict) and item.get("from") and item["from"] != me["uid"]
        })
        group_profiles = {}
        if group_uids:
            begin_stage(log, progress, "补全群成员名片")
            group_profiles = _cards(http, group_uids, log, should_stop, progress=progress,
                                    label="补全群成员名片")
        store = MediaStore(http, out_dir, headers=HEADERS, warn=lambda msg: log(f"  ! {msg}"))
        begin_stage(log, progress, "下载账号与会话头像")
        me_avatar = store.image(_https(me.get("avatar") or ""), "avatars") or _https(me.get("avatar") or "")
        for index, conv in enumerate(results, 1):
            avatar = _https(conv.get("avatar") or "")
            if not str(avatar).startswith("avatars/"):
                conv["avatar"] = store.image(avatar, "avatars") or avatar
            if results:
                progress(index, len(results), "下载账号与会话头像")
        begin_stage(log, progress, "下载消息头像、图片与语音")
        total_messages = sum(len(conv.get("messages", [])) for conv in results)
        processed = 0
        for conv in results:
            for item in conv.get("messages", []):
                http.check()
                pic_url = _https(item.get("picUrl") or "")
                if pic_url:
                    relative = store.image(pic_url)
                    item["pics"] = [relative] if relative else [pic_url]
                item.setdefault("pics", [])
                audio_url = _https(item.get("audioUrl") or "")
                if audio_url:
                    stem = "audio/" + hashlib.md5(audio_url.split("?")[0].encode()).hexdigest()[:16]
                    relative = store.download(audio_url, stem, extensions=("m4a", "mp3", "aac", "amr"))
                    item["audio"] = relative or audio_url
                sender = item.get("from") or ""
                card = group_profiles.get(sender) if conv["isGroup"] else None
                if card:
                    item["fromName"] = card.get("name") or item.get("fromName") or f"成员 {sender}"
                if not str(item.get("avatar") or "").startswith("avatars/"):
                    card_face = _https(card.get("face") or "") if card else ""
                    local_card = store.image(card_face, "avatars") if card_face else ""
                    item["avatar"] = (local_card or card_face or
                                      (me_avatar if sender == me["uid"] else conv["avatar"] if sender else ""))
                if not item.get("fromName"):
                    item["fromName"] = f"成员 {sender}" if sender else "系统"
                if item.get("pics"):
                    item.pop("picUrl", None)
                if item.get("audio"):
                    item.pop("audioUrl", None)
                item.pop("self", None)
                item.pop("avatarSrc", None)
                processed += 1
                if total_messages and (processed == total_messages or processed % 10 == 0):
                    progress(processed, total_messages, "下载消息头像、图片与语音")
        begin_stage(log, progress, "写入导出文件")
        return finish_export(
            out_dir, template_path, "bilibili",
            {"uid": me["uid"], "name": me["name"], "avatar": me_avatar},
            results, remark=remark,
        )