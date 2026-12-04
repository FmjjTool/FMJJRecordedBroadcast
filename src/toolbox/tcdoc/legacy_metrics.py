"""Fixed, credential-free summary of the unbound historical tcdoc.db.

This reader never adopts the store into an account, initializes a database or
reads browser/member identity fields. Ordinary metadata observations do not
provide HANDLE isolation against hostile path replacement.
"""
from __future__ import annotations

from datetime import date, datetime
import re
import sqlite3

MAX_DAILY_ROWS = 1_000_000
MAX_DOCUMENTS = 20_000
MAX_TEXT_BYTES = 64 * 1024 * 1024
MAX_RESULT_BYTES = 16 * 1024 * 1024
MAX_INTEGER = (1 << 63) - 1
_KEY = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")
_FIELDS = frozenset(("source_state", "storage_mode", "doc_count", "views",
                     "members", "readers", "coverage", "last_ts"))
_METRICS = ("views", "members", "readers")


def _access():
    from . import local_access
    return local_access


def _reject(reason="protocol"):
    _access()._reject(reason)


def validate_options(options):
    if type(options) is not dict or options:
        _reject("input")
    return options


def _integer(value, high=MAX_INTEGER):
    return type(value) is int and 0 <= value <= high


def _timestamp(value):
    if type(value) is not str or len(value) != 19:
        return False
    try:
        return datetime.fromisoformat(value).isoformat(sep=" ", timespec="seconds") == value
    except ValueError:
        return False


def validate_view(options, value):
    """Pure exact DTO validation; NULL metrics remain explicitly unknown."""
    validate_options(options)
    if (type(value) is not dict or set(value) != _FIELDS
            or type(value["source_state"]) is not str
            or value["source_state"] not in ("missing", "empty", "present")
            or value["storage_mode"] != "legacy-unbound"
            or not _integer(value["doc_count"], MAX_DOCUMENTS)
            or type(value["coverage"]) is not dict or set(value["coverage"]) != set(_METRICS)
            or type(value["last_ts"]) is not str):
        _reject()
    count = value["doc_count"]
    if ((count == 0) != (value["source_state"] in ("missing", "empty"))
            or (count == 0 and value["last_ts"] != "")
            or (count > 0 and not _timestamp(value["last_ts"]))):
        _reject()
    for name in _METRICS:
        known, total = value["coverage"][name], value[name]
        if (not _integer(known, count)
                or (known == count and not _integer(total))
                or (known < count and total is not None)
                or (count == 0 and total != 0)):
            _reject()
    _access()._encoded_limit(value, MAX_RESULT_BYTES)
    return value


def _files(path):
    result = []
    access = _access()
    for suffix in ("", "-wal", "-shm", "-journal"):
        access.active_operation().step()
        part = access._local_path(path.with_name(path.name + suffix), file=True)
        try:
            info = part.stat()
        except FileNotFoundError:
            result.append(None)
            continue
        if suffix in ("-wal", "-journal") and info.st_size:
            _reject("busy")
        result.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
    return tuple(result)


def _schema(conn):
    """Recognize fixed storage-owner templates without reading their rows."""
    from . import storage, storage_guard as guard
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if type(version) is not int or version not in (0, 1, 2):
        _reject()
    bound = conn.execute(
        "SELECT COUNT(*),COALESCE(MAX(length(CAST(sql AS BLOB))),0),"
        "COALESCE(SUM(length(CAST(sql AS BLOB))),0) FROM sqlite_master "
        "WHERE name NOT GLOB 'sqlite_autoindex_*' AND name!='sqlite_sequence'"
    ).fetchone()
    if not bound or bound[0] > 32 or bound[1] > 65536 or bound[2] > 262144:
        _reject("resources")
    rows = conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "WHERE name NOT GLOB 'sqlite_autoindex_*' AND name!='sqlite_sequence' LIMIT 33"
    ).fetchmany(33)
    if any(any(type(part) is not str for part in row) for row in rows):
        _reject()
    actual = {(row[0], row[1]): (row[2], guard._normalize(row[3])) for row in rows}
    if not actual and version == 0:
        return None
    current, legacy, variants = storage._schemas()
    if not any(actual == guard._template(script) for script in (current, *legacy, *variants)):
        _reject()
    columns = conn.execute("PRAGMA table_info(daily)").fetchmany(11)
    return "readers" in {row[1] for row in columns}


def _summary(conn, has_readers, operation):
    numbers = ("id", "views", "members") + (("readers",) if has_readers else ())
    invalid = ["typeof(id)!='integer'", "id<0"]
    for name in numbers[1:]:
        invalid.extend(("typeof(" + name + ") NOT IN ('integer','null')", name + "<0"))
    for name in ("doc_key", "ts", "date"):
        invalid.append("typeof(" + name + ")!='text'")
    if conn.execute("SELECT 1 FROM daily WHERE " + " OR ".join(invalid) + " LIMIT 1").fetchone():
        _reject()
    sizes = conn.execute(
        "SELECT COUNT(*),COALESCE(MAX(length(CAST(doc_key AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(ts AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(date AS BLOB))),0),"
        "COALESCE(SUM(length(CAST(doc_key AS BLOB))+length(CAST(ts AS BLOB))"
        "+length(CAST(date AS BLOB))),0) FROM daily"
    ).fetchone()
    if (not sizes or sizes[0] > MAX_DAILY_ROWS or sizes[1] > 256
            or sizes[2] > 19 or sizes[3] > 10 or sizes[4] > MAX_TEXT_BYTES):
        _reject("resources")
    operation.charge(sizes[4])
    operation.check()
    reader_column = "readers" if has_readers else "NULL"
    cursor = conn.execute(
        "SELECT doc_key,ts,date,id,views,members," + reader_column +
        " FROM daily ORDER BY doc_key,ts DESC,id DESC LIMIT ?", (MAX_DAILY_ROWS + 1,))
    count, observed, last_key, last_ts = 0, 0, None, ""
    totals = dict.fromkeys(_METRICS, 0)
    coverage = dict.fromkeys(_METRICS, 0)
    while True:
        operation.check()
        batch = cursor.fetchmany(128)
        if not batch:
            break
        for key, ts, day, _identity, views, members, readers in batch:
            operation.step()
            observed += 1
            if observed > sizes[0]:
                _reject("changed")
            if _KEY.fullmatch(key) is None or not _timestamp(ts):
                _reject()
            try:
                if len(day) != 10 or date.fromisoformat(day).isoformat() != day:
                    _reject()
            except ValueError:
                _reject()
            if key == last_key:
                continue
            last_key = key
            count += 1
            if count > MAX_DOCUMENTS:
                _reject("resources")
            last_ts = max(last_ts, ts)
            for name, value in zip(_METRICS, (views, members, readers)):
                if value is not None:
                    coverage[name] += 1
                    totals[name] += value
                    if totals[name] > MAX_INTEGER:
                        _reject("resources")
    if observed != sizes[0]:
        _reject("changed")
    return {"source_state": "present" if count else "empty", "storage_mode": "legacy-unbound",
            "doc_count": count, "coverage": coverage, "last_ts": last_ts,
            **{name: totals[name] if coverage[name] == count else None for name in _METRICS}}


def local_view(options):
    """Worker-only fixed-file read; no account lookup or legacy writer calls."""
    access = _access()
    access.require_local_worker()
    validate_options(options)
    operation = access.active_operation()
    root = access.current_root()
    if root is None:
        _reject("input")
    path = root / "tcdoc.db"
    before = _files(path)
    value = {"source_state": "missing" if before[0] is None else "empty",
             "storage_mode": "legacy-unbound", "doc_count": 0, "views": 0,
             "members": 0, "readers": 0, "coverage": dict.fromkeys(_METRICS, 0), "last_ts": ""}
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
            has_readers = _schema(conn)
            if has_readers is not None:
                value = _summary(conn, has_readers, operation)
            operation.check()
            conn.close()
            conn = None
        if before != _files(path):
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
            # The owned worker will exit after failure. Do not reuse this
            # connection or let a secondary close error replace its first error.
            try:
                conn.close()
            except BaseException:
                operation.fail()


def read_summary(*, check=None, timeout=60.0):
    return _access().call("local_metrics_summary", {}, {}, check=check, timeout=timeout)["result"]
