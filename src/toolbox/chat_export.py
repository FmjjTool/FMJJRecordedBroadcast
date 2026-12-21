"""Chat record export service (Qt-free L3).

Data storage contract:
- ``config/chat_export.json`` (owner: this module; readers: desktop page;
  single writer guarded by ``_CONFIG_LOCK`` with atomic replace):
  ``{"schema_version": 1, "remarks": {"<platform>": "<remark>"}}``.
  Contains only local display remarks (max 40 chars), never credentials.
- Export output: registered category ``chat_export`` ("本地工具/聊天记录"),
  one sub-directory per platform. ``raw.json`` is the primary baseline;
  ``{平台}聊天记录.html`` is derived and rewritten atomically. Retention is
  user-controlled (page delete action or removing the platform folder).
- Credentials are read only through ``auth.cookie_identity_snapshot`` and are
  passed to adapters in memory; nothing here stores or logs credentials.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path

import auth
from . import config_manager
from .chat_export_common import (
    ChatExportError,
    MAX_BASELINE_BYTES,
    MAX_MESSAGES_PER_CONV,
    PLATFORM_ORDER,
    PLATFORMS,
    account_display_name,
    normalize_conversations,
    normalize_remark,
    platform_meta,
    reread_viewer,
    safe_summary,
    write_json_atomic,
)

CATEGORY = "chat_export"
TEMPLATE_PATH = Path(__file__).resolve().parent / "chat_export_assets" / "viewer.html"
_CONFIG_LOCK = threading.RLock()
_OUTPUT_LOCKS: dict[str, threading.Lock] = {platform: threading.Lock() for platform in PLATFORM_ORDER}


def platforms() -> list[dict]:
    """Public page metadata (no paths or credentials)."""
    return [{
        "key": key,
        "name": PLATFORMS[key]["name"],
        "viewer_name": PLATFORMS[key]["viewer_name"],
        "transport": PLATFORMS[key]["transport"],
        "is_browser": key in ("taobao", "douyin"),
    } for key in PLATFORM_ORDER]


def _platform(platform: str) -> str:
    if type(platform) is not str or platform not in PLATFORMS:
        raise ChatExportError("input")
    return platform


def _config_path() -> Path:
    return Path(config_manager.get_config_dir()) / "chat_export.json"


def _load_config() -> dict:
    path = _config_path()
    if not path.exists():
        return {"schema_version": 1, "remarks": {}}
    try:
        if path.stat().st_size > 256 * 1024:
            raise ValueError("too large")
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return {"schema_version": 1, "remarks": {}}
    remarks = value.get("remarks") if isinstance(value, dict) else None
    clean = {}
    if isinstance(remarks, dict):
        for key, item in remarks.items():
            if key in PLATFORMS:
                try:
                    clean[key] = normalize_remark(item)
                except ChatExportError:
                    continue
    return {"schema_version": 1, "remarks": clean}


def _save_config(data: dict) -> None:
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"schema_version": 1, "remarks": data.get("remarks") or {}},
                         ensure_ascii=False, indent=1)
    fd, temp_name = tempfile.mkstemp(prefix=".chat_export-", suffix=".tmp", dir=path.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def get_remark(platform: str) -> str:
    _platform(platform)
    with _CONFIG_LOCK:
        return normalize_remark(_load_config()["remarks"].get(platform, ""))


def set_remark(platform: str, value: str) -> str:
    _platform(platform)
    clean = normalize_remark(value)
    with _CONFIG_LOCK:
        data = _load_config()
        if clean:
            data["remarks"][platform] = clean
        else:
            data["remarks"].pop(platform, None)
        _save_config(data)
    return clean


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


def _read_payload(platform: str) -> dict:
    out_dir = export_dir(platform, create=False)
    raw = out_dir / "raw.json"
    if not raw.exists():
        return {}
    try:
        if raw.stat().st_size > MAX_BASELINE_BYTES:
            raise ChatExportError("storage")
        value = json.loads(raw.read_text(encoding="utf-8"))
    except ChatExportError:
        raise
    except (OSError, ValueError, UnicodeError):
        raise ChatExportError("storage", detail="本地聊天记录文件无法读取") from None
    if not isinstance(value, dict) or not isinstance(value.get("convs"), list):
        raise ChatExportError("storage", detail="本地聊天记录文件结构不合法")
    if value.get("platform") not in (None, platform):
        raise ChatExportError("storage", detail="本地聊天记录不属于当前平台")
    return value


def summary(platform: str) -> dict:
    _platform(platform)
    try:
        payload = _read_payload(platform)
    except ChatExportError:
        payload = {}
    if not payload:
        return {
            "platform": platform, "has_export": False, "conversations": 0,
            "messages": 0, "exported_at": "", "me_name": "",
            "viewer_exists": False, "remark": get_remark(platform),
        }
    base = safe_summary(payload, platform)
    base.update({
        "has_export": True,
        "viewer_exists": viewer_path(platform).is_file(),
        "remark": get_remark(platform),
    })
    return base


def load_viewer_data(platform: str) -> dict:
    _platform(platform)
    payload = _read_payload(platform)
    if not payload or payload.get("fixed") is not True:
        return {}
    return payload


def panel_data(platform: str) -> dict:
    """Single read used by the desktop page refresh worker."""
    _platform(platform)
    try:
        payload = _read_payload(platform)
    except ChatExportError:
        payload = {}
    if payload and payload.get("fixed") is True:
        base = safe_summary(payload, platform)
        summary = {
            **base, "platform": platform, "has_export": True,
            "viewer_exists": viewer_path(platform).is_file(),
            "remark": get_remark(platform),
        }
    else:
        payload = {}
        summary = {
            "platform": platform, "has_export": False, "conversations": 0,
            "messages": 0, "exported_at": "", "me_name": "",
            "viewer_exists": False, "remark": get_remark(platform),
        }
    return {"summary": summary, "payload": payload}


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
        payload["convs"] = normalize_conversations(convs)
        payload["total"] = sum(len(item.get("messages") or []) for item in payload["convs"])
        out_dir = export_dir(platform, create=True)
        write_json_atomic(out_dir / "raw.json", payload)
        reread_viewer(out_dir, TEMPLATE_PATH, platform, payload)
        return safe_summary(payload, platform)


def run_export(platform: str, *, mode: str = "incremental", only_uid: str = "",
               urls: list[str] | None = None, only: str = "",
               max_dm: int = MAX_MESSAGES_PER_CONV, max_group: int = 3000,
               max_messages: int = 50000, log=None, progress=None, cancel_event=None) -> dict:
    _platform(platform)
    if mode not in ("incremental", "full"):
        raise ChatExportError("input")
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
                only_uid=only_uid, remark=remark, template_path=TEMPLATE_PATH,
                should_stop=should_stop, identity_check=identity_check, log=log, progress=progress,
            )
        elif platform == "bilibili":
            from platforms.chat_export_bilibili import export
            payload = export(
                out_dir, cookie=cookie, mode=mode, max_dm=max_dm, max_group=max_group,
                only_uid=only_uid, remark=remark, template_path=TEMPLATE_PATH,
                should_stop=should_stop, identity_check=identity_check, log=log, progress=progress,
            )
        elif platform == "taobao":
            from platforms.chat_export_taobao import export
            payload = export(
                out_dir, cookie=cookie, mode=mode, urls=list(urls or []), only=only,
                remark=remark, template_path=TEMPLATE_PATH,
                should_stop=should_stop, identity_check=identity_check, log=log, progress=progress,
            )
        else:
            from platforms.chat_export_douyin import export
            payload = export(
                out_dir, cookie=cookie, mode=mode, only=only, max_messages=max_messages,
                remark=remark, template_path=TEMPLATE_PATH,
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
    return safe_summary(payload, platform)