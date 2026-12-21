"""Chat export shared helpers (Qt-free, L3/L4 building blocks).

Data contract:
- Output directory: owner is ``toolbox.chat_export.export_dir()`` (one folder per
  platform under the registered export category). Adapters only write inside the
  directory they are given.
- ``raw.json`` schema_version=1: primary stored export baseline (messages/convs).
  ``{平台}聊天记录.html`` is derived from ``raw.json`` and the bundled template.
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
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .utils import sanitize_filename

SCHEMA_VERSION = 1
MAX_BASELINE_BYTES = 192 * 1024 * 1024
MAX_CONVERSATIONS = 5000
MAX_MESSAGES_PER_CONV = 200000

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
        "transport": "无头浏览器（不弹出窗口）",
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
        super().__init__(_ERROR_MESSAGES[self.code])

    def public_message(self) -> str:
        message = _ERROR_MESSAGES[self.code]
        if self.detail:
            return f"{message}：{self.detail}"
        return message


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


def safe_file_stem(value, *, fallback: str = "conversation", max_len: int = 60) -> str:
    return sanitize_filename(str(value or ""), max_len=max_len, fallback=fallback)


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


def write_json_atomic(path: Path, value) -> None:
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=1))


def load_baseline(out_dir: Path, platform: str) -> dict:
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


def normalize_conversations(convs: list[dict]) -> list[dict]:
    result = []
    for conv in convs or []:
        if not isinstance(conv, dict):
            continue
        item = dict(conv)
        messages = [m for m in (item.get("messages") or []) if isinstance(m, dict)]
        messages.sort(key=lambda m: (m.get("ts") or 0, str(m.get("id") or "")))
        item["messages"] = messages[:MAX_MESSAGES_PER_CONV]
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


def render_viewer_html(template_path: Path, payload: dict) -> str:
    try:
        source = Path(template_path).read_text(encoding="utf-8")
    except OSError:
        raise ChatExportError("storage", detail="离线查看模板不可用") from None
    if "__DATA__" not in source:
        raise ChatExportError("storage", detail="离线查看模板格式不正确")
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return source.replace("__DATA__", encoded, 1)


def finish_export(out_dir: Path, template_path: Path, platform: str, me: dict,
                  convs: list[dict], *, remark: str = "") -> dict:
    out_dir = _check_target_dir(out_dir)
    meta = platform_meta(platform)
    clean_me = dict(me or {})
    if remark:
        clean_me["remark"] = normalize_remark(remark)
    normalized = normalize_conversations(convs)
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
    html = render_viewer_html(template_path, payload)
    page_tmp = page.with_name(page.name + ".tmp")
    atomic_write_text(page_tmp, html)
    try:
        write_json_atomic(out_dir / "raw.json", payload)
        os.replace(page_tmp, page)
    finally:
        if page_tmp.exists():
            try:
                page_tmp.unlink()
            except OSError:
                pass
    return payload


def reread_viewer(out_dir: Path, template_path: Path, platform: str, payload: dict) -> None:
    """Re-render HTML after a local record change without touching raw.json twice."""
    meta = platform_meta(platform)
    out_dir = _check_target_dir(out_dir)
    page = ensure_within(out_dir, out_dir / meta["viewer_name"])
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