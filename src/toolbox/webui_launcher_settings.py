"""Launcher-list use cases shared with the existing desktop configuration owner.

The public DTO keeps stored local paths opaque. Saving changes only launcher
settings; it never starts a program, opens a URL, or copies an icon.
"""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import ipaddress
import json
from pathlib import PureWindowsPath
import re
import time
from urllib.parse import urlsplit

from .config_manager import load_launcher_items_readonly, save_launcher_items_settings


MAX_ITEMS = 128
MAX_PAYLOAD_BYTES = 1024 * 1024
MAX_ICON_BYTES = 20 * 1024 * 1024
MAX_TOTAL_ICON_BYTES = 64 * 1024 * 1024
OPERATION_SECONDS = 15.0
FIELDS = {
    "name": {"label": "名称", "type": "str", "max_length": 256},
    "type": {"label": "类型", "type": "choice", "values": ["app", "link"],
             "labels": ["软件", "链接"]},
    "target": {"label": "新程序路径或链接", "type": "str", "max_length": 4096,
               "omitted": "preserve", "empty": "clear"},
    "icon": {"label": "新图标路径", "type": "str", "max_length": 4096,
             "omitted": "preserve", "empty": "clear"},
    "linked": {"label": "桌面启动时跟随进程树", "type": "bool", "default": True,
               "scope": "desktop"},
}
_STORED_KEYS = {"name", "path", "icon", "type", "linked"}
_ROW_KEYS = {"source_index", "name", "type", "linked", "target", "icon"}


def _text(value, limit):
    if (type(value) is not str or len(value) > limit
            or any(ord(char) < 32 or ord(char) == 127
                   or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise ValueError("快捷项字段类型、长度或字符不受支持")
    return value


def _encoded(value):
    try:
        data = json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise ValueError("快捷项内容编码不受支持") from None
    if len(data) > MAX_PAYLOAD_BYTES:
        raise ValueError("快捷项列表超过1MiB")
    return data


def _snapshot(items):
    if type(items) is not list or len(items) > MAX_ITEMS:
        raise ValueError("快捷项列表无效或超过128项")
    for item in items:
        if type(item) is not dict or set(item) - _STORED_KEYS:
            raise ValueError("快捷项配置格式不受支持，请在桌面端检查")
        for key, limit in (("name", 256), ("path", 4096), ("icon", 4096), ("type", 16)):
            _text(item.get(key, ""), limit)
        if (item.get("type", "") not in ("", "app", "link")
                or "linked" in item and type(item["linked"]) is not bool):
            raise ValueError("快捷项类型设置不受支持")
    data = _encoded(items)
    return json.loads(data), hashlib.sha256(data).hexdigest()


def _kind(item):
    target = item.get("path", "")
    if target:
        return "link" if target.lower().startswith(("http://", "https://")) else "app"
    return "link" if item.get("type") == "link" else "app"


def _link(value):
    _text(value, 4096)
    if (not value or chr(92) in value or any(char.isspace() for char in value)
            or re.search(r"%(?:0[0-9a-f]|1[0-9a-f]|7f)", value, re.I)):
        raise ValueError("链接仅支持无身份信息的HTTP/HTTPS地址")
    try:
        url = urlsplit(value)
        hostname = url.hostname
        if (url.scheme.lower() not in ("http", "https") or not url.netloc
                or not hostname or url.username is not None or url.password is not None
                or url.port is not None and not 1 <= url.port <= 65535):
            raise ValueError
        if ":" in hostname:
            ipaddress.IPv6Address(hostname)
        else:
            host = hostname.rstrip(".").encode("idna").decode("ascii")
            if (len(host) > 253 or not host
                    or any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
                           for part in host.split("."))):
                raise ValueError
    except (ValueError, UnicodeError):
        raise ValueError("链接仅支持无身份信息的HTTP/HTTPS地址") from None
    return value


def _label(item):
    target = item.get("path", "")
    if not target:
        return ""
    if _kind(item) == "link":
        try:
            return urlsplit(_link(target)).hostname or "已保存链接"
        except ValueError:
            return "已保存链接（格式待检查）"
    return PureWindowsPath(target).name or "已保存程序"


def _dto(items, revision):
    rows = [{"source_index": index, "name": item.get("name", ""),
             "type": _kind(item), "linked": item.get("linked", True),
             "target_label": _label(item), "has_target": bool(item.get("path")),
             "icon_label": PureWindowsPath(item.get("icon", "")).name,
             "has_icon": bool(item.get("icon"))}
            for index, item in enumerate(items)]
    return {"revision": revision, "items": rows, "max_items": MAX_ITEMS,
            "fields": json.loads(json.dumps(FIELDS, ensure_ascii=False)),
            "note": "按当前顺序保存全部快捷项；省略新路径保留原值，留空并勾选替换则清除。"
                    "新增程序仅支持Windows本机固定磁盘EXE/COM，图标支持PNG/JPEG/WebP。"
                    "保存不启动程序或打开链接；跟随进程树仅用于桌面端。"}


def _public_result(value):
    try:
        from .output_privacy import json_bytes, public_payload

        def exact(before, after, path=(), allow_display=False):
            kind = type(before)
            if type(after) is not kind:
                raise ValueError
            if kind is dict:
                if list(before) != list(after):
                    raise ValueError
                for key in before:
                    exact(before[key], after[key], path + (key,), allow_display)
            elif kind is list:
                if len(before) != len(after):
                    raise ValueError
                for index, child in enumerate(before):
                    exact(child, after[index], path + (index,), allow_display)
            elif (allow_display and kind is str and len(path) == 3
                  and path[0] == "items" and type(path[1]) is int
                  and path[2] in ("target_label", "icon_label")):
                return
            elif kind is float:
                if before.hex() != after.hex():
                    raise ValueError
            elif kind not in (str, int, bool, type(None)) or before != after:
                raise ValueError

        clean = public_payload(value)
        exact(value, clean, allow_display=True)
        final = json.loads(json_bytes(clean))
        exact(clean, final)
        return final
    except Exception:
        raise ValueError() from None


def settings():
    items, revision = _snapshot(load_launcher_items_readonly())
    return _public_result(_dto(items, revision))


def _check(deadline):
    if time.monotonic() > deadline:
        raise ValueError("快捷项校验超过时间预算，请减少本次修改后重试")


def _pin_target(stack, value):
    from .webui_tools import _launcher_locked_target, _launcher_target_path
    target = _launcher_target_path(value)
    if target.suffix.lower() not in (".exe", ".com"):
        raise ValueError("新增或替换的程序仅支持EXE/COM")
    stack.enter_context(_launcher_locked_target(value))


def _pin_icon(stack, value, remaining, *, check=None, timeout=10.0):
    from .recording_file_store import recording_directory
    from .sidecar_merge import validate_cover_bytes
    from .webui_tools import _launcher_target_path
    target = _launcher_target_path(value)
    suffix = target.suffix.lower()
    if suffix not in (".png", ".jpg", ".jpeg", ".webp"):
        raise ValueError("新图标仅支持PNG/JPEG/WebP")
    owner = stack.enter_context(recording_directory(target.parent))
    if remaining <= 0:
        raise ValueError("本次新图标总大小超过64MiB，请分批修改")
    if check is not None:
        check()
    data = owner.read(target.name, max_bytes=min(MAX_ICON_BYTES, remaining))
    validate_cover_bytes(data, suffix, check=check, timeout=timeout)
    return len(data)


def save_settings(payload):
    """Replace the ordered list, compare-and-swap it, and return its saved DTO."""
    deadline = time.monotonic() + OPERATION_SECONDS
    if (type(payload) is not dict or set(payload) != {"revision", "confirmed", "items"}
            or payload.get("confirmed") is not True
            or type(payload.get("revision")) is not str
            or re.fullmatch(r"[0-9a-f]{64}", payload["revision"]) is None
            or type(payload.get("items")) is not list
            or len(payload["items"]) > MAX_ITEMS):
        raise ValueError("快捷项保存请求无效，请刷新后重新确认")
    _encoded(payload)
    current, revision = _snapshot(load_launcher_items_readonly())
    if payload["revision"] != revision:
        raise ValueError("快捷项配置已变化，请刷新后重新编辑")
    updated, seen, icon_bytes = [], set(), 0
    with ExitStack() as stack:
        for row in payload["items"]:
            _check(deadline)
            if (type(row) is not dict or set(row) - _ROW_KEYS
                    or not {"source_index", "name", "type", "linked"} <= set(row)
                    or type(row["type"]) is not str or row["type"] not in ("app", "link")
                    or type(row["linked"]) is not bool):
                raise ValueError("快捷项编辑内容无效")
            source = row["source_index"]
            if source is None:
                if "target" not in row:
                    raise ValueError("新增快捷项必须明确填写或清空目标")
                item = {}
            elif type(source) is int and 0 <= source < len(current) and source not in seen:
                seen.add(source)
                item = dict(current[source])
            else:
                raise ValueError("快捷项来源编号无效或重复，请刷新后重新编辑")
            old_target, old_icon = item.get("path", ""), item.get("icon", "")
            target = _text(row.get("target", old_target), 4096)
            icon = _text(row.get("icon", old_icon), 4096)
            name = _text(row["name"], 256)
            if target:
                if row["type"] == "link":
                    if target != old_target or source is None or _kind(item) != "link":
                        _link(target)
                elif target.lower().startswith(("http://", "https://")):
                    raise ValueError("程序类型与已保存链接不一致，请同时替换目标")
                elif target != old_target or source is None:
                    _pin_target(stack, target)
            if icon and (icon != old_icon or source is None):
                icon_bytes += _pin_icon(stack, icon, MAX_TOTAL_ICON_BYTES - icon_bytes,
                    check=lambda: _check(deadline), timeout=max(0.000001, min(10.0, deadline - time.monotonic())))
            item.update(name=name, path=target, icon=icon, type=row["type"], linked=row["linked"])
            updated.append(item)
        _check(deadline)
        updated, expected = _snapshot(updated)
        saved, actual = _snapshot(save_launcher_items_settings(updated, revision))
        if actual != expected or saved != updated:
            raise ValueError("快捷项保存结果未能核对，请刷新后检查")
    result = _dto(saved, actual)
    result.update(ok=True, message="快捷项已保存，请刷新启动列表后重新确认。")
    return _public_result(result)
