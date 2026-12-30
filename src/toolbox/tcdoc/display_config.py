"""Bounded local display settings projected inside a schema2 worker only.

The result carries no account, path or unrelated configuration fields. Display
defaults do not adopt legacy history and never modify collection/write policy.
"""
from __future__ import annotations

import hashlib
import json

MAX_DOCUMENTS = 20_000
MAX_TABS = 2000
MAX_RESULT_BYTES = 16 * 1024 * 1024
_FIELDS = frozenset(("source_state", "config_stamp", "docs", "page_size", "auto",
                     "selected_tabs", "table_selections"))


def _access():
    from . import local_access
    return local_access


def _reject(reason="protocol"):
    _access()._reject(reason)


def validate_options(options):
    if type(options) is not dict or options:
        _reject("input")
    return options


def _document(doc, *, reason="protocol"):
    from . import config
    access = _access()
    if (type(doc) is not dict or set(doc) != {"key", "name", "url", "kind"}
            or type(doc["key"]) is not str or access._KEY.fullmatch(doc["key"]) is None
            or not access._text(doc["name"], 4096, empty=False)
            or not access._text(doc["url"], 4096, empty=False)
            or not access._text(doc["kind"], 80, empty=False)):
        _reject(reason)
    parsed = config.parse_url(doc["url"])
    # An explicit document key may override the parsed URL key, as before.
    if parsed is None or parsed[1] != doc["kind"] or parsed[2] != doc["url"]:
        _reject(reason)


def _stamp(value, operation=None):
    access = _access()
    access._encoded_limit(value, MAX_RESULT_BYTES)
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(ensure_ascii=True, allow_nan=False,
                               sort_keys=True, separators=(",", ":"))
    for chunk in encoder.iterencode(value):
        if operation is not None:
            operation.step()
        digest.update(chunk.encode("ascii"))
    return digest.hexdigest()


def validate_view(value, *, operation=None):
    access = _access()
    access.bounded_tree(value, operation=operation, max_nodes=access.MAX_NODES)
    if (type(value) is not dict or set(value) != _FIELDS
            or type(value["source_state"]) is not str or value["source_state"] not in ("missing", "present")
            or not access._stamp(value["config_stamp"])
            or not access._int(value["page_size"], 20, 200)
            or type(value["auto"]) is not bool
            or type(value["docs"]) is not list or len(value["docs"]) > MAX_DOCUMENTS
            or type(value["selected_tabs"]) is not dict
            or type(value["table_selections"]) is not dict):
        _reject()
    seen = set()
    for doc in value["docs"]:
        if operation is not None:
            operation.step()
        _document(doc)
        if doc["key"] in seen:
            _reject()
        seen.add(doc["key"])
    if set(value["selected_tabs"]) != seen or set(value["table_selections"]) != seen:
        _reject()
    from . import table_scope
    for key, selection in value["table_selections"].items():
        if (type(selection) is not dict or set(selection) != {"value", "missing", "revision"}
                or type(selection["missing"]) is not bool
                or selection["missing"] and selection["value"] is not None):
            _reject()
        try:
            mapping = {} if selection["missing"] else {key: selection["value"]}
            expected = table_scope.read_selection(key, settings={"tcdoc_sync_tabs": mapping})
            if selection != expected or value["selected_tabs"][key] != table_scope.selection_names(selection["value"]):
                _reject()
        except ValueError:
            _reject()
    for tabs in value["selected_tabs"].values():
        if operation is not None:
            operation.step()
        if tabs is None:
            continue
        if type(tabs) is not list or len(tabs) > MAX_TABS:
            _reject()
        for name in tabs:
            if operation is not None:
                operation.step()
            if not access._text(name, 512):
                _reject()
    projected = {name: part for name, part in value.items() if name != "config_stamp"}
    if _stamp(projected, operation) != value["config_stamp"]:
        _reject()
    access._encoded_limit(value, MAX_RESULT_BYTES)
    return value


def local_view(options, *, settings, source_state):
    access = _access()
    access.require_local_worker()
    validate_options(options)
    operation = access.active_operation()
    if type(source_state) is not str or source_state not in ("missing", "present"):
        _reject("input")
    try:
        access.bounded_tree(settings, operation=operation, max_nodes=access.MAX_NODES,
                            max_string=access.MAX_SETTINGS_BYTES)
        if type(settings) is not dict or type(settings.get("convert", {})) is not dict:
            _reject("input")
        from . import config
        convert = settings.get("convert", {})
        raw_docs = convert.get("tcdocs")
        if type(raw_docs) is not list:
            raw_docs = config.DEFAULT_DOCS
        if len(raw_docs) > MAX_DOCUMENTS:
            _reject("resources")
        docs, keys = [], set()
        for item in raw_docs:
            operation.step()
            access.bounded_tree(item, max_nodes=2000, max_string=4096)
            if type(item) is dict and any(name in item and item[name] is not None
                    and type(item[name]) is not str for name in ("key", "name", "url", "kind")):
                _reject("input")
            doc = config.normalize_doc(item)
            if doc is None:
                continue
            _document(doc, reason="input")
            if doc["key"] in keys:
                _reject("input")
            keys.add(doc["key"])
            docs.append(doc)
        page_size = max(20, min(200, int(convert.get("tcdoc_table_page", 200) or 200)))
        auto = bool(convert.get("tcdoc_auto_enabled", True))
        from . import table_scope
        selected, selections = {}, {}
        for doc in docs:
            operation.step()
            key = doc["key"]
            selection = table_scope.read_selection(key, settings=convert)
            selections[key] = selection
            tabs = table_scope.selection_names(selection["value"])
            if type(tabs) is list:
                if len(tabs) > MAX_TABS:
                    _reject("resources")
                copied = []
                for name in tabs:
                    operation.step()
                    if not access._text(name, 512):
                        _reject("input")
                    copied.append(name)
                selected[key] = copied
            else:
                selected[key] = None
        value = {"source_state": source_state, "docs": docs, "page_size": page_size,
                 "auto": auto, "selected_tabs": selected, "table_selections": selections}
        access.bounded_tree(value, max_nodes=access.MAX_NODES)
        value["config_stamp"] = _stamp(value, operation)
        validate_view(value, operation=operation)
        operation.check()
        return value
    except access.LocalAccessError:
        raise
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        operation.check()
        _reject("input")


def read_display_config(*, check=None, timeout=60.0):
    return _access().call("local_display_config", {}, {}, check=check, timeout=timeout)["result"]
