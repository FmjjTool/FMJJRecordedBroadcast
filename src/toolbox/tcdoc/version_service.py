"""采集版本只读用例，供桌面与 Web 共用。

版本文件的唯一写入方是 versions；本模块只校验清单身份、组装展示 DTO。
选择历史仅改变调用方的预览状态，不恢复/覆盖当前数据库、导出文件或云端。
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import time


class _CompatibilityRead:
    """One deadline and cumulative DTO budget for a legacy-shaped result."""
    def __init__(self, *, check=None, timeout=60.0):
        started = time.monotonic()
        from . import local_access as access
        self.access = access
        if (type(timeout) not in (int, float) or not math.isfinite(timeout)
                or not 0 < timeout <= access.MAX_SECONDS
                or check is not None and not callable(check)):
            raise access.LocalAccessError("input")
        self.deadline, self.checkpoint = started + timeout, check
        self.nodes = self.text = self.encoded = 0
        self.max_nodes, self.max_text = access.MAX_NODES, access.MAX_TEXT_BYTES
        self.max_encoded, self.stopped = access.MAX_RESULT_BYTES, False
        self.check()

    def reject(self, reason):
        self.stopped = True
        raise self.access.LocalAccessError(reason)

    def fail(self):
        self.stopped = True

    def check(self):
        if self.stopped:
            self.reject("resources")
        if time.monotonic() >= self.deadline:
            self.reject("timeout")
        if self.checkpoint is not None:
            try:
                self.checkpoint()
            except BaseException:
                self.stopped = True
                raise
        if time.monotonic() >= self.deadline:
            self.reject("timeout")

    def remaining(self):
        self.check()
        left = self.deadline - time.monotonic()
        if left <= 0:
            self.reject("timeout")
        return min(self.access.MAX_SECONDS, left)

    def step(self):
        self.check()
        self.nodes += 1
        if self.nodes > self.max_nodes:
            self.reject("resources")

    def charge(self, size):
        self.check()
        if size > self.max_text - self.text:
            self.reject("resources")
        self.text += size

    def _encoded(self, size):
        self.check()
        if size > self.max_encoded - self.encoded:
            self.reject("resources")
        self.encoded += size

    def accept(self, value):
        # Check cumulative nodes/text before retaining a chunk or constructing a
        # larger result. Count JSON bytes in bounded string pieces, never by
        # encoding the reconstructed full document and checking it afterwards.
        self.access.bounded_tree(value, operation=self, max_nodes=self.max_nodes,
                                 max_string=self.max_text)
        pending = [value]
        while pending:
            self.check()
            item = pending.pop()
            kind = type(item)
            if kind is str:
                self._encoded(2)
                for start in range(0, len(item), 16384):
                    part = json.dumps(item[start:start + 16384], ensure_ascii=True)
                    self._encoded(len(part.encode("utf-8")) - 2)
            elif kind in (list, dict):
                self._encoded(2 + max(0, len(item) - 1) + (len(item) if kind is dict else 0))
                if kind is dict:
                    for key, part in item.items():
                        pending.append(key)
                        pending.append(part)
                else:
                    pending.extend(item)
            else:
                self._encoded(len(json.dumps(item, allow_nan=False)))
        self.check()

    def read(self, function, *args, **kwargs):
        value = function(*args, **kwargs, check=self.check, timeout=self.remaining())
        self.check()
        self.accept(value)
        return value["result"]


def list_versions(doc_key: str, source: str | None = None, *,
                  check=None, timeout: float = 60.0) -> list[dict]:
    """Assemble the complete old index shape under one bounded local read."""
    budget = _CompatibilityRead(check=check, timeout=timeout)
    if source not in (None, "tables", "body"):
        raise ValueError("采集版本类型无效，请刷新后重试")
    rows, offset, stamp, signature, seen = [], 0, "", None, set()
    while True:
        data = budget.read(read_local_index, doc_key, source=source or "",
                           offset=offset, limit=200, expected_index=stamp)
        current = (data["index_stamp"], data["total"], data["invalid_count"])
        if signature is None:
            signature, stamp = current, data["index_stamp"]
        if current != signature:
            budget.reject("changed")
        for item in data["rows"]:
            budget.check()
            version_id = item["version_id"]
            if version_id in seen or rows and rows[-1]["version_id"] <= version_id:
                budget.reject("changed")
            seen.add(version_id)
            rows.append(item)
        if data["next_offset"] == -1:
            budget.check()
            return rows
        offset = data["next_offset"]


def read_version(doc_key: str, version_id: str, *, check=None,
                 timeout: float = 60.0) -> dict:
    """Reconstruct the legacy DTO only from pinned, bounded schema-2 pages."""
    budget = _CompatibilityRead(check=check, timeout=timeout)
    opened = budget.read(read_local_version, doc_key, version_id)
    stamp = opened["package_stamp"]
    if (sum(sheet["total"] for sheet in opened["sheets"]) != opened["meta"]["rows"]
            or len({sheet["tab_id"] for sheet in opened["sheets"]}) != len(opened["sheets"])
            or len({page["id"] for page in opened["pages"]}) != len(opened["pages"])
            or opened["meta"]["source"] == "tables" and opened["pages"]
            or opened["meta"]["source"] == "body" and opened["sheets"]):
        budget.reject("protocol")
    if (sum(sheet["total"] for sheet in opened["sheets"]) > budget.max_nodes
            or sum(page["total_chars"] for page in opened["pages"]) > budget.max_text):
        budget.reject("resources")
    from . import body_preview as limits
    if sum(len(page['html'].encode('utf-8')) for page in opened['pages']) > limits.MAX_HTML_BYTES:
        budget.reject('resources')
    result = {"meta": opened["meta"], "sheets": [], "pages": []}
    for sheet in opened["sheets"]:
        rows, seen, page = [], set(), 1
        while True:
            data = budget.read(read_local_table_page, doc_key, version_id,
                sheet["tab_id"], expected_stamp=stamp, page=page, page_size=200)
            if (data["meta"] != opened["meta"] or data["package_stamp"] != stamp
                    or data["sheet"] != sheet):
                budget.reject("changed")
            for row in data["rows"]:
                budget.check()
                if row["record_id"] in seen:
                    budget.reject("changed")
                seen.add(row["record_id"])
                rows.append(row)
            if data["page"] == data["pages"]:
                break
            page += 1
        result["sheets"].append({**{key: value for key, value in sheet.items()
                                     if key != "total"}, "rows": rows})
    for page in opened["pages"]:
        parts, offset = [], 0
        while True:
            data = budget.read(read_local_body_chunk, doc_key, version_id, page["id"],
                expected_stamp=stamp, offset=offset, limit=65536)
            if (data["meta"] != opened["meta"] or data["package_stamp"] != stamp
                    or data["page"] != page):
                budget.reject("changed")
            parts.append(data["text"])
            if data["complete"]:
                break
            offset = data["next_offset"]
        result["pages"].append({**{key: value for key, value in page.items()
                                    if key != "total_chars"}, "text": "".join(parts)})
    budget.check()
    return result


def table_page(doc_key: str, version_id: str, tab_id: str,
               page: int = 1, page_size: int = 200, *,
               sort_column: str = "", descending: bool = False,
               check=None, timeout: float = 60.0) -> dict:
    """先按共享显示键排整个历史子表，再分页；不改历史原始顺序。"""
    budget = _CompatibilityRead(check=check, timeout=timeout)
    opened = budget.read(read_local_version, doc_key, version_id)
    sheet = next((item for item in opened["sheets"]
                  if item.get("tab_id") == tab_id), None)
    if sheet is None:
        raise ValueError("该采集版本没有此工作表，请重新选择")
    if sort_column != "":
        columns = sheet.get("columns") or []
        try:
            index = int(sort_column)
            if not 0 <= index <= len(columns):
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise ValueError("排序列无效，请重新选择") from exc
        sort_column = str(index)
    try:
        page_size = max(1, min(200, int(page_size)))
        page = max(1, min(1_000_000, int(page)))
    except (TypeError, ValueError) as exc:
        raise ValueError("页码无效，请重新选择") from exc
    data = budget.read(read_local_table_page, doc_key, version_id, tab_id,
        expected_stamp=opened["package_stamp"], page=page, page_size=page_size,
        sort_column=sort_column, descending=bool(descending))
    if (data["meta"] != opened["meta"] or data["package_stamp"] != opened["package_stamp"]
            or data["sheet"] != sheet):
        budget.reject("changed")
    budget.check()
    return {"sheet": {key: value for key, value in sheet.items() if key != "total"},
            **{key: data[key] for key in ("rows", "total", "page", "pages", "page_size")}}


def read_asset(doc_key: str, version_id: str, asset_id: str, *,
               check=None, timeout: float = 60.0) -> tuple[bytes, str]:
    """Digest-bound encoded bytes/MIME, not pixel-certified; no parent decoder."""
    budget = _CompatibilityRead(check=check, timeout=timeout)
    value = read_local_asset(doc_key, version_id, asset_id,
                             check=budget.check, timeout=budget.remaining())
    budget.check()
    return value


def preview_asset(doc_key: str, version_id: str, asset_id: str, batch, *, expected_stamp: str = ""):
    """Decode the verified archive bytes only inside the bounded raster worker."""
    batch.check()
    data, _mime = read_local_asset(doc_key, version_id, asset_id,
                                  expected_stamp=expected_stamp, check=batch.check)
    batch.check()
    return batch.decode(data, max_bytes=32 * 1024 * 1024)


# Every public compatibility reader above uses these bounded facades. Missing
# native transport or any failed chunk is a refusal, never a full-content or
# in-process archive fallback.
def read_local_index(doc_key: str, *, source: str = "", offset: int = 0,
                     limit: int = 200, expected_index: str = "", check=None,
                     timeout: float = 60.0) -> dict:
    from . import local_access
    return local_access.call("local_version_index", {"doc_key": doc_key},
        {"source": source, "offset": offset, "limit": limit, "expected_index": expected_index},
        check=check, timeout=timeout)


def read_local_version(doc_key: str, version_id: str, *, expected_stamp: str = "", check=None,
                       timeout: float = 60.0) -> dict:
    from . import local_access
    return local_access.call("local_version_open", {"doc_key": doc_key, "version_id": version_id},
                             {"expected_stamp": expected_stamp}, check=check, timeout=timeout)


def read_local_table_page(doc_key: str, version_id: str, tab_id: str, *,
                          expected_stamp: str, page: int = 1, page_size: int = 200,
                          sort_column: str = "", descending: bool = False, check=None,
                          timeout: float = 60.0) -> dict:
    from . import local_access
    return local_access.call("local_version_table_page", {"doc_key": doc_key,
        "version_id": version_id, "tab_id": tab_id}, {"expected_stamp": expected_stamp,
        "page": page, "page_size": page_size, "sort_column": sort_column,
        "descending": descending}, check=check, timeout=timeout)


def read_local_body_chunk(doc_key: str, version_id: str, page_id: str, *,
                          expected_stamp: str, offset: int = 0, limit: int = 65536, check=None,
                          timeout: float = 60.0) -> dict:
    from . import local_access
    return local_access.call("local_version_body_chunk", {"doc_key": doc_key,
        "version_id": version_id, "page_id": page_id},
        {"expected_stamp": expected_stamp, "offset": offset, "limit": limit},
        check=check, timeout=timeout)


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
