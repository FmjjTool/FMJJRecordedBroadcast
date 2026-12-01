"""腾讯文档写入的 L4 安全与合法性检查；不依赖页面或 L3。"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from toolbox.tcdoc.protection_store import ProtectionError, read

DOC_KEY = "DRnd3bkhkQUR1aEJr"
TAB_IDS = frozenset({"ss_h2uh2s", "ss_1xgstm"})
WRITE_OPERATIONS = frozenset({"addRecords", "updateRecords", "deleteRecords"})
_SECRET_NAMES = frozenset({"cookie", "cookies", "authorization", "token", "accesstoken",
                           "refreshtoken", "apikey", "clientsecret", "secret",
                           "clientid", "openid", "password",
                           "storagestate", "登录快照", "认证信息", "密码", "密钥"})


def _secret_name(name: str) -> bool:
    return re.sub(r"[\s_\-]", "", name).casefold() in _SECRET_NAMES


def _record_id(value) -> bool:
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and len(value) <= 512 and not any(ord(char) < 32 for char in value))


def validate_batch_count(count: int, rules: dict | None = None) -> None:
    rules = rules if rules is not None else read()[0]
    if type(count) is not int or not 1 <= count <= rules["max_batch_records"]:
        raise ProtectionError("数据防护已阻止写入：本批记录数超出设置上限，请分批操作")


def _url(value, strict: bool) -> None:
    if (not isinstance(value, str) or not value or any(ord(c) < 32 for c in value)
            or "\\" in value):
        raise ProtectionError("数据防护已阻止写入：链接格式无效，请检查链接字段")
    try:
        parts = urlsplit(value)
        if (parts.scheme.casefold() not in {"http", "https"} or not parts.hostname
                or parts.username is not None or parts.password is not None):
            raise ValueError
        if strict:
            if any(c.isspace() for c in value) or re.search(r"%(?![0-9a-fA-F]{2})", value):
                raise ValueError
            parts.port
            hostname = parts.hostname.encode("idna").decode("ascii")
            if (not hostname or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-:"
                                    for c in hostname)):
                raise ValueError
    except (ValueError, UnicodeError):
        raise ProtectionError("数据防护已阻止写入：链接格式无效，请检查链接字段") from None


def _empty(value) -> bool:
    if value is None or value == "" or value == []:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, list):
        return all(_empty(item) for item in value)
    if isinstance(value, dict):
        return not any(not _empty(value.get(key)) for key in
                       ("text", "link", "imageID", "fileID", "id", "name"))
    return False


def _walk(value, rules: dict, depth: int = 0) -> None:
    if depth > 8:
        raise ProtectionError("数据防护已阻止写入：字段数据嵌套过深")
    if isinstance(value, float) and not math.isfinite(value):
        raise ProtectionError("数据防护已阻止写入：数字必须为有限数值")
    if isinstance(value, dict):
        if value.get("type") == "url":
            _url(value.get("link"), rules["strict_links"])
        for key, item in value.items():
            if not isinstance(key, str) or _secret_name(key):
                raise ProtectionError("数据防护已阻止写入：包含禁止写入的敏感字段")
            if key in {"link", "url"} and item:
                _url(item, rules["strict_links"])
            _walk(item, rules, depth + 1)
    elif isinstance(value, list):
        if len(value) > 10000:
            raise ProtectionError("数据防护已阻止写入：字段条目过多")
        for item in value:
            _walk(item, rules, depth + 1)
    elif not isinstance(value, (str, int, float, bool, type(None))):
        raise ProtectionError("数据防护已阻止写入：字段数据类型无效")


def _text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(item.get("text", "") for item in value
                       if isinstance(item, dict) and isinstance(item.get("text", ""), str))
    return ""


def _references(value, names: tuple[str, ...], *, allow_text: bool = False) -> bool:
    if not isinstance(value, list):
        return False
    for item in value:
        if not isinstance(item, dict):
            return False
        present = [item[name] for name in names if name in item]
        if any(not isinstance(ref, str) or not ref.strip() for ref in present):
            return False
        if "text" in item and (not isinstance(item["text"], str)
                               or allow_text and not item["text"].strip()):
            return False
        if not present and not (allow_text and isinstance(item.get("text"), str)
                                and item["text"].strip()):
            return False
    return True


def _typed(value, field: dict, rules: dict) -> None:
    ftype = field.get("fieldType")
    try:
        ftype = int(ftype)
    except (ValueError, TypeError):
        raise ProtectionError("数据防护已阻止写入：字段类型无法识别，请刷新字段") from None
    if ftype not in {1, 2, 3, 4, 5, 6, 7, 8, 9, 16, 17}:
        raise ProtectionError("数据防护已阻止写入：此字段不支持行级写入")
    if value is None:
        return
    if ftype in {1, 7, 16}:
        if not (isinstance(value, str) or isinstance(value, list) and all(
                isinstance(item, dict) and item.get("type") in {"text", "url"}
                and isinstance(item.get("text"), str) for item in value)):
            raise ProtectionError("数据防护已阻止写入：文本字段格式无效")
    elif ftype == 2:
        if type(value) not in {int, float} or (type(value) is float and not math.isfinite(value)):
            raise ProtectionError("数据防护已阻止写入：数字字段格式无效")
    elif ftype == 3:
        if type(value) is not bool:
            raise ProtectionError("数据防护已阻止写入：复选字段格式无效")
    elif ftype == 4:
        if type(value) not in {int, str} or not re.fullmatch(r"-?\d{1,16}", str(value)):
            raise ProtectionError("数据防护已阻止写入：日期字段格式无效")
        try:
            datetime.fromtimestamp(int(value) / 1000, timezone.utc)
        except (ValueError, OverflowError, OSError):
            raise ProtectionError("数据防护已阻止写入：日期超出可表示范围") from None
    elif ftype == 8:
        if not isinstance(value, list) or not all(isinstance(item, dict)
                and isinstance(item.get("link"), str) and item.get("link") for item in value):
            raise ProtectionError("数据防护已阻止写入：链接字段格式无效")
    elif ftype in {9, 17}:
        if (not _references(value, ("id",), allow_text=True)
                or ftype == 9 and len(value) > 1):
            raise ProtectionError("数据防护已阻止写入：选项字段格式无效")
    elif ftype in {5, 6}:
        if not _references(value, ("imageID", "fileID", "id")):
            raise ProtectionError("数据防护已阻止写入：图片或附件字段格式无效")
    else:
        raise ProtectionError("数据防护已阻止写入：此字段不支持行级写入")
    if ftype in {1, 7, 8, 9, 16, 17} and len(_text(value)) > rules["max_text_length"]:
        raise ProtectionError("数据防护已阻止写入：字段文本超过设置上限，请缩短内容")


def validate_payload(doc_key: str, tab_id: str, payload: dict, *,
                     fields: list[dict] | None = None, rules: dict | None = None) -> None:
    rules = rules if rules is not None else read()[0]
    if doc_key != DOC_KEY or tab_id not in TAB_IDS:
        raise ProtectionError("数据防护已阻止写入：目标不在允许的两张表内")
    if not isinstance(payload, dict) or not payload or not set(payload) <= WRITE_OPERATIONS:
        raise ProtectionError("数据防护已阻止写入：仅允许明确记录的行级操作")
    count = 0
    field_map = {}
    if fields is not None:
        for field in fields:
            if not isinstance(field, dict):
                raise ProtectionError("数据防护已阻止写入：字段清单无效，请重新刷新")
            for name in (field.get("fieldID"), field.get("fieldTitle")):
                if isinstance(name, str) and name:
                    if name in field_map and field_map[name] is not field:
                        raise ProtectionError("数据防护已阻止写入：字段标识重复，请重新刷新")
                    field_map[name] = field
    required = rules["required_official" if tab_id == "ss_h2uh2s" else "required_live"]
    for operation, block in payload.items():
        if not isinstance(block, dict):
            raise ProtectionError("数据防护已阻止写入：行数据格式无效")
        if operation == "deleteRecords":
            ids = block.get("recordIDs")
            if (set(block) != {"recordIDs"} or not isinstance(ids, list) or not ids
                    or not all(_record_id(rid) for rid in ids)
                    or len(ids) != len(set(ids)) or len(ids) > 20):
                raise ProtectionError("数据防护已阻止删除：需指定不超过 20 条且不重复的记录")
            count += len(ids)
            continue
        records = block.get("records")
        if set(block) != {"records"} or not isinstance(records, list) or not records:
            raise ProtectionError("数据防护已阻止写入：缺少明确行数据")
        count += len(records)
        for record in records:
            if (not isinstance(record, dict) or set(record) - {"recordID", "values"}
                    or not isinstance(record.get("values"), dict) or not record["values"]):
                raise ProtectionError("数据防护已阻止写入：缺少明确字段值")
            if operation == "addRecords" and set(record) != {"values"}:
                raise ProtectionError("数据防护已阻止新增：新增行不能指定已有记录标识")
            if operation == "updateRecords" and (
                    not _record_id(record.get("recordID"))):
                raise ProtectionError("数据防护已阻止修改：缺少明确记录标识")
            values = record["values"]
            resolved = {}
            for name, value in values.items():
                if not isinstance(name, str) or not name.strip() or _secret_name(name):
                    raise ProtectionError("数据防护已阻止写入：包含无效或敏感字段")
                _walk(value, rules)
                if (isinstance(value, list) and any(isinstance(item, dict)
                        and "text" in item for item in value)
                        and len(_text(value)) > rules["max_text_length"]):
                    raise ProtectionError("数据防护已阻止写入：字段文本超过设置上限，请缩短内容")
                if fields is not None:
                    field = field_map.get(name)
                    if field is None:
                        raise ProtectionError("数据防护已阻止写入：字段不在当前表内，请重新预览")
                    title = str(field.get("fieldTitle") or field.get("fieldID") or "")
                    if _secret_name(title):
                        raise ProtectionError("数据防护已阻止写入：包含禁止写入的敏感字段")
                    if title in resolved:
                        raise ProtectionError("数据防护已阻止写入：同一字段不能重复指定")
                    resolved[title] = value
                    _typed(value, field, rules)
            if fields is not None:
                for title in required:
                    if title not in field_map:
                        raise ProtectionError("数据防护已阻止写入：设置的必填字段不存在，请检查字段名")
                    field = field_map[title]
                    resolved_title = str(field.get("fieldTitle") or field.get("fieldID") or "")
                    if (operation == "addRecords" or resolved_title in resolved) and _empty(
                            resolved.get(resolved_title)):
                        raise ProtectionError("数据防护已阻止写入：必填字段为空，请补齐后重试")
    validate_batch_count(count, rules)
