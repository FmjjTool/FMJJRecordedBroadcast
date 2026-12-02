"""L5, strict read-only access to the existing complete-song table snapshot.

The Tencent tables owner remains the only writer and owns schema/migrations.
This reader never imports that owner, opens SQLite on a source pathname, creates
directories/sidecars, or reads credentials. The public configuration path owner
selects the existing export location. Native handles pin each local NTFS path
component and deny file writes/deletion while the bytes are captured.

Only a checkpointed database is supported: a non-empty WAL or rollback journal
is an explicit busy result, never an older/partial successful snapshot. SQLite
only sees an in-memory image; its WAL header flags are normalized there only.
No source data or derived index is persisted by this module.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Callable

DOC_KEY = "DRnd3bkhkQUR1aEJr"
TAB_ID = "ss_ktwk0t"
DB_NAME = "tables.db"
MAX_DB_BYTES = 64 * 1024**2
MAX_SOURCE_ROWS = 20_000
MAX_ROW_BYTES = 256 * 1024
MAX_ROWS_BYTES = 32 * 1024**2
MAX_READ_SECONDS = 10
MAX_SQL_STEPS = 5_000_000

_COLUMNS = {
    "rows": ("doc_key", "tab_id", "record_id", "row_no", "data_json",
             "row_hash", "updated_ts", "synced_at"),
    "sheets": ("doc_key", "tab_id", "tab_name", "kind", "cols_json",
               "n_rows", "skipped", "fetched_at"),
}
_MESSAGES = {
    "missing": "本地完整歌曲快照不存在",
    "empty": "本地完整歌曲快照为空",
    "busy": "完整歌曲快照正在使用或尚有未检查点日志，请稍后重试",
    "unreadable": "本地完整歌曲快照暂时无法安全读取",
    "invalid": "本地完整歌曲快照结构或内容无效",
    "limited": "完整歌曲快照超过读取预算，未返回不完整曲库",
}


@dataclass(frozen=True, slots=True)
class SourceRow:
    """Private source identity and bounded JSON; never send this DTO to a UI."""

    record_id: str
    row_no: int
    data_json: str


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    status: str
    rows: tuple[SourceRow, ...] = ()
    raw_total: int | None = None
    revision: str = ""
    fetched_at: str = ""
    message: str = ""

    @property
    def complete(self):
        return self.status in {"ready", "empty"}


class _ReadFailure(Exception):
    def __init__(self, status, total=None):
        self.status, self.total = status, total


class _Budget:
    def __init__(self, is_cancelled):
        self.cancelled = is_cancelled
        self.deadline = time.monotonic() + MAX_READ_SECONDS
        self.steps = 0
        self.stopped = False

    def check(self):
        if self.stopped or self.cancelled is not None and self.cancelled():
            self.stopped = True
            raise InterruptedError("已取消完整歌曲读取")
        if time.monotonic() >= self.deadline:
            raise _ReadFailure("limited")

    def progress(self):
        self.steps += 1000
        try:
            self.check()
            return int(self.steps > MAX_SQL_STEPS)
        except (InterruptedError, _ReadFailure):
            return 1


def _default_path():
    # This owner entry neither creates/probes export directories nor migrates.
    from .config_manager import get_export_subdir_path

    return get_export_subdir_path("tcdoc") / DB_NAME


def _stamp(stream):
    value = os.fstat(stream.fileno())
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns,
            value.st_nlink)


def _capture(path, budget):
    """Pin DB and every known sidecar without ever handing paths to SQLite."""
    from .native_media_directory import locked_directory

    path = Path(path)
    if path.name != DB_NAME:
        raise _ReadFailure("unreadable")
    with ExitStack() as stack:
        directory = stack.enter_context(locked_directory(path.parent))
        streams, before = {}, {}
        for suffix in ("", "-wal", "-shm", "-journal"):
            budget.check()
            try:
                stream = stack.enter_context(directory.file(DB_NAME + suffix))
            except FileNotFoundError:
                if not suffix:
                    raise _ReadFailure("missing") from None
                streams[suffix] = None
                continue
            streams[suffix] = stream
            before[suffix] = _stamp(stream)
            if suffix in {"-wal", "-journal"} and before[suffix][2]:
                raise _ReadFailure("busy")
            if suffix == "-shm" and before[suffix][2] > 1024**2:
                raise _ReadFailure("limited")
        source = streams[""]
        if before[""][2] > MAX_DB_BYTES:
            raise _ReadFailure("limited")
        chunks, size = [], 0
        while True:
            budget.check()
            block = source.read(min(1024**2, MAX_DB_BYTES - size + 1))
            if not block:
                break
            size += len(block)
            if size > MAX_DB_BYTES:
                raise _ReadFailure("limited")
            chunks.append(block)
        for suffix, stream in streams.items():
            budget.check()
            if stream is None:
                if directory.check(DB_NAME + suffix, missing_ok=True):
                    raise _ReadFailure("busy")
            elif before[suffix] != _stamp(stream):
                raise _ReadFailure("busy")
        if size != before[""][2]:
            raise _ReadFailure("busy")
        return b"".join(chunks)


def _schema(connection):
    for name, columns in _COLUMNS.items():
        row = connection.execute(
            "SELECT type,sql FROM sqlite_schema WHERE name=?", (name,)).fetchone()
        if (row is None or row[0] != "table" or type(row[1]) is not str
                or re.match(r"\s*CREATE\s+VIRTUAL\s+TABLE", row[1], re.I)):
            raise _ReadFailure("invalid")
        actual = connection.execute(f'PRAGMA table_xinfo("{name}")').fetchall()
        if (tuple(item[1] for item in actual) != columns
                or any(item[6] for item in actual)):
            raise _ReadFailure("invalid")


def _decode_image(data, budget):
    if (len(data) < 100 or not data.startswith(b"SQLite format 3\0")
            or data[18:20] not in {b"\x01\x01", b"\x02\x02"}):
        raise _ReadFailure("invalid")
    page_size = int.from_bytes(data[16:18], "big")
    page_size = 65536 if page_size == 1 else page_size
    if (not 512 <= page_size <= 65536 or page_size & (page_size - 1)
            or len(data) % page_size):
        raise _ReadFailure("invalid")
    connection = sqlite3.connect(":memory:", timeout=0)
    try:
        if not callable(getattr(connection, "deserialize", None)):
            raise _ReadFailure("unreadable")
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_ROW_BYTES + 8192)
        connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 16384)
        connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        connection.deserialize(data[:18] + b"\x01\x01" + data[20:])
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.set_progress_handler(budget.progress, 1000)
        _schema(connection)
        budget.check()
        if connection.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise _ReadFailure("invalid")
        sheet = connection.execute(
            "SELECT fetched_at FROM sheets WHERE doc_key=? AND tab_id=?",
            (DOC_KEY, TAB_ID)).fetchall()
        if not sheet:
            raise _ReadFailure("missing")
        if len(sheet) != 1 or (sheet[0][0] is not None and type(sheet[0][0]) is not str):
            raise _ReadFailure("invalid")
        fetched = sheet[0][0] or ""
        if len(fetched) > 100 or any(ord(char) < 32 for char in fetched):
            raise _ReadFailure("invalid")
        raw_total, total_bytes, largest = connection.execute(
            "SELECT COUNT(*),COALESCE(SUM(LENGTH(CAST(data_json AS BLOB))),0),"
            "COALESCE(MAX(LENGTH(CAST(data_json AS BLOB))),0) FROM rows "
            "WHERE doc_key=? AND tab_id=?", (DOC_KEY, TAB_ID)).fetchone()
        if (raw_total > MAX_SOURCE_ROWS or total_bytes > MAX_ROWS_BYTES
                or largest > MAX_ROW_BYTES):
            raise _ReadFailure("limited", raw_total)
        rows, seen = [], set()
        cursor = connection.execute(
            "SELECT record_id,row_no,data_json FROM rows WHERE doc_key=? AND tab_id=? "
            "ORDER BY row_no,record_id", (DOC_KEY, TAB_ID))
        for record_id, row_no, payload in cursor:
            budget.check()
            if (type(record_id) is not str
                    or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", record_id) is None
                    or record_id in seen or type(row_no) is not int
                    or not 0 <= row_no <= 2**31 - 1 or type(payload) is not str):
                raise _ReadFailure("invalid", raw_total)
            seen.add(record_id)
            rows.append(SourceRow(record_id, row_no, payload))
        if len(rows) != raw_total:
            raise _ReadFailure("invalid", raw_total)
        budget.check()
        return SourceSnapshot("ready" if rows else "empty", tuple(rows), raw_total,
                              hashlib.sha256(data).hexdigest(), fetched,
                              "" if rows else _MESSAGES["empty"])
    except sqlite3.Error:
        budget.check()
        if budget.steps > MAX_SQL_STEPS:
            raise _ReadFailure("limited") from None
        raise _ReadFailure("invalid") from None
    finally:
        connection.close()


class CompleteSongStore:
    """No caller-controlled path in a business request; injection is server-only."""

    def __init__(self, *, path_provider: Callable | None = None):
        if path_provider is not None and not callable(path_provider):
            raise TypeError("path_provider must be callable")
        self._path_provider = path_provider or _default_path

    def read(self, *, is_cancelled=None):
        if is_cancelled is not None and not callable(is_cancelled):
            raise TypeError("is_cancelled must be callable")
        budget = _Budget(is_cancelled)
        try:
            budget.check()
            image = _capture(self._path_provider(), budget)
            return _decode_image(image, budget)
        except InterruptedError:
            raise
        except _ReadFailure as error:
            return SourceSnapshot(error.status, raw_total=error.total,
                                  message=_MESSAGES[error.status])
        except FileNotFoundError:
            return SourceSnapshot("missing", message=_MESSAGES["missing"])
        except Exception:
            return SourceSnapshot("unreadable", message=_MESSAGES["unreadable"])
