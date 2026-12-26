"""Local-only Douyin message source contract for the chat SQLite store.

Version 1 is optional in messages.data_json. It follows its parent message's
retention and is never part of the search index, UI or exported viewer data.
No transport envelopes, account state, network or file access here.
"""

from __future__ import annotations

import json
import re
import unicodedata
from urllib.parse import unquote

from .output_privacy import MAX_RESPONSE_NODES, MAX_TEXT_BYTES, PrivacyError, clean_text, public_payload

SOURCE = "_douyin_source"
STICKER_FILE = re.compile(r"stickers/[a-f0-9]{64}\.(?:jpg|png|gif|webp)\Z")
_BODY_FIELDS = ("content_json", "content")
_REF_FIELDS = ("refmsg_content", "content", "nickname")
_RECALL_MARKER = "recall content hidden"
_PRIVATE = re.compile(
    r"cookie|authorization|authkey|authtoken|session|token|ticket|secret|password|passwd|"
    r"credential|csrf|xsrf|headers?|signature|privatekey|accesskey|apikey|sidtt|sidguard|"
    r"uidtt|ttwid|passport|xbogus|abogus|(?:encryption|encrypt|decrypt|decryption|client)key|"
    r"^(?:sign|auth|pwd|sid|bearer|storage|webid|skey|tkey|pskey)$"
)
_PRIVATE_TEXT = re.compile(
    r"(?:cookie|authorization|password|passwd|session(?:id(?:_ss)?)?|sid_tt|sid_guard|uid_tt|"
    r"ttwid|ms_?token|[ax]-bogus|api[_-]?key|access[_-]?key|csrf|xsrf|"
    r"token|ticket|auth[_-]?key|credential|signature|secret|sign|auth|headers?|[st]key|"
    r"(?:encryption|encrypt|decrypt|decryption|client)[_-]?key)"
    r"['\"]?\s*[:=]", re.I,
)


def is_visible(item: dict, *, envelope: bool = False) -> bool:
    """Respect explicit JSON restrictions. IM field 12 is not such a flag."""
    value = item.get("visible", True)
    # Older IM envelopes named their numeric f12 'visible'. Do not apply
    # this exception to JSON quotes, nested resources or boolean denials.
    if envelope and type(value) is int and "server_id" in item and "content_json" in item:
        return True
    return str(value).strip().lower() in ("1", "true", "yes")


def _flagged(item: dict) -> bool:
    return any(str(item[key]).strip().lower() not in ("", "0", "false", "no", "none")
               for key in ("is_recalled", "recall", "isRecalled", "refmsg_is_recalled") if key in item)


def _marker(value) -> bool:
    return isinstance(value, str) and value.strip().casefold() == _RECALL_MARKER


def decode_body(value):
    """Unwrap JSON strings without treating a literal [表情] as a JSON array."""
    for _ in range(3):
        if not isinstance(value, str) or not value.lstrip().startswith(('{', '[', '"')):
            break
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            break
    return value


def is_recalled(item: dict) -> bool:
    if _flagged(item) or _marker(item.get("text")):
        return True
    text = item.get("text")
    if isinstance(text, str) and text.startswith("[引用] ") and _marker(text.rpartition("\n")[2]):
        return True
    for key in (*_BODY_FIELDS, "refmsg_content"):
        if key not in item:
            continue
        body = decode_body(item[key])
        if _marker(body) or (isinstance(body, dict) and (
                _flagged(body) or _marker(body.get("text")) or _marker(body.get("content")))):
            return True
    return False


def recalled_message(message: dict) -> dict:
    result = {k: message[k] for k in ("id", "ts", "from", "fromName", "direction", "avatar") if k in message}
    return {**result, "recall": 1, "text": "", "pics": [], "audio": ""}


def unavailable_message(message: dict) -> dict:
    """An explicitly restricted JSON object is not a recall event."""
    return {**recalled_message(message), "recall": 0, "text": "[消息不可见]"}


def safe_pictures(pics) -> list[str]:
    """Discard old CDN signatures before deciding whether a picture is missing."""
    if not isinstance(pics, list):
        return []
    return [p for p in pics if isinstance(p, str) and 0 < len(p) <= 4096
            and not contains_private_text(p)
            and (not p.startswith("stickers/") or STICKER_FILE.fullmatch(p))]


def display_message(message: dict) -> dict:
    """Project the same public fields for the desktop and offline HTML."""
    if is_recalled(message):
        return recalled_message(message)
    if not is_visible(message):
        return unavailable_message(message)
    result = {key: message[key] for key in (
        "id", "ts", "from", "fromName", "direction", "avatar", "text", "pics", "audio", "video", "recall",
    ) if key in message}
    if "recall" in result:
        # Some legacy messages carry the string "0", which is truthy in Qt and JS.
        result["recall"] = 0
    if "pics" in result:
        result["pics"] = safe_pictures(result["pics"])
    return result


def _inspect(text: str) -> str:
    if text.isascii():
        return text
    return "".join(ch for ch in unicodedata.normalize("NFKC", text)
                   if unicodedata.category(ch) not in ("Cf", "Cc", "Mn"))


def contains_private_text(text: str) -> bool:
    inspected = _inspect(text)
    if "%" in inspected:
        inspected = unquote(inspected)
    return bool(_PRIVATE_TEXT.search(inspected))


def _clean_body(value):
    """Inspect nested JSON too. Keep the original spelling only if unmodified."""
    remaining = MAX_RESPONSE_NODES

    def walk(obj, depth):
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 24:
            raise PrivacyError()
        if isinstance(obj, dict):
            if _flagged(obj) or not is_visible(obj) or len(obj) > remaining:
                return {}
            result = {}
            # Reuse the shared credential policy for keys without applying a
            # text filter to an entire JSON envelope containing quoted JSON.
            keys = public_payload(dict.fromkeys(obj))
            for key in keys:
                if key not in obj:
                    continue
                normalized = re.sub(r"[^a-z0-9]", "", _inspect(key).casefold())
                if _PRIVATE.search(normalized) or key in (SOURCE, "_ref_msg"):
                    continue
                result[key] = walk(obj[key], depth + 1)
            return result
        if isinstance(obj, list):
            return [walk(v, depth + 1) for v in obj]
        if not isinstance(obj, str):
            return public_payload(obj)
        if len(obj) > MAX_TEXT_BYTES:
            raise PrivacyError()
        if obj.lstrip().startswith(('{', '[', '"')):
            duplicate = False

            def pairs(items):
                nonlocal duplicate
                result = dict(items)
                duplicate |= len(items) != len(result)
                return result

            try:
                parsed = json.loads(obj, object_pairs_hook=pairs)
            except ValueError:
                if obj.lstrip().startswith(('{"', '[{', '["')):
                    return ""
            else:
                cleaned = walk(parsed, depth + 1)
                if not duplicate and cleaned == parsed:
                    return obj
                return json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
        if _marker(obj) or contains_private_text(obj):
            return ""
        # Preserve the public product ID consumed by the existing card parser.
        if re.fullmatch(r"sslocal://[\w./-]+\?commodity_id=[0-9]{1,30}", obj):
            return obj
        return clean_text(obj)

    return walk(value, 0)


def _type_code(item: dict) -> dict:
    value = item.get("type_code")
    return {"type_code": value} if re.fullmatch(r"[0-9]{1,10}", str(value)) else {}


def message_source(item: dict, *, envelope: bool = False) -> dict:
    """Allow only message content, type and one visible, non-recalled quote."""
    if not is_visible(item, envelope=envelope) or is_recalled(item):
        return {}
    source = {"version": 1, **_type_code(item)}
    ref = item.get("_ref_msg")
    try:
        for key in _BODY_FIELDS:
            if key in item:
                source[key] = _clean_body(item[key])
        if isinstance(ref, dict) and is_visible(ref) and not is_recalled(ref):
            quote = {key: _clean_body(ref[key]) for key in _REF_FIELDS if key in ref}
            ref_id = str(ref.get("server_id") or "")
            if re.fullmatch(r"[0-9]{1,30}", ref_id):
                quote["server_id"] = ref_id
            source["_ref_msg"] = {**quote, **_type_code(ref)}
        if len(json.dumps(source, ensure_ascii=False).encode("utf-8")) > MAX_TEXT_BYTES:
            raise PrivacyError()
    except (ValueError, TypeError, OverflowError, RecursionError):
        # Never copy an unchecked original into storage if validation fails.
        return {"version": 1, **_type_code(item)}
    return source


def storage_message(message: dict) -> dict:
    """Validate again at the sole writer, including legacy imports and rewrites."""
    clean = display_message(message)
    source = message.get(SOURCE)
    if (not clean.get("recall") and is_visible(message) and isinstance(source, dict)
            and source.get("version", 1) == 1):
        snapshot = message_source(source)
        if not snapshot:
            return recalled_message(clean) if is_recalled(source) else unavailable_message(clean)
        clean[SOURCE] = snapshot
    return clean
