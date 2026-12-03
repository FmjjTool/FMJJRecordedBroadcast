"""WebUI 字幕设置与恢复备份入口（L3）。

字幕页的配置仍由 ``config_manager`` 作为唯一 owner 持久化；本模块只
提供 WebUI 需要的受控 DTO，不复制桌面配置或文件列表。移除操作经
服务器预览绑定原生文件身份，将原件改名为同目录的可恢复备份。
"""

from __future__ import annotations

import json

from toolbox.config_manager import (load_convert_config_readonly,
                                    save_subtitle_config_settings)


SUBTITLE_FORMATS = {
    "text": "纯文字 TXT",
    "timed_text": "带时间轴 TXT",
    "lrc": "LRC",
    "ass": "ASS",
    "srt": "SRT",
}
_SETTING_KEYS = {"selected_formats", "use_same_dir", "use_date_folder"}



def _same_output(before, after, path=()):
    if type(before) is not type(after):
        return False
    if type(before) is dict:
        return (list(before) == list(after) and
                all(_same_output(before[key], after[key], path + (key,))
                    for key in before))
    if type(before) is list:
        return (len(before) == len(after) and
                all(_same_output(left, right, path + (index,))
                    for index, (left, right) in enumerate(zip(before, after))))
    if type(before) is str and len(path) == 3 and path[0] == "formats" and path[2] == "label":
        return True
    return before == after


def _public_settings(value):
    try:
        from toolbox.output_privacy import json_bytes
        result = json.loads(json_bytes(value))
        if type(result) is not dict or not _same_output(value, result):
            raise ValueError()
        return result
    except Exception:
        raise ValueError() from None


def _raw_settings() -> dict:
    """Return the current subtitle settings without exposing file paths."""
    cfg = load_convert_config_readonly()
    formats = [item for item in (cfg.get("subtitle_formats") or [])
               if isinstance(item, str) and item in SUBTITLE_FORMATS]
    if not formats:
        formats = ["text"]
    return {
        "formats": [{"key": key, "label": SUBTITLE_FORMATS[key]}
                    for key in SUBTITLE_FORMATS],
        "selected_formats": formats,
        "use_same_dir": bool(cfg.get("subtitle_use_same_dir", True)),
        "use_date_folder": bool(cfg.get("subtitle_use_date_folder", False)),
        "can_delete": True,
        "delete_mode": "backup_move",
    }


def settings() -> dict:
    return _public_settings(_raw_settings())


def save_settings(payload: dict) -> dict:
    """Validate and persist the subtitle page settings via the config owner."""
    if type(payload) is not dict:
        raise ValueError("字幕设置格式不正确")
    if set(payload) - _SETTING_KEYS:
        raise ValueError("字幕设置包含不支持的字段")
    raw_formats = payload.get("selected_formats")
    if not isinstance(raw_formats, list):
        raise ValueError("输出格式格式不正确")
    formats = []
    for item in raw_formats:
        if type(item) is not str or item not in SUBTITLE_FORMATS:
            raise ValueError("包含不支持的字幕格式")
        if item not in formats:
            formats.append(item)
    if not formats:
        raise ValueError("请至少选择一种输出格式")
    same_dir = payload.get("use_same_dir")
    date_folder = payload.get("use_date_folder")
    if type(same_dir) is not bool or type(date_folder) is not bool:
        raise ValueError("字幕输出开关格式不正确")
    try:
        save_subtitle_config_settings(formats, same_dir, date_folder)
    except Exception:
        raise ValueError("字幕设置无法安全保存，请稍后重试") from None
    current = _raw_settings()
    if (current["selected_formats"] != formats
            or current["use_same_dir"] is not same_dir
            or current["use_date_folder"] is not date_folder):
        raise ValueError("字幕设置保存失败，请重试")
    return _public_settings(current)


def delete_selected(plan_token, confirmed=False, **callbacks) -> dict:
    """Execute only a server-owned preview; raw paths cannot delete files."""
    from toolbox.webui_subtitle_delete import execute
    return execute(plan_token, confirmed=confirmed, **callbacks)
