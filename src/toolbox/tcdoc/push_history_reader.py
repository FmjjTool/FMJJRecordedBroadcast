"""Bounded, worker-only view of the fixed global push-history JSONL file.

This module has no writer, configuration loader, document selector or arbitrary
path input. Malformed selected lines fail explicitly; old lines outside the
requested physical tail window are not parsed.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
import stat

HISTORY_NAME = "推送历史.jsonl"
MAX_LIMIT = 300
MAX_SCAN_BYTES = 4 * 1024 * 1024
MAX_LINE_BYTES = 64 * 1024
MAX_RESULT_BYTES = 16 * 1024 * 1024
MAX_JSON_DEPTH = 4
_CHUNK = 4096
_FIELDS = frozenset(("time", "doc_key", "tab_name", "tab_id", "profile", "source",
    "status", "added", "skipped", "images", "failed", "record_ids", "remark", "note"))
_TEXT = {"doc_key": (256, 1024), "tab_name": (512, 2048),
         "tab_id": (256, 1024), "profile": (128, 512),
         "source": (128, 512), "status": (64, 256),
         "remark": (300, 1200), "note": (300, 1200)}


def _reject(reason="protocol"):
    from .local_access import LocalAccessError
    raise LocalAccessError(reason) from None


def validate_options(options):
    if (type(options) is not dict or set(options) != {"limit"}
            or type(options["limit"]) is not int
            or not 1 <= options["limit"] <= MAX_LIMIT):
        _reject("input")
    return options


def _text(value, characters, maximum, *, multiline=False):
    if type(value) is not str or len(value) > characters:
        _reject()
    if any((ord(char) < 32 and not (multiline and char in "\n\r\t"))
           or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in value):
        _reject()
    try:
        if len(value.encode("utf-8")) > maximum:
            _reject("resources")
    except UnicodeError:
        _reject()


def _entry(value):
    if type(value) is not dict or set(value) != _FIELDS:
        _reject()
    _text(value["time"], 19, 19)
    try:
        if datetime.strptime(value["time"], "%Y-%m-%d %H:%M:%S").strftime(
                "%Y-%m-%d %H:%M:%S") != value["time"]:
            _reject()
    except ValueError:
        _reject()
    for name, (characters, maximum) in _TEXT.items():
        _text(value[name], characters, maximum, multiline=name in ("remark", "note"))
    for name in ("added", "skipped", "images", "failed"):
        if type(value[name]) is not int or not 0 <= value[name] <= 2**31 - 1:
            _reject()
    if type(value["record_ids"]) is not list or len(value["record_ids"]) > 50:
        _reject()
    for record_id in value["record_ids"]:
        _text(record_id, 256, 1024)
    return value


def _encoded_size(value, maximum, *, ascii):
    size = 0
    try:
        for part in json.JSONEncoder(ensure_ascii=ascii, allow_nan=False,
                separators=(",", ":")).iterencode(value):
            size += len(part) if ascii else len(part.encode("utf-8"))
            if size > maximum:
                _reject("resources")
    except (UnicodeError, ValueError, TypeError, RecursionError, OverflowError):
        _reject()
    return size


def validate_view(options, value):
    """Pure exact result validator, shared by worker and parent transport."""
    validate_options(options)
    if (type(value) is not dict or set(value) != {"entries", "limit", "source_state",
            "tail_truncated", "scanned_bytes"}
            or type(value["limit"]) is not int or value["limit"] != options["limit"]
            or type(value["entries"]) is not list or len(value["entries"]) > options["limit"]
            or type(value["source_state"]) is not str
            or value["source_state"] not in ("missing", "present")
            or type(value["tail_truncated"]) is not bool
            or type(value["scanned_bytes"]) is not int
            or not 0 <= value["scanned_bytes"] <= MAX_SCAN_BYTES):
        _reject()
    if value["source_state"] == "missing" and (value["entries"]
            or value["tail_truncated"] or value["scanned_bytes"]):
        _reject()
    for entry in value["entries"]:
        _entry(entry)
    if _encoded_size(value["entries"], MAX_SCAN_BYTES + 2, ascii=False) > value["scanned_bytes"] + 2:
        _reject()
    _encoded_size(value, MAX_RESULT_BYTES, ascii=True)
    return value


def _depth(raw, operation):
    depth = 0
    quoted = escaped = False
    for index, byte in enumerate(raw):
        if index % _CHUNK == 0:
            operation.check()
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (91, 123):
            depth += 1
            if depth > MAX_JSON_DEPTH:
                _reject("resources")
        elif byte in (93, 125):
            depth -= 1
            if depth < 0:
                _reject()


def _parse(raw, operation):
    if len(raw) > MAX_LINE_BYTES:
        _reject("resources")
    _depth(raw, operation)
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                _reject()
            result[key] = value
        return result
    def integer(token):
        if len(token) > 10:
            _reject("resources")
        return int(token)
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
            parse_int=integer, parse_float=lambda _token: _reject(),
            parse_constant=lambda _token: _reject())
    except (UnicodeError, json.JSONDecodeError, RecursionError, OverflowError):
        _reject()
    return _entry(value)


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _tail(stream, size, limit, operation):
    parts, start, newlines, scanned = [], size, 0, 0
    while start and newlines < limit + 1:
        operation.check()
        count = min(_CHUNK, start, MAX_SCAN_BYTES - scanned)
        if count <= 0:
            _reject("resources")
        start -= count
        stream.seek(start)
        part = stream.read(count)
        if len(part) != count:
            _reject("changed")
        operation.charge(count)
        scanned += count
        newlines += part.count(b"\n")
        parts.append(part)
    raw = b"".join(reversed(parts))
    lines = raw.split(b"\n")
    if raw.endswith(b"\n"):
        lines.pop()
    if start:
        if len(lines) <= limit:
            _reject("resources")
        lines.pop(0)
    truncated = bool(start or len(lines) > limit)
    result = []
    for line in lines[-limit:]:
        operation.step()
        if len(line) > MAX_LINE_BYTES:
            _reject("resources")
        if line.endswith(b"\r"):
            line = line[:-1]
        if line.strip():
            result.append(_parse(line, operation))
    result.reverse()
    return result, truncated, scanned


def local_view(options):
    """Read only the fixed filename under the active worker's global root."""
    from . import local_access as access
    access.require_local_worker()
    validate_options(options)
    operation = access.active_operation()
    root = access.current_root()
    if root is None:
        _reject("input")
    path = access._local_path(root / HISTORY_NAME, file=True)
    value = {"entries": [], "limit": options["limit"], "source_state": "missing",
             "tail_truncated": False, "scanned_bytes": 0}
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        operation.check()
        return validate_view(options, value)
    except OSError:
        _reject("operation")
    try:
        with stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size < 0:
                _reject("input")
            value["entries"], value["tail_truncated"], value["scanned_bytes"] = _tail(
                stream, before.st_size, options["limit"], operation)
            operation.check()
            after = os.fstat(stream.fileno())
            access._local_path(path, file=True)
            if _signature(before) != _signature(after) or _signature(before) != _signature(path.stat()):
                _reject("changed")
    except FileNotFoundError:
        _reject("changed")
    except OSError:
        _reject("operation")
    value["source_state"] = "present"
    return validate_view(options, value)
