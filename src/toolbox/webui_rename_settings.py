"""L3 naming parameters; persistent data remains owned by config_manager."""
from __future__ import annotations

import json
import math
import re

from . import config_manager
from .output_privacy import json_bytes

FIELDS = {
    "account_list": {"label": "账户列表", "type": "strlist", "min_items": 1, "max_items": 128, "max_length": 120},
    "live_types": {"label": "直播类型", "type": "strlist", "min_items": 0, "max_items": 128, "max_length": 120},
    "platform_list": {"label": "直播平台", "type": "strlist", "min_items": 1, "max_items": 128, "max_length": 120},
    "video_suffix": {"label": "视频后缀", "type": "str", "max_length": 13},
    "subtitle_match_threshold": {"label": "字幕匹配阈值", "type": "float", "min": 0, "max": 1, "step": 0.05},
    "extra_info": {"label": "附加信息", "type": "text", "max_bytes": 8192},
    "append_extra_info": {"label": "写入版权属性", "type": "bool"},
}


def _valid_label(value):
    return (type(value) is str and 0 < len(value) <= 120
            and value == value.strip() and value not in {".", ".."}
            and not any(ord(char) < 32 or ord(char) == 127 or char in '\\/:*?"<>|'
                        or 0xD800 <= ord(char) <= 0xDFFF for char in value))


def validate_settings(payload):
    if type(payload) is not dict or not payload or set(payload) - set(FIELDS):
        raise ValueError("命名设置包含不支持的字段")
    result = {}
    for key, value in payload.items():
        spec = FIELDS[key]
        if spec["type"] == "strlist":
            if (type(value) is not list or not spec["min_items"] <= len(value) <= spec["max_items"]
                    or any(not _valid_label(item) for item in value)
                    or len(set(value)) != len(value)):
                raise ValueError(spec["label"] + "须由不重复的有效名称组成")
            result[key] = list(value)
        elif key == "video_suffix":
            if type(value) is not str or not re.fullmatch(r"\.[A-Za-z0-9]{1,12}", value):
                raise ValueError("视频后缀须为点号加 1–12 个英文字母或数字")
            result[key] = value
        elif key == "subtitle_match_threshold":
            if (type(value) not in (int, float) or not math.isfinite(value)
                    or not 0 <= value <= 1):
                raise ValueError("字幕匹配阈值须为 0–1 的有限数值")
            result[key] = float(value)
        elif key == "extra_info":
            try:
                valid = type(value) is str and '\0' not in value and len(value.encode("utf-8")) <= 8192
            except UnicodeError:
                valid = False
            if not valid:
                raise ValueError("附加信息格式无效或超过 8192 字节")
            result[key] = value
        elif type(value) is not bool:
            raise ValueError("写入版权属性开关格式无效")
        else:
            result[key] = value
    return result


def _same_output_value(original, output, path=()):
    if type(original) is not type(output):
        return False
    if type(original) is dict:
        return (list(original) == list(output)
                and all(_same_output_value(value, output[key], path + (key,))
                        for key, value in original.items()))
    if type(original) is list:
        return (len(original) == len(output)
                and all(_same_output_value(left, right, path + (index,))
                        for index, (left, right) in enumerate(zip(original, output))))
    if type(original) is str and (path == ("message",) or
            len(path) == 3 and path[0] == "fields" and path[2] == "label"):
        return True
    if type(original) is float:
        return original.hex() == output.hex()
    return (original is None or type(original) in (str, bool, int)) and original == output


def _public_response(value):
    try:
        output = json.loads(json_bytes(value))
        if not _same_output_value(value, output):
            raise ValueError
        return output
    except Exception:
        raise ValueError() from None


def _settings_raw():
    config = config_manager.load_rename_config_readonly()
    values = validate_settings({key: getattr(config, key) for key in FIELDS})
    return {"fields": {key: dict(value) for key, value in FIELDS.items()},
            "values": values, "default_platform": config.default_platform}


def settings():
    return _public_response(_settings_raw())


def save_settings(payload):
    values = validate_settings(payload)
    try:
        config_manager.save_rename_config_settings(values)
        current = _settings_raw()
    except Exception:
        raise ValueError("命名设置无法安全保存，请刷新后重试") from None
    if any(current["values"].get(key) != value for key, value in values.items()):
        raise ValueError("命名设置保存后校验不一致，请刷新后核对")
    return _public_response(dict(current, ok=True, message="命名参数已保存"))


def options():
    values = _settings_raw()["values"]
    return _public_response({"accounts": values["account_list"], "types": values["live_types"],
            "platforms": values["platform_list"],
            "copyright_enabled": values["append_extra_info"],
            "copyright_text": values["extra_info"]})


def _post_settings_raw():
    current = config_manager.load_organize_config_readonly()
    enabled = current.get("auto_upload", False)
    if type(enabled) is not bool:
        raise ValueError("完成后投稿开关格式无效")
    return {"auto_upload": enabled}


def post_settings():
    return _public_response(_post_settings_raw())


def save_post_settings(payload):
    if (type(payload) is not dict or set(payload) != {"auto_upload"}
            or type(payload["auto_upload"]) is not bool):
        raise ValueError("完成后投稿设置格式无效")
    try:
        config_manager.save_organize_auto_upload(payload["auto_upload"])
        current = _post_settings_raw()
    except Exception:
        raise ValueError("完成后投稿设置无法安全保存，请刷新后重试") from None
    if current["auto_upload"] is not payload["auto_upload"]:
        raise ValueError("完成后投稿设置保存后校验不一致")
    return _public_response(dict(current, ok=True))
