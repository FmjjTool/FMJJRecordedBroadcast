"""证书第二、三段前缀的 Qt-free L3 增删改服务。

本模块是目录的唯一业务 owner；L5 certificate_prefix_store 负责持久化。
schema v1: version、prefix2、prefix3；每段以 strip+ASCII upper 为独立去重键，
最多128项，每项1–8位 ASCII 字母/数字。缺文件使用默认值但不落盘，空列表
是有效状态。目录是编号下拉的来源，不从历史派生；改名/删除仅改目录，
不迁移已签发证书、当前表单或历史/保留序号。备份不作为第二数据源。
"""

from __future__ import annotations

import re

from toolbox import certificate_prefix_store as _store
from toolbox.config_manager import get_config_dir_readonly as get_config_dir

MAX_ENTRIES = 128
MAX_FILE_BYTES = _store.MAX_FILE_BYTES
SEGMENTS = ("prefix2", "prefix3")
DEFAULT_PREFIXES = {"prefix2": ("DB",), "prefix3": ("ART",)}
_PREFIX_RE = re.compile(r"[A-Z0-9]{1,8}", re.ASCII)


def normalize_prefix(value: str) -> str:
    if not isinstance(value, str) or not value.isascii():
        raise ValueError("前缀请填写 1–8 位英文字母或数字")
    normalized = value.strip().upper()
    if not _PREFIX_RE.fullmatch(normalized):
        raise ValueError("前缀请填写 1–8 位英文字母或数字")
    return normalized


def _validate_payload(payload: dict | None) -> dict[str, list[str]]:
    if payload is None:
        return {key: list(values) for key, values in DEFAULT_PREFIXES.items()}
    if (not isinstance(payload, dict) or set(payload) != {"version", *SEGMENTS}
            or type(payload.get("version")) is not int or payload["version"] != 1):
        raise ValueError("前缀配置格式或版本无效，原文件已保留")
    catalog = {}
    for key in SEGMENTS:
        values = payload[key]
        if not isinstance(values, list) or len(values) > MAX_ENTRIES:
            raise ValueError("前缀配置清单无效，原文件已保留")
        normalized = [normalize_prefix(value) for value in values]
        if len(set(normalized)) != len(normalized):
            raise ValueError("前缀配置含重复条目，原文件已保留")
        catalog[key] = normalized
    return catalog


def load_prefixes() -> dict[str, list[str]]:
    return _validate_payload(_store.load_payload(get_config_dir()))


def _change(segment: str, action: str, value: str, old: str | None = None) -> dict:
    if not isinstance(segment, str) or segment not in SEGMENTS:
        raise ValueError("只能管理编号的第二段或第三段前缀")
    value = normalize_prefix(value)
    old = normalize_prefix(old) if old is not None else None

    def apply(payload):
        catalog = _validate_payload(payload)
        values = catalog[segment]
        if action in ("update", "delete") and (old or value) not in values:
            raise ValueError("所选前缀已不存在，请重新选择")
        if action == "update" and old == value:
            return payload
        if action in ("add", "update") and value in values:
            raise ValueError("该段已有相同前缀，请勿重复添加")
        if action == "add":
            if len(values) >= MAX_ENTRIES:
                raise ValueError(f"每段最多保存 {MAX_ENTRIES} 个前缀，请先删除不再使用的条目")
            values.append(value)
        elif action == "update":
            values[values.index(old)] = value
        else:
            values.remove(value)
        return {"version": 1, **catalog}

    payload = _store.change_payload(get_config_dir(), apply)
    return _validate_payload(payload)


def add_prefix(segment: str, value: str) -> dict[str, list[str]]:
    return _change(segment, "add", value)


def update_prefix(segment: str, old: str, new: str) -> dict[str, list[str]]:
    return _change(segment, "update", new, old)


def delete_prefix(segment: str, value: str) -> dict[str, list[str]]:
    return _change(segment, "delete", value)
