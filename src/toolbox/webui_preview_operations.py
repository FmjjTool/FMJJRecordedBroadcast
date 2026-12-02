"""Fixed, bounded DTOs for the two read-only preview worker operations.

The worker invokes only the private local implementations below. Public L3
entry points always pass through a controlled worker, including direct calls.
This protocol is not a filesystem sandbox and never authorizes write actions.
"""
from __future__ import annotations

import atexit
import json
import threading

OPERATIONS = frozenset({"file_time_preview", "rename_batch_preview"})
MAX_INPUT_BYTES = 2 * 1024 * 1024 - 128
MAX_OUTPUT_BYTES = 8 * 1024 * 1024 - 128
MAX_ROWS = 2000
MAX_PATH_BYTES = 128 * 1024
MAX_TEXT_BYTES = 1024 * 1024
_MAX_INTEGER = 2 ** 63 - 1
_INPUT_ERROR = "预览请求格式或大小不符合要求"
_RESULT_ERROR = "预览结果格式或大小不符合要求"
_DEFAULT_LOCK = threading.Lock()
_DEFAULT_ISOLATED = None
_DEFAULT_CLOSED = False


def _fail(message):
    raise ValueError(message) from None


def _operation(operation, message):
    if type(operation) is not str or operation not in OPERATIONS:
        _fail(message)


def _keys(value, message, *, required=None, allowed=None):
    if type(value) is not dict or any(type(key) is not str for key in value):
        _fail(message)
    keys = set(value)
    if ((required is not None and keys != required) or
            (allowed is not None and not keys <= allowed)):
        _fail(message)


def _text(value, limit, message):
    if type(value) is not str or len(value) > limit:
        _fail(message)
    try:
        if len(value.encode("utf-8")) > limit:
            _fail(message)
    except UnicodeError:
        _fail(message)
    return value


def _integer(value, message, *, minimum=0, maximum=_MAX_INTEGER):
    if type(value) is not int or not minimum <= value <= maximum:
        _fail(message)
    return value


def _size(value, limit, message):
    # Only exact, already-validated JSON primitives reach the encoder.
    # Count encoded chunks so a rejected DTO is never assembled in full.
    size = 0
    try:
        chunks = json.JSONEncoder(ensure_ascii=False, allow_nan=False).iterencode(value)
        for chunk in chunks:
            size += len(chunk.encode("utf-8"))
            if size > limit:
                _fail(message)
    except (ValueError, UnicodeError, OverflowError, RecursionError):
        _fail(message)


def _options(operation, options):
    if options is None:
        return {}
    if operation == "file_time_preview":
        allowed = {"path", "recursive", "filter", "mode", "value", "offset"}
        _keys(options, _INPUT_ERROR, allowed=allowed)
        result = {}
        for name, value in options.items():
            if value is not None:
                if name == "recursive":
                    if type(value) is not bool:
                        _fail(_INPUT_ERROR)
                else:
                    _text(value, MAX_PATH_BYTES if name == "path" else MAX_TEXT_BYTES,
                          _INPUT_ERROR)
            result[name] = value
        return result
    # The form contract has one source; None is deliberately preserved for
    # the existing normalize() defaults used by the L2 adapter.
    from toolbox.webui_rename_batch import FIELDS
    _keys(options, _INPUT_ERROR, allowed=set(FIELDS))
    result = {}
    for name, value in options.items():
        kind = FIELDS[name]["type"]
        if value is not None:
            if kind == "bool":
                if type(value) is not bool:
                    _fail(_INPUT_ERROR)
            elif kind == "int":
                # Browser number inputs use .value and therefore send strings;
                # the existing normalize() owns their default/clamp semantics.
                if type(value) is str:
                    _text(value, MAX_TEXT_BYTES, _INPUT_ERROR)
                else:
                    _integer(value, _INPUT_ERROR, minimum=-_MAX_INTEGER - 1)
            elif kind == "strlist":
                if type(value) is not list or len(value) > 256:
                    _fail(_INPUT_ERROR)
                value = [_text(item, MAX_TEXT_BYTES, _INPUT_ERROR) for item in value]
            elif kind in ("str", "enum"):
                _text(value, MAX_TEXT_BYTES, _INPUT_ERROR)
            else:
                _fail(_INPUT_ERROR)
        result[name] = value
    return result


def validate_payload(operation, payload):
    """Return an exact JSON input copy without coercing arbitrary objects."""
    _operation(operation, _INPUT_ERROR)
    _keys(payload, _INPUT_ERROR, required={"path", "options"})
    path = _text(payload["path"], MAX_PATH_BYTES, _INPUT_ERROR).strip()
    if not path or "\x00" in path:
        _fail(_INPUT_ERROR)
    result = {"path": path, "options": _options(operation, payload["options"])}
    _size(result, MAX_INPUT_BYTES, _INPUT_ERROR)
    return result


def _common_result(value, required):
    _keys(value, _RESULT_ERROR, required=required)
    path = _text(value["path"], MAX_PATH_BYTES, _RESULT_ERROR)
    rows = value["rows"]
    if type(rows) is not list or len(rows) > MAX_ROWS:
        _fail(_RESULT_ERROR)
    total = _integer(value["total"], _RESULT_ERROR, maximum=MAX_ROWS)
    if total != len(rows) or type(value["truncated"]) is not bool:
        _fail(_RESULT_ERROR)
    return {"path": path, "rows": [], "total": total,
            "truncated": value["truncated"],
            "note": _text(value["note"], MAX_TEXT_BYTES, _RESULT_ERROR)}


def validate_result(operation, value):
    """Validate a bounded worker DTO; parent transport applies public redaction."""
    _operation(operation, _RESULT_ERROR)
    if operation == "file_time_preview":
        from toolbox.webui_file_time import _MODES
        result = _common_result(value, {"path", "rows", "total", "ready",
                                        "truncated", "mode", "note"})
        result["ready"] = _integer(value["ready"], _RESULT_ERROR,
                                   maximum=result["total"])
        result["mode"] = _text(value["mode"], MAX_TEXT_BYTES, _RESULT_ERROR)
        if result["mode"] not in _MODES:
            _fail(_RESULT_ERROR)
        row_keys = {"index", "rel", "name", "mtime", "ctime",
                    "new_mtime", "new_ctime", "status"}
        for index, row in enumerate(value["rows"], 1):
            _keys(row, _RESULT_ERROR, required=row_keys)
            if _integer(row["index"], _RESULT_ERROR, maximum=MAX_ROWS) != index:
                _fail(_RESULT_ERROR)
            item = {"index": index}
            for name in row_keys - {"index"}:
                item[name] = _text(row[name], MAX_PATH_BYTES if name in ("rel", "name")
                                   else MAX_TEXT_BYTES, _RESULT_ERROR)
            result["rows"].append(item)
    else:
        from toolbox.webui_rename_batch import _EXT_GROUPS
        result = _common_result(value, {"path", "rows", "total", "changed",
                                        "truncated", "recursive", "filter", "note"})
        result["changed"] = _integer(value["changed"], _RESULT_ERROR,
                                     maximum=result["total"])
        if type(value["recursive"]) is not bool:
            _fail(_RESULT_ERROR)
        result["recursive"] = value["recursive"]
        result["filter"] = _text(value["filter"], MAX_TEXT_BYTES, _RESULT_ERROR)
        if result["filter"] not in {"all", *_EXT_GROUPS}:
            _fail(_RESULT_ERROR)
        row_keys = {"index", "old", "rel", "new", "status", "kind", "ext", "size"}
        for index, row in enumerate(value["rows"], 1):
            _keys(row, _RESULT_ERROR, required=row_keys)
            if _integer(row["index"], _RESULT_ERROR, maximum=MAX_ROWS) != index:
                _fail(_RESULT_ERROR)
            item = {"index": index, "size": _integer(row["size"], _RESULT_ERROR)}
            for name in row_keys - {"index", "size"}:
                item[name] = _text(row[name], MAX_PATH_BYTES if name in ("old", "rel", "new")
                                   else MAX_TEXT_BYTES, _RESULT_ERROR)
            if item["kind"] not in ("file", "dir"):
                _fail(_RESULT_ERROR)
            result["rows"].append(item)
    _size(result, MAX_OUTPUT_BYTES, _RESULT_ERROR)
    return result


def run_preview(operation, payload):
    """Execute only an explicitly allowed read-only local implementation."""
    payload = validate_payload(operation, payload)
    try:
        if operation == "file_time_preview":
            from toolbox.webui_file_time import _preview_local
            value = _preview_local(payload["path"], payload["options"])
        elif operation == "rename_batch_preview":
            from toolbox.webui_rename_batch import _preview_local
            value = _preview_local(payload["path"], payload["options"])
        else:
            _fail(_INPUT_ERROR)
    except Exception:
        raise ValueError("预览执行失败") from None
    return validate_result(operation, value)


def close_default_workers():
    """Stop the private direct-call pool without touching injected workers."""
    global _DEFAULT_CLOSED
    with _DEFAULT_LOCK:
        _DEFAULT_CLOSED = True
        calls = _DEFAULT_ISOLATED
        # Retain quarantined slots/handles so a later close can retry cleanup.
    if calls is not None:
        calls.close()


def _default_workers():
    global _DEFAULT_ISOLATED
    with _DEFAULT_LOCK:
        if _DEFAULT_CLOSED:
            raise ValueError("预览执行服务已停止")
        if _DEFAULT_ISOLATED is None:
            # Lazy to avoid a protocol/worker import cycle.
            from toolbox.webui.isolated_calls import IsolatedCalls
            _DEFAULT_ISOLATED = IsolatedCalls(timeout=30, max_active=2)
            atexit.register(close_default_workers)
        return _DEFAULT_ISOLATED


def call_preview(operation, payload, *, isolated=None, cancel=None):
    """Guard direct L3 calls and preserve the injected runner lifecycle."""
    payload = validate_payload(operation, payload)
    calls = _default_workers() if isolated is None else isolated
    result = validate_result(operation, calls.call(operation, payload, cancel=cancel))
    # The UI uses the submitted form path; never publish the local root path.
    result["path"] = ""
    try:
        # A trusted transport also scrubs output; direct injected runners must
        # not be able to bypass the public L3 output boundary.
        from toolbox.output_privacy import json_bytes, public_payload
        result = validate_result(operation, public_payload(result))
        # A secret can equal a replacement marker or cross JSON boundaries.
        # Reject the final serialized representation as well as its fields.
        json_bytes(result)
    except Exception:
        _fail(_RESULT_ERROR)
    return result
