"""腾讯文档防护配置的唯一存储 owner（schema 1，primary）。

仅本模块写 config/tcdoc_data_protection.json；L3 服务及 L4 写入检查读取。
不保存业务数据或账户信息，不迁移旧文件，不自动清理。恢复由全局配置备份负责。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from toolbox import config_manager
from toolbox.durable_io import atomic_write_json, exclusive_file_lock

SCHEMA_VERSION = 1
DEFAULT_RULES = {
    "required_official": [],
    "required_live": [],
    "max_text_length": 10000,
    "strict_links": True,
    "max_batch_records": 50,
}


class ProtectionError(ValueError):
    """可显示的防护错误；不包含用户提交的字段值。"""


def config_path() -> Path:
    # readonly 路径解析不会创建目录、写探针或初始化账户管理器。
    return config_manager.get_config_dir_readonly() / "tcdoc_data_protection.json"


def _check_path(path: Path) -> None:
    for component in (path, *path.parents):
        if component.is_symlink() or getattr(os.path, "isjunction", lambda _p: False)(component):
            raise ProtectionError("数据防护配置位置不安全，请检查配置目录后重试")


def normalize_rules(raw: dict) -> dict:
    if not isinstance(raw, dict) or set(raw) != set(DEFAULT_RULES):
        raise ProtectionError("数据防护规则项目不完整或含未知项目，请重新打开设置")
    out = {}
    for name in ("required_official", "required_live"):
        values = raw[name]
        if not isinstance(values, list) or len(values) > 100:
            raise ProtectionError("必填字段应为不超过 100 项的字段名列表")
        normalized = []
        for value in values:
            if (not isinstance(value, str) or not value.strip() or len(value) > 100
                    or any(ord(char) < 32 for char in value)):
                raise ProtectionError("必填字段名称无效，请按完整字段名填写")
            value = value.strip()
            if value not in normalized:
                normalized.append(value)
        out[name] = normalized
    for name, low, high in (("max_text_length", 1, 100000),
                            ("max_batch_records", 1, 50)):
        value = raw[name]
        if type(value) is not int or not low <= value <= high:
            raise ProtectionError("数据防护数值超出允许范围，请检查输入")
        out[name] = value
    if type(raw["strict_links"]) is not bool:
        raise ProtectionError("链接格式检查应为开启或关闭")
    out["strict_links"] = raw["strict_links"]
    return out


def _object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ProtectionError("数据防护配置含重复项目，请检查后重试")
        out[key] = value
    return out


def read() -> tuple[dict, str]:
    path = config_path()
    _check_path(path)
    try:
        with path.open("rb") as stream:
            raw = stream.read(65537)
    except FileNotFoundError:
        return normalize_rules(DEFAULT_RULES), hashlib.sha256(b"missing").hexdigest()
    except OSError:
        raise ProtectionError("读取数据防护规则失败，请检查配置目录后重试") from None
    if len(raw) > 65536:
        raise ProtectionError("数据防护配置过大，写入已停止，请检查配置")
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
        if (not isinstance(document, dict) or set(document) != {"schema_version", "rules"}
                or type(document["schema_version"]) is not int
                or document["schema_version"] != SCHEMA_VERSION):
            raise ProtectionError("数据防护配置版本不支持，写入已停止，请检查配置")
        rules = normalize_rules(document["rules"])
    except (UnicodeError, json.JSONDecodeError):
        raise ProtectionError("数据防护配置已损坏，写入已停止，请检查配置") from None
    return rules, hashlib.sha256(raw).hexdigest()


def save(rules: dict, *, expected_revision: str) -> tuple[dict, str]:
    normalized = normalize_rules(rules)
    if not isinstance(expected_revision, str) or not expected_revision:
        raise ProtectionError("缺少数据防护设置版本，请重新打开后保存")
    path = config_path()
    _check_path(path)
    try:
        with exclusive_file_lock(path.with_suffix(".json.lock")):
            _, current_revision = read()
            if expected_revision != current_revision:
                raise ProtectionError("数据防护规则已在其他窗口修改，请重新打开后保存")
            _check_path(path)
            atomic_write_json(path, {"schema_version": SCHEMA_VERSION, "rules": normalized})
            return read()
    except (OSError, TimeoutError):
        raise ProtectionError("保存数据防护规则失败，请稍后重试并检查配置目录") from None
