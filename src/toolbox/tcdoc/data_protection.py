"""腾讯文档数据防护 L3 接口，桌面与 WebUI 共用同一配置和规则。"""
from __future__ import annotations

from toolbox.tcdoc import protection_rules, protection_store
from toolbox.tcdoc.protection_store import ProtectionError

FIELDS = (
    {"name": "required_official", "label": "官方动态必填字段", "type": "strlist"},
    {"name": "required_live", "label": "直播记录必填字段", "type": "strlist"},
    {"name": "max_text_length", "label": "单字段文本上限", "type": "int",
     "min": 1, "max": 100000, "suffix": " 字"},
    {"name": "strict_links", "label": "严格检查链接格式", "type": "bool"},
    {"name": "max_batch_records", "label": "单批记录上限", "type": "int",
     "min": 1, "max": 50, "suffix": " 条"},
)
LOCKED_RULES = (
    "写入仅限数据汇总库中已勾选且具备对应写入能力的子表，禁止更改表结构",
    "仅允许明确记录的行级操作，敏感认证字段禁止写入",
    "链接仅允许安全的 HTTP 或 HTTPS 地址，禁止携带认证信息",
    "同步刷新、当次确认和写后核对仍按原有流程执行",
)


def _describe(rules: dict, revision: str) -> dict:
    return {"rules": rules, "revision": revision,
            "fields": [dict(field) for field in FIELDS],
            "locked_rules": list(LOCKED_RULES)}


def describe() -> dict:
    return _describe(*protection_store.read())


def save_rules(rules: dict, *, expected_revision: str) -> dict:
    return _describe(*protection_store.save(rules, expected_revision=expected_revision))


def validate_batch_count(count: int) -> None:
    protection_rules.validate_batch_count(count)


def validate_write(doc_key: str, tab_id: str, payload: dict, *,
                   fields: list[dict] | None = None) -> None:
    protection_rules.validate_payload(doc_key, tab_id, payload, fields=fields)
