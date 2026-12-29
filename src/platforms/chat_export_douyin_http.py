"""Read-only Douyin chat transport using the existing IM protobuf contract.

No browser, signer, login-state store or account refresh is used. Credentials
remain in the bounded HTTP operation and are sent only to the two fixed API
hosts; response tickets are never written back to authentication storage.
"""

from __future__ import annotations

import json
import re
import secrets
from urllib.parse import urlencode

from toolbox.chat_export_common import ChatExportError, MAX_CONVERSATIONS
from .chat_export_http import SafeHTTP, cookie_pairs

IM_HOST = "imapi.douyin.com"
WEB_HOST = "www.douyin.com"
SELF_API = "https://www.douyin.com/aweme/v1/web/user/profile/self/"
USER_INFO_API = "https://www.douyin.com/aweme/v1/web/im/user/info/"
MEDIA_SUFFIXES = ("douyinpic.com", "byteimg.com", "douyin.com", "pstatp.com", "snssdk.com",
                  "douyinstatic.com")
MAX_PROTO_BYTES = 8 * 1024 * 1024
_DIGITS = re.compile(r"[0-9]{1,30}\Z")
_SEC_UID = re.compile(r"[A-Za-z0-9._-]{1,256}\Z")


def _number(value) -> str:
    if type(value) is int:
        value = str(value)
    if type(value) is not str or not _DIGITS.fullmatch(value):
        raise ChatExportError("parse")
    number = int(value)
    if number >= 2 ** 64:
        raise ChatExportError("parse")
    return str(number)


def _varint(value: int) -> bytes:
    if type(value) is not int or not 0 <= value < 2 ** 64:
        raise ChatExportError("input")
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def _int(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def _bytes(field: int, value: bytes) -> bytes:
    return _varint((field << 3) | 2) + _varint(len(value)) + value


def _text(field: int, value: str) -> bytes:
    return _bytes(field, value.encode("utf-8"))


def _entries(data: bytes) -> list[tuple[int, int, object]]:
    """Strict bounded protobuf wire reader; int64 values never pass through floats."""
    if type(data) is not bytes or len(data) > MAX_PROTO_BYTES:
        raise ChatExportError("parse")
    offset = 0

    def read_int():
        nonlocal offset
        value = 0
        for index in range(10):
            if offset >= len(data):
                raise ChatExportError("parse")
            byte = data[offset]
            offset += 1
            if index == 9 and byte > 1:
                raise ChatExportError("parse")
            value |= (byte & 127) << (index * 7)
            if byte < 128:
                return value
        raise ChatExportError("parse")

    result = []
    while offset < len(data):
        if len(result) >= 100000:
            raise ChatExportError("limit")
        tag = read_int()
        field, wire = tag >> 3, tag & 7
        if not 0 < field < 2 ** 29:
            raise ChatExportError("parse")
        if wire == 0:
            value = read_int()
        elif wire in (1, 2, 5):
            size = read_int() if wire == 2 else (8 if wire == 1 else 4)
            if offset + size > len(data):
                raise ChatExportError("parse")
            value = data[offset:offset + size]
            offset += size
        else:
            raise ChatExportError("parse")
        result.append((field, wire, value))
    return result


def _one(entries, field, wire, default=None):
    values = [value for number, kind, value in entries if number == field and kind == wire]
    if len(values) > 1:
        raise ChatExportError("parse")
    return values[0] if values else default


def _decode(value: bytes) -> str:
    try:
        return value.decode("utf-8")
    except UnicodeError:
        raise ChatExportError("parse") from None


def _participant(data: bytes) -> dict:
    entries = _entries(data)
    return {
        "uid": str(_one(entries, 1, 0, "")),
        "alias": _decode(_one(entries, 4, 2, b"")),
        "secUid": _decode(_one(entries, 5, 2, b"")),
        "avatar": _decode(_one(entries, 40, 2, b"")),
    }


def _conversation(data: bytes) -> dict:
    entries = _entries(data)
    participants = []
    for field, wire, value in entries:
        if field == 6 and wire == 2:
            for pf, pw, pv in _entries(value):
                if pf == 1 and pw == 2:
                    participants.append(_participant(pv))
        elif field == 20 and wire == 2:
            user = _participant(value)
            if not any(p["uid"] == user["uid"] and p["secUid"] == user["secUid"]
                       for p in participants):
                participants.append(user)
    core = _entries(_one(entries, 50, 2, b""))
    conv_id = _decode(_one(entries, 1, 2, b""))
    if not conv_id or len(conv_id) > 256 or any(ord(c) < 32 for c in conv_id):
        raise ChatExportError("parse")
    return {
        "id": conv_id, "shortId": str(_one(entries, 2, 0, "")),
        "type": _one(entries, 3, 0, 0), "inboxType": _one(entries, 9, 0, 1),
        "name": _decode(_one(core, 5, 2, b"")),
        "icon": _decode(_one(core, 7, 2, b"")), "participants": participants,
    }


def _response(data: bytes, command: int) -> list:
    top = _entries(data)
    status = _one(top, 3, 0)
    if status is None:
        raise ChatExportError("parse")
    if status not in (0, 200):
        # Only classify explicit authentication diagnostics; never publish them.
        description = _one(top, 4, 2, b"").decode("utf-8", "replace").lower()
        if status == 8 or any(word in description for word in ("session", "login", "auth", "token", "cookie")):
            raise ChatExportError("auth")
        if status == 429 or any(word in description for word in ("too many", "rate limit", "frequen", "频繁")):
            raise ChatExportError("rate")
        if any(word in description for word in ("captcha", "blocked", "risk", "验证", "风控")):
            raise ChatExportError("blocked")
        raise ChatExportError("blocked")
    body = _one(top, 6, 2)
    if body is None:
        raise ChatExportError("parse")
    inner = _one(_entries(body), command, 2)
    if inner is None:
        raise ChatExportError("parse")
    return _entries(inner)


def _message(data: bytes) -> dict:
    result = {}
    integer_fields = {3: "server_id", 4: "created_at_us", 5: "order", 7: "sender_uid"}
    # The wire value at f12 is also zero on ordinary delivered messages.
    # It is not the explicit JSON visibility flag used on quotes and media.
    flags = {6: "type_code", 11: "is_recalled"}
    texts = {1: "conv_id", 8: "content_json", 14: "sender_sec_uid"}
    for field, wire, value in _entries(data):
        if field == 11 and wire != 0:
            raise ChatExportError("parse")
        if wire == 0 and field in integer_fields:
            result[integer_fields[field]] = str(value)
        elif wire == 0 and field in flags:
            if field == 11:
                # A recall may be marked by its millisecond timestamp.
                if "is_recalled" in result or (value not in (0, 1) and not 10**12 <= value < 253402300800000):
                    raise ChatExportError("parse")
            result[flags[field]] = value
        elif wire == 2 and field in texts:
            result[texts[field]] = _decode(value)
        elif field == 18 and wire == 2:
            ref = _entries(value)
            ref_id, raw = _one(ref, 1, 0), _one(ref, 2, 2)
            # Legacy parser accepts a string-valued ref ID as well.
            if ref_id is None:
                raw_id = _one(ref, 1, 2)
                ref_id = _decode(raw_id) if raw_id is not None else None
            if ref_id is not None and raw is not None:
                try:
                    obj = json.loads(_decode(raw))
                except (ValueError, TypeError, RecursionError):
                    obj = {}
                if isinstance(obj, dict):
                    result["_ref_msg"] = {
                        "server_id": str(ref_id),
                        **{key: obj[key] for key in (
                            "content", "nickname", "refmsg_content", "type_code", "visible",
                            "is_recalled", "recall", "isRecalled", "refmsg_is_recalled",
                        ) if key in obj},
                    }
    return result


def _avatar(user: dict) -> str:
    for key in ("avatar_thumb", "avatar_medium", "avatar_larger", "avatar_300x300"):
        item = user.get(key)
        urls = item.get("url_list") if isinstance(item, dict) else None
        if isinstance(urls, list) and urls and type(urls[0]) is str:
            return urls[0]
    return ""


class DouyinChatHTTP(SafeHTTP):
    def __init__(self, cookie: str, *, user_agent: str, should_stop=None, identity_check=None):
        pairs = cookie_pairs(cookie)
        if not any(name in ("sessionid", "sessionid_ss", "sid_tt") and value
                   for name, value in pairs):
            raise ChatExportError("auth")
        super().__init__(cookie, hosts=(IM_HOST, WEB_HOST), suffixes=MEDIA_SUFFIXES,
                         cookie_hosts=(IM_HOST, WEB_HOST), should_stop=should_stop,
                         identity_check=identity_check)
        self.headers = {"User-Agent": user_agent, "Referer": "https://www.douyin.com/chat",
                        "Origin": "https://www.douyin.com"}
        self.device_id = str(secrets.randbelow(9 * 10 ** 16) + 10 ** 16)

    def self_info(self) -> dict:
        payload = self.get_json(SELF_API, params={"device_platform": "webapp",
            "aid": "6383", "version_code": "170808"}, headers=self.headers, max_bytes=256 * 1024)
        if not isinstance(payload, dict):
            raise ChatExportError("parse")
        status = payload.get("status_code")
        if status == 8:
            raise ChatExportError("auth")
        if type(status) is not int:
            raise ChatExportError("parse")
        if status != 0:
            raise ChatExportError("rate" if status == 429 else "blocked")
        user = payload.get("user")
        if not isinstance(user, dict):
            raise ChatExportError("parse")
        uid = _number(user.get("uid_str") or user.get("uid"))
        if user.get("uid_str") and user.get("uid") and _number(user["uid_str"]) != _number(user["uid"]):
            raise ChatExportError("identity")
        if uid == "0":
            raise ChatExportError("parse")
        name = user.get("nickname") or "我"
        if type(name) is not str or len(name) > 256 or any(ord(c) < 32 for c in name):
            raise ChatExportError("parse")
        self.check()
        return {"uid": uid, "name": name, "avatar": _avatar(user)}

    def _envelope(self, command: int, inner: bytes, inbox_type: int = 1, *, message=False) -> bytes:
        return b"".join((_int(1, command), _int(2, 10027 if message else self.requests + 1),
            _text(3, "0.1.6" if message else ""), _text(4, ""), _int(5, 3), _int(6, inbox_type),
            _text(7, "fef1a80:p/lzg/store" if message else ""), _bytes(8, _bytes(command, inner)),
            _text(9, "0" if message else self.device_id), _text(11, "douyin_pc"),
            _text(14, "360000" if message else "360010"), _int(18, 1),
            _text(21, "douyin_pc" if message else "douyin_web")))

    def _proto(self, route: str, command: int, inner: bytes, inbox_type=1, *, message=False):
        routes = {2043: "message/get_message_by_init", 2006: "conversation/list",
                  301: "message/get_by_conversation", 2004: "media/get_urls"}
        if routes.get(command) != route or type(inbox_type) is not int or not 0 <= inbox_type <= 100:
            raise ChatExportError("input")
        content = self._envelope(command, inner, inbox_type, message=message)
        data = self.post_bytes("https://imapi.douyin.com/v1/" + route, content,
            headers={**self.headers, "Content-Type": "application/x-protobuf",
                     "Accept": "application/x-protobuf"})
        return _response(data, command)

    def video_urls(self, vid: str) -> list[str]:
        """Resolve an ordinary attachment using the native IM media contract."""
        if type(vid) is not str or not re.fullmatch(r"[0-9A-Za-z_-]{1,128}", vid):
            raise ChatExportError("input")
        # GetMediaUrls: uri=f2, VIDEO=f3, VideoOption=f6 (vid=f1).
        rows = self._proto("media/get_urls", 2004,
                           _text(2, vid) + _int(3, 2) + _bytes(6, _text(1, vid)))
        if _one(rows, 2, 0) != 2 or any(field == 7 for field, _, _ in rows):
            raise ChatExportError("unsupported", detail="视频未返回普通可播放资源")
        urls = []
        for field, wire, value in rows:
            if field != 4:
                continue
            if wire != 2:
                raise ChatExportError("parse")
            option = _entries(value)
            if _decode(_one(option, 1, 2, b"")) != vid:
                raise ChatExportError("parse")
            for key, kind, url in option:
                if key == 100:
                    if kind != 2 or len(url) > 4096 or len(urls) >= 8:
                        raise ChatExportError("limit")
                    urls.append(_decode(url))
        if not urls:
            raise ChatExportError("parse", detail="视频没有可用播放地址")
        return urls

    def conversations(self) -> dict:
        seen = {}
        version = ""
        for page in range(60):
            inner = (_int(1, int(version)) if version else b"") + _int(2, page) + _int(3, 20) + _int(4, 1)
            rows = self._proto("message/get_message_by_init", 2043, inner)
            old_size = len(seen)
            for field, wire, value in rows:
                if field == 1 and wire == 2:
                    conv_data = _one(_entries(value), 1, 2)
                    if conv_data is None:
                        raise ChatExportError("parse")
                    conv = _conversation(conv_data)
                    seen[conv["id"]] = conv
            if len(seen) > MAX_CONVERSATIONS:
                raise ChatExportError("limit")
            more = bool(_one(rows, 2, 0, 0))
            if not more:
                break
            next_version = str(_one(rows, 3, 0, ""))
            if not next_version or next_version == version or len(seen) == old_size:
                raise ChatExportError("parse")
            version = next_version
        else:
            raise ChatExportError("limit")
        if seen:
            return {"list": list(seen.values()), "errors": []}
        # A valid empty init response can omit secondary inboxes. Use the same
        # bounded list fallback as the existing browser protocol.
        for conv_type in (0, 1, 2):
            cursor = "0"
            for _page in range(60):
                inner = _int(1, 1) + _int(2, int(cursor)) + _int(3, conv_type) + _int(4, 100)
                rows = self._proto("conversation/list", 2006, inner)
                old_size = len(seen)
                for field, wire, value in rows:
                    if field == 1 and wire == 2:
                        conv = _conversation(value)
                        seen[conv["id"]] = conv
                if len(seen) > MAX_CONVERSATIONS:
                    raise ChatExportError("limit")
                if not _one(rows, 2, 0, 0):
                    break
                next_cursor = str(_one(rows, 3, 0, ""))
                if not next_cursor or next_cursor == cursor or len(seen) == old_size:
                    raise ChatExportError("parse")
                cursor = next_cursor
            else:
                raise ChatExportError("limit")
        return {"list": list(seen.values()), "errors": []}

    def profiles(self, secs: list[str]) -> list[dict]:
        if (not isinstance(secs, list) or len(secs) > 20
                or any(type(s) is not str or not _SEC_UID.fullmatch(s) for s in secs)):
            raise ChatExportError("input")
        content = urlencode({"sec_user_ids": json.dumps(secs)}).encode("ascii")
        raw = self.post_bytes(USER_INFO_API, content, headers={**self.headers,
            "Content-Type": "application/x-www-form-urlencoded"},
            content_types=("application/json", "text/plain", "text/javascript"), max_bytes=1024 * 1024)
        try:
            payload = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, UnicodeError, RecursionError):
            raise ChatExportError("parse") from None
        if not isinstance(payload, dict):
            raise ChatExportError("parse")
        if payload.get("status_code") == 8:
            raise ChatExportError("auth")
        if payload.get("status_code", 0) != 0:
            raise ChatExportError("rate" if payload["status_code"] == 429 else "blocked")
        if not isinstance(payload.get("data"), list):
            raise ChatExportError("parse")
        if len(payload["data"]) > 100:
            raise ChatExportError("limit")
        result = []
        for user in payload["data"]:
            if not isinstance(user, dict):
                raise ChatExportError("parse")
            name = user.get("nickname")
            if type(name) is not str or len(name) > 256 or any(ord(c) < 32 for c in name):
                raise ChatExportError("parse")
            result.append({"uid": _number(user.get("uid")),
                "sec_uid": str(user.get("sec_uid") or ""), "nickname": name,
                "avatar_url": _avatar(user), "unique_id": str(user.get("unique_id") or "")})
        return result

    def fetch_batch(self, conv_id: str, short_id: str, timestamp: str,
                    max_pages: int, conv_type: int, inbox_type: int) -> dict:
        if (type(conv_id) is not str or not conv_id or len(conv_id) > 256
                or any(ord(c) < 32 for c in conv_id) or conv_type not in (1, 2)
                or type(max_pages) is not int or not 1 <= max_pages <= 5):
            raise ChatExportError("input")
        short_id, timestamp = _number(short_id), _number(timestamp)
        messages, more = [], 1
        for _page in range(max_pages):
            inner = (_text(1, conv_id) + _int(2, conv_type) + _int(3, int(short_id))
                     + _int(4, 1) + _int(5, int(timestamp)) + _int(6, 50))
            rows = self._proto("message/get_by_conversation", 301, inner, inbox_type, message=True)
            if any((field == 1 and wire != 2) or (field in (2, 3) and wire != 0)
                   for field, wire, _ in rows):
                raise ChatExportError("parse")
            batch = [_message(value) for field, wire, value in rows if field == 1 and wire == 2]
            if any(not item.get("server_id") or not item.get("conv_id") for item in batch):
                raise ChatExportError("parse")
            if any(item["conv_id"] != conv_id for item in batch):
                raise ChatExportError("parse")
            messages.extend(batch)
            more = _one(rows, 3, 0, 0)
            if more not in (0, 1):
                raise ChatExportError("parse")
            next_ts = str(_one(rows, 2, 0, timestamp))
            if not more:
                timestamp = next_ts
                break
            if not batch:
                # A page claiming more data must either return messages or
                # move the cursor backwards. Treat any empty page as a
                # malformed response instead of silently accepting a partial
                # conversation.
                raise ChatExportError("parse")
            if int(next_ts) >= int(timestamp):
                raise ChatExportError("parse")
            timestamp = next_ts
        return {"msgs": messages, "nextTs": timestamp, "hasMore": more}
