"""WebUI 字幕设置与删除能力边界（L3）。

字幕页的配置仍由 ``config_manager`` 作为唯一 owner 持久化；本模块只
提供 WebUI 需要的受控 DTO，不复制桌面配置或文件列表。系统回收操作
尚无可绑定已验证文件身份的底层能力，因此删除入口在产生副作用前拒绝。
"""

from __future__ import annotations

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
_DELETE_UNAVAILABLE_MESSAGE = (
    "当前无法将字幕文件身份与系统回收操作安全绑定，已拒绝删除；未删除任何文件"
)


def settings() -> dict:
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
        "can_delete": False,
    }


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
    current = settings()
    if (current["selected_formats"] != formats
            or current["use_same_dir"] is not same_dir
            or current["use_date_folder"] is not date_folder):
        raise ValueError("字幕设置保存失败，请重试")
    return current


def delete_selected(rel_paths, confirmed=False) -> dict:
    """Refuse deletion before any side effect until safe recycling is available.

    A path-only recycle adapter can act on a replacement leaf after validation.
    Keep the endpoint closed until the recycle operation itself can bind the
    validated file identity; repeated path checks cannot provide that guarantee.
    """
    raise ValueError(_DELETE_UNAVAILABLE_MESSAGE)
