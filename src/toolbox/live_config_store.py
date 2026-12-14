"""直播设置和房间缓存的 L5 存储。只按固定分区读写，不扫描或迁移配置目录。

live/danmaku.json v1 保存两平台设置与画布。cache/live_rooms.json v1 保存可重建的
账号解析和抖音房间缓存，按账号 ID / 房间号更新。两文档独立加锁，旧版同分区文件
继续原位读写。新旧重复、损坏或版本未知时保留原件，缓存失效不阻断直播。
"""
from __future__ import annotations

from pathlib import Path

from toolbox.config_layout import (ConfigLayoutConflict, check_json_size, checked_file,
                                   file_version, read_config_object)
from toolbox.config_manager import get_config_dir_readonly
from toolbox.durable_io import atomic_write_json, exclusive_file_lock
from toolbox.output_privacy import public_payload

_SETTINGS = {"bili": "bili_live.json", "douyin": "douyin_live.json",
             "overlay": "danmaku_overlay.json"}
_ROOMS = {"accounts": "live_rooms.json", "douyin": "douyin_live_rooms.json"}
_PLATFORM_FIELDS = {
    "monitor_interval": int, "stats_interval": int, "poll_interval": int,
    "last_room": (str, int), "mode": str, "save_danmaku": bool, "save_stats": bool,
    "keep_scroll": bool, "dark_mode": bool, "poll_enabled": bool, "auto_save_danmaku": bool,
    "filter_gift": bool, "filter_chat": bool, "filter_enter": bool, "filter_like": bool,
    "filter_log": bool, "_cfg_v1": bool,
}
_OVERLAY_FIELDS = {"font_size": int, "rows": int, "background_alpha": int, "footer": str}
_ROOM_FIELDS = {
    "accounts": {"platform": str, "url": str, "room": (str, int), "note": str,
                 "ts": (int, float), "v": int},
    "douyin": {"roomId": (str, int), "anchor": str, "title": str},
}


def _validate_fields(data: dict, fields: dict) -> None:
    if not isinstance(data, dict) or data.keys() - fields.keys():
        raise ValueError("直播配置字段不支持")
    for key, value in data.items():
        types = fields[key]
        if type(value) not in (types if isinstance(types, tuple) else (types,)):
            raise ValueError("直播配置字段类型错误")


def _validate(section: str, data: dict, *, cache: bool) -> None:
    if cache:
        if not isinstance(data, dict):
            raise ValueError("房间缓存格式错误")
        for key, entry in data.items():
            if not isinstance(key, str) or not key:
                raise ValueError("房间缓存标识错误")
            _validate_fields(entry, _ROOM_FIELDS[section])
    else:
        _validate_fields(data, _OVERLAY_FIELDS if section == "overlay" else _PLATFORM_FIELDS)
        if section != "overlay":
            for key in ("stats_interval", "poll_interval", "monitor_interval"):
                if key in data and not 0 <= data[key] <= 2_147_483:
                    raise ValueError("直播设置间隔超出范围")


def _access(section: str, *, cache: bool, update: dict | None = None) -> dict:
    names = _ROOMS if cache else _SETTINGS
    if section not in names:
        raise ValueError("未知直播配置分区")
    root = get_config_dir_readonly()
    grouped = root / ("cache/live_rooms.json" if cache else "live/danmaku.json")
    limit = 4 * 1024 * 1024 if cache else 128 * 1024
    legacy = root / names[section]
    lock = grouped.with_suffix(".lock")

    def read() -> tuple[Path, dict, dict]:
        doc = read_config_object(grouped, limit)
        if doc is None:
            doc = {"version": 1}
        if (type(doc.get("version")) is not int or doc["version"] != 1
                or doc.keys() - {"version", *names}):
            raise ValueError("直播配置版本或结构不支持")
        for key in names:
            if key in doc:
                _validate(key, doc[key], cache=cache)
        old = read_config_object(legacy, limit)
        if old is None:
            return grouped, doc, doc.get(section, {})
        if section in doc:
            raise ConfigLayoutConflict("同一项直播配置在新旧位置均有记录，请先核对内容")
        if cache:
            _validate(section, old, cache=True)
            return legacy, old, old
        # 老版本的额外字段不交给界面，也不挪到新文件。仅保留可安全原样回写的字段。
        fields = _OVERLAY_FIELDS if section == "overlay" else _PLATFORM_FIELDS
        known = {key: old[key] for key in old.keys() & fields.keys()}
        _validate(section, known, cache=False)
        extras = {key: old[key] for key in old.keys() - fields.keys() if key != "room_list"}
        return legacy, extras, known

    if update is None:
        return read()[2]
    _validate(section, update, cache=cache)
    if public_payload(update) != update:
        raise ValueError("直播配置含不支持保存的内容")
    checked_file(lock)
    with exclusive_file_lock(lock, timeout=2):
        checked_file(lock)
        versions = file_version(grouped), file_version(legacy)
        path, doc, current = read()
        # 每次都在锁内读取最新版本。缓存仅合并本次命中的 ID，不回放旧快照。
        value = {**current, **update} if cache else update
        if path == grouped:
            doc[section] = value
        elif cache:
            doc = value
        else:
            if public_payload(doc) != doc:
                raise ValueError("旧版配置包含不支持的内容，原文件已保留")
            doc.update(value)
        check_json_size(doc, limit)
        if versions != (file_version(grouped), file_version(legacy)):
            raise ConfigLayoutConflict("直播配置在保存期间发生变化，已停止保存")
        atomic_write_json(path, doc)
        return value


def load_settings(section: str) -> dict:
    return _access(section, cache=False)


def save_settings(section: str, data: dict) -> None:
    if not isinstance(data, dict):
        raise ValueError("直播设置须为对象")
    _access(section, cache=False, update=data)


def load_rooms(section: str) -> dict:
    try:
        return _access(section, cache=True)
    except (OSError, ValueError):
        return {}


def update_rooms(section: str, entries: dict) -> bool:
    if not entries:
        return False
    try:
        _access(section, cache=True, update=entries)
        return True
    except (OSError, ValueError):
        return False
