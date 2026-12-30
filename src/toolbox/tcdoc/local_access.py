"""Fixed, credential-free contracts for bounded local version reads.

The native transport is deliberately separate from the online identity protocol.
Only a fixed dispatcher can resolve local sources; paths, accounts and principal
proofs are never accepted as input. Existing callers are not redirected here.
"""
from __future__ import annotations

import base64
import binascii
import json
import math
from pathlib import Path
import re
import stat
import sys
import threading
import time
import uuid
from contextvars import ContextVar

MAX_SECONDS = 60.0
MAX_RESULT_BYTES = 16 * 1024 * 1024
MAX_NODES = 500_000
MAX_DEPTH = 48
MAX_TEXT_BYTES = 64 * 1024 * 1024
MAX_CELL_BYTES = 256 * 1024
MAX_OPERATIONS = 2_000_000
STEP_CHECK_INTERVAL = 256
MAX_SETTINGS_BYTES = 32 * 1024 * 1024
MAX_INDEX_ENTRIES = 20_000
MAX_DESCRIPTORS = 2000
MAX_ASSET_BYTES = 32 * 1024 * 1024
MAX_ASSET_CHUNK = 65536
_ASSET_MIMES = frozenset(("image/png", "image/jpeg", "image/gif",
                          "image/webp", "image/bmp", "image/avif"))
OPERATIONS = frozenset((
    "local_version_index", "local_version_open",
    "local_version_table_page", "local_version_body_chunk",
    "local_version_asset_chunk", "local_body_cache", "local_body_asset_chunk",
    "local_table_overview", "local_table_page", "local_table_changes", "local_push_history",
    "local_metrics_summary", "local_metrics_recent", "local_metrics_docs", "local_metrics_history",
    "local_display_config", "local_offline_events", "local_bridge_targets"))
_SEAL = object()
_ACTIVE = ContextVar("tcdoc_local_read_operation", default=None)
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_KEY = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")
_VERSION = re.compile(r"[0-9]{8}T[0-9]{12}-[0-9a-f]{32}\Z")
_ERRORS = {
    "input": "本地读取参数无效，请刷新后重试",
    "protocol": "本地读取结果校验失败，已停止",
    "resources": "本地读取超过资源上限，请缩小范围后重试",
    "timeout": "本地读取超过时间上限，已停止",
    "cancelled": "本地读取已取消",
    "unavailable": "本地读取的受控工作进程尚不可用",
    "changed": "本地采集版本发生变化，请刷新后重试",
    "busy": "本地采集版本正在更新，请稍后重试",
    "operation": "本地采集版本读取失败，请刷新后重试",
}


class LocalAccessError(ValueError):
    def __init__(self, reason="operation"):
        self.reason = reason if reason in _ERRORS else "operation"
        super().__init__(_ERRORS[self.reason])


def _reject(reason="protocol"):
    raise LocalAccessError(reason) from None


def _int(value, low, high):
    return type(value) is int and low <= value <= high


def _text(value, maximum, *, empty=True):
    return (type(value) is str and (empty or bool(value))
            and len(value) <= maximum and not any(
                ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF
                for c in value))


def _stamp(value, *, empty=False):
    return type(value) is str and (empty and value == "" or _HEX.fullmatch(value) is not None)


def _version(value):
    if type(value) is not str or _VERSION.fullmatch(value) is None:
        return False
    from datetime import datetime
    try:
        datetime.strptime(value.split("-", 1)[0], "%Y%m%dT%H%M%S%f")
    except ValueError:
        return False
    return True


def _utf8_size(value, maximum):
    size = 0
    try:
        for start in range(0, len(value), 16384):
            size += len(value[start:start + 16384].encode("utf-8"))
            if size > maximum:
                _reject("resources")
    except UnicodeError:
        _reject()
    return size


def bounded_tree(value, *, operation=None, max_nodes=MAX_NODES,
                 max_string=4 * 1024 * 1024):
    """Check before cloning/encoding; a failed local budget stays stopped."""
    pending, nodes, text = [(value, 0)], 0, 0
    try:
        while pending:
            item, depth = pending.pop()
            nodes += 1
            if nodes > max_nodes or depth > MAX_DEPTH:
                _reject("resources")
            if operation is not None:
                operation.step()
            kind = type(item)
            if item is None or kind is bool:
                continue
            if kind is str:
                size = _utf8_size(item, max_string)
                text += size
                if text > MAX_TEXT_BYTES:
                    _reject("resources")
                if operation is not None:
                    operation.charge(size)
            elif kind is int:
                if not -(2**63) <= item <= 2**63 - 1:
                    _reject()
            elif kind is float:
                if not math.isfinite(item):
                    _reject()
            elif kind in (list, dict):
                if len(item) > max_nodes - nodes - len(pending):
                    _reject("resources")
                if kind is dict:
                    for key, part in item.items():
                        if type(key) is not str or len(key) > 4096:
                            _reject()
                        size = _utf8_size(key, 16 * 1024)
                        text += size
                        if text > MAX_TEXT_BYTES:
                            _reject("resources")
                        if operation is not None:
                            operation.charge(size)
                        pending.append((part, depth + 1))
                else:
                    pending.extend((part, depth + 1) for part in item)
            else:
                _reject()
        return value
    except BaseException:
        if operation is not None:
            operation.fail()
        raise


def validate_cell(value, *, operation=None):
    """Bound the whole cell before sorting can materialize its display text.

    Plain strings keep the full UTF-8 allowance. Nested values also account for
    container punctuation and conservative Python repr escaping, because the
    shared display sorter calls str(value). No large repr is built to measure it.
    """
    pending, nodes, size = [(value, 0)], 0, 0
    try:
        while pending:
            item, depth = pending.pop()
            nodes += 1
            if nodes > MAX_NODES or depth > MAX_DEPTH:
                _reject("resources")
            if operation is not None:
                operation.step()
            kind = type(item)
            if kind is str:
                size += _utf8_size(item, MAX_CELL_BYTES)
                if depth:
                    size += 2
                    for index, char in enumerate(item):
                        ordinal = ord(char)
                        if char in ("\\", "'", '"'):
                            size += 1
                        elif not char.isprintable():
                            size += 3 if ordinal <= 255 else 5 if ordinal <= 65535 else 9
                        if size > MAX_CELL_BYTES:
                            _reject("resources")
                        if operation is not None and index % 16384 == 0:
                            operation.check()
            elif item is None or kind is bool:
                size += 5
            elif kind is int:
                if not -(2**63) <= item <= 2**63 - 1:
                    _reject()
                size += 20
            elif kind is float:
                if not math.isfinite(item):
                    _reject()
                size += 32
            elif kind in (list, dict):
                size += 2 + (4 if kind is dict else 2) * len(item)
                if size > MAX_CELL_BYTES or len(item) > MAX_NODES - nodes - len(pending):
                    _reject("resources")
                if kind is dict:
                    for key, part in item.items():
                        if type(key) is not str or len(key) > 4096:
                            _reject()
                        pending.extend(((key, depth + 1), (part, depth + 1)))
                else:
                    pending.extend((part, depth + 1) for part in item)
            else:
                _reject()
            if size > MAX_CELL_BYTES:
                _reject("resources")
        return value
    except BaseException:
        if operation is not None:
            operation.fail()
        raise


def _clone(value):
    kind = type(value)
    if kind is dict:
        return {key: _clone(part) for key, part in value.items()}
    if kind is list:
        return [_clone(part) for part in value]
    return value


def _snapshot(value):
    bounded_tree(value)
    try:
        result = _clone(value)
        bounded_tree(result)
        return result
    except LocalAccessError:
        raise
    except (RuntimeError, RecursionError, ValueError, TypeError):
        _reject()


def _encoded_limit(value, maximum=MAX_RESULT_BYTES):
    size = 0
    try:
        encoder = json.JSONEncoder(ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        for chunk in encoder.iterencode(value):
            size += len(chunk)
            if size > maximum:
                _reject("resources")
    except (UnicodeError, RecursionError, OverflowError, TypeError):
        _reject()


def validate_request(value):
    """Return an independent strict schema2 request; never inspect files."""
    bounded_tree(value, max_nodes=2000, max_string=4096)
    if (type(value) is not dict or set(value) != {"schema", "permission",
            "operation", "request_id", "selector", "options", "timeout"}
            or type(value["schema"]) is not int or value["schema"] != 2
            or value["permission"] != "local-read-v1"
            or type(value["operation"]) is not str or value["operation"] not in OPERATIONS
            or type(value["request_id"]) is not str
            or re.fullmatch(r"[0-9a-f]{32}", value["request_id"]) is None
            or type(value["timeout"]) not in (int, float)
            or not math.isfinite(value["timeout"]) or not 0 < value["timeout"] <= MAX_SECONDS
            or type(value["selector"]) is not dict or type(value["options"]) is not dict):
        _reject("input")
    op, selector, options = value["operation"], value["selector"], value["options"]
    if op == "local_bridge_targets":
        from . import bridge_targets
        if selector:
            _reject("input")
        bridge_targets.validate_options(options)
        return _snapshot(value)
    if op == "local_offline_events":
        from . import offline_events_reader
        if selector:
            _reject("input")
        offline_events_reader.validate_options(options)
        return _snapshot(value)
    if op == "local_display_config":
        from . import display_config
        if selector:
            _reject("input")
        display_config.validate_options(options)
        return _snapshot(value)
    if op in ("local_metrics_docs", "local_metrics_history"):
        from . import legacy_history
        if selector:
            _reject("input")
        legacy_history.validate_options(op, options)
        return _snapshot(value)
    if op == "local_metrics_recent":
        from . import legacy_recent
        if selector:
            _reject("input")
        legacy_recent.validate_options(options)
        return _snapshot(value)
    if op == "local_metrics_summary":
        from . import legacy_metrics
        if selector:
            _reject("input")
        legacy_metrics.validate_options(options)
        return _snapshot(value)
    if op == "local_push_history":
        from . import push_history_reader
        if selector:
            _reject("input")
        push_history_reader.validate_options(options)
        return _snapshot(value)
    if op in ("local_table_overview", "local_table_page", "local_table_changes"):
        from . import table_cache
        table_cache.validate_options(op, selector, options)
        return _snapshot(value)
    if op in ("local_body_cache", "local_body_asset_chunk"):
        from . import body_cache
        keys = {"doc_key"} if op == "local_body_cache" else {"doc_key", "page_id", "image_key"}
        if set(selector) != keys or not body_cache._key(selector["doc_key"]):
            _reject("input")
        if op == "local_body_cache":
            if options:
                _reject("input")
        elif (not body_cache._key(selector["page_id"]) or not _stamp(selector["image_key"])
                or set(options) != {"expected_stamp", "offset", "limit"}
                or not _stamp(options["expected_stamp"])
                or not _int(options["offset"], 0, body_cache.MAX_ASSET_BYTES)
                or not _int(options["limit"], 1, body_cache.MAX_ASSET_CHUNK)):
            _reject("input")
        return _snapshot(value)
    keys = {"doc_key"}
    if op != "local_version_index":
        keys.add("version_id")
    if op == "local_version_table_page":
        keys.add("tab_id")
    if op == "local_version_body_chunk":
        keys.add("page_id")
    if op == "local_version_asset_chunk":
        keys.add("asset_id")
    if (set(selector) != keys or type(selector["doc_key"]) is not str
            or _KEY.fullmatch(selector["doc_key"]) is None
            or "version_id" in selector and not _version(selector["version_id"])
            or any(not _text(selector[name], 256, empty=False) for name in
                   (keys - {"doc_key", "version_id"}))):
        _reject("input")
    if op == "local_version_asset_chunk" and not _stamp(selector["asset_id"]):
        _reject("input")
    if op == "local_version_index":
        if (set(options) != {"source", "offset", "limit", "expected_index"}
                or type(options["source"]) is not str or options["source"] not in ("", "tables", "body")
                or not _int(options["offset"], 0, MAX_INDEX_ENTRIES)
                or not _int(options["limit"], 1, 200)
                or not _stamp(options["expected_index"], empty=options["offset"] == 0)):
            _reject("input")
    else:
        expected = {"expected_stamp"}
        if op == "local_version_table_page":
            expected |= {"page", "page_size", "sort_column", "descending"}
        elif op in ("local_version_body_chunk", "local_version_asset_chunk"):
            expected |= {"offset", "limit"}
        if set(options) != expected or not _stamp(options["expected_stamp"], empty=op == "local_version_open"):
            _reject("input")
        if op == "local_version_table_page" and (
                not _int(options["page"], 1, 1_000_000)
                or not _int(options["page_size"], 1, 200)
                or type(options["sort_column"]) is not str
                or re.fullmatch(r"(?:|0|[1-9][0-9]{0,3})", options["sort_column"]) is None
                or type(options["descending"]) is not bool):
            _reject("input")
        if op == "local_version_body_chunk" and (
                not _int(options["offset"], 0, 128 * 1024 * 1024)
                or not _int(options["limit"], 1, 262144)):
            _reject("input")
        if op == "local_version_asset_chunk" and (
                not _int(options["offset"], 0, MAX_ASSET_BYTES)
                or not _int(options["limit"], 1, MAX_ASSET_CHUNK)):
            _reject("input")
    return _snapshot(value)


def make_request(operation, selector, options, *, timeout=MAX_SECONDS):
    return validate_request({"schema": 2, "permission": "local-read-v1",
        "operation": operation, "request_id": uuid.uuid4().hex,
        "selector": selector, "options": options, "timeout": timeout})


def _exact(value, keys):
    if type(value) is not dict or set(value) != set(keys):
        _reject()


def validate_meta(meta, version_id=None):
    _exact(meta, ("version_id", "captured_at", "label", "source", "complete",
                  "missing_images", "sheets", "rows", "pages", "images", "name"))
    if (not _version(meta["version_id"]) or version_id is not None and meta["version_id"] != version_id
            or not _text(meta["captured_at"], 19, empty=False)
            or not _text(meta["label"], 100, empty=False)
            or type(meta["source"]) is not str or meta["source"] not in ("tables", "body")
            or type(meta["complete"]) is not bool or not _text(meta["name"], 512)
            or any(not _int(meta[name], 0, 1_000_000) for name in
                   ("missing_images", "sheets", "rows", "pages", "images"))):
        _reject()


def _images(images):
    if type(images) is not list or len(images) > 10000:
        _reject("resources")
    allowed = {"asset_id", "status", "key", "name", "width", "height", "field", "index"}
    for item in images:
        if type(item) is not dict or set(item) - allowed:
            _reject()
        for key, part in item.items():
            if key in ("width", "height", "index"):
                if not _int(part, 0, 50_000_000):
                    _reject()
            elif not _text(part, 512):
                _reject()
        if item.get("asset_id") and not _stamp(item["asset_id"]):
            _reject()


def validate_sheet(sheet):
    _exact(sheet, ("tab_id", "tab_name", "kind", "columns", "skipped", "fetched_at", "total"))
    if (not _text(sheet["tab_id"], 256, empty=False) or not _text(sheet["tab_name"], 512)
            or not _text(sheet["kind"], 64) or not _text(sheet["fetched_at"], 64)
            or type(sheet["skipped"]) is not bool or not _int(sheet["total"], 0, 1_000_000)
            or type(sheet["columns"]) is not list or len(sheet["columns"]) > 2048):
        _reject()
    for column in sheet["columns"]:
        if type(column) not in (str, dict):
            _reject()
        validate_cell(column)


def validate_page(page):
    _exact(page, ("id", "title", "level", "order", "fetched_at",
                  "images_captured", "total_chars", "images", "html"))
    if (not _text(page["id"], 256, empty=False) or not _text(page["title"], 512)
            or not _text(page["fetched_at"], 64) or not _int(page["level"], 0, 1_000_000)
            or not _int(page["order"], 0, 1_000_000)
            or type(page["images_captured"]) is not bool
            or not _int(page["total_chars"], 0, 128 * 1024 * 1024)):
        _reject()
    _images(page["images"])
    from . import body_preview as limits
    try:
        operation = _ACTIVE.get()
        limits.html_bytes(page['html'], image_count=len(page['images']),
                          check=operation.step if operation is not None else None)
    except (ValueError, RuntimeError, TypeError):
        _reject()


def validate_result(request, value):
    """Validate the exact requested view, then detach the returned data tree."""
    request = validate_request(request)
    bounded_tree(value)
    _exact(value, ("schema", "permission", "operation", "request_id",
                   "storage_mode", "doc_key", "result"))
    if (type(value["schema"]) is not int or value["schema"] != 2
            or any(value[name] != request[name] for name in ("permission", "operation", "request_id"))
            or value["storage_mode"] != "legacy-unbound"
            or value["doc_key"] != request["selector"].get("doc_key", "")):
        _reject()
    op, options, data = request["operation"], request["options"], value["result"]
    if op == "local_bridge_targets":
        from . import bridge_targets
        bridge_targets.validate_view(data)
        _encoded_limit(value, bridge_targets.MAX_RESULT_BYTES)
        return _snapshot(value)
    if op == "local_offline_events":
        from . import offline_events_reader
        offline_events_reader.validate_view(options, data)
        _encoded_limit(value, offline_events_reader.MAX_RESULT_BYTES)
        return _snapshot(value)
    if op == "local_display_config":
        from . import display_config
        display_config.validate_view(data)
        _encoded_limit(value, display_config.MAX_RESULT_BYTES)
        return _snapshot(value)
    if op in ("local_metrics_docs", "local_metrics_history"):
        from . import legacy_history
        legacy_history.validate_view(op, options, data)
        _encoded_limit(value, legacy_history.MAX_RESULT_BYTES)
        return _snapshot(value)
    if op == "local_metrics_recent":
        from . import legacy_recent
        legacy_recent.validate_view(options, data)
        _encoded_limit(value, legacy_recent.MAX_RESULT_BYTES)
        return _snapshot(value)
    if op == "local_metrics_summary":
        from . import legacy_metrics
        legacy_metrics.validate_view(options, data)
        _encoded_limit(value, legacy_metrics.MAX_RESULT_BYTES)
        return _snapshot(value)
    if op == "local_push_history":
        from . import push_history_reader
        push_history_reader.validate_view(options, data)
        _encoded_limit(value, push_history_reader.MAX_RESULT_BYTES)
        return _snapshot(value)
    if op in ("local_table_overview", "local_table_page", "local_table_changes"):
        from . import table_cache
        table_cache.validate_view(op, request["selector"], options, data)
        _encoded_limit(value, table_cache.MAX_RESULT_BYTES)
        return _snapshot(value)
    if op in ("local_body_cache", "local_body_asset_chunk"):
        from . import body_cache
        if op == "local_body_cache":
            body_cache.validate_cache(request["selector"]["doc_key"], data)
        else:
            body_cache.validate_chunk(request["selector"], options, data)
        _encoded_limit(value, body_cache.MAX_RESULT_BYTES)
        return _snapshot(value)
    if op == "local_version_index":
        _exact(data, ("rows", "index_stamp", "offset", "limit", "total", "invalid_count", "next_offset"))
        if (type(data["rows"]) is not list or len(data["rows"]) > options["limit"]
                or not _stamp(data["index_stamp"])
                or data["offset"] != options["offset"] or type(data["offset"]) is not int
                or data["limit"] != options["limit"] or type(data["limit"]) is not int
                or not _int(data["total"], 0, MAX_INDEX_ENTRIES)
                or not _int(data["invalid_count"], 0, MAX_INDEX_ENTRIES)
                or not _int(data["next_offset"], -1, MAX_INDEX_ENTRIES)
                or len(data["rows"]) != max(0, min(data["limit"], data["total"] - data["offset"]))
                or data["next_offset"] != (data["offset"] + len(data["rows"])
                    if data["offset"] + len(data["rows"]) < data["total"] else -1)
                or options["expected_index"] and options["expected_index"] != data["index_stamp"]):
            _reject()
        seen = set()
        for meta in data["rows"]:
            validate_meta(meta)
            if (meta["version_id"] in seen or options["source"] and meta["source"] != options["source"]):
                _reject()
            seen.add(meta["version_id"])
        if [x["version_id"] for x in data["rows"]] != sorted(seen, reverse=True):
            _reject()
    else:
        common = {"meta", "package_stamp"}
        keys = {"local_version_open": {"sheets", "pages"},
                "local_version_table_page": {"sheet", "rows", "total", "page", "pages", "page_size"},
                "local_version_body_chunk": {"page", "offset", "next_offset", "total_chars", "text", "complete"},
                "local_version_asset_chunk": {"asset_id", "mime", "sha256", "total_bytes",
                    "offset", "next_offset", "data_base64", "complete"}}[op]
        _exact(data, common | keys)
        validate_meta(data["meta"], request["selector"]["version_id"])
        if (not _stamp(data["package_stamp"]) or options["expected_stamp"]
                and options["expected_stamp"] != data["package_stamp"]):
            _reject()
        if op == "local_version_open":
            for key, validator in (("sheets", validate_sheet), ("pages", validate_page)):
                if type(data[key]) is not list or len(data[key]) > MAX_DESCRIPTORS:
                    _reject("resources")
                for item in data[key]:
                    validator(item)
            from . import body_preview as limits
            if sum(len(page['html'].encode('utf-8')) for page in data['pages']) > limits.MAX_HTML_BYTES:
                _reject('resources')
            if len(data["sheets"]) != data["meta"]["sheets"] or len(data["pages"]) != data["meta"]["pages"]:
                _reject()
        elif op == "local_version_table_page":
            validate_sheet(data["sheet"])
            if (data["meta"]["source"] != "tables"
                    or data["sheet"]["tab_id"] != request["selector"]["tab_id"]
                    or not _int(data["total"], 0, 1_000_000) or data["total"] != data["sheet"]["total"]
                    or not _int(data["page_size"], 1, 200) or data["page_size"] != options["page_size"]
                    or not _int(data["pages"], 1, 1_000_000)
                    or data["pages"] != max(1, (data["total"] + data["page_size"] - 1) // data["page_size"])
                    or not _int(data["page"], 1, data["pages"]) or data["page"] != min(options["page"], data["pages"])
                    or type(data["rows"]) is not list
                    or len(data["rows"]) != max(0, min(data["page_size"], data["total"] - (data["page"] - 1) * data["page_size"]))):
                _reject()
            for row in data["rows"]:
                _exact(row, ("record_id", "row_no", "values", "updated_ts", "synced_at", "images"))
                if (not _text(row["record_id"], 256) or not _int(row["row_no"], 0, 1_000_000)
                        or type(row["values"]) is not dict or not _text(row["updated_ts"], 64)
                        or not _text(row["synced_at"], 64)):
                    _reject()
                for part in row["values"].values():
                    validate_cell(part)
                _images(row["images"])
        elif op == "local_version_body_chunk":
            validate_page(data["page"])
            if (data["meta"]["source"] != "body"
                    or data["page"]["id"] != request["selector"]["page_id"]
                    or not _int(data["offset"], 0, data["page"]["total_chars"])
                    or data["offset"] != options["offset"]
                    or not _int(data["total_chars"], 0, 128 * 1024 * 1024)
                    or data["total_chars"] != data["page"]["total_chars"]
                    or type(data["text"]) is not str
                    or len(data["text"]) != min(options["limit"], data["total_chars"] - data["offset"])
                    or type(data["next_offset"]) is not int
                    or data["next_offset"] != data["offset"] + len(data["text"])
                    or type(data["complete"]) is not bool
                    or data["complete"] != (data["next_offset"] == data["total_chars"])):
                _reject()
        else:
            if (data["asset_id"] != request["selector"]["asset_id"]
                    or data["sha256"] != data["asset_id"]
                    or type(data["mime"]) is not str or data["mime"] not in _ASSET_MIMES
                    or not _int(data["total_bytes"], 1, MAX_ASSET_BYTES)
                    or not _int(data["offset"], 0, data["total_bytes"])
                    or data["offset"] != options["offset"]
                    or type(data["data_base64"]) is not str
                    or len(data["data_base64"]) > 4 * ((options["limit"] + 2) // 3)):
                _reject()
            try:
                decoded = base64.b64decode(data["data_base64"], validate=True)
            except (ValueError, binascii.Error):
                _reject()
            if (base64.b64encode(decoded).decode("ascii") != data["data_base64"]
                    or len(decoded) != min(options["limit"], data["total_bytes"] - data["offset"])
                    or type(data["next_offset"]) is not int
                    or data["next_offset"] != data["offset"] + len(decoded)
                    or type(data["complete"]) is not bool
                    or data["complete"] != (data["next_offset"] == data["total_bytes"])):
                _reject()
    _encoded_limit(value)
    return _snapshot(value)


class _LocalOperation:
    __slots__ = ("_seal", "_deadline", "_failed", "_steps", "_text", "_check", "_lock", "_root", "_doc")

    def __init__(self, seal, timeout, check=None, root=None):
        if seal is not _SEAL:
            _reject("input")
        for name, value in (("_seal", seal), ("_deadline", time.monotonic() + timeout),
                ("_failed", False), ("_steps", 0), ("_text", 0),
                ("_check", check), ("_lock", threading.RLock()), ("_root", root), ("_doc", None)):
            object.__setattr__(self, name, value)

    def __setattr__(self, name, value):
        raise AttributeError("本地读取范围不可修改")

    def fail(self):
        object.__setattr__(self, "_failed", True)

    def check(self):
        if self._seal is not _SEAL or self._failed:
            _reject("resources")
        if time.monotonic() >= self._deadline:
            self.fail()
            _reject("timeout")
        if self._check is not None:
            try:
                self._check()
            except BaseException:
                self.fail()
                raise

    def step(self):
        # 逐行计步不做完整身份核对：33k 行的表格快照会把它放大成数秒。
        # 计数/封条/时限每次仍检查，身份核对改为每 STEP_CHECK_INTERVAL 步一次，
        # 另外所有显式 check()（操作边界、批次、结果校验）仍是完整核对。
        with self._lock:
            if self._seal is not _SEAL or self._failed:
                _reject("resources")
            if time.monotonic() >= self._deadline:
                self.fail()
                _reject("timeout")
            steps = self._steps + 1
            object.__setattr__(self, "_steps", steps)
            if steps > MAX_OPERATIONS:
                self.fail()
                _reject("resources")
        if not steps % STEP_CHECK_INTERVAL and self._check is not None:
            self.check()

    def charge(self, size):
        with self._lock:
            self.check()
            if not _int(size, 0, MAX_TEXT_BYTES - self._text):
                self.fail()
                _reject("resources")
            object.__setattr__(self, "_text", self._text + size)


def active_operation():
    operation = _ACTIVE.get()
    if type(operation) is not _LocalOperation or operation._seal is not _SEAL:
        _reject("input")
    operation.check()
    return operation


def current_root():
    if _ACTIVE.get() is None:
        return None
    operation = active_operation()
    if type(operation._root) is not type(Path()):
        operation.fail()
        _reject("input")
    return operation._root


def current_document():
    operation = active_operation()
    if type(operation._doc) is not tuple or len(operation._doc) != 4:
        operation.fail()
        _reject("input")
    return dict(zip(("key", "name", "url", "kind"), operation._doc))


def require_local_worker():
    """Reject accidental parent execution; this is not a Python sandbox."""
    from . import job_runtime
    if job_runtime._IS_WORKER is not True or job_runtime._WORKER_MODE != "local":
        _reject("input")


def _local_path(path, *, file=False):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or str(path).startswith(("\\", "//")):
        _reject("input")
    for part in reversed((path, *path.parents)):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024
                or part == path and file and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)
                or not (part == path and file) and not stat.S_ISDIR(info.st_mode)):
            _reject("input")
    return path


def _display_settings(operation):
    """Fixed settings only; never resolve exports or access a data store."""
    require_local_worker()
    from toolbox import config_manager
    path = _local_path(Path(config_manager.get_config_dir_readonly()) / "config.json", file=True)
    operation.check()
    try:
        before = path.stat()
    except FileNotFoundError:
        operation.check()
        return {}, "missing"
    if before.st_size > MAX_SETTINGS_BYTES:
        _reject("resources")
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_SETTINGS_BYTES + 1)
        operation.check()
        after = path.stat()
    except FileNotFoundError:
        _reject("changed")
    if len(raw) > MAX_SETTINGS_BYTES:
        _reject("resources")
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        _reject("changed")
    data = config_json(raw)
    operation.check()
    if type(data) is not dict:
        _reject("input")
    return data, "present"


def _resolve(doc_key, operation):
    from toolbox import config_manager
    from . import config
    path = _local_path(Path(config_manager.get_config_dir_readonly()) / "config.json", file=True)
    operation.check()
    try:
        before = path.stat()
    except FileNotFoundError:
        data = {}
    else:
        if before.st_size > MAX_SETTINGS_BYTES:
            _reject("resources")
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_SETTINGS_BYTES + 1)
        except FileNotFoundError:
            _reject("changed")
        operation.check()
        if len(raw) > MAX_SETTINGS_BYTES:
            _reject("resources")
        try:
            after = path.stat()
        except FileNotFoundError:
            _reject("changed")
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            _reject("changed")
        data = config_json(raw)
    if type(data) is not dict:
        _reject("input")
    selected = []
    if doc_key is not None:
        convert = data.get("convert", {})
        if type(convert) is not dict:
            _reject("input")
        docs = convert.get("tcdocs")
        if docs is None:
            docs = config.DEFAULT_DOCS
        if type(docs) is not list or len(docs) > MAX_INDEX_ENTRIES:
            _reject("resources")
        for item in docs:
            operation.step()
            if type(item) is not dict:
                _reject("input")
            bounded_tree(item, max_nodes=2000, max_string=4096)
            doc = config.normalize_doc(item)
            if doc is not None and doc.get("key") == doc_key:
                selected.append(doc)
        if len(selected) != 1:
            _reject("input")
    export = data.get("export_dir")
    if export is not None and not _text(export, 32760):
        _reject("input")
    base = Path(export) if export else config_manager.get_app_root() / "download"
    category = config_manager.EXPORT_CATEGORIES.get("tcdoc")
    if not _text(category, 80, empty=False) or Path(category).name != category:
        _reject("input")
    root = _local_path(base / category)
    operation.check()
    object.__setattr__(operation, "_root", root)
    if selected:
        object.__setattr__(operation, "_doc", tuple(selected[0][name] for name in ("key", "name", "url", "kind")))
    return data


def config_json(raw):
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                _reject("input")
            result[key] = value
        return result
    try:
        result = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=pairs,
            parse_constant=lambda _value: _reject("input"))
        bounded_tree(result, max_string=MAX_SETTINGS_BYTES)
        return result
    except LocalAccessError:
        raise
    except (UnicodeError, ValueError, RecursionError, OverflowError):
        _reject("input")


def execute(request):
    """Worker-only fixed local owner dispatch, with no online identity lookup."""
    request = validate_request(request)
    if request["operation"] in ("local_push_history", "local_table_overview", "local_table_page", "local_table_changes", "local_metrics_summary", "local_metrics_recent", "local_metrics_docs", "local_metrics_history", "local_display_config", "local_offline_events", "local_bridge_targets"):
        require_local_worker()
    if _ACTIVE.get() is not None:
        _reject("input")
    operation = _LocalOperation(_SEAL, request["timeout"])
    token = _ACTIVE.set(operation)
    try:
        if request["operation"] == "local_display_config":
            settings, source_state = _display_settings(operation)
        else:
            settings = _resolve(request["selector"].get("doc_key"), operation)
        if request["operation"] == "local_display_config":
            from . import display_config
            data = display_config.local_view(request["options"], settings=settings, source_state=source_state)
        elif request["operation"] == "local_bridge_targets":
            from . import bridge_targets
            data = bridge_targets.local_view(request["options"], settings=settings)
        elif request["operation"] == "local_offline_events":
            from . import offline_events_reader
            data = offline_events_reader.local_view(request["options"])
        elif request["operation"] in ("local_metrics_docs", "local_metrics_history"):
            from . import legacy_history
            data = legacy_history.local_view(request["operation"], request["options"], settings=settings)
        elif request["operation"] == "local_metrics_recent":
            from . import legacy_recent
            data = legacy_recent.local_view(request["options"])
        elif request["operation"] == "local_metrics_summary":
            from . import legacy_metrics
            data = legacy_metrics.local_view(request["options"])
        elif request["operation"] == "local_push_history":
            from . import push_history_reader
            data = push_history_reader.local_view(request["options"])
        elif request["operation"] in ("local_table_overview", "local_table_page", "local_table_changes"):
            from . import table_cache
            data = table_cache.local_view(request["operation"], request["selector"], request["options"])
        elif request["operation"] in ("local_body_cache", "local_body_asset_chunk"):
            from . import archive
            function = {"local_body_cache": archive._local_body_cache,
                        "local_body_asset_chunk": archive._local_body_asset_chunk}[request["operation"]]
        else:
            from . import versions
            function = {"local_version_index": versions._local_version_index,
                        "local_version_open": versions._local_version_open,
                        "local_version_table_page": versions._local_version_table_page,
                        "local_version_body_chunk": versions._local_version_body_chunk,
                        "local_version_asset_chunk": versions._local_version_asset_chunk}[request["operation"]]
        if request["operation"] not in ("local_push_history", "local_table_overview", "local_table_page", "local_table_changes", "local_metrics_summary", "local_metrics_recent", "local_metrics_docs", "local_metrics_history", "local_display_config", "local_offline_events", "local_bridge_targets"):
            data = function(**request["selector"], **request["options"])
        operation.check()
        result = validate_result(request, {"schema": 2, "permission": "local-read-v1",
            "operation": request["operation"], "request_id": request["request_id"],
            "storage_mode": "legacy-unbound", "doc_key": request["selector"].get("doc_key", ""),
            "result": data})
        operation.check()
        return result
    except BaseException:
        operation.fail()
        raise
    finally:
        _ACTIVE.reset(token)


def call(operation, selector, options, *, check=None, timeout=MAX_SECONDS):
    """Public facade; never falls back to unsupervised in-process execution."""
    if check is not None and not callable(check) or _ACTIVE.get() is not None:
        _reject("input")
    module = sys.modules.get("toolbox.tcdoc.http_api")
    identity = getattr(module, "_JOB_IDENTITY", None)
    if identity is not None and identity.get() is not None:
        _reject("input")
    request = make_request(operation, selector, options, timeout=timeout)
    scope = _LocalOperation(_SEAL, timeout, check)
    from . import job_runtime
    transport = getattr(job_runtime, "run_local", None)
    if not callable(transport):
        _reject("unavailable")
    try:
        scope.check()
        result = transport(request, check=scope.check, on_status=None)
        scope.check()
        result = validate_result(request, result)
        scope.check()
        return result
    except BaseException:
        scope.fail()
        raise
