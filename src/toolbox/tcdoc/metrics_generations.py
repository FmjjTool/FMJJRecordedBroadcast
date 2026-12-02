"""Account-bound metrics packages, sealed sampling and fixed retained catalog.

storage owns canonical schema 2 SQL; report owns Excel presentation. This owner
admits only a successfully closed, server-proved sample in its original scope,
prepares all three artifacts, and publishes once through the generation engine.
Old roots are never adopted. Failed workspaces and old generations remain.

Reservations are cooperative logical-byte limits, not native handle pinning or
an OS quota. Catalog validation has one cooperative outer deadline; an engine
operation already in progress may consume its own bounded validation interval.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
import zipfile
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path

from . import generations as g, http_api, resource_guard, storage_guard

FILES = ("data.sqlite", "capture.json", "report.xlsx")
DB_BYTES = 128 * 1024 * 1024
XLSX_BYTES = 128 * 1024 * 1024
METADATA_BYTES = 64 * 1024
PAYLOAD_BYTES = DB_BYTES + XLSX_BYTES + METADATA_BYTES
# Closed work DB + active WAL/checkpoint/backup headroom; report+atomic temp;
# metadata+atomic temp. Engine publication reserves a separate overlapping copy.
PREPARATION_BYTES = DB_BYTES * 4 + XLSX_BYTES * 2 + METADATA_BYTES * 2 + g.CONTROL_BYTES
MAX_CATALOG_DOCS = 4096
MAX_CATALOG_TEXT = 2 * 1024 * 1024
MAX_SAMPLE_ROWS = 100000
MAX_SAMPLE_BYTES = 16 * 1024 * 1024
_ACTIVE = ContextVar("tcdoc_metrics_preparation", default=None)
_SEAL = object()
_DOC_PATH = re.compile(r"/([a-z]{1,32})/([A-Za-z0-9_-]{1,256})/?\Z")
_STATES = frozenset(("not-requested", "success", "partial", "failed"))


def _error():
    return g.GenerationError("指标存档需使用已验证账户的完整采集代")


def _scope():
    scope = http_api._JOB_IDENTITY.get()
    if type(scope) is not http_api.JobIdentityScope:
        raise _error()
    scope.check()
    return scope


def _original(scope):
    if http_api._JOB_IDENTITY.get() is not scope:
        scope.stop()
    scope.check()


def _text(value, maximum=32760):
    if type(value) is not str or len(value) > maximum or len(value.encode("utf-8")) > maximum:
        raise _error()
    return value


def _number(value, *, nullable=True, signed=False):
    if nullable and value is None:
        return None
    if type(value) is not int or not (-(1 << 63) if signed else 0) <= value <= (1 << 63) - 1:
        raise _error()
    return value


def _safe(value):
    from toolbox import output_privacy
    return _text(output_privacy.clean_text(_text(value, 65536)))


def _timestamps(ts, day):
    _text(ts, 19)
    _text(day, 10)
    try:
        if (datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S") != ts
                or datetime.strptime(day, "%Y-%m-%d").strftime("%Y-%m-%d") != day
                or ts[:10] != day):
            raise ValueError
    except (ValueError, TypeError):
        raise _error() from None


def normalize_doc(doc):
    """Freeze a small pure document DTO without touching paths/configuration."""
    if type(doc) is not dict:
        raise _error()
    key = storage_guard.validate_capture_key(doc.get("key"))
    url = _text(doc.get("url"), 4096)
    parsed = http_api._trusted_url(url.split("#", 1)[0])
    match = _DOC_PATH.fullmatch(parsed.path)
    kind = _text(doc.get("kind"), 32)
    if match is None or match.group(1) != kind or match.group(2) != key:
        raise _error()
    return {"key": key, "name": _text(doc.get("name") or key, 4096),
            "url": "https://docs.qq.com/" + kind + "/" + key, "kind": kind}


def normalize_docs(docs):
    if type(docs) not in (list, tuple) or not docs or len(docs) > MAX_CATALOG_DOCS:
        raise _error()
    out, seen = [], set()
    for doc in docs:
        value = normalize_doc(doc)
        if value["key"] in seen:
            raise _error()
        seen.add(value["key"])
        out.append(value)
    return out


def _encoded(data, maximum):
    # Callers construct small, enumerated metadata/receipt trees. Sample rows
    # have already been counted and charged individually before this encoding.
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > maximum:
        raise _error()
    return raw


class _MetricsSample:
    __slots__ = ("_scope", "_raw", "_digest", "_used", "_seal")
    def __init__(self, seal, scope, values):
        if seal is not _SEAL:
            raise _error()
        _original(scope)
        raw = _encoded(values, MAX_SAMPLE_BYTES)
        for key, value in (("_scope", scope), ("_raw", raw),
                           ("_digest", hashlib.sha256(raw).digest()),
                           ("_used", False), ("_seal", seal)):
            object.__setattr__(self, key, value)
        _original(scope)
    def __setattr__(self, name, value):
        raise AttributeError("指标采样能力不可修改")
    def _values(self, *, consume=False):
        _original(self._scope)
        if (self._seal is not _SEAL or self._used
                or hashlib.sha256(self._raw).digest() != self._digest):
            self._scope.stop()
        result = g._json(self._raw)
        _original(self._scope)
        if consume:
            object.__setattr__(self, "_used", True)
        return result


def collect_sample(doc, *, include_browsers=False, on_status=None):
    if type(include_browsers) is not bool or on_status is not None and not callable(on_status):
        raise _error()
    doc, scope = normalize_doc(doc), _scope()
    # Actual trusted self transport and successful close precede every storage
    # context/path/reservation. HTTP and browser clients also close themselves.
    with http_api._client() as client:
        if client._scope is not scope:
            raise _error()
        client.preflight(doc)
    _original(scope)
    scope.require_principal()
    items = http_api.collect_metrics([dict(doc)], on_status=on_status)
    _original(scope)
    if type(items) is not list or len(items) != 1 or type(items[0]) is not dict:
        raise _error()
    item = items[0]
    if item.get("doc_key") != doc["key"] or type(item.get("ok")) is not bool:
        raise _error()
    values = {"doc": doc, "ok": item["ok"],
              "error": _safe(item.get("error") or ""),
              "source": _safe(item.get("source") or ""),
              "views": _number(item.get("views")),
              "members": _number(item.get("members")),
              "readers": _number(item.get("readers")),
              "browse_state": "not-requested", "rows": []}
    if include_browsers and item["ok"]:
        from . import browse, tables
        try:
            info = browse.collect(dict(doc), on_status=on_status)
        except (http_api.SessionStopped, resource_guard.ResourceLimitError, tables.RenderLimitError):
            raise
        except Exception:
            _original(scope)
            values["browse_state"] = "failed"
        else:
            _original(scope)
            if (type(info) is not dict or info.get("doc_key") != doc["key"]
                    or type(info.get("complete")) is not bool
                    or type(info.get("rows")) is not list or len(info["rows"]) > MAX_SAMPLE_ROWS):
                raise _error()
            values["browse_state"] = "success" if info["complete"] else "partial"
            budget, total, seen = scope._render_budget, 0, set()
            for row in info["rows"]:
                _original(scope)
                budget.step()
                if type(row) is not dict:
                    raise _error()
                uid = _text(row.get("uid"), 256)
                if not uid or uid in seen:
                    raise _error()
                seen.add(uid)
                value = {"uid": uid, "nick": _text(row.get("nick") or ""),
                         "avatar": _text(row.get("avatar") or "", 8192),
                         "uid_source": _number(row.get("uid_source")),
                         "last_ts": _number(row.get("last_ts"))}
                for cell in value.values():
                    budget.step()
                    if type(cell) is str:
                        size = len(cell.encode("utf-8"))
                        total += size
                        budget.charge(size)
                if total > MAX_SAMPLE_BYTES:
                    raise _error()
                values["rows"].append(value)
    _original(scope)
    scope.require_principal()
    return _MetricsSample(_SEAL, scope, values)


class _Workspace:
    __slots__ = ("context", "candidate", "doc_key", "path", "active", "seal")
    def __init__(self, seal, context, candidate, doc_key, path):
        if seal is not _SEAL:
            raise _error()
        self.context, self.candidate, self.doc_key = context, candidate, doc_key
        self.path, self.active, self.seal = path, True, seal
    def check(self):
        if not self.active or self.seal is not _SEAL or _ACTIVE.get() is not self:
            raise _error()
        self.context.check()
        self.candidate._check()
        resource_guard._check_path(self.path, directory=True)


def _workspace(doc_key=None, path=None):
    work = _ACTIVE.get()
    if type(work) is not _Workspace:
        raise _error()
    work.check()
    if (doc_key is not None and doc_key != work.doc_key
            or path is not None and Path(path).absolute() != work.path / FILES[0]):
        raise _error()
    return work


def writer_connection(path, doc_key=None):
    work = _workspace(doc_key, path)
    storage_guard.checked_sqlite_path(work.path / FILES[0])
    return work


def configure_connection(conn):
    work = _workspace()
    conn.set_progress_handler(lambda: _progress(work), 1000)
    conn.execute("PRAGMA page_size=4096")
    if conn.execute("PRAGMA page_size").fetchone()[0] != 4096:
        raise _error()
    conn.execute("PRAGMA max_page_count=" + str(DB_BYTES // 4096))
    conn.execute("PRAGMA cache_spill=OFF")
    conn.execute("PRAGMA journal_size_limit=" + str(DB_BYTES * 2))
    conn.execute("PRAGMA wal_autocheckpoint=256")
    work.check()


def _progress(work):
    work.check()
    return 0


def _validate_view(view, doc_key):
    if (type(view) is not g.GenerationView or view._doc_key != doc_key
            or view._source != "metrics" or set(view.files) != set(FILES)):
        raise _error()
    view.check()
    for name, maximum in zip(FILES, (DB_BYTES, METADATA_BYTES, XLSX_BYTES)):
        if not 0 < g._stat(view._path / name).st_size <= maximum:
            raise _error()


@contextmanager
def reader(doc_key, *, view=None, path=None, legacy_unbound=False):
    """One immutable canonical view, or the exact active owner workspace."""
    from . import storage
    storage_guard.validate_capture_key(doc_key)
    if type(legacy_unbound) is not bool:
        raise _error()
    canonical = True
    if view is not None:
        if path is not None or legacy_unbound:
            raise _error()
        _validate_view(view, doc_key)
        uri, check = view.sqlite_uri(FILES[0]), view._context.check
    elif legacy_unbound:
        if path is None:
            raise _error()
        target = storage_guard.checked_sqlite_path(path)
        # An account payload can only be read through a validated view.
        reserved = g._root() / "accounts"
        if target == reserved or reserved in target.parents:
            raise _error()
        for suffix in ("-wal", "-journal"):
            side = target.with_name(target.name + suffix)
            if side.exists() and side.stat().st_size:
                raise _error()
        if not target.is_file():
            raise _error()
        uri, check, canonical = target.as_uri() + "?mode=ro&immutable=1", storage_guard.check_active, False
    else:
        work = _workspace(doc_key, path)
        target = storage_guard.checked_sqlite_path(work.path / FILES[0])
        uri, check = target.as_uri() + "?mode=ro&immutable=1", work.check
    database = view._path / FILES[0] if view is not None else target
    for suffix in ("-wal", "-journal"):
        side = database.with_name(database.name + suffix)
        if side.exists() and side.stat().st_size:
            raise _error()
    deadline, conn = time.monotonic() + g.VALIDATION_SECONDS, None
    def checkpoint():
        check()
        if time.monotonic() >= deadline:
            raise _error()
        return 0
    try:
        checkpoint()
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.set_progress_handler(checkpoint, 1000)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        storage._validate_read_schema(conn, doc_key, canonical=canonical)
        yield conn
        checkpoint()
        if view is not None:
            view.check()
    finally:
        if conn is not None:
            conn.close()
        check()


def _metadata(value, doc_key):
    keys = {"schema_version", "doc_key", "name", "url", "kind", "ts", "day", "ok",
            "error", "source", "views", "members", "readers", "browse_state", "browse"}
    if (type(value) is not dict or len(value) != len(keys) or set(value) != keys or type(value["schema_version"]) is not int
            or value["schema_version"] != 1 or value["doc_key"] != doc_key
            or type(value["ok"]) is not bool or value["browse_state"] not in _STATES):
        raise _error()
    doc = normalize_doc({"key": doc_key, **{key: value[key] for key in ("name", "url", "kind")}})
    if any(doc[key] != value[key] for key in ("name", "url", "kind")):
        raise _error()
    for key in ("ts", "day", "error", "source"):
        _text(value[key])
    for key in ("views", "members", "readers"):
        _number(value[key])
    _timestamps(value["ts"], value["day"])
    if (re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", value["ts"]) is None
            or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value["day"]) is None
            or type(value["browse"]) is not dict or set(value["browse"]) != {"added", "updated", "total"}):
        raise _error()
    for number in value["browse"].values():
        _number(number, nullable=False)
    if (value["browse"]["added"] + value["browse"]["updated"] > value["browse"]["total"]
            or value["browse"]["total"] > MAX_SAMPLE_ROWS
            or value["browse_state"] in ("not-requested", "failed") and any(value["browse"].values())
            or value["ok"] and value["error"]
            or not value["ok"] and any(value[key] is not None for key in ("views", "members", "readers"))):
        raise _error()
    _encoded(value, METADATA_BYTES)
    return value


def _view_metadata(view, doc_key):
    _validate_view(view, doc_key)
    data = g._json(view.read_bytes(FILES[1], max_bytes=METADATA_BYTES))
    value = _metadata(data, doc_key)
    with reader(doc_key, view=view) as conn:
        _metadata_matches(conn, value)
    _validate_xlsx(view._path / FILES[2], view._context.check)
    return value


def _metadata_matches(conn, value):
    row = conn.execute("SELECT * FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
    if row is None or any(row[key] != value[key] for key in ("doc_key", "ts", "views", "members", "readers")) or row["ok"] != int(value["ok"]):
        raise _error()
    expected_note = (value["source"] if value["views"] is None and "未读取到浏览量" in value["source"] else "") if value["ok"] else value["error"]
    if row["message"] != expected_note:
        raise _error()
    if value["ok"]:
        daily = conn.execute("SELECT * FROM daily ORDER BY id DESC LIMIT 1").fetchone()
        if daily is None or any(daily[key] != value[key] for key in ("doc_key", "ts", "views", "members", "readers")) or daily["date"] != value["day"]:
            raise _error()


def open_view(doc_key):
    view = g.open_current(g.storage_context(), doc_key, "metrics")
    if view is not None:
        _view_metadata(view, doc_key)
    return view


@contextmanager
def _prepare(context, candidate, doc_key, *, base=None):
    path = g._owner(context, doc_key, "metrics") / (".work-" + uuid.uuid4().hex)
    with _reserve_preparation(context):
        with context._scope.effect():
            context.check()
            resource_guard._check_path(path, directory=True)
            path.mkdir(exist_ok=False)
        work = _Workspace(_SEAL, context, candidate, doc_key, path)
        token = _ACTIVE.set(work)
        try:
            origin_view = candidate.base_view if base is None else base
            if origin_view is not None:
                _view_metadata(origin_view, doc_key)
                with reader(doc_key, view=origin_view) as origin:
                    if origin.execute("PRAGMA page_size").fetchone()[0] != 4096 or origin.execute("PRAGMA page_count").fetchone()[0] * 4096 > DB_BYTES:
                        raise _error()
                    with context._scope.effect():
                        with closing(sqlite3.connect(str(path / FILES[0]))) as destination:
                            origin.backup(destination, pages=64, progress=lambda *_: work.check())
            yield work
        finally:
            work.active = False
            _ACTIVE.reset(token)


@contextmanager
def _reserve_preparation(context):
    primary = None
    try:
        with resource_guard.reserve(PREPARATION_BYTES, root=context._root, check=context.check):
            try:
                yield
            except BaseException as exc:
                primary = exc
                raise
    except BaseException:
        if primary is not None:
            raise primary from None
        raise


class _CheckedOutput:
    def __init__(self, stream, maximum, check):
        self.stream, self.maximum, self.check = stream, maximum, check
        self.written, self.cleanup = 0, False
    def __getattr__(self, name):
        return getattr(self.stream, name)
    def write(self, value):
        if not self.cleanup:
            self.check()
        size = len(value.encode("utf-8")) if type(value) is str else len(value)
        if self.written + size > self.maximum:
            raise resource_guard.ResourceLimitError("指标导出资源限制校验失败")
        with (nullcontext() if self.cleanup else storage_guard.effect()):
            result = self.stream.write(value)
        self.written += size
        if not self.cleanup:
            self.check()
        return result


@contextmanager
def atomic_output(target, *, maximum=XLSX_BYTES):
    import tempfile
    target = storage_guard.checked_path(target)
    for part in target.parts[1:]:
        if (not part or len(part) > 240 or part.endswith((" ", "."))
                or part.split(".", 1)[0].rstrip(" .").casefold() in g._DEVICES
                or any(ord(ch) < 32 or ord(ch) == 127 or ch in '<>:"|?*' for ch in part)):
            raise _error()
    scope = _scope()
    work = _ACTIVE.get()
    if work is not None:
        work.check()
        if target not in (work.path / FILES[1], work.path / FILES[2]):
            raise _error()
        reservation, check = nullcontext(), work.check
    else:
        reserved = g._root() / "accounts"
        if target == reserved or reserved in target.parents:
            raise _error()
        check = lambda: _original(scope)
        reservation = resource_guard.reserve_output(target, maximum, check=check)
    # Only temporary files owned by this invocation are removed on failure.
    with reservation:
        temporary = stream = None
        try:
            with scope.effect():
                check()
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
                stream = os.fdopen(fd, "w+b")
            checked = _CheckedOutput(stream, maximum, check)
            yield checked
            check()
            with scope.effect():
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                stream = None
                storage_guard.checked_path(target)
                os.replace(temporary, target)
                storage_guard.sync_parent(target)
            check()
        finally:
            if stream is not None:
                stream.close()
            if temporary is not None and os.path.exists(temporary):
                os.unlink(temporary)
            _original(scope)


def save_workbook(wb, target):
    """Real bounded ZIP sink; worksheet XML never spills to an OS temp dir."""
    from openpyxl.writer.excel import ExcelWriter
    from openpyxl.worksheet._writer import WorksheetWriter
    check = _workspace().check
    uncompressed = 0
    class EntryOutput(_CheckedOutput):
        def __enter__(self):
            self.stream.__enter__()
            return self
        def __exit__(self, *args):
            return self.stream.__exit__(*args)
        def write(self, value):
            nonlocal uncompressed
            size = len(value.encode("utf-8")) if type(value) is str else len(value)
            if uncompressed + size > XLSX_BYTES * 2:
                raise resource_guard.ResourceLimitError("指标工作簿内容超出资源限制")
            result = super().write(value)
            uncompressed += size
            return result
    class BoundedZip(zipfile.ZipFile):
        def open(self, name, mode="r", pwd=None, *, force_zip64=False):
            if mode == "w":
                check()
                if len(self.filelist) >= 1024:
                    raise resource_guard.ResourceLimitError("指标工作簿条目超出资源限制")
            result = super().open(name, mode, pwd, force_zip64=force_zip64)
            return EntryOutput(result, XLSX_BYTES, check) if mode == "w" else result
    class MetricsWriter(ExcelWriter):
        def write_worksheet(self, sheet):
            if self.workbook.write_only or sheet._charts or sheet._images:
                raise _error()
            with self._archive.open(sheet.path[1:], "w") as entry:
                output = _CheckedOutput(entry, XLSX_BYTES, check)
                writer = WorksheetWriter(sheet, out=output)
                try:
                    writer.write()
                    check()
                finally:
                    output.cleanup = True
                    entry.cleanup = True
                    writer.close()
                sheet._rels = writer._rels
            self.manifest.append(sheet)
    try:
        with atomic_output(target) as stream:
            package = BoundedZip(stream, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True)
            try:
                MetricsWriter(wb, package).write_data()
                check()
            finally:
                stream.cleanup = True
                package.close()
            check()
    finally:
        wb.close()
        check()


def _validate_xlsx(path, check):
    check()
    with zipfile.ZipFile(path) as package:
        entries = package.infolist()
        if (len(entries) > 1024 or len({item.filename for item in entries}) != len(entries)
                or sum(item.file_size for item in entries) > XLSX_BYTES * 2
                or any(item.file_size > XLSX_BYTES or item.flag_bits & 1 for item in entries)
                or not {"[Content_Types].xml", "xl/workbook.xml"}.issubset({item.filename for item in entries})):
            raise _error()
        for entry in entries:
            check()
            with package.open(entry) as source:
                while source.read(g.READ_CHUNK):
                    check()
    check()


def _seal(work, metadata):
    work.check()
    g._tree(work.path, FILES, work.check, manifest=False)
    with reader(work.doc_key) as conn:
        if [tuple(row) for row in conn.execute("PRAGMA integrity_check")] != [("ok",)]:
            raise _error()
        _metadata_matches(conn, metadata)
    raw, _, _ = g._read(work.path / FILES[1], METADATA_BYTES, work.check)
    if _metadata(g._json(raw), work.doc_key) != metadata:
        raise _error()
    _validate_xlsx(work.path / FILES[2], work.check)
    for name, maximum in zip(FILES, (DB_BYTES, METADATA_BYTES, XLSX_BYTES)):
        work.check()
        path = work.path / name
        if not 0 < g._stat(path).st_size <= maximum:
            raise _error()
        with work.context._scope.effect():
            with path.open("r+b") as stream:
                os.fsync(stream.fileno())
    work.check()


class _Receipt(dict):
    __slots__ = ("_scope", "_snapshot", "_seal")
    def __init__(self, seal, values, scope):
        if seal is not _SEAL:
            raise _error()
        _original(scope)
        super().__init__(values)
        object.__setattr__(self, "_scope", scope)
        object.__setattr__(self, "_seal", seal)
        object.__setattr__(self, "_snapshot", _receipt_bytes(self))
        _original(scope)
    def __setattr__(self, name, value):
        raise AttributeError("指标回执不可修改")


def _receipt_bytes(receipt):
    keys = {"doc_key", "name", "url", "kind", "ok", "error", "views", "members", "readers",
            "source", "date", "stored", "status", "browse_state", "browse", "storage_mode",
            "generation", "sequence", "db", "json", "report", "report_error"}
    if type(receipt) not in (dict, _Receipt) or len(receipt) != len(keys) or set(receipt) != keys:
        raise _error()
    value = dict(receipt)
    for key in ("db", "json", "report"):
        if type(value[key]) not in (str, type(Path())):
            raise _error()
        value[key] = _text(str(value[key]), 32760)
    for key in keys - {"ok", "stored", "views", "members", "readers", "sequence", "browse", "db", "json", "report"}:
        _text(value[key])
    normalize_doc({"key": value["doc_key"], **{key: value[key] for key in ("name", "url", "kind")}})
    if (type(value["ok"]) is not bool or value["stored"] is not True
            or value["status"] != ("success" if value["ok"] else "failure-recorded")
            or value["browse_state"] not in _STATES or value["report_error"]
            or value["storage_mode"] != "account-generation"
            or re.fullmatch(r"[0-9a-f]{32}", value["generation"]) is None
            or type(value["browse"]) is not dict or set(value["browse"]) != {"added", "updated", "total"}):
        raise _error()
    for key in ("views", "members", "readers"):
        _number(value[key])
    if _number(value["sequence"], nullable=False) < 1:
        raise _error()
    for item in value["browse"].values():
        _number(item, nullable=False)
    return _encoded(value, METADATA_BYTES * 4)


def check_result(receipt):
    if type(receipt) is not _Receipt or receipt._seal is not _SEAL:
        raise http_api.SessionStopped("指标采集回执校验失败，任务已停止")
    try:
        _original(receipt._scope)
        if _receipt_bytes(receipt) != receipt._snapshot:
            receipt._scope.stop()
        _original(receipt._scope)
    except Exception:
        receipt._scope.stop()


def _publish(context, doc_key, values, ts, day, *, base=None, refresh=False):
    from . import report, storage
    with g.begin(context, doc_key, "metrics", files=FILES, max_bytes=PAYLOAD_BYTES) as candidate:
        with _prepare(context, candidate, doc_key, base=base) as work:
            storage.init_db(work.path / FILES[0])
            if refresh:
                storage.refresh_deltas(work.path / FILES[0], doc_key)
                metadata = dict(values)
            else:
                stats = storage.save_sample(work.path / FILES[0], doc_key, values, ts, day)
                doc = values["doc"]
                metadata = {"schema_version": 1, "doc_key": doc_key,
                    **{key: doc[key] for key in ("name", "url", "kind")}, "ts": ts, "day": day,
                    **{key: values[key] for key in ("ok", "error", "source", "views", "members", "readers", "browse_state")},
                    "browse": stats}
            _metadata(metadata, doc_key)
            report.build_report(doc_key, work.path / FILES[2], doc_name=metadata["name"])
            with atomic_output(work.path / FILES[1], maximum=METADATA_BYTES) as stream:
                stream.write(_encoded(metadata, METADATA_BYTES))
            _seal(work, metadata)
            for name in FILES:
                with (work.path / name).open("rb") as stream:
                    candidate.copy_file(name, stream)
            view = candidate.publish()
            result = {key: metadata[key] for key in ("doc_key", "name", "url", "kind", "ok", "error", "views", "members", "readers", "source", "browse_state", "browse")}
            result.update(date=metadata["day"], stored=True,
                status="success" if metadata["ok"] else "failure-recorded",
                storage_mode="account-generation", generation=view.generation,
                sequence=view.sequence, db=view._path / FILES[0], json=view._path / FILES[1],
                report=view._path / FILES[2], report_error="")
            return _Receipt(_SEAL, result, context._scope)


def publish_sample(sample, *, ts=None, day=None):
    from . import storage
    if type(sample) is not _MetricsSample:
        raise _error()
    ts, day = ts if ts is not None else storage.now_str(), day if day is not None else storage.today_str()
    _timestamps(ts, day)
    values = sample._values(consume=True)
    context = g.storage_context()
    _original(sample._scope)
    return _publish(context, values["doc"]["key"], values, ts, day)


def capture(doc, *, include_browsers=False, on_status=None):
    return publish_sample(collect_sample(doc, include_browsers=include_browsers, on_status=on_status))


def rebuild(doc_key, *, view, doc_name=""):
    metadata = _view_metadata(view, doc_key)
    if doc_name:
        metadata["name"] = _text(doc_name, 4096)
    return _publish(g.storage_context(), doc_key, metadata, metadata["ts"], metadata["day"], base=view, refresh=True)


def export_report(doc_key, target, *, view):
    _view_metadata(view, doc_key)
    with atomic_output(target) as output:
        with (view._path / FILES[2]).open("rb") as source:
            while True:
                view.check()
                data = source.read(g.READ_CHUNK)
                if not data:
                    break
                output.write(data)
        view.check()
    return Path(target)


class _Catalog:
    __slots__ = ("_context", "_entries", "_views", "_stamp", "_seal")
    def __init__(self, seal, context, entries, views):
        if seal is not _SEAL:
            raise _error()
        context.check()
        raw = _encoded(entries, MAX_CATALOG_TEXT)
        stamp = hashlib.sha256(context._account.encode("ascii") + b"\0" + raw + b"\0" +
            b"".join(views[key]._stamp_json for key in sorted(views))).hexdigest()
        for key, value in (("_context", context), ("_entries", raw), ("_views", tuple(sorted(views.items()))),
                           ("_stamp", stamp), ("_seal", seal)):
            object.__setattr__(self, key, value)
        context.check()
    def __setattr__(self, name, value):
        raise AttributeError("指标目录快照不可修改")


def _sweep(context, check):
    root = context._root / "accounts" / context._account / "generations"
    check()
    resource_guard._check_path(root, directory=True)
    if not root.exists():
        check()
        return ()
    items, scanned, text_size = [], 0, 0
    with os.scandir(root) as entries:
        for entry in entries:
            check()
            scanned += 1
            if scanned > resource_guard.MAX_RESOURCE_FILES:
                raise resource_guard.ResourceLimitError("指标目录扫描超出资源限制")
            path = Path(entry.path)
            resource_guard._check_path(path, directory=True)
            if re.fullmatch(r"[0-9a-f]{64}", entry.name) is None or not entry.is_dir(follow_symlinks=False):
                raise _error()
            owner = path / "metrics"
            resource_guard._check_path(owner, directory=True)
            pointer = owner / "current.json"
            if not pointer.exists():
                continue
            raw, _, _ = g._read(pointer, g.MAX_POINTER_BYTES, check)
            value = g._json(raw)
            if type(value) is not dict:
                raise _error()
            key = storage_guard.validate_capture_key(value.get("doc_key"))
            if hashlib.sha256(key.encode("ascii")).hexdigest() != entry.name:
                raise _error()
            stamp = g._pointer(value, context, key, "metrics")
            if len(items) >= MAX_CATALOG_DOCS:
                raise resource_guard.ResourceLimitError("指标目录文档数超出聚合读取限制")
            text_size += len(key) + len(entry.name) + len(stamp["generation"]) + len(stamp["manifest_sha256"]) + 32
            if text_size > MAX_CATALOG_TEXT:
                raise resource_guard.ResourceLimitError("指标目录文本超出聚合读取限制")
            items.append((entry.name, key, stamp["sequence"], stamp["generation"], stamp["manifest_sha256"]))
    check()
    return tuple(sorted(items))


def open_catalog():
    context, deadline = g.storage_context(), time.monotonic() + g.VALIDATION_SECONDS
    def check():
        context.check()
        if time.monotonic() >= deadline:
            raise _error()
    for _ in range(3):
        before = _sweep(context, check)
        views, metadata = {}, []
        changed = False
        for _, key, sequence, generation, digest in before:
            check()
            view = g.open_current(context, key, "metrics")
            check()
            if view is None or (view.sequence, view.generation, g._json(view._stamp_json)["manifest_sha256"]) != (sequence, generation, digest):
                changed = True
                break
            value = _view_metadata(view, key)
            metadata.append({key: value[key] for key in ("doc_key", "name", "url", "kind")})
            metadata[-1].update(generation=view.generation, sequence=view.sequence)
            views[key] = view
        after = _sweep(context, check)
        if not changed and before == after:
            check()
            return _Catalog(_SEAL, context, metadata, views)
    raise g.StaleGenerationError("指标目录正在变化，请稍后重试")


def check_catalog(catalog):
    if type(catalog) is not _Catalog or catalog._seal is not _SEAL:
        raise _error()
    catalog._context.check()
    deadline = time.monotonic() + g.VALIDATION_SECONDS
    for key, view in catalog._views:
        if time.monotonic() >= deadline:
            raise _error()
        _view_metadata(view, key)
    catalog._context.check()


def catalog_snapshot(catalog):
    check_catalog(catalog)
    return tuple(g._json(catalog._entries))


def catalog_view(catalog, doc_key):
    storage_guard.validate_capture_key(doc_key)
    if type(catalog) is not _Catalog or catalog._seal is not _SEAL:
        raise _error()
    catalog._context.check()
    view = next((view for key, view in catalog._views if key == doc_key), None)
    if view is not None:
        _view_metadata(view, doc_key)
    catalog._context.check()
    return view


def catalog_stamp(catalog):
    check_catalog(catalog)
    return catalog._stamp
