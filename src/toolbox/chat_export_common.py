"""Chat export shared helpers (Qt-free, L3/L4 building blocks).

Data contract:
- Output directory: owner is ``toolbox.chat_export.export_dir()`` (one folder per
  platform under the registered export category). Adapters only write inside the
  directory they are given.
- ``chat_export.db`` schema_version=1 (SQLite): primary stored export baseline
  (messages/convs). Legacy ``raw.json`` is accepted once for migration and left
  untouched as a read-only fallback copy.
  ``{平台}聊天记录.html`` is derived from the stored payload and the bundled
  template.
- Dedup key: platform message id (Weibo/Bilibili/Douyin); Taobao uses the
  composed visible key defined in its adapter.
- Retention/cleanup: user-controlled from the page or by deleting the platform
  output folder; no automatic cleanup.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import chat_export_store as _store
from .chat_export_douyin_source import SOURCE as DOUYIN_SOURCE, display_message

SCHEMA_VERSION = 1
DB_NAME = _store.DB_NAME
MAX_BASELINE_BYTES = 192 * 1024 * 1024
MAX_CONVERSATIONS = 5000
MAX_MESSAGES_PER_CONV = 200000
MAX_SELECTED_CONVERSATIONS = 2000

PLATFORMS = {
    "weibo": {
        "name": "微博",
        "viewer_name": "微博聊天记录.html",
        "transport": "HTTP 接口",
    },
    "bilibili": {
        "name": "B站",
        "viewer_name": "B站聊天记录.html",
        "transport": "HTTP 接口",
    },
    "taobao": {
        "name": "淘宝",
        "viewer_name": "淘宝聊天记录.html",
        "transport": "无头浏览器（不弹出窗口）",
    },
    "douyin": {
        "name": "抖音",
        "viewer_name": "抖音聊天记录.html",
        "transport": "HTTP 优先，浏览器按需回退",
    },
}

PLATFORM_ORDER = ("weibo", "bilibili", "taobao", "douyin")

_ERROR_MESSAGES = {
    "auth": "登录状态不可用或已失效",
    "identity": "登录状态已变化，请重新导出",
    "network": "网络请求失败，请检查网络后重试",
    "rate": "请求过于频繁，请稍后再试",
    "blocked": "平台暂时拒绝访问，请稍后重试",
    "parse": "返回数据结构无法识别，接口可能已变化",
    "limit": "已达到本轮导出上限",
    "cancelled": "导出已取消",
    "input": "输入参数不符合要求",
    "storage": "本地导出文件不可用或无法读取",
    "unsupported": "当前环境缺少所需组件，功能不可用",
    "empty": "没有可导出的会话或消息",
}


class ChatExportError(RuntimeError):
    """Typed public error; never carries cookies, response bodies or paths."""

    def __init__(self, code: str, *, detail: str = "", stage: str = ""):
        self.code = code if code in _ERROR_MESSAGES else "parse"
        self.stage = stage
        self.detail = detail
        self._message = _ERROR_MESSAGES[self.code]
        if detail:
            self._message = f"{self._message}：{detail}"
        super().__init__(self._message)

    def public_message(self) -> str:
        return self._message


def platform_meta(platform: str) -> dict:
    if type(platform) is not str or platform not in PLATFORMS:
        raise ChatExportError("input")
    return dict(PLATFORMS[platform])


def platform_name(platform: str) -> str:
    return platform_meta(platform)["name"]


def viewer_name(platform: str) -> str:
    return platform_meta(platform)["viewer_name"]


DEFAULT_ACCOUNT_NAME = "默认账号"


def normalize_remark(value) -> str:
    """Normalize the local remark for the current single account."""
    if value is None:
        return ""
    if type(value) is not str:
        raise ChatExportError("input")
    cleaned = "".join(ch for ch in value if ord(ch) >= 32 and ord(ch) != 127)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:40]


def account_display_name(remark: str = "") -> str:
    """Single-account standard naming: remark if set, otherwise 默认账号."""
    return normalize_remark(remark) or DEFAULT_ACCOUNT_NAME


def normalize_only_ids(value, *, legacy: str = "") -> list[str]:
    """Validate the unified conversation-ID selection list."""
    if value is None:
        raw_values: list = []
    elif isinstance(value, (list, tuple)):
        raw_values = list(value)
    else:
        raise ChatExportError("input", detail="会话 ID 列表格式不正确")
    if legacy not in (None, ""):
        if type(legacy) is not str:
            raise ChatExportError("input", detail="会话 ID 格式不正确")
        if legacy.strip():
            raw_values.append(legacy.strip())
    result: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        if type(raw) is not str:
            raise ChatExportError("input", detail="会话 ID 必须是文本")
        text = raw.strip()
        if not text:
            continue
        if len(text) > 200 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise ChatExportError("input", detail="会话 ID 格式不正确")
        if text in seen:
            continue
        seen.add(text)
        result.append(text)
        if len(result) > MAX_SELECTED_CONVERSATIONS:
            raise ChatExportError("limit", detail="一次选择的会话数量过多")
    return result


def normalize_conversation_options(items: list[dict] | None) -> list[dict]:
    """Normalize selectable conversation DTOs returned by platform adapters."""
    result: list[dict] = []
    seen: set[str] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        conv_id = str(item.get("id") or "").strip()
        if not conv_id or len(conv_id) > 200 or any(ord(ch) < 32 or ord(ch) == 127 for ch in conv_id):
            continue
        if conv_id in seen:
            continue
        name = str(item.get("name") or conv_id).replace("\xa0", " ").replace("\u200b", "")
        name = " ".join(name.split())[:200] or conv_id
        seen.add(conv_id)
        result.append({"id": conv_id, "name": name, "is_group": bool(item.get("is_group"))})
        if len(result) >= MAX_CONVERSATIONS:
            break
    return result


def begin_stage(log, progress, label: str) -> None:
    """Announce one visible export stage in the log and progress label."""
    log(f"阶段：{label}")
    progress(0, 0, label)


def message_key(message: dict):
    return (message.get("ts") or 0, str(message.get("id") or ""))


def message_direction(sender_uid, me_uid) -> str:
    sender, owner = str(sender_uid or "").strip(), str(me_uid or "").strip()
    if not sender or not owner:
        return ""
    return "outgoing" if sender == owner else "incoming"


def merge_messages_by_id(new: list[dict], old: list[dict] | None = None) -> list[dict]:
    by_id = {str(item.get("id")): dict(item) for item in (old or []) if isinstance(item, dict)}
    for item in new or []:
        if isinstance(item, dict):
            by_id[str(item.get("id"))] = item
    return sorted(by_id.values(), key=message_key)


def safe_name(value) -> str:
    text = str(value or "")
    return text if re.fullmatch(r"[\w-]+", text, flags=re.ASCII) else hashlib.md5(text.encode("utf-8")).hexdigest()


def image_stem(url: str) -> str:
    return hashlib.md5(str(url).split("?")[0].encode("utf-8")).hexdigest()[:16]




def ensure_within(base: Path, target: Path) -> Path:
    base = Path(base).resolve()
    target = Path(target).resolve()
    if target != base and base not in target.parents:
        raise ChatExportError("storage")
    return target


def check_host(url: str, *, schemes=("https",), hosts=(), suffixes=()) -> str:
    """Validate an outbound URL before any request (SSRF / redirect guard)."""
    if type(url) is not str or len(url) > 4096 or any(ord(c) < 32 for c in url):
        raise ChatExportError("input")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise ChatExportError("input") from None
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        raise ChatExportError("input") from None
    if (parts.scheme not in schemes or not host or parts.username or parts.password
            or port not in (None, 443, 80)
            or (port == 80 and parts.scheme != "http")
            or (port == 443 and parts.scheme != "https")):
        raise ChatExportError("input")
    allowed = host in {item.lower() for item in hosts} or any(
        host.endswith("." + item.lower().lstrip(".")) for item in suffixes)
    if not allowed:
        raise ChatExportError("input")
    return host


def _check_target_dir(path: Path) -> Path:
    path = Path(path)
    if path.exists() and not path.is_dir():
        raise ChatExportError("storage")
    return path


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + "-", suffix=".tmp", dir=path.parent)
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))




def _load_legacy_raw(out_dir: Path, platform: str) -> dict:
    path = Path(out_dir) / "raw.json"
    if not path.exists():
        return {}
    try:
        if path.stat().st_size > MAX_BASELINE_BYTES:
            raise ChatExportError("storage")
        value = json.loads(path.read_text(encoding="utf-8"))
    except ChatExportError:
        raise
    except (OSError, ValueError, UnicodeError):
        raise ChatExportError("storage", detail="旧 raw.json 无法读取，已停止导出以保护历史记录") from None
    if not isinstance(value, dict) or not isinstance(value.get("convs"), list):
        raise ChatExportError("storage", detail="旧 raw.json 结构不合法，已停止导出以保护历史记录")
    if value.get("fixed") is not True:
        return {}
    if value.get("platform") not in (None, platform):
        raise ChatExportError("storage", detail="旧导出记录不属于当前平台，已停止导出")
    return value


def ensure_store(out_dir: Path, platform: str) -> bool:
    """Ensure the platform SQLite store exists, migrating legacy raw.json once.

    Returns True when a usable database was present or created; legacy raw.json
    is never modified or deleted.
    """
    out_dir = Path(out_dir)
    db_path = out_dir / DB_NAME
    if db_path.exists():
        return True
    legacy = _load_legacy_raw(out_dir, platform)
    if not legacy:
        return False
    legacy = dict(legacy)
    if not legacy.get("platform"):
        legacy["platform"] = platform
    if not legacy.get("platformName"):
        legacy["platformName"] = PLATFORMS.get(platform, {}).get("name", "")
    try:
        _store.write_payload(out_dir, legacy)
    except _store.StoreError as exc:
        raise ChatExportError("storage", detail=str(exc)) from None
    return True


def load_baseline(out_dir: Path, platform: str) -> dict:
    out_dir = Path(out_dir)
    try:
        if not ensure_store(out_dir, platform):
            return {}
        payload = _store.read_payload(out_dir, platform)
    except _store.StoreError as exc:
        raise ChatExportError("storage", detail=str(exc)) from None
    if not payload or payload.get("fixed") is not True:
        return {}
    if payload.get("platform") not in (None, platform):
        raise ChatExportError("storage", detail="本地聊天记录不属于当前平台")
    return payload


def write_baseline(out_dir: Path, platform: str, payload: dict, *, check_progress=None, before_commit=None) -> None:
    """Persist a normalized payload through the sole SQLite store writer."""
    try:
        if payload.get("platform") not in (None, platform):
            raise ChatExportError("storage", detail="本地聊天记录不属于当前平台")
        _store.write_payload(Path(out_dir), payload, check_progress=check_progress, before_commit=before_commit)
    except _store.StoreError as exc:
        raise ChatExportError("storage", detail=str(exc)) from None


def normalize_conversations(convs: list[dict], *,
                            max_messages: int = MAX_MESSAGES_PER_CONV) -> list[dict]:
    result = []
    for conv in convs or []:
        if not isinstance(conv, dict):
            continue
        item = dict(conv)
        messages = [m for m in (item.get("messages") or []) if isinstance(m, dict)]
        messages.sort(key=lambda m: (m.get("ts") or 0, str(m.get("id") or "")))
        if max_messages > 0:
            messages = messages[:max_messages]
        item["messages"] = messages
        item["count"] = len(item["messages"])
        result.append(item)
        if len(result) >= MAX_CONVERSATIONS:
            break
    result.sort(
        key=lambda item: (bool(item["count"]),
                          item["messages"][-1].get("ts", 0) if item["count"] else 0),
        reverse=True,
    )
    return result


_AVATAR_REL_RE = re.compile(r"^avatars/[^/\\\x00-\x1f\x7f]+$")


def list_local_avatars(out_dir: Path) -> set[str]:
    """Return the local avatar relative paths available in one export folder."""
    folder = Path(out_dir) / "avatars"
    try:
        return {
            f"avatars/{entry.name}"
            for entry in folder.iterdir()
            if entry.is_file() and not entry.name.startswith(".")
        }
    except OSError:
        return set()


def normalize_avatar_rel(value) -> str:
    """Normalize a local avatar path and reject traversal or remote values."""
    text = str(value or "").strip().replace("\\", "/")
    if not text or len(text) > 240 or not _AVATAR_REL_RE.match(text):
        return ""
    return text


def safe_local_avatar(value, existing: set[str]) -> str:
    rel = normalize_avatar_rel(value)
    return rel if rel and rel in existing else ""


def legacy_conversation_avatars(platform: str, conv: dict) -> tuple[str, ...]:
    # Old Douyin direct conversations stored their localized avatar as
    # ``avatars/conv_<sanitized uid>.webp`` even when the migrated row lost the
    # avatar column; reuse that existing index before falling back to messages.
    uid = str(conv.get("uid") or "").strip()
    if platform != "douyin" or not uid:
        return ()
    safe_uid = re.sub(r"[^0-9A-Za-z_]+", "_", uid)
    return tuple(f"avatars/conv_{safe_uid}.{ext}" for ext in ("webp", "jpg", "jpeg", "png"))


def resolve_conversation_avatar(out_dir_or_existing, platform: str, conv: dict) -> str:
    """Resolve a conversation avatar to an existing local file or remote URL."""
    existing = (out_dir_or_existing if isinstance(out_dir_or_existing, set)
                else list_local_avatars(out_dir_or_existing))
    raw = str(conv.get("avatar") or "").strip()
    local = safe_local_avatar(raw, existing)
    if local:
        return local
    local = next((rel for rel in legacy_conversation_avatars(platform, conv) if rel in existing), "")
    if local:
        return local
    if raw.startswith(("http://", "https://")):
        return raw
    return ""


def enrich_conversation_avatars(out_dir: Path, platform: str, convs: list[dict],
                                fallback_lookup=None) -> None:
    """Fill missing conversation avatars from local files/index without DB writes."""
    existing = list_local_avatars(out_dir)
    pending: list[dict] = []
    for conv in convs:
        if not isinstance(conv, dict):
            continue
        resolved = resolve_conversation_avatar(existing, platform, conv)
        if resolved:
            conv["avatar"] = resolved
        else:
            raw = str(conv.get("avatar") or "").strip()
            conv["avatar"] = raw if raw.startswith(("http://", "https://")) else ""
            if not conv.get("isGroup"):
                pending.append(conv)
    if not pending or not callable(fallback_lookup):
        return
    uids = [str(conv.get("uid") or "") for conv in pending if conv.get("uid")]
    if not uids:
        return
    try:
        fallback = fallback_lookup(uids)
    except Exception:
        fallback = {}
    if not isinstance(fallback, dict):
        return
    for conv in pending:
        rel = safe_local_avatar(fallback.get(str(conv.get("uid") or "")), existing)
        if rel:
            conv["avatar"] = rel


def hydrate_payload_avatars(out_dir: Path, platform: str, payload: dict) -> None:
    """Apply local avatar/index fallbacks to an in-memory viewer payload.

    This is display hydration only: message avatars missing in older migrated
    records reuse the conversation avatar or the sender's local avatar index,
    and unresolved users keep an empty value so the viewer draws a monogram.
    """
    if not isinstance(payload, dict):
        return
    existing = list_local_avatars(out_dir)
    me = payload.get("me") if isinstance(payload.get("me"), dict) else {}
    me_uid = str(me.get("uid") or "")
    if me:
        me_local = safe_local_avatar(me.get("avatar"), existing)
        if me_local:
            me["avatar"] = me_local
    me_avatar = safe_local_avatar(me.get("avatar"), existing) if me else ""
    for conv in payload.get("convs") or []:
        if not isinstance(conv, dict):
            continue
        messages = conv.get("messages") if isinstance(conv.get("messages"), list) else []
        from_counts: dict[str, Counter] = defaultdict(Counter)
        name_counts: dict[str, Counter] = defaultdict(Counter)
        total_counts: Counter = Counter()
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("direction") == "outgoing":
                continue
            rel = safe_local_avatar(msg.get("avatar"), existing)
            if not rel:
                continue
            sender = str(msg.get("from") or "")
            if sender:
                from_counts[sender][rel] += 1
            sender_name = str(msg.get("fromName") or "")
            if sender_name:
                name_counts[sender_name][rel] += 1
            total_counts[rel] += 1
        is_group = bool(conv.get("isGroup"))
        conv_avatar = safe_local_avatar(
            resolve_conversation_avatar(existing, platform, conv), existing
        )
        if not conv_avatar and not is_group and total_counts:
            conv_avatar = total_counts.most_common(1)[0][0]
        if conv_avatar:
            conv["avatar"] = conv_avatar
        else:
            raw = str(conv.get("avatar") or "").strip()
            conv["avatar"] = raw if raw.startswith(("http://", "https://")) else ""
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            current = safe_local_avatar(msg.get("avatar"), existing)
            if current:
                msg["avatar"] = current
                continue
            direction = msg.get("direction")
            sender = str(msg.get("from") or "")
            if direction == "outgoing" or (
                    direction not in ("incoming", "outgoing") and me_uid and sender == me_uid):
                resolved = me_avatar
            elif not is_group:
                resolved = conv_avatar
            else:
                resolved = ""
                if sender and from_counts.get(sender):
                    resolved = from_counts[sender].most_common(1)[0][0]
                elif msg.get("fromName") and name_counts.get(str(msg.get("fromName"))):
                    resolved = name_counts[str(msg.get("fromName"))].most_common(1)[0][0]
            if resolved:
                msg["avatar"] = resolved
            else:
                raw = str(msg.get("avatar") or "").strip()
                msg["avatar"] = raw if raw.startswith(("http://", "https://")) else ""


def render_viewer_html(template_path: Path, payload: dict) -> str:
    try:
        source = Path(template_path).read_text(encoding="utf-8")
    except OSError:
        raise ChatExportError("storage", detail="离线查看模板不可用") from None
    if "__DATA__" not in source:
        raise ChatExportError("storage", detail="离线查看模板格式不正确")
    # Keep local sources out of HTML, search and TXT even if an old payload
    # has no platform label. Do not mutate the SQLite baseline on a rebuild.
    douyin = payload.get("platform") == "douyin"
    payload = {**payload, "convs": [
        {**conv, "messages": [display_message(m) if douyin or DOUYIN_SOURCE in m else m
                             for m in conv.get("messages", [])]}
        for conv in payload.get("convs", [])
    ]}
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return source.replace("__DATA__", encoded, 1)


def _publish_douyin(out_dir: Path, page: Path, html: str, payload: dict, should_stop, identity_check) -> None:
    """Keep the prior viewer until the SQLite transaction has committed."""
    def check_cancelled():
        if should_stop and should_stop():
            raise ChatExportError("cancelled")

    def check_owner():
        check_cancelled()
        if identity_check and not identity_check():
            raise ChatExportError("identity")

    check_owner()
    # A unique sibling prevents competing exports sharing a fixed .tmp path.
    work = Path(tempfile.mkdtemp(prefix=".chat-export-", dir=out_dir))
    staged, previous = work / "viewer.tmp", work / "previous.tmp"
    published = False
    keep_backup = False

    def publish():
        nonlocal published
        check_owner()
        os.replace(staged, page)
        published = True

    try:
        atomic_write_text(staged, html)
        if page.exists():
            if not page.is_file() or page.stat().st_size > _store.MAX_DB_BYTES:
                raise ChatExportError("storage", detail="无法安全保留原有离线页面")
            shutil.copyfile(page, previous)
        check_owner()
        write_baseline(out_dir, "douyin", payload, check_progress=check_cancelled, before_commit=publish)
    except BaseException:
        if published:
            try:
                if previous.exists():
                    os.replace(previous, page)
                else:
                    page.unlink(missing_ok=True)
            except OSError:
                keep_backup = True
                raise ChatExportError("storage", detail="离线页面恢复失败，已保留恢复文件") from None
        raise
    finally:
        if not keep_backup:
            try:
                staged.unlink(missing_ok=True)
                previous.unlink(missing_ok=True)
                work.rmdir()
            except OSError:
                pass


def finish_export(out_dir: Path, template_path: Path, platform: str, me: dict,
                  convs: list[dict], *, remark: str = "", should_stop=None,
                  identity_check=None, max_messages: int = MAX_MESSAGES_PER_CONV) -> dict:
    out_dir = _check_target_dir(out_dir)
    meta = platform_meta(platform)
    clean_me = dict(me or {})
    if remark:
        clean_me["remark"] = normalize_remark(remark)
    normalized = normalize_conversations(convs, max_messages=max_messages)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "platform": platform,
        "platformName": meta["name"],
        "exportedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "me": clean_me,
        "fixed": True,
        "total": sum(item["count"] for item in normalized),
        "convs": normalized,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    page = ensure_within(out_dir, out_dir / meta["viewer_name"])
    hydrate_payload_avatars(out_dir, platform, payload)
    html = render_viewer_html(template_path, payload)
    if platform == "douyin":
        _publish_douyin(out_dir, page, html, payload, should_stop, identity_check)
        return payload
    page_tmp = page.with_name(page.name + ".tmp")
    atomic_write_text(page_tmp, html)
    try:
        write_baseline(out_dir, platform, payload)
        os.replace(page_tmp, page)
    finally:
        if page_tmp.exists():
            try:
                page_tmp.unlink()
            except OSError:
                pass
    return payload


def reread_viewer(out_dir: Path, template_path: Path, platform: str, payload: dict) -> None:
    """Re-render HTML after a local record change without touching the database."""
    meta = platform_meta(platform)
    out_dir = _check_target_dir(out_dir)
    page = ensure_within(out_dir, out_dir / meta["viewer_name"])
    hydrate_payload_avatars(out_dir, platform, payload)
    html = render_viewer_html(template_path, payload)
    atomic_write_text(page, html)


def safe_summary(payload: dict, platform: str) -> dict:
    convs = payload.get("convs") if isinstance(payload, dict) else []
    convs = convs if isinstance(convs, list) else []
    total = sum(len(c.get("messages") or []) for c in convs if isinstance(c, dict))
    return {
        "platform": platform,
        "conversations": len(convs),
        "messages": total,
        "exported_at": str(payload.get("exportedAt") or "") if isinstance(payload, dict) else "",
        "me_name": str(((payload.get("me") or {}) if isinstance(payload, dict) else {}).get("name") or ""),
    }
