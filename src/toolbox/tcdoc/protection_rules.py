"""腾讯文档写入的 L4 安全与合法性检查；不依赖页面或 L3。"""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from toolbox.tcdoc.protection_store import ProtectionError, read
from toolbox.tcdoc import table_scope

DOC_KEY = table_scope.DOC_KEY
# 兼容能力集合不代表已授权；实际权限统一核对已保存的子表勾选。
TAB_IDS = table_scope.ROW_TAB_IDS
TAB_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
PLAYLIST_TAB = "ss_e1kkm2"
PLAYLIST_COLUMNS = frozenset({"活动歌单_网易云", "活动歌单_酷狗", "活动歌单_QQ"})
_PLAYLIST_ID = r"[1-9][0-9]{0,19}"
_PLAYLIST_TZ = timezone(timedelta(hours=8))
_PLAYLIST_URLS = {
    "活动歌单_网易云": rf"https://music\.163\.com/playlist\?id={_PLAYLIST_ID}",
    "活动歌单_QQ": rf"https://y\.qq\.com/n/ryqq_v2/playlist/{_PLAYLIST_ID}",
    "活动歌单_酷狗": (rf"https://www\.kugou\.com/yy/special/single/"
                     rf"(?:{_PLAYLIST_ID}|collection_3_{_PLAYLIST_ID}_{_PLAYLIST_ID}_0)\.html"),
}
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
    try:
        table_scope.require_write(doc_key, tab_id)
    except table_scope.TableScopeError as exc:
        raise ProtectionError(str(exc)) from None
    rules = rules if rules is not None else read()[0]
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
    # 必填规则只对各自的表生效；按界面选中的其它表写入时不再套用这两张表的
    # 必填列（否则会因「必填字段不存在」被误拦）。字段合法性仍由各自的
    # make_song_plan / make_candidate_plan 与下方字段、类型校验保证。
    if tab_id == "ss_h2uh2s":
        required = rules["required_official"]
    elif tab_id == "ss_1xgstm":
        required = rules["required_live"]
    else:
        required = ()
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


def validate_playlist_url(column, url) -> None:
    """只接收对应平台的明确公开歌单 URL，不从内部目录 ID 推导地址。"""
    if (not isinstance(column, str) or column not in PLAYLIST_COLUMNS
            or not isinstance(url, str)
            or re.fullmatch(_PLAYLIST_URLS[column], url) is None):
        raise ProtectionError("歌单回填已阻止：必须提供对应平台的 HTTPS 公开歌单链接")


def _playlist_identity_text(value, depth: int = 0) -> str | None:
    if depth > 4:
        return None
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        text = value.get("text", value.get("name"))
        return text.strip() if isinstance(text, str) else None
    if isinstance(value, list):
        parts = [_playlist_identity_text(item, depth + 1) for item in value]
        return "".join(parts).strip() if all(item is not None for item in parts) else None
    return None


def _playlist_date(value) -> str | None:
    raw = str(value) if type(value) is int else _playlist_identity_text(value)
    if raw is None or not raw:
        return raw
    try:
        date_parts = re.fullmatch(r"([0-9]{4})([-/.年])([0-9]{1,2})([-/.月])([0-9]{1,2})(日?)", raw)
        if date_parts:
            year, first, month, second, day, suffix = date_parts.groups()
            if (first == second and first in "-/." and not suffix
                    or first == "年" and second == "月"):
                return datetime(int(year), int(month), int(day)).date().isoformat()
            return None
        if re.fullmatch(r"[0-9]{1,16}", raw):
            seconds = int(raw) / (1000 if len(raw) > 10 else 1)
            return datetime.fromtimestamp(seconds, _PLAYLIST_TZ).date().isoformat()
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9:.+Z-]+)?", raw):
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(_PLAYLIST_TZ)
            return parsed.date().isoformat()
    except (ValueError, OverflowError, OSError):
        pass
    return None


def playlist_event_matches(row, event) -> bool:
    """同时绑定已有 recordID、活动名称与日期；空日期只匹配空日期。"""
    if (not isinstance(row, dict) or not isinstance(event, dict)
            or not {"record_id", "name", "date"} <= set(event)
            or not _record_id(event.get("record_id"))
            or row.get("recordID") != event["record_id"]
            or not isinstance(row.get("values"), dict)):
        return False
    name = _playlist_identity_text(event["name"])
    values = row["values"]
    day = _playlist_date(event["date"])
    return bool(name and name == _playlist_identity_text(values.get("活动名称"))
                and day is not None and day == _playlist_date(values.get("活动日期")))


def _playlist_field(fields, column) -> dict:
    if not isinstance(fields, list) or not fields or any(
            not isinstance(field, dict) for field in fields):
        raise ProtectionError("歌单回填已阻止：缺少当前字段清单")
    hits = [field for field in fields if field.get("fieldTitle") == column]
    if len(hits) != 1:
        raise ProtectionError("歌单回填已阻止：原生目标列缺失或不唯一，不允许映射其它列")
    field = hits[0]
    fid = field.get("fieldID")
    if (not _record_id(fid) or sum(item.get("fieldID") == fid for item in fields) != 1
            or type(field.get("fieldType")) is not int or field["fieldType"] not in {1, 8}):
        raise ProtectionError("歌单回填已阻止：目标字段身份或类型无效")
    for key in ("hidden", "isHidden", "fieldHidden", "hide", "isHide", "is_hidden"):
        if key in field and not (field[key] is False or type(field[key]) is int and field[key] == 0):
            raise ProtectionError("歌单回填已阻止：目标字段已隐藏或可见状态不明")
    for key in ("visible", "isVisible"):
        if key in field and not (field[key] is True or type(field[key]) is int and field[key] == 1):
            raise ProtectionError("歌单回填已阻止：目标字段已隐藏或可见状态不明")
    if "visibility" in field and field["visibility"] not in ("visible", "show"):
        raise ProtectionError("歌单回填已阻止：目标字段已隐藏或可见状态不明")
    return field


def _playlist_current(value, depth: int = 0) -> str | None:
    """仅识别空值、纯文本或单个链接；未知结构不能当作空白覆盖。"""
    if depth > 4:
        return None
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        if (set(value) <= {"type", "text"} and value.get("type") == "text"
                and isinstance(value.get("text"), str)):
            return value["text"].strip()
        if (set(value) <= {"type", "text", "link"} and value.get("type") == "url"
                and isinstance(value.get("text"), str)
                and isinstance(value.get("link"), str)):
            return value["link"] if value["link"] else ("" if not value["text"].strip() else None)
        return None
    if isinstance(value, list):
        if not value:
            return ""
        if len(value) == 1:
            return _playlist_current(value[0], depth + 1)
        if all(isinstance(item, dict) and set(item) == {"type", "text"}
               and item.get("type") == "text" and isinstance(item.get("text"), str)
               for item in value):
            return "".join(item["text"] for item in value).strip()
    return None


def validate_playlist_payload(doc_key: str, tab_id: str, payload: dict, *,
                              fields: list[dict], records: list[dict], event: dict,
                              rules: dict | None = None) -> None:
    """活动歌单专用例外：实时快照绑定一个已有行的一列，仅填空或相同链接。"""
    if doc_key != DOC_KEY or tab_id != PLAYLIST_TAB:
        raise ProtectionError("歌单回填已阻止：目标必须是指定文档的线下活动表")
    try:
        table_scope.require_write(doc_key, tab_id, operation="playlist")
    except table_scope.TableScopeError as exc:
        raise ProtectionError(str(exc)) from None
    if (not isinstance(payload, dict) or set(payload) != {"updateRecords"}
            or not isinstance(payload["updateRecords"], dict)
            or set(payload["updateRecords"]) != {"records"}):
        raise ProtectionError("歌单回填已阻止：仅允许专用的单行更新")
    updates = payload["updateRecords"]["records"]
    if (not isinstance(updates, list) or len(updates) != 1
            or not isinstance(updates[0], dict) or set(updates[0]) != {"recordID", "values"}
            or not _record_id(updates[0]["recordID"])
            or not isinstance(updates[0]["values"], dict) or len(updates[0]["values"]) != 1):
        raise ProtectionError("歌单回填已阻止：每次必须明确一个已有行和一个歌单列")
    update = updates[0]
    column, value = next(iter(update["values"].items()))
    if not isinstance(column, str) or column not in PLAYLIST_COLUMNS:
        raise ProtectionError("歌单回填已阻止：仅允许三个原生平台歌单列，不接受字段 ID 或映射")
    field = _playlist_field(fields, column)
    rules = rules if rules is not None else read()[0]
    if (not isinstance(rules, dict) or type(rules.get("max_text_length")) is not int
            or rules["max_text_length"] < 1
            or type(rules.get("max_batch_records")) is not int):
        raise ProtectionError("歌单回填已阻止：数据防护设置无效")
    validate_batch_count(1, rules)
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
        raise ProtectionError("歌单回填已阻止：歌单单元格格式无效")
    cell = value[0]
    keys = {"type", "text"} if field["fieldType"] == 1 else {"type", "text", "link"}
    if (set(cell) != keys or cell.get("type") != ("text" if field["fieldType"] == 1 else "url")
            or not isinstance(cell.get("text"), str)):
        raise ProtectionError("歌单回填已阻止：负载与当前文本或链接字段类型不一致")
    url = cell["text"] if field["fieldType"] == 1 else cell["link"]
    validate_playlist_url(column, url)
    if (len(url) > rules["max_text_length"] or len(cell["text"]) > rules["max_text_length"]
            or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in cell["text"])):
        raise ProtectionError("歌单回填已阻止：歌单文本或链接超过限制或包含控制字符")
    if not isinstance(records, list) or not records:
        raise ProtectionError("歌单回填已阻止：缺少当前完整记录快照")
    seen, matches = set(), []
    for row in records:
        if (not isinstance(row, dict) or not _record_id(row.get("recordID"))
                or not isinstance(row.get("values"), dict) or row["recordID"] in seen):
            raise ProtectionError("歌单回填已阻止：当前记录身份缺失或重复")
        seen.add(row["recordID"])
        if row["recordID"] == update["recordID"]:
            matches.append(row)
    if len(matches) != 1 or not playlist_event_matches(matches[0], event):
        raise ProtectionError("歌单回填已阻止：所选活动的记录、名称或日期已变化，请重新选择")
    current = _playlist_current(matches[0]["values"].get(column))
    if current is None or current not in {"", url}:
        raise ProtectionError("歌单回填已阻止：当前单元格已有其它内容或格式不明，已完整保留")
