"""Account-bound revision/member preparation and fixed immutable readers.

revision/members remain the canonical SQLite and derived JSON/XLSX owners
(schema 2). This module owns only their private preparation capability and the
single generation publication use case. Legacy stores are never adopted,
migrated, initialized or attributed to an account. Failed workspaces remain;
there is no recovery promotion, payload deletion or GC.

Reservations cover the full additional preparation and publication payload
peak, including bounded SQLite pages/WAL, derived temporaries and duplicate
copies. They are cooperative logical-byte budgets, not OS allocation quotas or
hostile-filesystem/native-SQLite-handle pinning.
"""
from __future__ import annotations

import os
import sqlite3
import time
import uuid
import zipfile
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path

from . import generations as g, resource_guard, storage_guard

FILES = ("data.sqlite", "snapshot.json", "export.xlsx")
DB_BYTES = 128 * 1024 * 1024
EXPORT_BYTES = 128 * 1024 * 1024
PAYLOAD_BYTES = DB_BYTES + EXPORT_BYTES * 2
# One bounded DB, WAL/checkpoint and backup headroom, plus two derived outputs
# and their complete atomic-write temporaries. Publication reserves separately.
PREPARATION_BYTES = DB_BYTES * 4 + EXPORT_BYTES * 4 + g.CONTROL_BYTES
_ACTIVE = ContextVar("tcdoc_history_preparation", default=None)
_LOCAL = ContextVar("tcdoc_history_local_write", default=None)
_SEAL = object()


def local_target():
    """当前是否处于本机旧库写入上下文；返回 (source, doc_key, root) 或 None。"""
    value = _LOCAL.get()
    return value if type(value) is tuple and len(value) == 3 else None


class _LocalWork:
    """本机旧库写入句柄：没有账户代次，只做身份存活检查。"""

    __slots__ = ("path", "initialized", "source", "doc_key")

    def __init__(self, source, doc_key, path):
        self.source, self.doc_key, self.path = source, doc_key, Path(path)
        self.initialized = False

    def check(self):
        from . import http_api
        scope = http_api._JOB_IDENTITY.get()
        if scope is not None:
            scope.check()


@contextmanager
def local_write(source, doc_key):
    """显式本机写入上下文（桌面端旧布局）；不伪造主体，不写账户分区。"""
    from . import members, revision
    doc_key = storage_guard.validate_capture_key(doc_key)
    root = revision.db_path() if source == "revisions" else members.db_path()
    token = _LOCAL.set((source, doc_key, root))
    try:
        yield root
    finally:
        _LOCAL.reset(token)


def _error():
    return g.GenerationError("历史存档需使用已验证账户的完整采集代")


def _owner(source):
    if type(source) is not str:
        raise _error()
    if source == "revisions":
        from . import revision
        return revision
    if source == "members":
        from . import members
        return members
    raise _error()


class _Workspace:
    def __init__(self, seal, context, candidate, source, doc_key, path):
        if seal is not _SEAL:
            raise _error()
        self.context, self.candidate = context, candidate
        self.source, self.doc_key, self.path = source, doc_key, path
        self.initialized = False
        self.active = True

    def check(self):
        if not self.active or _ACTIVE.get() is not self:
            raise _error()
        self.context.check()
        self.candidate._check()
        resource_guard._check_path(self.path, directory=True)


def _workspace(source=None, doc_key=None):
    value = _ACTIVE.get()
    if type(value) is not _Workspace:
        raise _error()
    value.check()
    if (source is not None and source != value.source
            or doc_key is not None and doc_key != value.doc_key):
        raise _error()
    return value


def writer_path(source, doc_key=None, *, supplied=None):
    """Owner-only capability check; arbitrary old path arguments are refused."""
    if supplied is not None:
        raise _error()
    local = local_target()
    if local is not None:
        if local[0] != source or doc_key is not None and doc_key != local[1]:
            raise _error()
        return local[2]
    return _workspace(source, doc_key).path / FILES[0]


def writer_connection(path):
    """Verify an owner's internal SQLite path before opening it for writing."""
    local = local_target()
    if local is not None:
        if Path(path).absolute() != Path(local[2]).absolute():
            raise _error()
        return _LocalWork(local[0], local[1], local[2])
    work = _workspace()
    expected = work.path / FILES[0]
    if Path(path).absolute() != expected:
        raise _error()
    storage_guard.checked_sqlite_path(expected)
    return work


def configure_connection(conn):
    if local_target() is not None:
        conn.execute("PRAGMA busy_timeout=10000")
        return
    work = _workspace()
    conn.set_progress_handler(lambda: _progress(work), 1000)
    conn.execute("PRAGMA page_size=4096")
    size = conn.execute("PRAGMA page_size").fetchone()[0]
    if size != 4096:
        raise _error()
    conn.execute("PRAGMA max_page_count=" + str(DB_BYTES // size))
    # A single bounded transaction retains dirty pages until commit instead of
    # repeatedly spilling the same pages into an unbounded active WAL.
    conn.execute("PRAGMA cache_spill=OFF")
    conn.execute("PRAGMA journal_size_limit=" + str(DB_BYTES * 2))
    conn.execute("PRAGMA wal_autocheckpoint=256")
    work.check()


def _progress(work):
    work.check()
    return 0


def artifact_path(source, name):
    if name not in FILES[1:]:
        raise _error()
    return _workspace(source).path / name


def output_reservation(target):
    work = _ACTIVE.get()
    if work is not None:
        work.check()
        if Path(target).absolute() not in (work.path / name for name in FILES[1:]):
            raise _error()
        return nullcontext()
    # Public derived exports may not overwrite any owner-controlled account
    # file (payload, manifest, current pointer or a future candidate).
    reserved = g._root() / "accounts"
    target = Path(target).absolute()
    if target == reserved or reserved in target.parents:
        raise _error()
    return resource_guard.reserve_output(target, EXPORT_BYTES,
                                         check=storage_guard.check_active)


def _validate_view(view, source, doc_key):
    if (type(view) is not g.GenerationView or view._doc_key != doc_key
            or view._source != source or set(view.files) != set(FILES)):
        raise _error()
    view.check()


@contextmanager
def reader(source, doc_key, *, view=None, path=None, legacy_unbound=False):
    """One fixed read snapshot. No init/migrate/create or principal fallback.

    Explicit local reads use a read-only transaction so committed WAL changes
    are visible. A rollback journal still blocks the read.
    """
    storage_guard.validate_capture_key(doc_key)
    owner = _owner(source)
    if type(legacy_unbound) is not bool:
        raise _error()
    if view is not None:
        if path is not None or legacy_unbound:
            raise _error()
        _validate_view(view, source, doc_key)
        uri = view.sqlite_uri(FILES[0])
        check = view._context.check
    elif legacy_unbound:
        # 修订和成员共用路径校验，显式路径也只能指向本机库所在目录。
        from .revision import _output_path
        default = owner.db_path()
        target = _output_path(path if path is not None else default)
        if target.parent != default.parent:
            raise _error()
        target = storage_guard.checked_sqlite_path(target)
        if target.with_name(target.name + "-journal").exists():
            raise _error()
        if not target.exists():
            yield None
            return
        check = storage_guard.check_active
    else:
        raise _error()
    conn = None
    deadline = time.monotonic() + g.VALIDATION_SECONDS
    def checkpoint():
        check()
        if time.monotonic() >= deadline:
            raise _error()
        return 0
    try:
        checkpoint()
        if legacy_unbound:
            conn = storage_guard.connect(target, readonly=True, timeout=5.0)
        else:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.set_progress_handler(checkpoint, 1000)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        owner._validate_read_schema(conn, doc_key, canonical=view is not None)
        yield conn
        checkpoint()
        if view is not None:
            view.check()
    finally:
        if conn is not None:
            conn.close()


def open_view(doc_key, source):
    """Resolve one fixed account view in the current original valid scope."""
    _owner(source)
    return g.open_current(g.storage_context(), doc_key, source)


@contextmanager
def _prepare(context, candidate, source, doc_key):
    path = g._owner(context, doc_key, source) / (".work-" + uuid.uuid4().hex)
    with _reserve_preparation(context):
        with context._scope.effect():
            context.check()
            resource_guard._check_path(path, directory=True)
            path.mkdir(exist_ok=False)
        work = _Workspace(_SEAL, context, candidate, source, doc_key, path)
        token = _ACTIVE.set(work)
        try:
            base = candidate.base_view
            if base is not None:
                with reader(source, doc_key, view=base) as origin:
                    page_size = origin.execute("PRAGMA page_size").fetchone()[0]
                    page_count = origin.execute("PRAGMA page_count").fetchone()[0]
                    if (page_size != 4096 or page_count * page_size > DB_BYTES
                            or g._stat(base._path / FILES[0]).st_size > DB_BYTES):
                        raise _error()
                    target = path / FILES[0]
                    with context._scope.effect():
                        with closing(sqlite3.connect(str(target))) as destination:
                            origin.backup(destination, pages=64,
                                          progress=lambda *_: work.check())
            yield work
        finally:
            work.active = False
            _ACTIVE.reset(token)


@contextmanager
def _reserve_preparation(context):
    primary = None
    try:
        with resource_guard.reserve(PREPARATION_BYTES, root=context._root,
                                    check=context.check):
            try:
                yield
            except BaseException as exc:
                primary = exc
                raise
    except BaseException:
        if primary is not None:
            raise primary from None
        raise


def _seal(work, owner):
    work.check()
    g._tree(work.path, FILES, work.check, manifest=False)
    with closing(sqlite3.connect((work.path / FILES[0]).as_uri() + "?mode=ro&immutable=1",
                                 uri=True, timeout=5.0)) as conn:
        conn.set_progress_handler(lambda: _progress(work), 1000)
        owner._validate_read_schema(conn, work.doc_key, canonical=True)
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise _error()
    data, _, _ = g._read(work.path / FILES[1], EXPORT_BYTES, work.check)
    snapshot = g._json(data)
    if type(snapshot) is not dict or snapshot.get("doc_key") != work.doc_key:
        raise _error()
    with zipfile.ZipFile(work.path / FILES[2]) as package:
        entries = package.infolist()
        if (len(entries) > 1024 or sum(item.file_size for item in entries) > EXPORT_BYTES * 2
                or any(item.file_size > EXPORT_BYTES or item.flag_bits & 1
                       for item in entries) or package.testzip() is not None):
            raise _error()
    for name, maximum in ((FILES[0], DB_BYTES), (FILES[1], EXPORT_BYTES),
                           (FILES[2], EXPORT_BYTES)):
        work.check()
        target = work.path / name
        if not 0 < g._stat(target).st_size <= maximum:
            raise _error()
        with work.context._scope.effect():
            with target.open("r+b") as stream:
                os.fsync(stream.fileno())
    work.check()


def capture(source, doc, *, on_status=None, incremental=True, before_save=None,
            validate_result=None):
    """Self-verify before admission; prepare all artifacts and publish one CAS."""
    owner = _owner(source)
    if (type(doc) is not dict or type(incremental) is not bool
            or any(value is not None and not callable(value)
                   for value in (on_status, before_save, validate_result))):
        raise _error()
    doc_key = storage_guard.validate_capture_key(doc.get("key"))
    from . import http_api
    scope = http_api._JOB_IDENTITY.get()
    if type(scope) is not http_api.JobIdentityScope:
        raise _error()
    # No path, directory, reservation or candidate exists before this actual
    # self response and successful transport close in the original scope.
    with http_api._client() as client:
        if client._scope is not scope:
            raise _error()
        client.preflight(dict(doc))
    if http_api._JOB_IDENTITY.get() is not scope:
        raise _error()
    scope.check()
    context = g.storage_context()
    with g.begin(context, doc_key, source, files=FILES, max_bytes=PAYLOAD_BYTES) as candidate:
        with _prepare(context, candidate, source, doc_key) as work:
            owner.init_db()
            options = ({"incremental": incremental, "base_view": candidate.base_view}
                       if source == "revisions" else {})
            result = owner.collect(dict(doc), on_status=on_status, **options)
            work.check()
            if type(result) is not dict or result.get("doc_key") != doc_key:
                raise _error()
            if validate_result is not None:
                validate_result(result)
                work.check()
            if before_save is not None:
                before_save()
                work.check()
            saved = owner.save(result)
            if type(saved) is not dict or saved.get("doc_key") != doc_key:
                raise _error()
            _seal(work, owner)
            for name in FILES:
                with (work.path / name).open("rb") as stream:
                    candidate.copy_file(name, stream)
            view = candidate.publish()
            values = dict(saved)
            values.update(db=view._path / FILES[0], json=view._path / FILES[1],
                          excel=view._path / FILES[2], generation=view.generation,
                          sequence=view.sequence, storage_mode="account-generation",
                          complete=result.get("complete") is True,
                          pages=int(result.get("pages") or 0))
            return values
