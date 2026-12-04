"""Bounded daily records from the explicitly unbound historical tcdoc.db.

No account adoption, writer, schema initialization or identity-row read occurs.
Ordinary file observations do not provide HANDLE isolation against replacement.
"""
from __future__ import annotations

from datetime import date
import hashlib
import json
import sqlite3

from . import legacy_metrics as legacy

MAX_DAILY_ROWS = legacy.MAX_DAILY_ROWS
MAX_DOCUMENTS = legacy.MAX_DOCUMENTS
MAX_TEXT_BYTES = legacy.MAX_TEXT_BYTES
MAX_RESULT_BYTES = legacy.MAX_RESULT_BYTES
MAX_INTEGER = legacy.MAX_INTEGER
_FIELDS = frozenset(("source_state", "storage_mode", "cache_stamp", "total", "rows"))
_ROW_FIELDS = ("id", "doc_key", "ts", "date", "views", "members", "readers",
               "views_delta", "members_delta")


def _access():
    from . import local_access
    return local_access


def _reject(reason="protocol"):
    _access()._reject(reason)


def validate_options(options):
    if (type(options) is not dict or set(options) != {"limit"}
            or type(options["limit"]) is not int or not 1 <= options["limit"] <= 1001):
        _reject("input")
    return options


def _row(value):
    if (type(value) is not dict or set(value) != set(_ROW_FIELDS)
            or not legacy._integer(value["id"])
            or type(value["doc_key"]) is not str or legacy._KEY.fullmatch(value["doc_key"]) is None
            or not legacy._timestamp(value["ts"])
            or type(value["date"]) is not str or len(value["date"]) != 10):
        _reject()
    try:
        if date.fromisoformat(value["date"]).isoformat() != value["date"]:
            _reject()
    except ValueError:
        _reject()
    for name in ("views", "members", "readers"):
        if value[name] is not None and not legacy._integer(value[name]):
            _reject()
    for name in ("views_delta", "members_delta"):
        part = value[name]
        if part is not None and (type(part) is not int or not -(1 << 63) <= part <= MAX_INTEGER):
            _reject()


def validate_view(options, value):
    """Pure exact DTO check, including window length, order and unknown values."""
    validate_options(options)
    access = _access()
    if (type(value) is not dict or set(value) != _FIELDS
            or type(value["source_state"]) is not str
            or value["source_state"] not in ("missing", "empty", "present")
            or value["storage_mode"] != "legacy-unbound"
            or not access._stamp(value["cache_stamp"])
            or not legacy._integer(value["total"], MAX_DAILY_ROWS)
            or type(value["rows"]) is not list
            or len(value["rows"]) != min(value["total"], options["limit"])
            or ((value["total"] == 0) != (value["source_state"] in ("missing", "empty")))):
        _reject()
    previous, seen = None, set()
    for row in value["rows"]:
        _row(row)
        key = row["ts"], row["id"]
        if row["id"] in seen or previous is not None and key >= previous:
            _reject()
        seen.add(row["id"])
        previous = key
    access._encoded_limit(value, MAX_RESULT_BYTES)
    return value


def _recent(conn, has_readers, operation, limit):
    numbers = ("views", "members", "views_delta", "members_delta") + (("readers",) if has_readers else ())
    invalid = ["typeof(id)!='integer'", "id<0"]
    invalid.extend("typeof(" + name + ") NOT IN ('integer','null')" for name in numbers)
    invalid.extend(name + "<0" for name in (("views", "members", "readers") if has_readers else ("views", "members")))
    invalid.extend("typeof(" + name + ")!='text'" for name in ("doc_key", "ts", "date"))
    if conn.execute("SELECT 1 FROM daily WHERE " + " OR ".join(invalid) + " LIMIT 1").fetchone():
        _reject()
    sizes = conn.execute(
        "SELECT COUNT(*),COALESCE(MAX(length(CAST(doc_key AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(ts AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(date AS BLOB))),0),"
        "COALESCE(SUM(length(CAST(doc_key AS BLOB))+length(CAST(ts AS BLOB))"
        "+length(CAST(date AS BLOB))),0) FROM daily"
    ).fetchone()
    if (not sizes or sizes[0] > MAX_DAILY_ROWS or sizes[1] > 256 or sizes[2] > 19
            or sizes[3] > 10 or sizes[4] > MAX_TEXT_BYTES):
        _reject("resources")
    operation.charge(sizes[4])
    operation.check()
    reader_column = "readers" if has_readers else "NULL"
    cursor = conn.execute(
        "SELECT id,doc_key,ts,date,views,members," + reader_column +
        ",views_delta,members_delta FROM daily ORDER BY ts DESC,id DESC LIMIT ?",
        (MAX_DAILY_ROWS + 1,))
    rows, documents, observed = [], set(), 0
    digest = hashlib.sha256(b"tcdoc-local-metrics-recent-v1\0")
    while True:
        operation.check()
        batch = cursor.fetchmany(128)
        if not batch:
            break
        for values in batch:
            operation.step()
            observed += 1
            if observed > sizes[0]:
                _reject("changed")
            row = dict(zip(_ROW_FIELDS, values))
            _row(row)
            documents.add(row["doc_key"])
            if len(documents) > MAX_DOCUMENTS:
                _reject("resources")
            # Hash one bounded record at a time; even old rows outside the
            # returned window revoke the prior content-bound record IDs.
            digest.update(json.dumps(row, ensure_ascii=True, allow_nan=False,
                sort_keys=True, separators=(",", ":")).encode("ascii"))
            digest.update(b"\n")
            if len(rows) < limit:
                rows.append(row)
    if observed != sizes[0]:
        _reject("changed")
    state = "present" if observed else "empty"
    digest.update(state.encode("ascii"))
    return {"source_state": state, "storage_mode": "legacy-unbound",
            "cache_stamp": digest.hexdigest(), "total": observed, "rows": rows}


def local_view(options):
    """Worker-only fixed-file daily read; no online identity or legacy writer."""
    access = _access()
    access.require_local_worker()
    validate_options(options)
    operation = access.active_operation()
    root = access.current_root()
    if root is None:
        _reject("input")
    path = root / "tcdoc.db"
    before = legacy._files(path)
    state = "missing" if before[0] is None else "empty"
    value = {"source_state": state, "storage_mode": "legacy-unbound",
             "cache_stamp": hashlib.sha256(b"tcdoc-local-metrics-recent-v1\0" + state.encode("ascii")).hexdigest(),
             "total": 0, "rows": []}
    conn = None
    try:
        if before[0] is not None and before[0][2]:
            conn = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=.1)
            conn.set_progress_handler(lambda: (operation.check(), 0)[1], 1000)
            if hasattr(conn, "setlimit"):
                conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 262144)
                conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 65536)
            for pragma in ("query_only=ON", "trusted_schema=OFF", "temp_store=MEMORY", "busy_timeout=100"):
                conn.execute("PRAGMA " + pragma)
            conn.execute("BEGIN")
            has_readers = legacy._schema(conn)
            if has_readers is not None:
                value = _recent(conn, has_readers, operation, options["limit"])
            operation.check()
            conn.close()
            conn = None
        if before != legacy._files(path):
            _reject("changed")
        validate_view(options, value)
        operation.check()
        return value
    except access.LocalAccessError:
        raise
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, UnicodeError,
            OverflowError, RecursionError):
        operation.check()
        _reject("operation")
    finally:
        if conn is not None:
            try:
                conn.close()
            except BaseException:
                operation.fail()


def read_recent(limit=1001, *, check=None, timeout=60.0):
    return _access().call("local_metrics_recent", {}, {"limit": limit}, check=check, timeout=timeout)["result"]
