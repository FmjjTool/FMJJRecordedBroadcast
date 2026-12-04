"""Fixed local document selection and drawer history from unbound stores.

No account adoption, identity rows, writer initialization or online fallback.
Ordinary file observations do not provide HANDLE isolation against replacement.
"""
from __future__ import annotations

from datetime import date
import sqlite3

from . import legacy_metrics as legacy

MAX_DAILY_ROWS = legacy.MAX_DAILY_ROWS
MAX_DOCUMENTS = legacy.MAX_DOCUMENTS
MAX_REVISION_ROWS = 1_000_000
MAX_REVISION_DAYS = 20_000
MAX_RESULT_BYTES = legacy.MAX_RESULT_BYTES
_OPS = ("local_metrics_docs", "local_metrics_history")
_STATES = ("missing", "empty", "present")
_ROW_FIELDS = ("ts", "date", "views", "views_delta", "members", "members_delta", "readers")
# Exact revision owner schema; the isolated contract test binds this literal to
# revision._SCHEMA without importing its online collector dependencies here.
_REVISION_SCHEMA = """
CREATE TABLE IF NOT EXISTS revision_rows (
    doc_key TEXT, rev INTEGER, sub_rev INTEGER, version INTEGER,
    ts_ms INTEGER, author_uid TEXT, author_name TEXT, rev_type INTEGER,
    fetched_at TEXT,
    PRIMARY KEY (doc_key, rev, sub_rev, author_uid));
CREATE INDEX IF NOT EXISTS idx_rev_rows_ts ON revision_rows (doc_key, ts_ms DESC);
CREATE TABLE IF NOT EXISTS revision_meta (
    doc_key TEXT PRIMARY KEY, title TEXT, pad_id TEXT, pages INTEGER,
    versions INTEGER, total INTEGER, authors_json TEXT, login_user TEXT,
    last_ts_ms INTEGER, complete INTEGER, fetched_at TEXT);
"""


def _access():
    from . import local_access
    return local_access


def _reject(reason="protocol"):
    _access()._reject(reason)


def validate_options(operation, options):
    if operation not in _OPS or type(options) is not dict:
        _reject("input")
    if operation == "local_metrics_docs":
        if options:
            _reject("input")
    elif (set(options) != {"doc_key"} or type(options["doc_key"]) is not str
            or legacy._KEY.fullmatch(options["doc_key"]) is None):
        _reject("input")
    return options


def _day(value):
    if type(value) is not str or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _document(value):
    access = _access()
    if (type(value) is not dict or set(value) != {"key", "name", "url", "kind"}
            or type(value["key"]) is not str or legacy._KEY.fullmatch(value["key"]) is None
            or not access._text(value["name"], 4096, empty=False)
            or not access._text(value["url"], 4096)
            or not access._text(value["kind"], 80)):
        _reject()


def _row(value):
    if (type(value) is not dict or set(value) != set(_ROW_FIELDS)
            or not legacy._timestamp(value["ts"]) or not _day(value["date"])):
        _reject()
    for name in ("views", "members", "readers"):
        if value[name] is not None and not legacy._integer(value[name]):
            _reject()
    for name in ("views_delta", "members_delta"):
        part = value[name]
        if part is not None and (type(part) is not int or not -(1 << 63) <= part <= legacy.MAX_INTEGER):
            _reject()


def validate_view(operation, options, value):
    validate_options(operation, options)
    if (type(value) is not dict or value.get("storage_mode") != "legacy-unbound"
            or type(value.get("source_state")) is not str or value["source_state"] not in _STATES):
        _reject()
    if operation == "local_metrics_docs":
        if (set(value) != {"storage_mode", "source_state", "docs_source", "documents"}
                or value["docs_source"] not in ("config", "history")
                or type(value["documents"]) is not list or len(value["documents"]) > MAX_DOCUMENTS
                or (bool(value["documents"]) != (value["source_state"] == "present"))
                or value["docs_source"] == "config" and not value["documents"]):
            _reject()
        seen = set()
        for doc in value["documents"]:
            _document(doc)
            if doc["key"] in seen:
                _reject()
            seen.add(doc["key"])
    else:
        if (set(value) != {"storage_mode", "source_state", "revision_state", "doc_key", "rows", "revisions", "total"}
                or value["doc_key"] != options["doc_key"]
                or type(value["revision_state"]) is not str or value["revision_state"] not in _STATES
                or not legacy._integer(value["total"], MAX_DAILY_ROWS)
                or type(value["rows"]) is not list or len(value["rows"]) != min(value["total"], 5)
                or (value["total"] > 0) != (value["source_state"] == "present")
                or type(value["revisions"]) is not dict or len(value["revisions"]) > MAX_REVISION_DAYS
                or bool(value["revisions"]) != (value["revision_state"] == "present")):
            _reject()
        previous = None
        for row in value["rows"]:
            _row(row)
            if previous is not None and row["ts"] > previous:
                _reject()
            previous = row["ts"]
        count = 0
        for day, amount in value["revisions"].items():
            if not _day(day) or not legacy._integer(amount, MAX_REVISION_ROWS) or amount == 0:
                _reject()
            count += amount
        if count > MAX_REVISION_ROWS:
            _reject("resources")
    _access()._encoded_limit(value, MAX_RESULT_BYTES)
    return value


def _read(path, schema, consume, empty):
    """One fixed-file immutable transaction, including metadata recheck."""
    access = _access()
    operation = access.active_operation()
    before = legacy._files(path)
    conn = None
    value = empty("missing" if before[0] is None else "empty")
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
            layout = schema(conn)
            if layout is not None:
                value = consume(conn, layout, operation)
            operation.check()
            conn.close()
            conn = None
        if before != legacy._files(path):
            _reject("changed")
        operation.check()
        return value
    finally:
        if conn is not None:
            try:
                conn.close()
            except BaseException:
                operation.fail()


def _daily(conn, has_readers, operation, selected):
    numbers = ("views", "members", "views_delta", "members_delta") + (("readers",) if has_readers else ())
    invalid = ["typeof(id)!='integer'", "id<0"]
    invalid.extend("typeof(" + name + ") NOT IN ('integer','null')" for name in numbers)
    invalid.extend(name + "<0" for name in (("views", "members", "readers") if has_readers else ("views", "members")))
    invalid.extend("typeof(" + name + ")!='text'" for name in ("doc_key", "ts", "date"))
    if conn.execute("SELECT 1 FROM daily WHERE " + " OR ".join(invalid) + " LIMIT 1").fetchone():
        _reject()
    sizes = conn.execute(
        "SELECT COUNT(*),COALESCE(MAX(length(CAST(doc_key AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(ts AS BLOB))),0),COALESCE(MAX(length(CAST(date AS BLOB))),0),"
        "COALESCE(SUM(length(CAST(doc_key AS BLOB))+length(CAST(ts AS BLOB))+length(CAST(date AS BLOB))),0) FROM daily"
    ).fetchone()
    if (not sizes or sizes[0] > MAX_DAILY_ROWS or sizes[1] > 256 or sizes[2] > 19
            or sizes[3] > 10 or sizes[4] > legacy.MAX_TEXT_BYTES):
        _reject("resources")
    operation.charge(sizes[4])
    reader = "readers" if has_readers else "NULL"
    cursor = conn.execute("SELECT id,doc_key,ts,date,views,views_delta,members,members_delta," + reader +
        " FROM daily ORDER BY ts DESC,id DESC LIMIT ?", (MAX_DAILY_ROWS + 1,))
    observed, total, documents, rows = 0, 0, set(), []
    while True:
        operation.check()
        batch = cursor.fetchmany(128)
        if not batch:
            break
        for identity, key, *parts in batch:
            operation.step()
            observed += 1
            if observed > sizes[0]:
                _reject("changed")
            if not legacy._integer(identity) or type(key) is not str or legacy._KEY.fullmatch(key) is None:
                _reject()
            row = dict(zip(_ROW_FIELDS, parts))
            _row(row)
            documents.add(key)
            if len(documents) > MAX_DOCUMENTS:
                _reject("resources")
            if key == selected:
                total += 1
                if len(rows) < 5:
                    rows.append(row)
    if observed != sizes[0]:
        _reject("changed")
    return {"state": "present" if observed else "empty", "documents": sorted(documents), "rows": rows, "total": total}


def _revision_schema(conn):
    from . import storage_guard as guard
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if type(version) is not int or version not in (0, 1, 2):
        _reject()
    bound = conn.execute("SELECT COUNT(*),COALESCE(MAX(length(CAST(sql AS BLOB))),0),"
        "COALESCE(SUM(length(CAST(sql AS BLOB))),0) FROM sqlite_master "
        "WHERE name NOT GLOB 'sqlite_autoindex_*' AND name!='sqlite_sequence'").fetchone()
    if not bound or bound[0] > 32 or bound[1] > 65536 or bound[2] > 262144:
        _reject("resources")
    rows = conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master "
        "WHERE name NOT GLOB 'sqlite_autoindex_*' AND name!='sqlite_sequence' LIMIT 33").fetchmany(33)
    if any(any(type(part) is not str for part in row) for row in rows):
        _reject()
    actual = {(row[0], row[1]): (row[2], guard._normalize(row[3])) for row in rows}
    if not actual and version == 0:
        return None
    old = _REVISION_SCHEMA.replace("PRIMARY KEY (doc_key, rev, sub_rev, author_uid)", "PRIMARY KEY (doc_key, rev, sub_rev)")
    if not any(actual == guard._template(script) for script in
            (_REVISION_SCHEMA, _REVISION_SCHEMA + guard.CAPTURE_SCHEMA, old, old + guard.CAPTURE_SCHEMA)):
        _reject()
    return True


def _revisions(conn, _layout, operation, selected):
    if conn.execute("SELECT 1 FROM revision_rows WHERE typeof(doc_key)!='text' "
            "OR typeof(ts_ms)!='integer' OR ts_ms<0 OR ts_ms>253402300799999 LIMIT 1").fetchone():
        _reject()
    sizes = conn.execute("SELECT COUNT(*),COALESCE(MAX(length(CAST(doc_key AS BLOB))),0),"
        "COALESCE(SUM(length(CAST(doc_key AS BLOB))),0) FROM revision_rows").fetchone()
    if not sizes or sizes[0] > MAX_REVISION_ROWS or sizes[1] > 256 or sizes[2] > legacy.MAX_TEXT_BYTES:
        _reject("resources")
    operation.charge(sizes[2])
    # Only keys and timestamps are read. Author and metadata business values
    # remain inside their storage owner and never enter this DTO.
    cursor = conn.execute("SELECT doc_key,date(ts_ms/1000,'unixepoch','localtime') FROM revision_rows LIMIT ?", (MAX_REVISION_ROWS + 1,))
    observed, result = 0, {}
    while True:
        operation.check()
        batch = cursor.fetchmany(128)
        if not batch:
            break
        for key, day in batch:
            operation.step()
            observed += 1
            if observed > sizes[0]:
                _reject("changed")
            if type(key) is not str or legacy._KEY.fullmatch(key) is None or not _day(day):
                _reject()
            if key == selected:
                result[day] = result.get(day, 0) + 1
                if len(result) > MAX_REVISION_DAYS:
                    _reject("resources")
    if observed != sizes[0]:
        _reject("changed")
    return {"state": "present" if result else "empty", "revisions": result}


def _configured(settings, operation):
    from . import config
    if type(settings) is not dict or type(settings.get("convert", {})) is not dict:
        _reject("input")
    raw = settings.get("convert", {}).get("tcdocs")
    if raw is None:
        raw = config.DEFAULT_DOCS
    if type(raw) is not list or len(raw) > MAX_DOCUMENTS:
        _reject("input" if type(raw) is not list else "resources")
    result, seen = [], set()
    for item in raw:
        operation.step()
        _access().bounded_tree(item, operation=operation, max_nodes=2000, max_string=4096)
        if type(item) not in (str, dict):
            _reject("input")
        if type(item) is dict and any(name in item and item[name] is not None and type(item[name]) is not str
                for name in ("key", "name", "url", "kind")):
            _reject("input")
        doc = config.normalize_doc(item)
        if doc is None:
            continue
        _document(doc)
        if doc["key"] in seen:
            _reject("input")
        seen.add(doc["key"])
        result.append(doc)
    return result


def local_view(operation, options, *, settings):
    access = _access()
    access.require_local_worker()
    validate_options(operation, options)
    scope = access.active_operation()
    root = access.current_root()
    if root is None:
        _reject("input")
    try:
        if operation == "local_metrics_docs":
            docs = _configured(settings, scope)
            if docs:
                value = {"storage_mode": "legacy-unbound", "source_state": "present", "docs_source": "config", "documents": docs}
            else:
                data = _read(root / "tcdoc.db", legacy._schema, lambda c, h, s: _daily(c, h, s, None),
                    lambda state: {"state": state, "documents": [], "rows": [], "total": 0})
                value = {"storage_mode": "legacy-unbound", "source_state": data["state"], "docs_source": "history",
                    "documents": [{"key": key, "name": key, "url": "", "kind": ""} for key in data["documents"]]}
        else:
            selected = options["doc_key"]
            pair_before = (legacy._files(root / "tcdoc.db"), legacy._files(root / "revisions.db"))
            data = _read(root / "tcdoc.db", legacy._schema, lambda c, h, s: _daily(c, h, s, selected),
                lambda state: {"state": state, "rows": [], "total": 0})
            revisions = _read(root / "revisions.db", _revision_schema, lambda c, h, s: _revisions(c, h, s, selected),
                lambda state: {"state": state, "revisions": {}})
            if pair_before != (legacy._files(root / "tcdoc.db"), legacy._files(root / "revisions.db")):
                _reject("changed")
            value = {"storage_mode": "legacy-unbound", "source_state": "present" if data["total"] else
                "missing" if data["state"] == "missing" else "empty", "revision_state": revisions["state"],
                "doc_key": selected, "rows": data["rows"], "total": data["total"], "revisions": revisions["revisions"]}
        validate_view(operation, options, value)
        scope.check()
        return value
    except access.LocalAccessError:
        raise
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, UnicodeError, OverflowError, RecursionError):
        scope.check()
        _reject("operation")


def read_docs(*, check=None, timeout=60.0):
    return _access().call("local_metrics_docs", {}, {}, check=check, timeout=timeout)["result"]


def read_history(doc_key, *, check=None, timeout=60.0):
    return _access().call("local_metrics_history", {}, {"doc_key": doc_key}, check=check, timeout=timeout)["result"]
