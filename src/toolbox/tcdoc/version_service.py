"""采集版本只读用例，供桌面与 Web 共用。

版本文件的唯一写入方是 versions；本模块只校验清单身份、组装展示 DTO。
选择历史仅改变调用方的预览状态，不恢复/覆盖当前数据库、导出文件或云端。
"""

from __future__ import annotations

import base64
import hashlib
import math
import time


def _document(doc_key: str) -> dict:
    from . import config

    key = str(doc_key or "").strip()
    if not key or len(key) > 200:
        raise ValueError("请选择文档")
    doc = next((item for item in config.load_docs() if item.get("key") == key), None)
    if doc is None:
        raise ValueError("文档不在当前清单中，请刷新后重试")
    return doc


def list_versions(doc_key: str, source: str | None = None) -> list[dict]:
    from . import versions

    doc = _document(doc_key)
    if source not in (None, "tables", "body"):
        raise ValueError("采集版本类型无效，请刷新后重试")
    return versions.list_versions(doc["key"], source=source)


def read_version(doc_key: str, version_id: str) -> dict:
    from . import versions

    doc = _document(doc_key)
    return versions.read_version(doc["key"], version_id)


def table_page(doc_key: str, version_id: str, tab_id: str,
               page: int = 1, page_size: int = 200, *,
               sort_column: str = "", descending: bool = False) -> dict:
    """先按共享显示键排整个历史子表，再分页；不改历史原始顺序。"""
    from toolbox.table_sort_keys import sort_key, sort_records
    content = read_version(doc_key, version_id)
    sheet = next((item for item in content.get("sheets", [])
                  if item.get("tab_id") == tab_id), None)
    if sheet is None:
        raise ValueError("该采集版本没有此工作表，请重新选择")
    rows = sheet.get("rows") or []
    if sort_column != "":
        columns = sheet.get("columns") or []
        try:
            index = int(sort_column)
            if not 0 <= index <= len(columns):
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise ValueError("排序列无效，请重新选择") from exc
        column = columns[index - 1] if index else None
        name = column.get("name") if isinstance(column, dict) else str(column or "")
        rows = sort_records(rows, lambda row: sort_key(
            (row.get("values") or {}).get(name) if index else row.get("row_no")),
            ascending=not descending)
    try:
        page_size = max(1, min(200, int(page_size)))
        pages = max(1, (len(rows) + page_size - 1) // page_size)
        page = max(1, min(pages, int(page)))
    except (TypeError, ValueError) as exc:
        raise ValueError("页码无效，请重新选择") from exc
    offset = (page - 1) * page_size
    return {"sheet": {key: value for key, value in sheet.items() if key != "rows"},
            "rows": rows[offset:offset + page_size], "total": len(rows),
            "page": page, "pages": pages, "page_size": page_size}


def read_asset(doc_key: str, version_id: str, asset_id: str) -> tuple[bytes, str]:
    """Read digest-bound bytes only through the bounded local worker."""
    return read_local_asset(doc_key, version_id, asset_id)


def preview_asset(doc_key: str, version_id: str, asset_id: str, batch, *, expected_stamp: str = ""):
    """Decode the verified archive bytes only inside the bounded raster worker."""
    batch.check()
    data, _mime = read_local_asset(doc_key, version_id, asset_id,
                                  expected_stamp=expected_stamp, check=batch.check)
    batch.check()
    return batch.decode(data, max_bytes=32 * 1024 * 1024)


# New bounded facades are opt-in while the desktop/Web caller batch is pending.
# In particular they never fall back to the legacy full-content reader when the
# native local transport has not yet been installed.
def read_local_index(doc_key: str, *, source: str = "", offset: int = 0,
                     limit: int = 200, expected_index: str = "", check=None) -> dict:
    from . import local_access
    return local_access.call("local_version_index", {"doc_key": doc_key},
        {"source": source, "offset": offset, "limit": limit, "expected_index": expected_index},
        check=check)


def read_local_version(doc_key: str, version_id: str, *, expected_stamp: str = "", check=None) -> dict:
    from . import local_access
    return local_access.call("local_version_open", {"doc_key": doc_key, "version_id": version_id},
                             {"expected_stamp": expected_stamp}, check=check)


def read_local_table_page(doc_key: str, version_id: str, tab_id: str, *,
                          expected_stamp: str, page: int = 1, page_size: int = 200,
                          sort_column: str = "", descending: bool = False, check=None) -> dict:
    from . import local_access
    return local_access.call("local_version_table_page", {"doc_key": doc_key,
        "version_id": version_id, "tab_id": tab_id}, {"expected_stamp": expected_stamp,
        "page": page, "page_size": page_size, "sort_column": sort_column,
        "descending": descending}, check=check)


def read_local_body_chunk(doc_key: str, version_id: str, page_id: str, *,
                          expected_stamp: str, offset: int = 0, limit: int = 65536, check=None) -> dict:
    from . import local_access
    return local_access.call("local_version_body_chunk", {"doc_key": doc_key,
        "version_id": version_id, "page_id": page_id},
        {"expected_stamp": expected_stamp, "offset": offset, "limit": limit}, check=check)


def read_local_asset_chunk(doc_key: str, version_id: str, asset_id: str, *,
                           expected_stamp: str, offset: int = 0, limit: int = 65536,
                           check=None, timeout: float = 60.0) -> dict:
    """Return one strictly validated, digest-bound local archive chunk."""
    from . import local_access
    return local_access.call("local_version_asset_chunk", {"doc_key": doc_key,
        "version_id": version_id, "asset_id": asset_id},
        {"expected_stamp": expected_stamp, "offset": offset, "limit": limit},
        check=check, timeout=timeout)


def read_local_asset(doc_key: str, version_id: str, asset_id: str, *,
                     expected_stamp: str = "", check=None, timeout: float = 60.0) -> tuple[bytes, str]:
    """Reassemble a local asset under one deadline, including descriptor lookup.

    Any failed chunk discards the accumulated bytes. No legacy archive reader,
    online credential, URL or caller-supplied filesystem path is consulted.
    """
    started = time.monotonic()
    from . import local_access as access
    if (type(timeout) not in (int, float) or not math.isfinite(timeout)
            or not 0 < timeout <= access.MAX_SECONDS
            or check is not None and not callable(check)
            or not access._stamp(expected_stamp, empty=True)
            or not access._stamp(asset_id)):
        raise access.LocalAccessError("input")
    deadline = started + timeout
    def checkpoint():
        if time.monotonic() >= deadline:
            raise access.LocalAccessError("timeout")
        if check is not None:
            check()
        if time.monotonic() >= deadline:
            raise access.LocalAccessError("timeout")
    def remaining():
        checkpoint()
        left = deadline - time.monotonic()
        if left <= 0:
            raise access.LocalAccessError("timeout")
        return min(access.MAX_SECONDS, left)
    # Validate the selectors before any native launch, even when the package
    # descriptor must first supply its expected stamp.
    access.make_request("local_version_asset_chunk", {"doc_key": doc_key,
        "version_id": version_id, "asset_id": asset_id},
        {"expected_stamp": expected_stamp or "0" * 64, "offset": 0,
         "limit": access.MAX_ASSET_CHUNK}, timeout=timeout)
    if not expected_stamp:
        descriptor = access.call("local_version_open", {"doc_key": doc_key,
            "version_id": version_id}, {"expected_stamp": ""},
            check=checkpoint, timeout=remaining())
        expected_stamp = descriptor["result"]["package_stamp"]
    offset, signature, buffer = 0, None, bytearray()
    while True:
        value = read_local_asset_chunk(doc_key, version_id, asset_id,
            expected_stamp=expected_stamp, offset=offset,
            limit=access.MAX_ASSET_CHUNK, check=checkpoint, timeout=remaining())
        checkpoint()
        data = value["result"]
        current = tuple(data[name] for name in ("meta", "package_stamp",
            "asset_id", "mime", "sha256", "total_bytes"))
        if signature is None:
            signature = current
        if current != signature or data["offset"] != offset:
            raise access.LocalAccessError("changed")
        part = base64.b64decode(data["data_base64"], validate=True)
        if len(part) > access.MAX_ASSET_BYTES - len(buffer):
            raise access.LocalAccessError("resources")
        buffer.extend(part)
        offset = data["next_offset"]
        if data["complete"]:
            if len(buffer) != data["total_bytes"] or hashlib.sha256(buffer).hexdigest() != asset_id:
                raise access.LocalAccessError("protocol")
            checkpoint()
            return bytes(buffer), data["mime"]
