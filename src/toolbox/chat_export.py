"""Chat record export service (Qt-free L3).

Data storage contract:
- ``config/chat_export.json`` (owner: this module; readers: desktop page;
  single writer guarded by ``_CONFIG_LOCK`` with atomic replace):
  Schema 1 accepts ``remarks`` (platform -> display remark, max 40 chars) and
  optional ``pinned`` (platform -> unique conversation UID list). These local
  display preferences are primary metadata, never credentials; pinning does
  not modify the message database or derived HTML. Pins survive exports and
  are removed when their local conversation is deleted.
- Export output: registered category ``chat_export`` ("本地工具/聊天记录"),
  one sub-directory per platform. ``chat_export.db`` (SQLite) is the primary
  baseline; legacy ``raw.json`` is migrated on first read and left untouched.
  ``{平台}聊天记录.html`` is derived and rewritten atomically. Retention is
  user-controlled (page delete action or removing the platform folder).
- Credentials are read only through ``auth.cookie_identity_snapshot`` and are
  passed to adapters in memory; nothing here stores or logs credentials.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from datetime import date
from pathlib import Path

import auth
from . import chat_export_store as _store
from . import config_manager
from .chat_export_common import (
    ChatExportError, MAX_MESSAGES_PER_CONV, PLATFORM_ORDER, PLATFORMS, account_display_name,
    enrich_conversation_avatars, ensure_store, list_local_avatars, normalize_conversation_options,
    normalize_conversations, normalize_only_ids, normalize_remark, platform_meta, reread_viewer,
    safe_summary, write_baseline,
)

CATEGORY = "chat_export"
TEMPLATE_PATH = Path(__file__).resolve().parent / "chat_export_assets" / "viewer.html"
_CONFIG_LOCK = threading.RLock()
_OUTPUT_LOCKS: dict[str, threading.Lock] = {platform: threading.Lock() for platform in PLATFORM_ORDER}
_MAX_CONFIG_BYTES = 256 * 1024
_MAX_PINNED_PER_PLATFORM = 1000


def platforms() -> list[dict]:
    """Public page metadata (no paths or credentials)."""
    return [{
        "key": key,
        "name": PLATFORMS[key]["name"],
        "viewer_name": PLATFORMS[key]["viewer_name"],
        "transport": PLATFORMS[key]["transport"],
        "is_browser": key == "taobao",
    } for key in PLATFORM_ORDER]


def _platform(platform: str) -> str:
    if type(platform) is not str or platform not in PLATFORMS:
        raise ChatExportError("input")
    return platform


def _config_path() -> Path:
    return Path(config_manager.get_config_dir()) / "chat_export.json"


def _valid_conversation_uid(value) -> bool:
    return (type(value) is str and bool(value) and len(value) <= 200
            and value == value.strip()
            and not any(ord(ch) < 32 or ord(ch) == 127
                        or 0xD800 <= ord(ch) <= 0xDFFF for ch in value))


def _load_config(*, strict: bool = False) -> dict:
    path = _config_path()
    if not path.exists():
        return {"schema_version": 1, "remarks": {}, "pinned": {}}
    try:
        if path.stat().st_size > _MAX_CONFIG_BYTES:
            raise ValueError("too large")
        value = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(value, dict)
                or type(value.get("schema_version", 1)) is not int
                or value.get("schema_version", 1) != 1
                or not isinstance(value.get("remarks", {}), dict)
                or not isinstance(value.get("pinned", {}), dict)):
            raise ValueError("invalid config")
    except (OSError, ValueError, UnicodeError):
        if strict:
            raise ChatExportError("storage", detail="聊天显示设置无法读取，已保留原文件") from None
        return {"schema_version": 1, "remarks": {}, "pinned": {}}
    remarks = value.get("remarks", {})
    clean = {}
    for key, item in remarks.items():
        if key in PLATFORMS:
            try:
                clean[key] = normalize_remark(item)
            except ChatExportError:
                if strict:
                    raise ChatExportError("storage", detail="聊天显示设置格式不正确，已保留原文件") from None
    pinned = {}
    for key, items in value.get("pinned", {}).items():
        if key not in PLATFORMS:
            continue
        if (not isinstance(items, list) or len(items) > _MAX_PINNED_PER_PLATFORM
                or any(not _valid_conversation_uid(item) for item in items)):
            if strict:
                raise ChatExportError("storage", detail="聊天置顶设置格式不正确，已保留原文件")
            continue
        pinned[key] = list(dict.fromkeys(items))
    return {"schema_version": 1, "remarks": clean, "pinned": pinned}


def _save_config(data: dict) -> None:
    path = _config_path()
    payload = json.dumps({"schema_version": 1, "remarks": data.get("remarks") or {},
                          "pinned": data.get("pinned") or {}},
                         ensure_ascii=False, indent=1)
    if len(payload.encode("utf-8")) > _MAX_CONFIG_BYTES:
        raise ChatExportError("limit", detail="聊天显示设置已达到大小上限")
    temp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".chat_export-", suffix=".tmp", dir=path.parent)
        temp = Path(temp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    except OSError:
        raise ChatExportError("storage", detail="聊天显示设置保存失败，已保留原设置") from None
    finally:
        if temp is not None:
            try:
                if temp.exists():
                    temp.unlink()
            except OSError:
                pass


def get_remark(platform: str) -> str:
    _platform(platform)
    with _CONFIG_LOCK:
        return normalize_remark(_load_config()["remarks"].get(platform, ""))




def account_status(platform: str) -> dict:
    """Local-only login presence and standard display name; no network call."""
    _platform(platform)
    remark = get_remark(platform)
    logged_in = False
    try:
        logged_in = bool(auth.get_cookie(platform))
    except Exception:
        logged_in = False
    return {
        "platform": platform,
        "logged_in": logged_in,
        "remark": remark,
        "display_name": account_display_name(remark),
        "state_text": "已登录" if logged_in else "未登录",
    }


def export_dir(platform: str, *, create: bool = False) -> Path:
    _platform(platform)
    try:
        return Path(config_manager.export_output_dir(CATEGORY, _platform(platform), create=create))
    except OSError:
        raise ChatExportError("storage", detail="导出目录不可用，请检查全局设置中的路径和目录权限") from None


def viewer_path(platform: str) -> Path:
    return export_dir(platform, create=False) / platform_meta(platform)["viewer_name"]


def avatar_catalog(platform: str) -> set[str]:
    """Local avatar files available for one platform viewer (read-only)."""
    _platform(platform)
    try:
        return list_local_avatars(export_dir(platform, create=False))
    except (ChatExportError, OSError):
        return set()


def sticker_preview(relative: str) -> dict:
    """Read a local Douyin sticker only. Return bounded RGBA pixels for Qt."""
    from .chat_export_douyin_source import STICKER_FILE
    from .image_safety import image_raster

    if type(relative) is not str or not STICKER_FILE.fullmatch(relative):
        return {}
    try:
        path = export_dir("douyin", create=False) / relative
        image_format = {".jpg": "JPEG", ".png": "PNG", ".webp": "WEBP", ".gif": "GIF"}[path.suffix]
        return image_raster(path, max_bytes=8 * 1024 * 1024, max_pixels=16_000_000,
                            max_side=4096, max_frames=256, max_total_pixels=64_000_000,
                            allowed_formats=(image_format,), side=192, timeout=5)
    except (OSError, ValueError, ChatExportError):
        return {}


def _read_payload(platform: str) -> dict:
    out_dir = export_dir(platform, create=False)
    try:
        if not ensure_store(out_dir, platform):
            return {}
        payload = _store.read_payload(out_dir, platform)
    except _store.StoreError as exc:
        raise ChatExportError("storage", detail=str(exc)) from None
    if not isinstance(payload, dict) or not isinstance(payload.get("convs"), list):
        raise ChatExportError("storage", detail="本地聊天记录结构不合法")
    if payload.get("platform") not in (None, platform):
        raise ChatExportError("storage", detail="本地聊天记录不属于当前平台")
    return payload


def _empty_summary(platform: str, remark: str = "") -> dict:
    return {
        "platform": platform, "has_export": False, "conversations": 0,
        "messages": 0, "exported_at": "", "me_name": "",
        "viewer_exists": False, "remark": remark,
    }


def _lightweight_panel(platform: str, out_dir: Path, *,
                       info: dict | None = None, config: dict | None = None,
                       enrich_avatars: bool = True) -> tuple[dict, dict]:
    if info is None:
        if not ensure_store(out_dir, platform):
            return {}, {}
        info = _store.read_panel(out_dir, platform)
    if not info or info.get("fixed") is not True:
        return {}, {}
    if config is None:
        with _CONFIG_LOCK:
            config = _load_config()
    me = info.get("me") if isinstance(info.get("me"), dict) else {}
    convs = info.get("convs") if isinstance(info.get("convs"), list) else []
    pinned = set(config.get("pinned", {}).get(platform, []))
    convs = [{**conv, "pinned": str(conv.get("uid") or "") in pinned}
             for conv in convs if isinstance(conv, dict)]
    convs.sort(key=lambda conv: not conv["pinned"])
    if enrich_avatars:
        enrich_conversation_avatars(
            out_dir, platform, convs,
            lambda uids: _store.conversation_avatar_fallbacks(out_dir, platform, uids),
        )
    payload = {
        "schema_version": info.get("schema_version"),
        "platform": platform,
        "platformName": info.get("platformName") or "",
        "exportedAt": info.get("exportedAt") or "",
        "me": me,
        "fixed": True,
        "total": int(info.get("total") or 0),
        "convs": convs,
    }
    summary = {
        "platform": platform,
        "has_export": True,
        "conversations": len(convs),
        "messages": int(info.get("total") or 0),
        "exported_at": str(info.get("exportedAt") or ""),
        "me_name": str(me.get("name") or ""),
        "viewer_exists": viewer_path(platform).is_file(),
        "remark": config.get("remarks", {}).get(platform, ""),
    }
    return summary, payload


def summary(platform: str) -> dict:
    _platform(platform)
    remark = get_remark(platform)
    try:
        out_dir = export_dir(platform, create=False)
        summary_value, _payload = _lightweight_panel(platform, out_dir)
    except (ChatExportError, _store.StoreError):
        summary_value = {}
    return summary_value or _empty_summary(platform, remark)




def panel_data(platform: str) -> dict:
    """Single lightweight read used by the desktop page refresh worker."""
    _platform(platform)
    remark = get_remark(platform)
    try:
        out_dir = export_dir(platform, create=False)
        summary_value, payload = _lightweight_panel(platform, out_dir)
    except (ChatExportError, _store.StoreError):
        summary_value, payload = {}, {}
    if not summary_value:
        summary_value = _empty_summary(platform, remark)
        payload = {}
    return {"summary": summary_value, "payload": payload}


def set_conversation_pinned(platform: str, conv_uid: str, pinned: bool) -> dict:
    """Persist a local pin using conversation summaries only; no account access.

    Returns the same lightweight shape as ``panel_data``. Both pin groups keep
    the database conversation order; cancelling a pin restores that order.
    Avatar enrichment is left to ordinary panel refreshes so a pin never
    scans messages for fallback avatars; the page retains its existing avatars.
    """
    _platform(platform)
    if not _valid_conversation_uid(conv_uid) or type(pinned) is not bool:
        raise ChatExportError("input", detail="会话置顶参数格式不正确")
    lock = _OUTPUT_LOCKS[platform]
    if not lock.acquire(blocking=False):
        raise ChatExportError("blocked", detail="该平台已有聊天任务在进行")
    try:
        out_dir = export_dir(platform, create=False)
        info = _store.read_panel(out_dir, platform)
        if info.get("fixed") is not True or not any(
                isinstance(item, dict) and item.get("uid") == conv_uid
                for item in info.get("convs", [])):
            raise ChatExportError("input", detail="未找到要置顶的本机会话")
        with _CONFIG_LOCK:
            config = _load_config(strict=True)
            pins = config["pinned"].get(platform, [])
            changed = (conv_uid in pins) != pinned
            if changed:
                pins = [uid for uid in pins if uid != conv_uid]
                if pinned:
                    if len(pins) >= _MAX_PINNED_PER_PLATFORM:
                        raise ChatExportError("limit", detail="当前平台的置顶会话数量已达到上限")
                    pins.append(conv_uid)
                if pins:
                    config["pinned"][platform] = pins
                else:
                    config["pinned"].pop(platform, None)
            summary_value, payload = _lightweight_panel(
                platform, out_dir, info=info, config=config, enrich_avatars=False,
            )
            if changed:
                _save_config(config)
            return {"summary": summary_value, "payload": payload}
    except _store.StoreNotFound:
        raise ChatExportError("empty", detail="本机暂无可置顶的会话") from None
    except _store.StoreError as exc:
        raise ChatExportError("storage", detail=str(exc)) from None
    except OSError:
        raise ChatExportError("storage", detail="聊天显示设置无法保存") from None
    finally:
        lock.release()


def load_conversation_messages(platform: str, conv_uid: str, *, limit: int = 120,
                               search: str = "", max_results: int = 200,
                               before_seq: int | None = None,
                               cancel_event: threading.Event | None = None) -> dict:
    """Read one conversation's visible message window from the SQLite store."""
    _platform(platform)
    if (type(conv_uid) is not str or not conv_uid or len(conv_uid) > 200
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in conv_uid)):
        raise ChatExportError("input", detail="会话 ID 格式不正确")
    if type(limit) is not int or not (1 <= limit <= 2000):
        raise ChatExportError("input")
    if before_seq is not None and (type(before_seq) is not int or before_seq < 0):
        raise ChatExportError("input", detail="消息分页位置格式不正确")
    if type(search) is not str or len(search) > 200 or any(
            ord(ch) < 32 and ch not in "\t" or ord(ch) == 127 for ch in search):
        raise ChatExportError("input", detail="搜索关键词格式不正确")
    if type(max_results) is not int or not (1 <= max_results <= 2000):
        raise ChatExportError("input")
    if cancel_event is not None and not isinstance(cancel_event, threading.Event):
        raise ChatExportError("input")
    if cancel_event is not None and cancel_event.is_set():
        raise ChatExportError("cancelled", detail="消息读取已取消")
    out_dir = export_dir(platform, create=False)
    try:
        if not ensure_store(out_dir, platform):
            raise ChatExportError("empty")
        page = _store.load_messages(
            out_dir, platform, conv_uid, limit=limit,
            search=search.strip(), max_results=max_results,
            before_seq=before_seq,
            cancel_event=cancel_event,
        )
        if platform == "douyin":
            from platforms.chat_export_douyin import local_message
            page["messages"] = [local_message(m) for m in page["messages"]]
        return page
    except _store.StoreCancelled:
        raise ChatExportError("cancelled", detail="消息读取已取消") from None
    except _store.StoreNotFound as exc:
        raise ChatExportError("input", detail=str(exc)) from None
    except _store.StoreError as exc:
        raise ChatExportError("storage", detail=str(exc)) from None


def export_conversation_document(platform: str, conv_uid: str, file_format: str, *,
                                 start: date | None = None, end: date | None = None,
                                 include_images: bool = False, pdf_renderer=None,
                                 progress=None, cancel_event=None) -> dict:
    """Export one local conversation. Never fetch, migrate or rewrite its store."""
    from .chat_export_documents import write_document
    from .native_media_directory import locked_directory

    _platform(platform)
    if not _valid_conversation_uid(conv_uid):
        raise ChatExportError("input", detail="请选择一个本机会话")
    lock = _OUTPUT_LOCKS[platform]
    if not lock.acquire(blocking=False):
        raise ChatExportError("storage", detail="该平台有任务进行中，请稍后重试")
    try:
        with locked_directory(export_dir(platform, create=False)) as directory:
            return write_document(directory, platform, conv_uid, file_format,
                                  start=start, end=end, include_images=include_images,
                                  pdf_renderer=pdf_renderer,
                                  progress=progress, cancel_event=cancel_event)
    except ChatExportError:
        raise
    except _store.StoreError as exc:
        raise ChatExportError("storage", detail=str(exc)) from None
    except FileNotFoundError:
        raise ChatExportError("empty", detail="未找到本机聊天记录，请刷新记录后重试") from None
    except (OSError, ValueError):
        raise ChatExportError("storage", detail="请检查本机记录、目录权限和剩余空间后重试") from None
    except Exception:
        raise ChatExportError("storage", detail="未能生成会话文件，请刷新记录后重试") from None
    finally:
        lock.release()


def delete_conversation(platform: str, conv_uid: str) -> dict:
    _platform(platform)
    if type(conv_uid) is not str or not conv_uid or len(conv_uid) > 200:
        raise ChatExportError("input")
    lock = _OUTPUT_LOCKS[platform]
    with lock:
        payload = _read_payload(platform)
        if not payload:
            raise ChatExportError("empty")
        convs = [item for item in payload.get("convs", [])
                 if isinstance(item, dict) and str(item.get("uid")) != conv_uid]
        if len(convs) == len(payload.get("convs", [])):
            raise ChatExportError("input", detail="未找到要删除的会话")
        payload["convs"] = normalize_conversations(convs, max_messages=0)
        payload["total"] = sum(len(item.get("messages") or []) for item in payload["convs"])
        out_dir = export_dir(platform, create=True)
        with _CONFIG_LOCK:
            _load_config(strict=True)
        write_baseline(out_dir, platform, payload)
        reread_viewer(out_dir, TEMPLATE_PATH, platform, payload)
        try:
            with _CONFIG_LOCK:
                config = _load_config(strict=True)
                pins = config["pinned"].get(platform, [])
                if conv_uid in pins:
                    config["pinned"][platform] = [uid for uid in pins if uid != conv_uid]
                    _save_config(config)
        except (ChatExportError, OSError):
            raise ChatExportError("storage", detail="本机会话已删除，但置顶设置未能清理，请刷新本机记录") from None
        return safe_summary(payload, platform)


def parse_only_ids_text(value: str) -> list[str]:
    """Parse the unified comma/whitespace separated conversation ID input."""
    if type(value) is not str or len(value) > 16000:
        raise ChatExportError("input", detail="会话 ID 文本过长或格式不正确")
    parts = [part.strip() for part in re.split(r"[,，\s]+", value) if part.strip()]
    return normalize_only_ids(parts)


def fetch_conversations(platform: str, *, log=None, progress=None, cancel_event=None) -> list[dict]:
    """Read selectable conversation names and IDs without writing export files."""
    _platform(platform)
    log = log or (lambda _message: None)
    progress = progress or (lambda _done, _total, _label: None)
    try:
        snapshot = auth.cookie_identity_snapshot(platform)
    except Exception:
        raise ChatExportError("auth") from None
    if not snapshot.enabled or not snapshot.value:
        raise ChatExportError("auth")
    token = snapshot.token
    cookie = snapshot.value

    def identity_check() -> bool:
        try:
            return auth.cookie_identity_snapshot(platform).token == token
        except Exception:
            return False

    should_stop = cancel_event.is_set if cancel_event is not None else None
    lock = _OUTPUT_LOCKS[platform]
    if not lock.acquire(blocking=False):
        raise ChatExportError("blocked", detail="该平台已有任务在进行")
    try:
        if platform == "weibo":
            from platforms.chat_export_weibo import fetch_conversations as fetch_list
            raw = fetch_list(cookie, should_stop=should_stop, identity_check=identity_check,
                             log=log, progress=progress)
        elif platform == "bilibili":
            from platforms.chat_export_bilibili import fetch_conversations as fetch_list
            raw = fetch_list(cookie, should_stop=should_stop, identity_check=identity_check,
                             log=log, progress=progress)
        elif platform == "taobao":
            from platforms.chat_export_taobao import fetch_conversations as fetch_list
            raw = fetch_list(cookie, should_stop=should_stop, identity_check=identity_check,
                             log=log, progress=progress)
        else:
            from platforms.chat_export_douyin import fetch_conversations as fetch_list
            raw = fetch_list(cookie, should_stop=should_stop, identity_check=identity_check,
                             log=log, progress=progress)
    except ChatExportError:
        raise
    except OSError:
        raise ChatExportError("storage") from None
    except Exception:
        raise ChatExportError("parse", detail="读取会话列表时出现异常，请稍后重试") from None
    finally:
        cookie = ""
        lock.release()
    if not identity_check():
        raise ChatExportError("identity")
    items = normalize_conversation_options(raw)
    if not items:
        raise ChatExportError("empty", detail="当前账号没有可选择的会话")
    return items


def run_export(platform: str, *, mode: str = "incremental", only_uid: str = "",
               urls: list[str] | None = None, only: str = "",
               only_ids: list[str] | None = None,
               max_dm: int = MAX_MESSAGES_PER_CONV, max_group: int = 3000,
               max_messages: int = 50000, log=None, progress=None, cancel_event=None) -> dict:
    _platform(platform)
    if mode not in ("incremental", "full"):
        raise ChatExportError("input")
    selected_ids = normalize_only_ids(only_ids, legacy=only_uid)
    log = log or (lambda _message: None)
    progress = progress or (lambda _done, _total, _label: None)
    try:
        snapshot = auth.cookie_identity_snapshot(platform)
    except Exception:
        raise ChatExportError("auth") from None
    if not snapshot.enabled or not snapshot.value:
        raise ChatExportError("auth")
    token = snapshot.token
    cookie = snapshot.value

    def identity_check() -> bool:
        try:
            return auth.cookie_identity_snapshot(platform).token == token
        except Exception:
            return False

    should_stop = cancel_event.is_set if cancel_event is not None else None
    out_dir = export_dir(platform, create=True)
    remark = get_remark(platform)
    lock = _OUTPUT_LOCKS[platform]
    if not lock.acquire(blocking=False):
        raise ChatExportError("blocked", detail="该平台已有导出任务在进行")
    try:
        if platform == "weibo":
            from platforms.chat_export_weibo import export
            payload = export(
                out_dir, cookie=cookie, mode=mode, max_dm=max_dm, max_group=max_group,
                only_ids=selected_ids, remark=remark, template_path=TEMPLATE_PATH,
                should_stop=should_stop, identity_check=identity_check, log=log, progress=progress,
            )
        elif platform == "bilibili":
            from platforms.chat_export_bilibili import export
            payload = export(
                out_dir, cookie=cookie, mode=mode, max_dm=max_dm, max_group=max_group,
                only_ids=selected_ids, remark=remark, template_path=TEMPLATE_PATH,
                should_stop=should_stop, identity_check=identity_check, log=log, progress=progress,
            )
        elif platform == "taobao":
            from platforms.chat_export_taobao import export
            payload = export(
                out_dir, cookie=cookie, mode=mode, urls=list(urls or []), only=only,
                only_ids=selected_ids, remark=remark, template_path=TEMPLATE_PATH,
                should_stop=should_stop, identity_check=identity_check, log=log, progress=progress,
            )
        else:
            from platforms.chat_export_douyin import export
            payload = export(
                out_dir, cookie=cookie, mode=mode, only=only, only_ids=selected_ids,
                max_messages=max_messages, remark=remark, template_path=TEMPLATE_PATH,
                should_stop=should_stop, identity_check=identity_check, log=log, progress=progress,
            )
    except ChatExportError:
        raise
    except OSError:
        raise ChatExportError("storage") from None
    except Exception:
        raise ChatExportError("parse", detail="导出过程出现异常，请稍后重试") from None
    finally:
        cookie = ""
        lock.release()
    result = safe_summary(payload, platform)
    if platform == "douyin":
        result["repaired"] = int(payload.get("repaired") or 0)
        result["unresolved"] = int(payload.get("unresolved") or 0)
        result["preserved"] = int(payload.get("preserved") or 0)
        result["stickers_saved"] = int(payload.get("stickers_saved") or 0)
        result["stickers_missing"] = int(payload.get("stickers_missing") or 0)
    return result


def update_conversation(platform: str, conv_uid: str, *,
                        max_dm: int = MAX_MESSAGES_PER_CONV, max_group: int = 3000,
                        max_messages: int = 50000, log=None, progress=None,
                        cancel_event=None) -> dict:
    """Incrementally refresh one existing local conversation, preserving all others."""
    _platform(platform)
    selected = normalize_only_ids([conv_uid])
    if len(selected) != 1:
        raise ChatExportError("input", detail="请选择一个会话")
    uid = selected[0]
    out_dir = export_dir(platform, create=False)
    try:
        if not ensure_store(out_dir, platform):
            raise ChatExportError("empty")
        before_info = _store.read_panel(out_dir, platform)
    except _store.StoreError as exc:
        raise ChatExportError("storage", detail=str(exc)) from None
    before_conv = next(
        (item for item in (before_info.get("convs") or [])
         if isinstance(item, dict) and str(item.get("uid")) == uid),
        None,
    )
    if before_conv is None:
        raise ChatExportError("input", detail="未找到要更新的本机会话")
    before = int(before_conv.get("count") or 0)
    summary = run_export(
        platform, mode="incremental", only_ids=[uid],
        max_dm=max_dm, max_group=max_group, max_messages=max_messages,
        log=log, progress=progress, cancel_event=cancel_event,
    )
    try:
        after_info = _store.read_panel(out_dir, platform)
    except _store.StoreError as exc:
        raise ChatExportError("storage", detail=str(exc)) from None
    after_conv = next(
        (item for item in (after_info.get("convs") or [])
         if isinstance(item, dict) and str(item.get("uid")) == uid),
        None,
    )
    if after_conv is None:
        raise ChatExportError("storage", detail="更新后未找到该本机会话")
    after = int(after_conv.get("count") or 0)
    result = dict(summary)
    result.update({
        "uid": uid,
        "name": str(after_conv.get("name") or uid),
        "before": before,
        "after": after,
        "added": max(0, after - before),
    })
    return result


def localize_voices(platform: str, *, log=None, progress=None,
                    cancel_event=None) -> dict:
    """Save voice messages still pointing at remote URLs into the local export folder."""
    _platform(platform)
    if platform != "douyin":
        raise ChatExportError("unsupported", detail="当前平台的语音随导出保存到本地")
    log = log or (lambda _message: None)
    progress = progress or (lambda _done, _total, _label: None)
    should_stop = cancel_event.is_set if cancel_event is not None else None
    lock = _OUTPUT_LOCKS[platform]
    if not lock.acquire(blocking=False):
        raise ChatExportError("blocked", detail="该平台已有任务在进行")
    try:
        out_dir = export_dir(platform, create=False)
        payload = _read_payload(platform)
        if not payload:
            raise ChatExportError("empty", detail="本机暂无导出记录")
        from platforms.chat_export_douyin import localize_profile_voices
        result = localize_profile_voices(
            out_dir, payload, should_stop=should_stop, log=log, progress=progress)
        if result.get("downloaded"):
            write_baseline(out_dir, platform, payload)
            reread_viewer(out_dir, TEMPLATE_PATH, platform, payload)
        return result
    finally:
        lock.release()
