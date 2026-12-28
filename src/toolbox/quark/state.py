# -*- coding: utf-8 -*-
"""夸克网盘备份 · 本地状态库（增量判定的唯一依据）。

库文件：`config/quark_backup.db`
- `uploaded`：每条本地文件一行，记录 size / mtime / md5 / 云端 fid，用来判断「要不要传」
- `runs`    ：每次备份一行，供界面展示最近记录

判定口径（增量追加）：
- 没有记录 → 传
- size 或 mtime 变了 → 传
- 其余 → 跳过（云端多余文件一律不删）
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
import time
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Iterator

_SCHEMA = """
CREATE TABLE IF NOT EXISTS uploaded (
    local_path  TEXT PRIMARY KEY,
    mapping_id  TEXT NOT NULL DEFAULT '',
    remote_dir  TEXT NOT NULL DEFAULT '',
    size        INTEGER NOT NULL DEFAULT 0,
    mtime       REAL NOT NULL DEFAULT 0,
    md5         TEXT NOT NULL DEFAULT '',
    fid         TEXT NOT NULL DEFAULT '',
    uploaded_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_uploaded_mapping ON uploaded(mapping_id);

CREATE TABLE IF NOT EXISTS resume (
    token       TEXT PRIMARY KEY,
    provider    TEXT NOT NULL DEFAULT '',
    local_path  TEXT NOT NULL DEFAULT '',
    size        INTEGER NOT NULL DEFAULT 0,
    mtime       REAL NOT NULL DEFAULT 0,
    payload     TEXT NOT NULL DEFAULT '{}',
    updated_at  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mapping_id  TEXT NOT NULL DEFAULT '',
    local_dir   TEXT NOT NULL DEFAULT '',
    remote_dir  TEXT NOT NULL DEFAULT '',
    started_at  TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '',
    scanned     INTEGER NOT NULL DEFAULT 0,
    uploaded    INTEGER NOT NULL DEFAULT 0,
    skipped     INTEGER NOT NULL DEFAULT 0,
    failed      INTEGER NOT NULL DEFAULT 0,
    bytes       INTEGER NOT NULL DEFAULT 0,
    ok          INTEGER NOT NULL DEFAULT 1,
    message     TEXT NOT NULL DEFAULT ''
);
"""


def db_path() -> Path:
    from toolbox.config_manager import get_config_dir
    return Path(get_config_dir()) / "quark_backup.db"


@contextmanager
def connect(*, read_only=False) -> Iterator[sqlite3.Connection]:
    """打开状态库（首次自动建表）。"""
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    try:
        conn.executescript(_SCHEMA)
        if read_only:
            conn.execute("PRAGMA query_only=ON")
        yield conn
        if not read_only:
            conn.commit()
    finally:
        conn.close()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_lookups = ContextVar("quark_backup_lookups", default=None)


@contextmanager
def lookup_session():
    """同一备份任务复用短时只读连接。断点与上传记录每次仍实际查询。"""
    with ExitStack() as stack:
        connection = None
        opened = 0.0
        owner = threading.get_ident()
        active = True
        path = None

        @contextmanager
        def reader():
            nonlocal connection, opened, path
            # A copied context may outlive the mapping or run on another thread.
            if not active or threading.get_ident() != owner:
                with connect(read_only=True) as separate:
                    yield separate
                return
            current = db_path()
            if connection is None or current != path or time.monotonic() - opened >= 10:
                stack.close()
                connection = None
                candidate = stack.enter_context(connect(read_only=True))
                connection, path, opened = candidate, current, time.monotonic()
            try:
                yield connection
            except BaseException:
                connection = None
                stack.close()
                raise

        token = _lookups.set(reader)
        try:
            yield
        finally:
            active = False
            connection = None
            _lookups.reset(token)


def _read():
    reader = _lookups.get()
    return reader() if reader else connect(read_only=True)


# ==================== 已同步文件 ====================

def get_record(mapping_id: str, local_path: str) -> dict | None:
    with _read() as conn:
        row = conn.execute(
            "SELECT local_path, size, mtime, md5, fid FROM uploaded"
            " WHERE mapping_id=? AND local_path=?",
            (mapping_id, local_path),
        ).fetchone()
    if not row:
        return None
    return {"local_path": row[0], "size": row[1], "mtime": row[2],
            "md5": row[3], "fid": row[4]}


def put_record(mapping_id: str, local_path: str, remote_dir: str, size: int,
               mtime: float, md5: str = "", fid: str = "") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO uploaded (local_path, mapping_id, remote_dir, size, mtime,"
            " md5, fid, uploaded_at) VALUES (?,?,?,?,?,?,?,?)"
            " ON CONFLICT(local_path) DO UPDATE SET mapping_id=excluded.mapping_id,"
            " remote_dir=excluded.remote_dir, size=excluded.size, mtime=excluded.mtime,"
            " md5=excluded.md5, fid=excluded.fid, uploaded_at=excluded.uploaded_at",
            (local_path, mapping_id, remote_dir, int(size), float(mtime),
             md5, fid, _now()),
        )




def forget_mapping(mapping_id: str) -> int:
    """清掉某条映射的同步记录（下次备份会重新传一遍）。"""
    with connect() as conn:
        cur = conn.execute("DELETE FROM uploaded WHERE mapping_id=?", (mapping_id,))
        return cur.rowcount or 0


def mapping_stats(mapping_id: str) -> dict:
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM uploaded WHERE mapping_id=?",
            (mapping_id,),
        ).fetchone()
    return {"files": row[0] or 0, "bytes": row[1] or 0}


# ==================== 运行记录 ====================

def add_run(result) -> None:
    """写入一条运行记录（传入 backup.BackupResult）。"""
    with connect() as conn:
        conn.execute(
            "INSERT INTO runs (mapping_id, local_dir, remote_dir, started_at, finished_at,"
            " scanned, uploaded, skipped, failed, bytes, ok, message)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (result.mapping_id, result.local_dir, result.remote_dir,
             result.started_at, result.finished_at, result.scanned,
             result.uploaded, result.skipped, result.failed, result.bytes,
             1 if result.ok else 0, result.message or "; ".join(result.errors[:3])),
        )


def recent_runs(limit: int = 20) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT mapping_id, local_dir, remote_dir, started_at, finished_at,"
            " scanned, uploaded, skipped, failed, bytes, ok, message"
            " FROM runs ORDER BY id DESC LIMIT ?", (int(limit),),
        ).fetchall()
    keys = ("mapping_id", "local_dir", "remote_dir", "started_at", "finished_at",
            "scanned", "uploaded", "skipped", "failed", "bytes", "ok", "message")
    return [dict(zip(keys, row)) for row in rows]


# ==================== 断点续传 ====================

MAX_RESUME_BYTES = 4 * 1024 * 1024
# 四盘共用同一断点表；限额只针对逻辑载荷，不代表 SQLite 文件大小。
MAX_RESUME_RECORDS = 1000
MAX_RESUME_TOTAL_BYTES = 64 * 1024 * 1024


class ResumeStateError(RuntimeError):
    """已有断点不可解释时保留原记录，禁止当成新上传重建。"""
    retryable = False


def _resume_payload(payload: str) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate key')
            result[key] = value
        return result

    def number(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError('non-finite number')
        return parsed

    def constant(_value):
        raise ValueError('non-finite number')

    try:
        if not isinstance(payload, str) or not 0 < len(payload.encode('utf-8')) <= MAX_RESUME_BYTES:
            raise ValueError('payload limit')
        data = json.loads(payload, object_pairs_hook=pairs,
                          parse_float=number, parse_constant=constant)
        if not isinstance(data, dict) or not data:
            raise ValueError('nonempty object required')
        return data
    except (TypeError, ValueError, RecursionError, OverflowError):
        raise ResumeStateError('上传断点损坏或超限，已保留并停止，须人工核对') from None


class ResumeHandle:
    """一条文件的续传句柄：按 (后端, 路径, 大小, mtime, 远端目录) 定位。

    各后端自己决定 payload 结构（任务 id、分片进度、已完成的 etag/序号），
    引擎只负责创建句柄、成功后 clear()。
    """

    def __init__(self, provider: str, local_path: str, size: int, mtime: float,
                 remote_dir: str):
        raw = f"{provider}|{local_path}|{int(size)}|{float(mtime):.6f}|{remote_dir}"
        self.token = hashlib.sha1(raw.encode("utf-8")).hexdigest()
        self.provider = provider
        self.local_path = str(local_path)
        self.size = int(size)
        self.mtime = float(mtime)

    def load(self) -> dict:
        with _read() as conn:
            row = conn.execute(
                "SELECT CASE WHEN typeof(payload)='text'"
                " AND length(CAST(payload AS BLOB)) BETWEEN 1 AND ? THEN payload END"
                " FROM resume WHERE token=?", (MAX_RESUME_BYTES, self.token)).fetchone()
        if not row:
            return {}
        return _resume_payload(row[0])

    def save(self, payload: dict) -> None:
        try:
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            _resume_payload(encoded)
        except (TypeError, ValueError, RecursionError, OverflowError):
            raise ResumeStateError('上传断点格式或大小无效，原记录已保留') from None
        with connect() as conn:
            # 先取得写锁，容量检查与 upsert 才不会被另一短连接穿透。
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT token=?, typeof(payload), length(CAST(payload AS BLOB))"
                " FROM resume LIMIT ?",
                (self.token, MAX_RESUME_RECORDS + 1),
            ).fetchall()
            total = 0
            previous = 0
            found = False
            for matches, kind, length in rows:
                if kind != 'text' or not isinstance(length, int) or not 0 < length <= MAX_RESUME_BYTES:
                    raise ResumeStateError('上传断点存储损坏或超限，已保留并停止，须人工核对')
                total += length
                if matches:
                    found = True
                    previous = length
            if (len(rows) > MAX_RESUME_RECORDS
                    or total > MAX_RESUME_TOTAL_BYTES
                    or len(rows) + (0 if found else 1) > MAX_RESUME_RECORDS
                    or total - previous + len(encoded.encode('utf-8')) > MAX_RESUME_TOTAL_BYTES):
                raise ResumeStateError('上传断点存储损坏或超限，已保留并停止，须人工核对')
            conn.execute(
                "INSERT INTO resume (token, provider, local_path, size, mtime, payload,"
                " updated_at) VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(token) DO UPDATE SET payload=excluded.payload,"
                " updated_at=excluded.updated_at",
                (self.token, self.provider, self.local_path, self.size, self.mtime,
                 encoded, _now()),
            )

    def clear(self) -> None:
        with connect() as conn:
            conn.execute("DELETE FROM resume WHERE token=?", (self.token,))
