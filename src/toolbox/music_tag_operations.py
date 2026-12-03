"""Fixed read-only music draft operations, shared by desktop and WebUI.

No operation accepts a filesystem path, import descriptor, URL or executable.
Python regular expressions and XLSX decoding always run inside the owned,
killable worker; validation alone deliberately does not compile user regexes.
"""
from __future__ import annotations

import base64
import binascii
import io
import json
import math
from pathlib import PurePosixPath
import re
import zipfile
from xml.etree import ElementTree

from toolbox.music_tag_match import (XLSX_FIELD_LABELS, XLSX_MATCH_MIN,
                                     auto_map_field, cell_str, xlsx_match_score)

OPERATIONS = frozenset({"music_tag_text_preview", "music_tag_xlsx_read",
                        "music_tag_xlsx_match", "music_tag_manual_search", "music_tag_manual_preview"})
FIELDS = tuple(key for key, _label in XLSX_FIELD_LABELS if key != "filename")
MAX_FILES = 100
MAX_ROWS = 500
MAX_COLUMNS = 32
MAX_CELL_BYTES = 16 * 1024
MAX_TEXT_BYTES = 512 * 1024
MAX_XLSX_BYTES = 1024 * 1024
MAX_COMPARISONS = 20_000
MAX_INPUT_BYTES = 2 * 1024 * 1024 - 256
MAX_OUTPUT_BYTES = 8 * 1024 * 1024 - 256
_INPUT = "音乐草稿参数无效或超过安全上限"
_RESULT = "音乐草稿结果无效或超过安全上限"


def _fail(message=_INPUT):
    raise ValueError(message) from None


def _keys(value, expected, message=_INPUT):
    if type(value) is not dict or set(value) != set(expected):
        _fail(message)


def _text(value, maximum=MAX_CELL_BYTES, message=_INPUT):
    if type(value) is not str or len(value) > maximum or "\x00" in value:
        _fail(message)
    try:
        if len(value.encode("utf-8")) > maximum:
            _fail(message)
    except UnicodeError:
        _fail(message)
    return value


def _size(value, maximum, message=_INPUT):
    total = 0
    try:
        for part in json.JSONEncoder(ensure_ascii=False, allow_nan=False).iterencode(value):
            total += len(part.encode("utf-8"))
            if total > maximum:
                _fail(message)
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        _fail(message)


def _fields(value, message=_INPUT, *, filename=False):
    allowed = set(FIELDS) | ({"filename"} if filename else set())
    if type(value) is not dict or not value or not set(value) <= allowed:
        _fail(message)
    return {key: _text(text, message=message) for key, text in value.items()}


def _rows(value, message=_INPUT):
    if type(value) is not list or not 1 <= len(value) <= MAX_FILES:
        _fail(message)
    rows, ids, size = [], set(), 0
    for row in value:
        _keys(row, {"id", "filename", "fields"}, message)
        key = _text(row["id"], 128, message)
        filename = _text(row["filename"], 512, message)
        if not key or key in ids or not filename or any(c in filename for c in "/\\:"):
            _fail(message)
        ids.add(key)
        fields = _fields(row["fields"], message)
        size += sum(len(text.encode("utf-8")) for text in fields.values())
        if size > MAX_TEXT_BYTES:
            _fail(message)
        rows.append({"id": key, "filename": filename, "fields": fields})
    return rows


def _matrix(value, message=_INPUT):
    _keys(value, {"headers", "rows"}, message)
    headers, rows = value["headers"], value["rows"]
    if type(headers) is not list or not 1 <= len(headers) <= MAX_COLUMNS:
        _fail(message)
    headers = [_text(v, message=message) for v in headers]
    if type(rows) is not list or not 1 <= len(rows) <= MAX_ROWS:
        _fail(message)
    copied, size = [], sum(len(v.encode("utf-8")) for v in headers)
    for row in rows:
        if type(row) is not list or len(row) != len(headers):
            _fail(message)
        row = [_text(v, message=message) for v in row]
        size += sum(len(v.encode("utf-8")) for v in row)
        if size > MAX_TEXT_BYTES:
            _fail(message)
        copied.append(row)
    return {"headers": headers, "rows": copied}


def validate_payload(operation, payload):
    if operation in {"music_tag_manual_search", "music_tag_manual_preview"}:
        from toolbox.music_tag_manual_operations import validate_payload as manual_payload
        result = manual_payload(operation, payload)
        _size(result, MAX_INPUT_BYTES)
        return result
    if type(operation) is not str or operation not in OPERATIONS:
        _fail()
    if operation == "music_tag_text_preview":
        _keys(payload, {"rows", "fields", "find", "replacement", "regex", "match_case"})
        if (type(payload["fields"]) is not list or not payload["fields"] or
                any(type(v) is not str or v not in FIELDS for v in payload["fields"]) or
                len(payload["fields"]) != len(set(payload["fields"])) or
                type(payload["regex"]) is not bool or type(payload["match_case"]) is not bool):
            _fail()
        find, replacement = _text(payload["find"], 1000), _text(payload["replacement"], 1000)
        if not find:
            _fail("请输入查找内容")
        result = {"rows": _rows(payload["rows"]), "fields": list(payload["fields"]),
                  "find": find, "replacement": replacement,
                  "regex": payload["regex"], "match_case": payload["match_case"]}
    elif operation == "music_tag_xlsx_read":
        _keys(payload, {"filename", "data"})
        name = _text(payload["filename"], 180)
        if not name.lower().endswith(".xlsx") or any(c in name for c in "/\\:"):
            _fail("仅支持不含宏的 .xlsx 表格")
        encoded = _text(payload["data"], 4 * ((MAX_XLSX_BYTES + 2) // 3))
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            _fail()
        if not raw or len(raw) > MAX_XLSX_BYTES or base64.b64encode(raw).decode("ascii") != encoded:
            _fail()
        result = {"filename": name, "data": encoded}
    else:
        _keys(payload, {"matrix", "mapping", "rows"})
        matrix = _matrix(payload["matrix"])
        mapping = payload["mapping"]
        if type(mapping) is not list or len(mapping) != len(matrix["headers"]):
            _fail()
        if any(type(v) is not str or v not in {"", "filename", *FIELDS} for v in mapping):
            _fail()
        chosen = [v for v in mapping if v]
        if not chosen or len(chosen) != len(set(chosen)):
            _fail("每个字段只能映射一列，请核对列映射")
        if "filename" not in chosen and "title" not in chosen:
            _fail("至少映射文件名或标题以进行匹配")
        rows = _rows(payload["rows"])
        if len(rows) * len(matrix["rows"]) > MAX_COMPARISONS:
            _fail("匹配组合超过上限，请减少文件或表格行数")
        result = {"matrix": matrix, "mapping": list(mapping), "rows": rows}
    _size(result, MAX_INPUT_BYTES)
    return result


def _read_xlsx(payload):
    raw = base64.b64decode(payload["data"], validate=True)
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if not 1 <= len(entries) <= 128:
                _fail()
            names, total = set(), 0
            for entry in entries:
                name = entry.filename
                path = PurePosixPath(name)
                if (not name or "\\" in name or ":" in name or path.is_absolute() or
                        any(part in {".", ".."} for part in name.split("/")) or
                        name.lower() in names or entry.flag_bits & 1 or entry.is_dir() or
                        entry.file_size > 4 * 1024 * 1024 or entry.file_size < 0 or
                        entry.compress_size < 0 or entry.file_size > max(1, entry.compress_size) * 100 or
                        (entry.external_attr >> 16) & 0o170000 == 0o120000):
                    _fail("表格压缩包结构不符合安全要求")
                names.add(name.lower())
                total += entry.file_size
                if total > 8 * 1024 * 1024:
                    _fail("表格展开后超过安全上限")
                if name.lower().endswith((".bin", ".vba")) or "externallinks/" in name.lower():
                    _fail("不支持含宏或外部链接的表格")
                if not name.lower().endswith((".xml", ".rels")):
                    _fail("表格含有不支持的扩展内容")
                with archive.open(entry) as stream:
                    content = stream.read(4 * 1024 * 1024 + 1)
                if len(content) != entry.file_size or b"<!DOCTYPE" in content.upper() or b"<!ENTITY" in content.upper():
                    _fail("表格 XML 不符合安全要求")
                xml = ElementTree.fromstring(content)
                if name.lower().endswith(".rels"):
                    for rel in xml:
                        if rel.attrib.get("TargetMode", "").lower() == "external":
                            _fail("不支持含外部链接的表格")
                # openpyxl data_only does not evaluate formulas. Reject them
                # explicitly so no cached formula result can appear authoritative.
                if name.lower().startswith("xl/worksheets/") and any(
                        element.tag.rsplit("}", 1)[-1] == "f" for element in xml.iter()):
                    _fail("请先将公式转换为值后再导入")
                if name.lower().startswith("xl/worksheets/"):
                    for element in xml.iter():
                        if element.tag.rsplit("}", 1)[-1] == "c":
                            coordinate = element.attrib.get("r", "")
                            match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", coordinate)
                            if match is None:
                                _fail("表格单元格坐标无效")
                            column = 0
                            for letter in match[1]:
                                column = column * 26 + ord(letter) - 64
                            if column > MAX_COLUMNS or int(match[2]) > MAX_ROWS + 32:
                                _fail("表格实际行列数超过安全上限")
        from openpyxl import load_workbook
        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True, keep_links=False)
        try:
            sheet = workbook.active
            if sheet is None or sheet.max_row > MAX_ROWS + 32 or sheet.max_column > MAX_COLUMNS:
                _fail("表格行列数超过安全上限")
            values = []
            total_text = 0
            for row in sheet.iter_rows(min_row=1, max_row=MAX_ROWS + 32, min_col=1,
                                       max_col=MAX_COLUMNS, values_only=True):
                converted = []
                for value in row:
                    if type(value) is float and not math.isfinite(value):
                        _fail("表格包含无效数值")
                    text = _text(cell_str(value))
                    total_text += len(text.encode("utf-8"))
                    if total_text > MAX_TEXT_BYTES:
                        _fail("表格文字超过安全上限")
                    converted.append(text)
                if any(converted):
                    values.append(converted)
            if len(values) < 2 or len(values) - 1 > MAX_ROWS:
                _fail("表格没有数据行或超过行数上限")
            width = max(index + 1 for row in values for index, text in enumerate(row) if text)
            values = [row[:width] for row in values]
            matrix = _matrix({"headers": values[0], "rows": values[1:]})
        finally:
            workbook.close()
    except ValueError:
        raise
    except Exception:
        _fail("无法读取表格，请核对文件格式")
    mapping = [auto_map_field(header) for header in matrix["headers"]]
    # Duplicate auto-maps are visible but not silently overwritten. The user
    # must resolve them before preview; first-column precedence is never guessed.
    return {"version": 1, "matrix": matrix, "mapping": mapping,
            "duplicates": sorted({value for value in mapping if value and mapping.count(value) > 1})}


def _text_preview(payload):
    try:
        pattern = re.compile(payload["find"] if payload["regex"] else re.escape(payload["find"]),
                             0 if payload["match_case"] else re.IGNORECASE)
        replacement = payload["replacement"]
        if payload["regex"]:
            pattern.sub(replacement, "")  # Validate back-references even without a match.
        rows, total, budget = [], 0, 0
        for row in payload["rows"]:
            fields, changes = dict(row["fields"]), []
            for field in payload["fields"]:
                old = fields.get(field, "")
                if not old:  # Preserve the existing desktop empty-value rule.
                    continue
                new, count = pattern.subn(replacement if payload["regex"] else lambda _match: replacement, old)
                _text(new)
                total += count
                if old != new:
                    fields[field] = new
                    changes.append({"field": field, "before": old, "after": new, "matches": count})
            budget += sum(len(v.encode("utf-8")) for v in fields.values())
            if budget > MAX_TEXT_BYTES:
                _fail("替换后的文字超过安全上限，请缩小范围")
            rows.append({"id": row["id"], "fields": fields, "changes": changes})
        return {"version": 1, "rows": rows, "total_matches": total}
    except re.error:
        _fail("正则表达式或替换分组无效")


def _xlsx_match(payload):
    candidates = [{key: row[index] for index, key in enumerate(payload["mapping"]) if key}
                  for row in payload["matrix"]["rows"]]
    output = []
    for row in payload["rows"]:
        best, best_score, best_index = None, 0, 0
        for index, values in enumerate(candidates, 2):
            score = xlsx_match_score({"path": row["filename"], "tags": row["fields"]}, values)
            if score > best_score:  # Preserve first row on ties.
                best, best_score, best_index = values, score, index
        patch = {key: value for key, value in (best or {}).items()
                 if key != "filename" and value and best_score >= XLSX_MATCH_MIN}
        changes = [{"field": key, "before": row["fields"].get(key, ""), "after": value}
                   for key, value in patch.items() if row["fields"].get(key, "") != value]
        output.append({"id": row["id"], "matched": best_score >= XLSX_MATCH_MIN,
                       "score": best_score, "source_row": best_index if best else 0,
                       "patch": patch, "changes": changes})
    return {"version": 1, "rows": output, "minimum_score": XLSX_MATCH_MIN}


def validate_result(operation, result):
    if operation in {"music_tag_manual_search", "music_tag_manual_preview"}:
        from toolbox.music_tag_manual_operations import validate_result as manual_result
        result = manual_result(operation, result)
        _size(result, MAX_OUTPUT_BYTES, _RESULT)
        return result
    if operation not in OPERATIONS:
        _fail(_RESULT)
    if operation == "music_tag_xlsx_read":
        _keys(result, {"version", "matrix", "mapping", "duplicates"}, _RESULT)
        matrix = _matrix(result["matrix"], _RESULT)
        if (type(result["mapping"]) is not list or len(result["mapping"]) != len(matrix["headers"]) or
                any(type(v) is not str or v not in {"", "filename", *FIELDS} for v in result["mapping"]) or
                type(result["duplicates"]) is not list or result["duplicates"] != sorted({
                    v for v in result["mapping"] if v and result["mapping"].count(v) > 1})):
            _fail(_RESULT)
    else:
        expected = {"version", "rows", "total_matches" if operation == "music_tag_text_preview" else "minimum_score"}
        _keys(result, expected, _RESULT)
        rows = result["rows"]
        if type(rows) is not list or not 1 <= len(rows) <= MAX_FILES:
            _fail(_RESULT)
        ids, text_bytes = set(), 0
        for row in rows:
            text_mode = operation == "music_tag_text_preview"
            _keys(row, {"id", "fields", "changes"} if text_mode else
                  {"id", "matched", "score", "source_row", "patch", "changes"}, _RESULT)
            key = _text(row["id"], 128, _RESULT)
            if not key or key in ids:
                _fail(_RESULT)
            ids.add(key)
            fields = row["fields"] if text_mode else row["patch"]
            if fields:
                _fields(fields, _RESULT)
                text_bytes += sum(len(v.encode("utf-8")) for v in fields.values())
                if text_bytes > MAX_TEXT_BYTES:
                    _fail(_RESULT)
            elif type(fields) is not dict:
                _fail(_RESULT)
            changes = row["changes"]
            if type(changes) is not list or len(changes) > len(FIELDS):
                _fail(_RESULT)
            for change in changes:
                _keys(change, {"field", "before", "after", "matches"} if text_mode else
                      {"field", "before", "after"}, _RESULT)
                if change["field"] not in FIELDS:
                    _fail(_RESULT)
                _text(change["before"], message=_RESULT)
                _text(change["after"], message=_RESULT)
                if text_mode and (type(change["matches"]) is not int or not 0 <= change["matches"] <= MAX_TEXT_BYTES + 1):
                    _fail(_RESULT)
            if not text_mode and (type(row["matched"]) is not bool or type(row["score"]) not in (int, float)
                    or not math.isfinite(row["score"]) or not 0 <= row["score"] <= 100
                    or type(row["source_row"]) is not int or not 0 <= row["source_row"] <= MAX_ROWS + 1
                    or row["matched"] != (row["score"] >= XLSX_MATCH_MIN)):
                _fail(_RESULT)
        if operation == "music_tag_text_preview":
            if type(result["total_matches"]) is not int or not 0 <= result["total_matches"] <= MAX_TEXT_BYTES + MAX_FILES * len(FIELDS):
                _fail(_RESULT)
        elif result["minimum_score"] != XLSX_MATCH_MIN:
            _fail(_RESULT)
    if type(result["version"]) is not int or result["version"] != 1:
        _fail(_RESULT)
    _size(result, MAX_OUTPUT_BYTES, _RESULT)
    return result


def run_operation(operation, payload):
    """Worker-only entry: the public workflow calls an owned isolated pool."""
    payload = validate_payload(operation, payload)
    if operation in {"music_tag_manual_search", "music_tag_manual_preview"}:
        from toolbox.music_tag_manual_operations import run_operation as manual_run
        return manual_run(operation, payload)
    if operation == "music_tag_text_preview":
        result = _text_preview(payload)
    elif operation == "music_tag_xlsx_read":
        result = _read_xlsx(payload)
    else:
        result = _xlsx_match(payload)
    return validate_result(operation, result)
