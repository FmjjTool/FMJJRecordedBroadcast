"""普通表格只读校对契约。坐标只来自明确的列标和源表行号，不使用显示顺序。"""
from __future__ import annotations

import math
import re

from ..grid_reader import MAX_CELLS, MAX_COLS, MAX_ROWS
from .contracts import ProofreadError, RULES

_ADDRESS = re.compile(r"([A-Za-z]{1,2})([1-9][0-9]{0,5})")
_COLUMN = re.compile(r"[A-Za-z]{1,2}")
_ROW = re.compile(r"[1-9][0-9]{0,5}")
DYNAMIC = "@grid"


def _coordinate(column, row):
    if type(column) is not str or not _COLUMN.fullmatch(column):
        raise ProofreadError("列标须为英文字母，例如 A 或 AA")
    column = column.upper()
    index = 0
    for char in column:
        index = index * 26 + ord(char) - 64
    if index > MAX_COLS:
        raise ProofreadError(f"列标超出普通表格的 {MAX_COLS} 列限制")
    if type(row) is str and _ROW.fullmatch(row):
        row = int(row)
    if type(row) is not int or not 1 <= row <= MAX_ROWS:
        raise ProofreadError(f"行号须为 1 至 {MAX_ROWS} 的正整数")
    return column, row


def parse_address(text):
    match = _ADDRESS.fullmatch(text) if type(text) is str else None
    if not match:
        raise ProofreadError("请填写完整的单元格地址，例如 A14 或 AA14")
    return _coordinate(*match.groups())


def _pointer(value):
    from .readers import _secret_key
    if (type(value) is not str or not value.startswith("/") or not 1 < len(value) <= 4096
            or value.count("/") > 40 or re.search(r"~(?![012])|[\x00-\x1f]", value)):
        raise ProofreadError("普通表格的来源字段无效，请重新选择")
    for segment in value[1:].split("/"):
        key = segment.replace("~2", "*").replace("~1", "/").replace("~0", "~")
        if _secret_key(key) or key.casefold() in {"_source_evidence", "secret", "localstorage", "sessionstorage"}:
            raise ProofreadError("此字段不能作为单元格校对来源")
    return value


def binding_target(binding):
    """持久化、单条参考和完整测试共用相同的两种地址约定。"""
    if not isinstance(binding, dict):
        raise ProofreadError("普通表格的单元格对应格式无效")
    _pointer(binding.get("source"))
    if (type(binding.get("rule", "original")) is not str or binding.get("rule", "original") not in RULES
            or any(type(binding.get(key, "")) is not str for key in ("argument", "replacement"))):
        raise ProofreadError("单元格处理规则无效，请重新选择")
    if binding.get("target") == DYNAMIC:
        column, row = _pointer(binding.get("column_source")), _pointer(binding.get("row_source"))
        if column == row or "source_row" in binding:
            raise ProofreadError("逐条定位须分别选择列标来源和行号来源，不能同时指定固定记录")
        return {"target": DYNAMIC, "column_source": column, "row_source": row}
    column, row = parse_address(binding.get("target"))
    position = binding.get("source_row")
    if (type(position) is not int or not 1 <= position <= MAX_ROWS
            or "column_source" in binding or "row_source" in binding):
        raise ProofreadError("固定单元格须指定一条有效的来源记录")
    return {"target": f"{column}{row}", "source_row": position}


def resolve(coordinates, original, read_value):
    if coordinates["target"] != DYNAMIC:
        return coordinates["target"]
    column, row = _coordinate(read_value(original, coordinates["column_source"]),
                              read_value(original, coordinates["row_source"]))
    return f"{column}{row}"


def is_grid(plan, target):
    selected = plan.get("target") or {}
    if not isinstance(selected, dict) or not isinstance(target, dict):
        raise ProofreadError("请重新选择目标表")
    if selected.get("kind") != "grid" and target.get("kind") != "grid":
        return False
    if (selected.get("kind") != "grid" or target.get("kind") != "grid"
            or any(selected.get(k) != target.get(k) for k in ("doc_key", "tab_id"))):
        raise ProofreadError("普通表格方案与当前文档或工作表不一致，请重新指定坐标")
    if plan.get("match_field") or plan.get("row_name_source"):
        raise ProofreadError("普通表格按坐标定位，请移除旧行匹配设置")
    return True


def validate_identity(target):
    if target.get("kind") != "grid" or any(
            type(target.get(k)) is not str or not target[k].strip() for k in ("doc_key", "tab_id")):
        raise ProofreadError("普通表格缺少文档或工作表标识")


class Snapshot:
    """按原表行号建索引。明确的空串是空单元格，缺失的行、列或值不能当空串。"""

    def __init__(self, target, *, cancel=None):
        validate_identity(target)
        columns, records = target.get("columns"), target.get("records")
        if (not isinstance(columns, list) or not isinstance(records, list)
                or len(columns) > MAX_COLS or len(records) > MAX_ROWS
                or len(columns) * len(records) > MAX_CELLS):
            raise ProofreadError("普通表格快照行列无效或超限，请重新同步")
        self.columns, self.rows = set(), {}
        for field in columns:
            if not isinstance(field, dict):
                raise ProofreadError("普通表格列快照格式无效")
            column, _ = _coordinate(field.get("fieldID") or field.get("id"), 1)
            if column in self.columns or any(
                    field.get(k, column) != column for k in ("fieldID", "id", "fieldTitle", "name")):
                raise ProofreadError("普通表格列标重复或不一致，请重新同步")
            self.columns.add(column)
        expected = target.get("n_rows")
        if expected is not None and (type(expected) is not int or expected != len(records)):
            raise ProofreadError("普通表格快照行数不符，请重新同步")
        for record in records:
            if cancel and cancel():
                raise InterruptedError("读取已取消")
            if not isinstance(record, dict) or not isinstance(record.get("values"), dict):
                raise ProofreadError("普通表格行快照格式无效")
            row = record.get("row_no")
            identifier = record.get("recordID", "")
            if (type(row) is not int or not 1 <= row <= MAX_ROWS or row in self.rows
                    or (expected is not None and row > expected) or type(identifier) is not str
                    or (identifier.startswith("grid-row:") and identifier != f"grid-row:{row}")):
                raise ProofreadError("普通表格原行号缺失、重复或与快照不一致，请重新同步")
            self.rows[row] = record["values"]

    def lookup(self, address):
        column, row = parse_address(address)
        address = f"{column}{row}"
        if column not in self.columns or row not in self.rows:
            raise ProofreadError(f"{address} 不在当前工作表已同步范围内")
        values = self.rows[row]
        if column not in values:
            raise ProofreadError(f"{address} 缺少单元格快照，请重新同步")
        value = values[column]
        if value is not None and (type(value) not in (str, int, float, bool)
                                  or type(value) is float and not math.isfinite(value)):
            raise ProofreadError(f"{address} 的单元格快照格式无效")
        return value
