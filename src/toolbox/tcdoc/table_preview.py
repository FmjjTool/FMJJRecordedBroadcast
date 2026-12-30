"""腾讯文档本地表格的只读预览用例，桌面与 Web 共用展示排序。

不修改原始行序、快照或云端数据；存储仍由 tables 模块负责。
"""

from __future__ import annotations

from toolbox.table_sort_keys import parse_datetime, sort_key, sort_records

CHANGES_DESCRIPTION = (
    "本地同步检测记录：同步时对比云端当前数据与上次本地快照，记录新增、修改和删除。"
    "检测时间不是云端编辑时间；首次同步的记录也会显示为新增。"
    "云端版本和编辑人请查看「修订记录」。"
)


def _preview_sort_key(value):
    parsed = parse_datetime(str(value).strip()) if value is not None else None
    if parsed is not None:
        return (1, parsed)
    return sort_key(value)


def date_column(sheet: dict, rows: list[dict]) -> str:
    """优先使用已知时间列，未命中时仅从非空日期样本推断。"""
    names = [column["name"] for column in sheet.get("columns", [])]
    for name in ("开始时间", "发布时间", "直播时间", "日期", "时间", "创建时间"):
        if name in names:
            return name
    for name in names:
        sample = [str(row["values"].get(name) or "").strip() for row in rows[:20]]
        nonempty = [value for value in sample if value]
        hits = sum(_preview_sort_key(value)[0] == 1 for value in nonempty)
        if nonempty and hits >= min(5, len(nonempty)):
            return name
    return ""


def sort_newest_first(rows: list[dict], sheet: dict) -> list[dict]:
    if sheet.get("kind") == "grid":
        return list(rows)
    column = date_column(sheet, rows)
    if not column:
        return list(reversed(rows))
    return sort_records(rows, lambda row: _preview_sort_key(row["values"].get(column)),
                        ascending=False)


def read_overview(doc_key: str, *, check=None):
    """Read the fixed local table cache through the supervised worker."""
    from . import table_cache
    return table_cache.read_overview(doc_key, check=check)


def read_page(doc_key: str, sheet: dict, offset: int = 0, page_size: int = 200,
              newest_first: bool = True, sort_column: str = "",
              descending: bool = False, path=None, *, expected_stamp=""):
    """Compatibility tuple; sorting and all I/O stay in one worker snapshot."""
    from . import table_cache
    if path is not None:
        raise ValueError("本地表格只允许读取固定数据位置")
    tab_id = sheet.get("tab_id")
    if not doc_key or not tab_id:
        return [], 0, 0
    view = table_cache.read_page(doc_key, tab_id, offset, page_size,
        newest_first, sort_column, descending, expected_stamp=expected_stamp)
    return view["rows"], view["total"], view["offset"]


def recent_changes(doc_key: str, limit: int = 60, path=None) -> list[dict]:
    """Bounded local snapshot differences; never initializes a database."""
    from . import table_cache
    if path is not None:
        raise ValueError("本地表格只允许读取固定数据位置")
    if not doc_key:
        return []
    return table_cache.read_changes(doc_key, limit=limit)["rows"]
