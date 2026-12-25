"""Fixed-generation metrics DTOs for supervised desktop and Web reads.

The worker performs fresh self verification before opening the account catalog.
No caller supplies an account, filesystem path, or historical generation to
select. Continuations only assert equality with a preceding validated receipt.
Each native invocation has its own existing runtime budget; a receipt does not
mint a principal or reset/delegate a previously claimed worker budget.
"""
from __future__ import annotations

import hashlib
import heapq
import hmac
import json
import re
from urllib.parse import urlsplit

from . import http_api, job_runtime
from .browser_identity import browser_task, current_scope

MAX_DOCUMENTS = 1000
MAX_CATALOG_DOCUMENTS = 4096
MAX_OFFSET = 1_000_000
MAX_DATASET_ROWS = 500_000
_GENERATION = re.compile(r"[0-9a-f]{32}\Z")
_STAMP = re.compile(r"[0-9a-f]{64}\Z")
_KEY = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")
_KINDS = frozenset(("daily", "snapshots", "browsers"))
_MODES = frozenset(("summary", "recent", "datasets"))
_STORAGE_MODES = frozenset(("account-generation", "legacy-unbound"))
_DAILY = frozenset(("id", "doc_key", "ts", "date", "views", "members",
                    "readers", "views_delta", "members_delta"))
_SNAPSHOT = frozenset(("id", "doc_key", "ts", "views", "members", "readers",
                       "ok", "message"))
_BROWSER = frozenset(("doc_key", "uid", "nick", "avatar", "uid_source",
                      "last_ts", "first_seen", "last_seen"))


class MetricsReadError(ValueError):
    """A fixed safe failure, without stored text, credentials or paths."""


def _invalid():
    return MetricsReadError("指标历史读取校验失败，请刷新后重试")


def _text(value, maximum=65536):
    return (type(value) is str and len(value) <= maximum
            and not any(0xD800 <= ord(char) <= 0xDFFF for char in value))


def _label(value, maximum):
    return (_text(value, maximum)
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def _counter(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def _document(doc):
    """Freeze a bounded normalized document without touching configuration."""
    if type(doc) is not dict or len(doc) != 4 or set(doc) != {"key", "name", "url", "kind"}:
        raise _invalid()
    if any(not _label(doc[name], limit) for name, limit in
           (("key", 256), ("name", 4096), ("url", 4096), ("kind", 32))):
        raise _invalid()
    if any(len(doc[name].encode("utf-8")) > limit for name, limit in
           (("key", 256), ("name", 4096), ("url", 4096), ("kind", 32))):
        raise _invalid()
    try:
        parsed = urlsplit(doc["url"])
        match = re.fullmatch(r"/([a-z]{1,32})/([A-Za-z0-9_-]{1,256})/?", parsed.path)
        if (parsed.scheme != "https" or parsed.netloc not in ("docs.qq.com", "docs.qq.com:443")
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or match is None
                or match.group(1) != doc["kind"] or match.group(2) != doc["key"]):
            raise ValueError
    except ValueError:
        raise _invalid() from None
    return {"key": doc["key"], "name": doc["name"], "kind": doc["kind"],
            "url": "https://docs.qq.com/" + doc["kind"] + "/" + doc["key"]}


def _documents(docs):
    if type(docs) not in (list, tuple) or len(docs) > MAX_DOCUMENTS:
        raise _invalid()
    result, keys = [], set()
    for value in docs:
        doc = _document(value)
        if doc["key"] in keys:
            raise _invalid()
        keys.add(doc["key"])
        result.append(doc)
    return result


def _generation(generation, sequence, *, empty=False):
    if generation == "" and empty:
        return type(sequence) is int and sequence == 0
    return (type(generation) is str and _GENERATION.fullmatch(generation) is not None
            and _counter(sequence) and sequence > 0)


def _row(row, kind, key):
    fields = {"daily": _DAILY, "snapshots": _SNAPSHOT, "browsers": _BROWSER}[kind]
    if type(row) is not dict or set(row) != fields or row["doc_key"] != key:
        raise _invalid()
    for name, value in row.items():
        if name in {"doc_key", "ts", "date", "uid", "first_seen", "last_seen"}:
            valid = _label(value, 256 if name in {"doc_key", "uid"} else 64)
        elif name in {"nick", "avatar", "message"}:
            valid = value is None or _text(value)
        elif name in {"views_delta", "members_delta"}:
            valid = value is None or type(value) is int and -(2**63) <= value <= 2**63 - 1
        elif name == "ok":
            valid = type(value) is int and value in (0, 1)
        elif name == "id":
            valid = _counter(value) and value > 0
        else:
            valid = value is None or _counter(value)
        if not valid:
            raise _invalid()
    return row


def _ordered(rows, kind, *, descending):
    identity = (lambda row: row["uid"]) if kind == "browsers" else (lambda row: row["id"])
    order = ((lambda row: row["uid"]) if kind == "browsers" else
             (lambda row: (row["ts"], row["id"])) if kind == "daily" else (lambda row: row["id"]))
    seen = set()
    previous = None
    for row in rows:
        key = identity(row)
        value = order(row)
        if key in seen or previous is not None and ((value > previous) if descending else (value < previous)):
            raise _invalid()
        seen.add(key)
        previous = value


def _stats(counts, browsers, latest, key):
    if (type(counts) is not dict or set(counts) != {"daily", "snapshots", "daily_last"}
            or not _counter(counts["daily"]) or not _counter(counts["snapshots"])
            or not _label(counts["daily_last"], 64)
            or type(browsers) is not dict or set(browsers) != {"total", "last"}
            or not _counter(browsers["total"]) or not _label(browsers["last"], 64)
            or (latest is None) != (counts["daily"] == 0)
            or counts["daily"] == 0 and counts["daily_last"] != ""
            or browsers["total"] == 0 and browsers["last"] != ""):
        raise _invalid()
    if latest is not None:
        _row(latest, "daily", key)
        if latest["ts"] != counts["daily_last"]:
            raise _invalid()


def _options(table, limit, offset, expected_generation):
    maximum = 5000 if table == "snapshots" else 2000
    if (table not in {"daily", "snapshots"} or type(limit) is not int
            or not 1 <= limit <= maximum or type(offset) is not int
            or not 0 <= offset <= MAX_OFFSET or type(expected_generation) is not str
            or expected_generation != "" and _GENERATION.fullmatch(expected_generation) is None
            or offset > 0 and not expected_generation):
        raise _invalid()


def validate_options(operation, options):
    _snapshot_bytes(options)
    if type(options) is not dict:
        raise _invalid()
    if operation == "read_metrics_rows":
        if set(options) != {"doc", "table", "limit", "offset", "expected_generation"}:
            raise _invalid()
        if _document(options["doc"]) != options["doc"]:
            raise _invalid()
        _options(options["table"], options["limit"], options["offset"], options["expected_generation"])
    elif operation == "read_metrics_overview":
        if set(options) != {"docs", "selected_key", "daily_limit"}:
            raise _invalid()
        docs = _documents(options["docs"])
        if (docs != options["docs"] or type(options["selected_key"]) is not str
                or options["selected_key"] and options["selected_key"] not in {doc["key"] for doc in docs}
                or type(options["daily_limit"]) is not int or not 0 <= options["daily_limit"] <= 2000):
            raise _invalid()
    elif operation == "read_metrics_catalog":
        if (set(options) != {"mode", "limit", "offset", "expected_catalog"}
                or type(options["mode"]) is not str or options["mode"] not in _MODES
                or type(options["limit"]) is not int or not 1 <= options["limit"] <= 2000
                or type(options["offset"]) is not int or options["offset"] != 0
                or type(options["expected_catalog"]) is not str
                or options["expected_catalog"] != "" and _STAMP.fullmatch(options["expected_catalog"]) is None):
            raise _invalid()
    else:
        raise _invalid()
    return options


def validate_result(operation, options, result):
    """Pure exact DTO validation, called on both sides of native IPC."""
    validate_options(operation, options)
    _snapshot_bytes(result)
    if type(result) is not dict or result.get("storage_mode") not in _STORAGE_MODES:
        raise _invalid()
    if operation == "read_metrics_rows":
        _options(options["table"], options["limit"], options["offset"], options["expected_generation"])
        key = options["doc"]["key"]
        if (set(result) != {"query", "doc_key", "table", "generation", "sequence", "rows",
                            "total", "limit", "offset", "storage_mode"}
                or result["query"] != "rows" or result["doc_key"] != key
                or result["table"] != options["table"]
                or type(result["rows"]) is not list or not _counter(result["total"])
                or type(result["limit"]) is not int or result["limit"] != options["limit"]
                or type(result["offset"]) is not int or result["offset"] != options["offset"]
                or len(result["rows"]) != min(options["limit"], max(0, result["total"] - options["offset"]))
                or not _generation(result["generation"], result["sequence"], empty=True)
                or options["expected_generation"] and result["generation"] != options["expected_generation"]
                or result["generation"] == "" and (result["total"] or result["rows"])):
            raise _invalid()
        for row in result["rows"]:
            _row(row, options["table"], key)
        _ordered(result["rows"], options["table"], descending=True)
    elif operation == "read_metrics_overview":
        docs = _documents(options["docs"])
        if (set(result) != {"query", "catalog_stamp", "documents", "selected", "view", "storage_mode"}
                or result["query"] != "overview" or not _label(result["catalog_stamp"], 64)
                or _STAMP.fullmatch(result["catalog_stamp"]) is None
                or result["selected"] != options["selected_key"]
                or type(result["documents"]) is not list or len(result["documents"]) != len(docs)
                or type(result["view"]) is not dict
                or set(result["view"]) != {"doc_key", "generation", "sequence", "latest", "daily", "counts", "browser_stats"}):
            raise _invalid()
        for requested, item in zip(docs, result["documents"]):
            if (type(item) is not dict or set(item) != set(requested) | {"generation", "sequence", "records", "last"}
                    or any(item[name] != requested[name] for name in requested)
                    or not _generation(item["generation"], item["sequence"], empty=True)
                    or not _counter(item["records"]) or not _label(item["last"], 64)
                    or item["generation"] == "" and (item["records"] or item["last"])):
                raise _invalid()
        view = result["view"]
        if (view["doc_key"] != result["selected"]
                or not _generation(view["generation"], view["sequence"], empty=True)
                or type(view["daily"]) is not list):
            raise _invalid()
        _stats(view["counts"], view["browser_stats"], view["latest"], view["doc_key"])
        if (len(view["daily"]) != min(options["daily_limit"], view["counts"]["daily"])
                or not view["generation"] and (view["counts"]["daily"] or view["counts"]["snapshots"]
                    or view["browser_stats"]["total"])):
            raise _invalid()
        for row in view["daily"]:
            _row(row, "daily", view["doc_key"])
        _ordered(view["daily"], "daily", descending=True)
        if view["daily"] and view["daily"][0] != view["latest"]:
            raise _invalid()
        entry = next((item for item in result["documents"] if item["key"] == view["doc_key"]), None)
        if entry is None:
            if view["doc_key"] or view["generation"]:
                raise _invalid()
        elif (entry["generation"] != view["generation"] or entry["sequence"] != view["sequence"]
              or entry["records"] != view["counts"]["daily"] or entry["last"] != view["counts"]["daily_last"]):
            raise _invalid()
    elif operation == "read_metrics_catalog":
        if (set(result) != {"query", "mode", "catalog_stamp", "documents", "rows", "datasets", "total", "windowed", "storage_mode"}
                or result["query"] != "catalog" or result["mode"] != options["mode"]
                or not _label(result["catalog_stamp"], 64) or _STAMP.fullmatch(result["catalog_stamp"]) is None
                or options["expected_catalog"] and result["catalog_stamp"] != options["expected_catalog"]
                or type(result["documents"]) is not list or len(result["documents"]) > MAX_CATALOG_DOCUMENTS
                or type(result["rows"]) is not list or type(result["datasets"]) is not list
                or not _counter(result["total"]) or type(result["windowed"]) is not bool):
            raise _invalid()
        entries = {}
        for item in result["documents"]:
            if (type(item) is not dict or set(item) != {"doc_key", "name", "url", "kind", "generation", "sequence", "counts", "browser_stats", "latest"}
                    or not _generation(item["generation"], item["sequence"])):
                raise _invalid()
            doc = _document({"key": item["doc_key"], **{name: item[name] for name in ("name", "url", "kind")}})
            if item["url"] != doc["url"] or doc["key"] in entries:
                raise _invalid()
            _stats(item["counts"], item["browser_stats"], item["latest"], doc["key"])
            entries[doc["key"]] = item
        def entry_for(item, fields):
            if type(item) is not dict or set(item) != fields:
                raise _invalid()
            entry = entries.get(item["doc_key"])
            if entry is None or any(item[name] != entry[name] for name in ("generation", "sequence")):
                raise _invalid()
            return entry
        if options["mode"] == "summary":
            if result["total"] != len(entries) or result["windowed"] or result["rows"] or result["datasets"]:
                raise _invalid()
        elif options["mode"] == "recent":
            total = sum(item["counts"]["daily"] for item in entries.values())
            if (result["total"] != total or result["windowed"] != (total > options["limit"])
                    or result["datasets"] or len(result["rows"]) != min(total, options["limit"])):
                raise _invalid()
            seen = set()
            for item in result["rows"]:
                entry_for(item, {"doc_key", "generation", "sequence", "row"})
                _row(item["row"], "daily", item["doc_key"])
                identity = (item["doc_key"], item["generation"], item["row"]["id"])
                if identity in seen:
                    raise _invalid()
                seen.add(identity)
            order = lambda item: (item["row"]["ts"], item["doc_key"], item["generation"], item["row"]["id"])
            if any(order(a) < order(b) for a, b in zip(result["rows"], result["rows"][1:])):
                raise _invalid()
        else:
            total, seen = 0, set()
            if result["rows"] or result["windowed"] or len(result["datasets"]) != 3 * len(entries):
                raise _invalid()
            for item in result["datasets"]:
                entry = entry_for(item, {"doc_key", "generation", "sequence", "table", "rows", "total"})
                table = item["table"]
                if type(table) is not str or table not in _KINDS or type(item["rows"]) is not list:
                    raise _invalid()
                identity = (item["doc_key"], table)
                expected = entry["browser_stats"]["total"] if table == "browsers" else entry["counts"][table]
                if identity in seen or len(item["rows"]) != expected or not _counter(item["total"]) or item["total"] != expected:
                    raise _invalid()
                seen.add(identity)
                total += len(item["rows"])
                if total > MAX_DATASET_ROWS:
                    raise _invalid()
                for row in item["rows"]:
                    _row(row, table, item["doc_key"])
                _ordered(item["rows"], table, descending=False)
            expected_order = [(key, table) for key in sorted(entries) for table in ("daily", "snapshots", "browsers")]
            if [(item["doc_key"], item["table"]) for item in result["datasets"]] != expected_order:
                raise _invalid()
            if total != result["total"]:
                raise _invalid()
    else:
        raise _invalid()
    return result


def validate_capture(docs, result, root):
    """Validate published receipts, never turn their account fields into proof."""
    docs = _documents(docs)
    _snapshot_bytes(result)
    fields = {"doc_key", "name", "url", "kind", "ok", "error", "views", "members", "readers",
              "source", "date", "stored", "status", "browse_state", "browse", "storage_mode",
              "generation", "sequence", "db", "json", "report", "report_error"}
    if type(result) is not list or len(result) != len(docs):
        raise _invalid()
    partitions = set()
    for doc, item in zip(docs, result):
        if (type(item) is not dict or set(item) != fields or item["doc_key"] != doc["key"]
                or any(item[name] != doc[name] for name in ("name", "url", "kind"))
                or type(item["ok"]) is not bool or item["stored"] is not True
                or item["storage_mode"] != "account-generation"
                or not _generation(item["generation"], item["sequence"])
                or item["status"] != ("success" if item["ok"] else "failure-recorded")
                or type(item["browse_state"]) is not str or item["browse_state"] not in {"not-requested", "success", "partial", "failed"}
                or not _text(item["error"]) or not _text(item["source"], 4096)
                or not _label(item["date"], 10) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", item["date"]) is None
                or item["report_error"] != "" or type(item["browse"]) is not dict
                or set(item["browse"]) != {"added", "updated", "total"}
                or any(not _counter(value) for value in item["browse"].values())
                or item["browse"]["added"] + item["browse"]["updated"] > item["browse"]["total"]
                or item["browse_state"] in {"not-requested", "failed"} and any(item["browse"].values())
                or any(item[name] is not None and not _counter(item[name]) for name in ("views", "members", "readers"))):
            raise _invalid()
        request = {"data_root": str(root), "kwargs": {"doc": doc}}
        locations = [job_runtime._history_location(request, item[name], "metrics", leaf, desktop=True)
                     for name, leaf in (("db", "data.sqlite"), ("json", "capture.json"), ("report", "report.xlsx"))]
        if len(set(locations)) != 1 or locations[0][1] != item["generation"]:
            raise _invalid()
        partitions.add(locations[0][0])
    if len(partitions) > 1:
        raise _invalid()
    return result


def validate_rebuild(docs, result, root):
    docs = _documents(docs)
    _snapshot_bytes(result)
    if (not docs or type(result) is not dict
            or set(result) != {"requested", "succeeded", "failed", "complete", "cancelled", "results"}
            or type(result["requested"]) is not int or result["requested"] != len(docs)
            or not _counter(result["succeeded"]) or not _counter(result["failed"])
            or result["succeeded"] + result["failed"] != len(docs)
            or type(result["complete"]) is not bool or result["complete"] != (result["failed"] == 0)
            or result["cancelled"] is not False or type(result["results"]) is not list or len(result["results"]) != len(docs)):
        raise _invalid()
    successes, partitions = 0, set()
    for doc, item in zip(docs, result["results"]):
        if (type(item) is not dict or set(item) != {"doc_key", "name", "status", "deltas_updated", "report"}
                or item["doc_key"] != doc["key"] or item["name"] != doc["name"]
                or type(item["status"]) is not str or item["status"] not in {"success", "failed"}
                or type(item["deltas_updated"]) is not bool or type(item["report"]) is not dict
                or set(item["report"]) != {"saved", "path", "error"}):
            raise _invalid()
        artifact = item["report"]
        successful = item["status"] == "success"
        if (artifact["saved"] is not successful or item["deltas_updated"] is not successful
                or not _text(artifact["error"], 512)
                or successful and artifact["error"] != ""
                or not successful and (not artifact["error"] or artifact["path"] != "")):
            raise _invalid()
        if successful:
            request = {"data_root": str(root), "kwargs": {"doc_key": doc["key"]}}
            partition, _ = job_runtime._history_location(request, artifact["path"], "metrics", "report.xlsx", desktop=False)
            partitions.add(partition)
            successes += 1
    if successes != result["succeeded"] or len(partitions) > 1:
        raise _invalid()
    return result


def local_metrics_enabled() -> bool:
    """桌面端默认读本机旧库（显式数据源选择，不是异常回退）。"""
    from . import config
    try:
        value = config.load_cfg().get("tcdoc_local_history", True)
    except Exception:  # noqa: BLE001 - 配置不可读时按本机库处理
        return True
    return value is not False


def _local_stamp(path) -> str:
    try:
        info = path.stat()
    except OSError:
        return "missing"
    return "%d/%d/%d/%d" % (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _local_generation(path, key) -> str:
    raw = "tcdoc-legacy\0metrics\0%s\0%s" % (key, _local_stamp(path))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _local_catalog_stamp(path) -> str:
    raw = "tcdoc-legacy\0catalog\0" + _local_stamp(path)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _local_rows(doc, table, limit, offset):
    from . import config, storage
    path = config.db_path()
    generation = _local_generation(path, doc["key"])
    page = storage.read_page(doc["key"], table, view=None, legacy_unbound=True,
                             limit=limit, offset=offset, path=path)
    total = page["total"]
    empty = not total and not page["rows"]
    return {"query": "rows", "doc_key": doc["key"], "table": table,
            "generation": "" if empty else generation,
            "sequence": 0 if empty else 1,
            "rows": page["rows"], "total": total, "limit": limit, "offset": offset,
            "storage_mode": "legacy-unbound"}


def _local_overview(docs, selected_key, daily_limit):
    from . import config, storage
    path = config.db_path()
    stamp = _local_catalog_stamp(path)
    documents, selected = [], _empty(selected_key)
    for doc in docs:
        key = doc["key"]
        snap = storage.read_snapshot(key, view=None, legacy_unbound=True, path=path,
                                     daily_limit=(daily_limit if key == selected_key else 0))
        counts = snap["counts"]
        populated = bool(counts["daily"] or counts["snapshots"] or snap["browser_stats"]["total"])
        generation = _local_generation(path, key) if populated else ""
        documents.append({**doc, "generation": generation,
                          "sequence": 1 if populated else 0,
                          "records": counts["daily"] if populated else 0,
                          "last": counts["daily_last"] if populated else ""})
        if key == selected_key:
            selected = {"doc_key": key, "generation": generation,
                        "sequence": 1 if populated else 0, "latest": snap["latest"],
                        "daily": snap["daily"], "counts": counts,
                        "browser_stats": snap["browser_stats"]}
    return {"query": "overview", "catalog_stamp": stamp, "documents": documents,
            "selected": selected_key, "view": selected,
            "storage_mode": "legacy-unbound"}


def _preflight(doc):
    scope = current_scope()
    client = http_api._client()
    try:
        if client._scope is not scope:
            scope.stop()
        client.preflight(doc)
        scope.check()
    finally:
        client.close()
    if http_api._JOB_IDENTITY.get() is not scope:
        scope.stop()
    scope.check()
    scope.require_principal()
    return scope


def _empty(key=""):
    return {"doc_key": key, "generation": "", "sequence": 0, "latest": None, "daily": [],
            "counts": {"daily": 0, "snapshots": 0, "daily_last": ""},
            "browser_stats": {"total": 0, "last": ""}}


def _owned(operation, options, on_status=None):
    """Fixed dispatcher implementation; no context/view/proof leaves the child."""
    validate_options(operation, options)
    from . import metrics_generations as owner, storage
    if local_metrics_enabled() and operation == "read_metrics_rows":
        doc = _document(options["doc"])
        _options(options["table"], options["limit"], options["offset"], options["expected_generation"])
        result = _local_rows(doc, options["table"], options["limit"], options["offset"])
        if options["expected_generation"] and result["generation"] != options["expected_generation"]:
            raise MetricsReadError("指标存档已变化，请刷新列表后重试")
        return result
    if local_metrics_enabled() and operation == "read_metrics_overview":
        return _local_overview(options["docs"], options["selected_key"], options["daily_limit"])
    scope = _preflight(options.get("doc") or {"url": "https://docs.qq.com/"})
    if operation == "read_metrics_rows":
        doc = _document(options["doc"])
        _options(options["table"], options["limit"], options["offset"], options["expected_generation"])
        view = owner.open_view(doc["key"])
        if options["expected_generation"] and (view is None or view.generation != options["expected_generation"]):
            raise MetricsReadError("指标存档已变化，请刷新列表后重试")
        page = ({"rows": [], "total": 0} if view is None else storage.read_page(doc["key"], options["table"],
                view=view, limit=options["limit"], offset=options["offset"]))
        result = {"query": "rows", "doc_key": doc["key"], "table": options["table"],
                  "generation": view.generation if view is not None else "", "sequence": view.sequence if view is not None else 0,
                  "rows": page["rows"], "total": page["total"], "limit": options["limit"], "offset": options["offset"],
                  "storage_mode": "account-generation"}
        if view is not None:
            view.check()
    else:
        catalog = owner.open_catalog()
        stamp = owner.catalog_stamp(catalog)
        metadata = owner.catalog_snapshot(catalog)
        if operation == "read_metrics_catalog" and options["expected_catalog"] and stamp != options["expected_catalog"]:
            raise MetricsReadError("指标存档已变化，请刷新列表后重试")
        entries, selected_data = [], _empty(options.get("selected_key", ""))
        for item in sorted(metadata, key=lambda value: value["doc_key"]):
            scope.check()
            key = item["doc_key"]
            view = owner.catalog_view(catalog, key)
            count = options["daily_limit"] if operation == "read_metrics_overview" and key == options["selected_key"] else 0
            data = storage.read_snapshot(key, view=view, daily_limit=count)
            entry = {**item, "counts": data["counts"], "browser_stats": data["browser_stats"], "latest": data["latest"]}
            entries.append(entry)
            if key == options.get("selected_key"):
                selected_data = {"doc_key": key, "generation": view.generation, "sequence": view.sequence,
                                 "latest": data["latest"], "daily": data["daily"], "counts": data["counts"], "browser_stats": data["browser_stats"]}
        if operation == "read_metrics_overview":
            by_key = {item["doc_key"]: item for item in entries}
            documents = []
            for doc in options["docs"]:
                entry = by_key.get(doc["key"])
                documents.append({**doc, "generation": entry["generation"] if entry else "", "sequence": entry["sequence"] if entry else 0,
                                  "records": entry["counts"]["daily"] if entry else 0, "last": entry["counts"]["daily_last"] if entry else ""})
            result = {"query": "overview", "catalog_stamp": stamp, "documents": documents, "selected": options["selected_key"],
                      "view": selected_data, "storage_mode": "account-generation"}
        else:
            mode, rows, datasets, total = options["mode"], [], [], 0
            if mode == "summary":
                total = len(entries)
            elif mode == "recent":
                heap = []
                for item in entries:
                    key, view = item["doc_key"], owner.catalog_view(catalog, item["doc_key"])
                    total += item["counts"]["daily"]
                    for row in storage.read_page(key, "daily", view=view, limit=options["limit"])["rows"]:
                        order = (row["ts"], key, item["generation"], row["id"])
                        value = {"doc_key": key, "generation": item["generation"], "sequence": item["sequence"], "row": row}
                        heapq.heappush(heap, (order, value))
                        if len(heap) > options["limit"]:
                            heapq.heappop(heap)
                rows = [value for _, value in sorted(heap, key=lambda pair: pair[0], reverse=True)]
            else:
                expected = sum(item["counts"]["daily"] + item["counts"]["snapshots"] + item["browser_stats"]["total"] for item in entries)
                if expected > MAX_DATASET_ROWS:
                    raise _invalid()
                # Charge the actual accumulated tree before accepting each page;
                # limits never turn a partial prefix into a complete dataset.
                for item in entries:
                    key, view = item["doc_key"], owner.catalog_view(catalog, item["doc_key"])
                    for table in ("daily", "snapshots", "browsers"):
                        values = []
                        count = item["browser_stats"]["total"] if table == "browsers" else item["counts"][table]
                        for offset in range(0, count, 1000):
                            scope.check()
                            page = storage.read_page(key, table, view=view, limit=1000, offset=offset)
                            if page["total"] != count or len(page["rows"]) != min(1000, count-offset):
                                raise _invalid()
                            values.extend(page["rows"])
                            _snapshot_bytes({"documents": entries, "datasets": datasets, "current": values})
                        if table in {"daily", "snapshots"}:
                            values.reverse()
                        else:
                            values.sort(key=lambda row: row["uid"])
                        total += len(values)
                        datasets.append({"doc_key": key, "generation": item["generation"], "sequence": item["sequence"], "table": table,
                                         "rows": values, "total": len(values)})
                if total != expected:
                    raise _invalid()
            result = {"query": "catalog", "mode": mode, "catalog_stamp": stamp, "documents": entries, "rows": rows,
                      "datasets": datasets, "total": total, "windowed": mode == "recent" and total > options["limit"], "storage_mode": "account-generation"}
        owner.check_catalog(catalog)
    scope.check()
    validate_result(operation, options, result)
    _snapshot_bytes(result)
    if http_api._JOB_IDENTITY.get() is not scope:
        scope.stop()
    scope.check()
    return result


def _rebuild_owned(docs, on_status=None):
    from pathlib import Path
    from . import config, metrics_generations as owner
    docs = _documents(docs)
    if not docs:
        raise _invalid()
    scope = _preflight({"url": "https://docs.qq.com/"})
    catalog = owner.open_catalog()
    result = {"requested": len(docs), "succeeded": 0, "failed": 0,
              "complete": False, "cancelled": False, "results": []}
    root = Path(config.resource_root())
    for index, doc in enumerate(docs, 1):
        scope.check()
        if on_status is not None:
            on_status("正在重建指标报告 " + str(index) + "/" + str(len(docs)))
            scope.check()
        view = owner.catalog_view(catalog, doc["key"])
        item = {"doc_key": doc["key"], "name": doc["name"], "status": "failed", "deltas_updated": False,
                "report": {"saved": False, "path": "", "error": "该文档暂无账户指标历史，未重建报告"}}
        if view is not None:
            # Identity, quota, schema, CAS and storage failures terminate the
            # whole invocation. Already published documents remain committed.
            receipt = owner.rebuild(doc["key"], view=view, doc_name=doc["name"])
            owner.check_result(receipt)
            artifact = Path(receipt["report"]).relative_to(root).as_posix()
            item.update(status="success", deltas_updated=True,
                        report={"saved": True, "path": artifact, "error": ""})
            result["succeeded"] += 1
        else:
            result["failed"] += 1
        result["results"].append(item)
    result["complete"] = result["failed"] == 0
    owner.check_catalog(catalog)
    scope.check()
    return validate_rebuild(docs, result, root)


def _snapshot_bytes(value):
    """Bound keys, nodes, text and encoded size before copying or sorting."""
    nodes = text_size = 0
    def visit(item, depth=0):
        nonlocal nodes, text_size
        nodes += 1
        if nodes > job_runtime.MAX_NODES or depth > job_runtime.MAX_DEPTH:
            raise _invalid()
        kind = type(item)
        if item is None or kind is bool:
            return item
        if kind is str:
            text_size += len(item) + 2
            if text_size > job_runtime.MAX_IPC_BYTES or not _text(item, 4 * 1024 * 1024):
                raise _invalid()
        elif kind is int:
            if not -(2**63) <= item <= 2**63-1:
                raise _invalid()
        elif kind is list:
            size = len(item)
            if size > job_runtime.MAX_NODES - nodes:
                raise _invalid()
            values = []
            for part in item:
                if len(values) >= size:
                    raise _invalid()
                values.append(visit(part, depth+1))
            if len(values) != size or len(item) != size:
                raise _invalid()
            return values
        elif kind is dict or depth == 0 and kind is _Receipt:
            size = len(item)
            if size > (job_runtime.MAX_NODES-nodes)//2:
                raise _invalid()
            values = {}
            for key, part in item.items():
                if len(values) >= size or type(key) is not str or len(key) > 4096:
                    raise _invalid()
                visit(key, depth+1)
                values[key] = visit(part, depth+1)
            if len(values) != size or len(item) != size:
                raise _invalid()
            return values
        else:
            raise _invalid()
        return item
    frozen = visit(value)
    data = bytearray()
    encoder = json.JSONEncoder(ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    for chunk in encoder.iterencode(frozen):
        if len(chunk) > job_runtime.MAX_IPC_BYTES-len(data):
            raise _invalid()
        data.extend(chunk.encode("ascii"))
    return bytes(data)


def bounded_snapshot(value):
    """Detach a pure DTO within the existing node/text/IPC limits.

    This is only a parent rendering/accumulation budget. It neither verifies
    identity nor turns accumulated data into an owner or publication receipt.
    """
    return job_runtime._decode(_snapshot_bytes(value))


class _Receipt(dict):
    __slots__ = ("_scope", "_operation", "_options", "_snapshot")
    def __init__(self, result, scope, operation, options):
        object.__setattr__(self, "_scope", scope)
        try:
            scope.check()
            raw = _snapshot_bytes(result)
            values = job_runtime._decode(raw)
            object.__setattr__(self, "_operation", operation)
            object.__setattr__(self, "_options", _snapshot_bytes(options))
            object.__setattr__(self, "_snapshot", hashlib.sha256(raw).digest())
            super().__init__(values)
            scope.check()
        except Exception:
            scope.stop()
    def __setattr__(self, name, value):
        raise AttributeError("指标读取回执不可重新绑定")


def check_identity(result):
    if type(result) is not _Receipt:
        raise _invalid()
    result._scope.check()


def check_result(result):
    check_identity(result)
    try:
        valid = hmac.compare_digest(hashlib.sha256(_snapshot_bytes(result)).digest(), result._snapshot)
    except (TypeError, ValueError, RuntimeError, RecursionError, OverflowError):
        valid = False
    if not valid:
        result._scope.stop()
    check_identity(result)


def snapshot(result):
    check_result(result)
    try:
        raw = _snapshot_bytes(result)
        if not hmac.compare_digest(hashlib.sha256(raw).digest(), result._snapshot):
            raise _invalid()
        values = job_runtime._decode(raw)
    except (TypeError, ValueError, RuntimeError, RecursionError, OverflowError):
        result._scope.stop()
    check_result(result)
    return values


@job_runtime.supervised("read_metrics_overview")
def _overview(docs, selected_key="", daily_limit=30, on_status=None):
    return _owned("read_metrics_overview", {"docs": docs, "selected_key": selected_key, "daily_limit": daily_limit}, on_status)


@job_runtime.supervised("read_metrics_rows")
def _rows(doc, table, limit=2000, offset=0, expected_generation="", on_status=None):
    return _owned("read_metrics_rows", {"doc": doc, "table": table, "limit": limit, "offset": offset,
                                       "expected_generation": expected_generation}, on_status)


@job_runtime.supervised("read_metrics_catalog")
def _catalog(mode="summary", limit=1001, offset=0, expected_catalog="", on_status=None):
    return _owned("read_metrics_catalog", {"mode": mode, "limit": limit, "offset": offset, "expected_catalog": expected_catalog}, on_status)


@job_runtime.supervised("metrics_rebuild")
def _rebuild(docs, on_status=None):
    return _rebuild_owned(docs, on_status)


def _finish(operation, options, result):
    validate_result(operation, options, result)
    receipt = _Receipt(result, current_scope(), operation, options)
    check_result(receipt)
    return receipt


@browser_task(safe_errors=(job_runtime.JobRuntimeError, MetricsReadError))
def read_overview(docs, *, selected_key="", daily_limit=30):
    docs = _documents(docs)
    if (type(selected_key) is not str or selected_key and selected_key not in {doc["key"] for doc in docs}
            or type(daily_limit) is not int or not 0 <= daily_limit <= 2000):
        raise _invalid()
    options = {"docs": docs, "selected_key": selected_key, "daily_limit": daily_limit}
    return _finish("read_metrics_overview", options, _overview(**options))


@browser_task(safe_errors=(job_runtime.JobRuntimeError, MetricsReadError))
def read_rows(doc, table, limit=2000, offset=0, *, previous=None):
    doc, expected = _document(doc), ""
    def checkpoint():
        if previous is not None:
            check_result(previous)
    if previous is not None:
        checkpoint()
        data = snapshot(previous)
        if previous._operation != "read_metrics_rows" or data["doc_key"] != doc["key"] or data["table"] != table:
            raise _invalid()
        expected = data["generation"]
    _options(table, limit, offset, expected)
    options = {"doc": doc, "table": table, "limit": limit, "offset": offset, "expected_generation": expected}
    with job_runtime.bind_caller_checkpoint(checkpoint):
        result = _rows(**options)
    checkpoint()
    return _finish("read_metrics_rows", options, result)


@browser_task(safe_errors=(job_runtime.JobRuntimeError, MetricsReadError))
def read_catalog(*, mode="summary", limit=1001, offset=0, previous=None):
    if type(mode) is not str or mode not in _MODES or type(limit) is not int or not 1 <= limit <= 2000 or type(offset) is not int or offset != 0:
        raise _invalid()
    expected = ""
    def checkpoint():
        if previous is not None:
            check_result(previous)
    if previous is not None:
        checkpoint()
        if previous._operation != "read_metrics_catalog":
            raise _invalid()
        expected = snapshot(previous)["catalog_stamp"]
    options = {"mode": mode, "limit": limit, "offset": offset, "expected_catalog": expected}
    with job_runtime.bind_caller_checkpoint(checkpoint):
        result = _catalog(**options)
    checkpoint()
    return _finish("read_metrics_catalog", options, result)


def _writeback_log(message: str) -> None:
    """管理后台写回结果写入任务日志；日志失败不影响指标采集回执。"""
    try:
        from . import job
        job.log(message)
    except Exception:
        pass


def _capture_local(docs, on_status=None, cancel=None, include_history=False, *,
                   on_stored=None, defer_schedule=False):
    """本机库采集。每篇落库后通知定时任务，后续失败也可保留准确的计数。"""
    from . import config, http_api as api, storage, storage_guard
    ts, day = storage.now_str(), storage.today_str()
    db_path = config.db_path()
    items = api.collect_metrics([dict(doc) for doc in docs], on_status=on_status)
    if type(items) is not list or len(items) != len(docs):
        raise _invalid()
    results = []
    history_notes = []
    for doc, item in zip(docs, items):
        if cancel is not None and cancel():
            break
        if type(item) is not dict or item.get("doc_key") != doc["key"] or type(item.get("ok")) is not bool:
            raise _invalid()
        sample = {"ok": item["ok"], "error": item.get("error") or "",
                  "source": item.get("source") or "",
                  "views": item.get("views"), "members": item.get("members"),
                  "readers": item.get("readers"),
                  "browse_state": "not-requested", "rows": []}
        with storage_guard.workflow_gate(db_path):
            storage.save_sample_local(db_path, doc["key"], sample, ts, day)
        results.append({
            "doc_key": doc["key"], "name": doc["name"], "url": doc["url"], "kind": doc["kind"],
            "ok": sample["ok"], "error": sample["error"], "views": sample["views"],
            "members": sample["members"], "readers": sample["readers"],
            "source": sample["source"], "date": day, "stored": True,
            "status": "success" if sample["ok"] else "failure-recorded",
            "browse_state": "not-requested", "browse": {"added": 0, "updated": 0, "total": 0},
            "storage_mode": "legacy-unbound", "generation": "", "sequence": 0,
            "db": str(db_path), "json": "", "report": "", "report_error": "",
        })
        if on_stored is not None:
            on_stored({"doc_key": doc["key"], "name": doc["name"], "ok": sample["ok"],
                       "error": "" if sample["ok"] else "历史指标采集失败，已记录失败状态"})
        try:
            from . import dashboard_metrics
            dashboard_metrics.sync_after_metrics_capture(
                doc["key"], doc.get("name") or doc["key"],
                sample["ok"], sample["views"], sample["members"],
                log=_writeback_log)
        except api.SessionStopped:
            raise
        except Exception:
            _writeback_log("管理后台指标写回未完成，未自动重试")
        if not defer_schedule:
            try:
                from . import dashboard_metrics
                dashboard_metrics.sync_schedule_after_metrics_capture(
                    doc["key"], doc.get("name") or doc["key"], sample["ok"],
                    log=_writeback_log)
            except api.SessionStopped:
                raise
            except Exception:
                _writeback_log("近期日程同步未完成，未自动重试")
        if include_history and cancel is not None and cancel():
            break
        if include_history and sample["ok"]:
            from . import history
            for source, label in (("revisions", "修订记录"), ("members", "成员名单")):
                if cancel is not None and cancel():
                    break
                try:
                    history.capture_current(source, dict(doc), incremental=True)
                except api.SessionStopped:
                    raise
                except Exception:  # noqa: BLE001 - 单项失败不影响指标结果
                    history_notes.append("%s/%s：采集或存档未完成" % (doc["name"], label))
                else:
                    history_notes.append("%s/%s：已更新" % (doc["name"], label))
        if include_history and on_status is not None:
            try:
                on_status("已采集指标 %d/%d" % (len(results), len(docs)))
            except Exception:  # noqa: BLE001 - 状态回调失败不影响采集
                pass
    return results, history_notes


@browser_task(safe_errors=(job_runtime.JobRuntimeError, job_runtime.JobCancelled,
                           MetricsReadError))
def capture_all(*, docs=None, on_status=None, cancel=None):
    from . import config, job
    docs = _documents(config.load_docs() if docs is None else docs)
    if local_metrics_enabled():
        # 采集指标同时更新修订与成员（用户确认合并）；单项失败不影响指标结果。
        result, _notes = _capture_local(docs, on_status, cancel, include_history=True)
        receipt = _Receipt({"query": "capture", "results": result}, current_scope(),
                           "collect_all", {"docs": docs})
        check_result(receipt)
        return receipt
    result = job.collect_all(docs=docs, on_status=on_status)
    # The worker and runtime have already verified paths against the child's
    # configured root. The parent binds only a deep DTO to its original scope.
    from toolbox import config_manager
    root = config_manager.get_export_dir_readonly() / config_manager.EXPORT_CATEGORIES["tcdoc"]
    validate_capture(docs, result, root)
    receipt = _Receipt({"query": "capture", "results": result}, current_scope(), "collect_all", {"docs": docs})
    check_result(receipt)
    return receipt


@browser_task(safe_errors=(job_runtime.JobRuntimeError, MetricsReadError))
def rebuild_reports(docs, *, on_status=None):
    docs = _documents(docs)
    if not docs:
        raise _invalid()
    result = _rebuild(docs=docs, on_status=on_status)
    from toolbox import config_manager
    root = config_manager.get_export_dir_readonly() / config_manager.EXPORT_CATEGORIES["tcdoc"]
    validate_rebuild(docs, result, root)
    receipt = _Receipt(result, current_scope(), "metrics_rebuild", {"docs": docs})
    check_result(receipt)
    return receipt
