"""L5 SQLite owner for account-tracking history (media and music).

One database per export category: ``账号历史.db`` in the same directory as the
legacy ``.xlsx`` files. The database is the primary store once a category is
migrated; the old workbooks stay untouched for compatibility and manual
rollback.

Writes load a bounded database image through a pinned native directory handle,
modify an in-memory SQLite copy and publish the serialized image through the
existing recoverable owner. Every publication keeps the previous image as a
``账号历史.db.fmjj-recovery-<32 hex>.bak`` file and the owner prunes only the
oldest exact matches, keeping at most ``MAX_RECOVERIES``. A failed publication
leaves the previous database untouched; SQLite transactions roll back before
anything is written.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import math
import re
import sqlite3
import time
from datetime import datetime

from toolbox.recording_file_store import RecordingPartialError, RecordingStoreError

DB_NAME = "账号历史.db"
MAX_DB = 64 * 1024**2
MAX_ROWS = 20000
MAX_TOTAL_ROWS = 200000
MAX_LIVE_TOTAL_ROWS = 50000
MAX_RECOVERIES = 16
SCHEMA_VERSION = 2

_RECOVERY_NAME = re.compile(re.escape(DB_NAME) + r"\.fmjj-recovery-[0-9a-f]{32}\.bak\Z")

_KNOWN_FIELDS = (
    "platform", "kind", "name", "fans", "following", "likes", "video_count",
    "weibo_count", "sign", "official_title", "verified_reason", "verified",
    "level", "fans_source", "fans_approximate", "interactions", "listens",
    "songs", "albums", "mvs", "works", "region", "birthday", "extra", "avatar",
    "error",
)
_RECORD_COLUMNS = ("id", "account", "time", *_KNOWN_FIELDS, "fingerprint")
_RECORD_COLUMNS_SQL = ",\n    ".join(f'"{name}"' for name in _KNOWN_FIELDS)

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS accounts (
    name       TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS records (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account     TEXT NOT NULL,
    time        TEXT NOT NULL,
    {_RECORD_COLUMNS_SQL},
    fingerprint TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_records_import
    ON records (account, fingerprint) WHERE fingerprint IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_records_account_id
    ON records (account, id DESC);
CREATE TABLE IF NOT EXISTS record_extra (
    record_id   INTEGER NOT NULL,
    field       TEXT NOT NULL,
    value_type  TEXT NOT NULL,
    value_text  TEXT NOT NULL,
    PRIMARY KEY (record_id, field)
);
CREATE TABLE IF NOT EXISTS live_records (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    account   TEXT NOT NULL,
    start     TEXT NOT NULL DEFAULT '',
    end       TEXT NOT NULL DEFAULT '',
    dur       TEXT NOT NULL DEFAULT '',
    title     TEXT NOT NULL DEFAULT '',
    room_id   TEXT NOT NULL DEFAULT '',
    hide      TEXT NOT NULL DEFAULT '否'
);
CREATE INDEX IF NOT EXISTS idx_live_account_id
    ON live_records (account, id DESC);
"""

_EXPECTED_TABLES = {"accounts", "records", "record_extra", "live_records", "sqlite_sequence"}
_EXPECTED_COLUMNS = {
    "accounts": ["name", "created_at", "updated_at"],
    "records": list(_RECORD_COLUMNS),
    "record_extra": ["record_id", "field", "value_type", "value_text"],
    "live_records": ["id", "account", "start", "end", "dur", "title", "room_id", "hide"],
}


class HistoryDbError(ValueError):
    def __init__(self, message="账号历史数据库暂时无法安全读取"):
        super().__init__(message)


def _error(message):
    from .tracker_history_store import HistoryError
    return HistoryError(message)


def _cell(value):
    if value is None or type(value) is bool:
        return value
    if type(value) is int and value.bit_length() < 128:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if (type(value) is str and len(value) <= 8192
            and not any(ord(c) < 32 and c not in "\t\r\n"
                        or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        return value
    raise _error("账号历史字段无效或超过预算")


def _record_data(record):
    if type(record) is not dict:
        raise _error("账号历史记录无效")
    data = {}
    for key, value in record.items():
        if key == "_time":
            continue
        if type(key) is not str or not key or len(key) > 80:
            raise _error("账号历史字段无效或超过预算")
        data[key] = _cell(value)
    return data


def _fingerprint(time_text, data):
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(time_text.encode("utf-8") + b"\0" + payload).hexdigest()


def _dump(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _split_record(data):
    known = {field: data.get(field) for field in _KNOWN_FIELDS}
    extra = {key: value for key, value in data.items() if key not in _KNOWN_FIELDS}
    return known, extra


def _extra_pair(value):
    if value is None:
        return None
    if type(value) is bool:
        return "b", "1" if value else "0"
    if type(value) is int:
        return "i", str(value)
    if type(value) is float and math.isfinite(value):
        return "f", repr(value)
    if type(value) is str and len(value) <= 8192:
        return "s", value
    if type(value) in (dict, list):
        return "j", _dump(value)
    raise _error("账号历史字段无效或超过预算")


def _extra_value(kind, text):
    if kind == "b":
        return text == "1"
    if kind == "i":
        return int(text)
    if kind == "f":
        return float(text)
    if kind == "j":
        return json.loads(text)
    return text


def _insert_record(conn, account, time_text, data, fingerprint, record_id=None):
    known, extra = _split_record(data)
    columns = ["account", "time", *_KNOWN_FIELDS, "fingerprint"]
    values = [account, time_text, *[known[field] for field in _KNOWN_FIELDS], fingerprint]
    if record_id is not None:
        columns.insert(0, "id")
        values.insert(0, record_id)
    quoted = ", ".join(f'"{column}"' for column in columns)
    marks = ", ".join("?" for _ in columns)
    cursor = conn.execute(f"INSERT INTO records ({quoted}) VALUES ({marks})", values)
    rid = int(record_id if record_id is not None else cursor.lastrowid)
    extras = []
    for field, value in extra.items():
        pair = _extra_pair(value)
        if pair is not None:
            extras.append((rid, field, *pair))
    if extras:
        conn.executemany("INSERT INTO record_extra (record_id, field, value_type, value_text) "
                         "VALUES (?, ?, ?, ?)", extras)
    return rid


def _recovery_mtime(owner, name):
    with owner.native.opened(name, owner.handle, directory=False) as (_, info, _path):
        return (int(info.modified.dwHighDateTime) << 32) | int(info.modified.dwLowDateTime)


def _delete_recovery(owner, name):
    native = owner.native
    value = ctypes.c_ubyte(1)
    with native.opened(name, owner.handle, directory=False, delete=True, links=1) as (handle, _, _path):
        if not native.k.SetFileInformationByHandle(
                handle, 4, ctypes.byref(value), ctypes.sizeof(value)):
            raise OSError("数据库恢复副本无法清理")


def prune_recoveries(owner, names):
    """Delete only the oldest exact ``账号历史.db`` recovery copies."""
    recoveries = [name for name in names if _RECOVERY_NAME.fullmatch(name)]
    excess = len(recoveries) - (MAX_RECOVERIES - 1)
    if excess <= 0:
        return
    ordered = sorted(recoveries, key=lambda name: (_recovery_mtime(owner, name), name))
    for name in ordered[:excess]:
        _delete_recovery(owner, name)


class DatabaseSession:
    """Account-history session backed by one SQLite image.

    ``account=None`` is the bulk-import mode used by the migration owner. It
    exposes the same ``records``/``binding`` surface used by the existing
    workbook session, so the desktop pages and the L3 services do not need a
    second data path.
    """

    def __init__(self, owner, account, fields, *, write=False, context=""):
        self.owner = owner
        self.name = DB_NAME
        self.fields = list(fields)
        self.write = write
        self.account = account
        self.raw = b""
        self._closed = False
        self._lock = time.monotonic()
        self.connection = None
        self.db_snapshot = None
        self.snapshot = None
        self.binding = {"directory": list(owner.identity) if owner else None,
                        "snapshot": None, "sha256": hashlib.sha256(b"").hexdigest(),
                        "context": context, "backend": "db"}
        self.records = []
        self.last_receipt = None
        self._load()

    def _read_image(self):
        """Retry the short publish window and transient reader pins."""
        last = None
        for attempt in range(40):
            try:
                snapshot = self.owner.snapshot(DB_NAME, missing_ok=True)
                if snapshot is None:
                    names = self.owner.names(10000)
                    if any(name.startswith(DB_NAME + ".fmjj-recovery-") for name in names):
                        raise RecordingStoreError()
                    return None, b""
                return snapshot, self.owner.read(DB_NAME, MAX_DB)
            except (RecordingStoreError, FileNotFoundError) as exc:
                last = exc
                if attempt == 39:
                    break
                time.sleep(0.02)
        raise last or RecordingStoreError()

    def _dolt_entry(self):
        from . import dolt_runtime as _dolt_rt
        if not _dolt_rt.enabled() or self.owner is None:
            return None
        path = getattr(self.owner, "path", None)
        if path is None:
            return None
        return _dolt_rt.get_entry_for_path(path / DB_NAME)

    def _dolt_snapshot(self):
        # Dolt 模式的数据在 Dolt 服务中，目录里的 账号历史.db 只是占位文件；
        # 不打开它，避免并发读取会话与写入会话因文件共享权限互相拒绝。
        return {"identity": None, "size": 0, "mtime_ns": 0}

    def _load_dolt(self, entry):
        from pathlib import Path
        db_path = Path(self.owner.path) / DB_NAME
        self.db_snapshot = self._dolt_snapshot()
        self.connection = sqlite3.connect(str(db_path), timeout=5)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA trusted_schema=OFF")
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 1:
            self._migrate_v1()
        elif version != SCHEMA_VERSION:
            raise HistoryDbError("账号历史数据库版本不受支持，原文件已保留")
        self._validate()
        if self.account is not None:
            self.records = self._records_for(self.account)
            self.snapshot = self.db_snapshot if self._has_account(self.account) else None
        else:
            self.snapshot = self.db_snapshot
        self.raw = b"dolt"
        self._dolt_mode = True
        self._dolt_entry = entry
        self._dolt_token = time.time_ns()
        self.binding = {
            "directory": list(self.owner.identity) if self.owner else None,
            "snapshot": self.db_snapshot,
            "sha256": hashlib.sha256(f"dolt:{entry.db}:{self._dolt_token}".encode("utf-8")).hexdigest(),
            "context": self.binding["context"],
            "backend": "dolt",
        }

    def _load(self):
        entry = self._dolt_entry()
        if entry is not None:
            self._load_dolt(entry)
            return
        self._dolt_mode = False
        if self.owner is not None:
            self.db_snapshot, self.raw = self._read_image()
        self.connection = sqlite3.connect(":memory:", timeout=5)
        self.connection.row_factory = sqlite3.Row
        try:
            if self.db_snapshot is None:
                self.connection.executescript(_SCHEMA)
                self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            else:
                if len(self.raw) < 100 or not self.raw.startswith(b"SQLite format 3\0"):
                    raise HistoryDbError("账号历史数据库格式无效，原文件已保留")
                # No active WAL is used by this owner. Normalize only the
                # in-memory image's read/write version bytes before deserialize.
                self.connection.deserialize(self.raw[:18] + b"\x01\x01" + self.raw[20:])
                version = self.connection.execute("PRAGMA user_version").fetchone()[0]
                if version == 1:
                    self._migrate_v1()
                elif version != SCHEMA_VERSION:
                    raise HistoryDbError("账号历史数据库版本不受支持，原文件已保留")
            self.connection.execute("PRAGMA trusted_schema=OFF")
            self._validate()
            if self.account is not None:
                self.records = self._records_for(self.account)
                self.snapshot = self.db_snapshot if self._has_account(self.account) else None
            else:
                self.snapshot = self.db_snapshot
            self.binding = {
                "directory": list(self.owner.identity) if self.owner else None,
                "snapshot": self.db_snapshot,
                "sha256": hashlib.sha256(self.raw).hexdigest(),
                "context": self.binding["context"],
                "backend": "db",
            }
        except Exception:
            self.connection.close()
            self.connection = None
            raise

    def _migrate_v1(self):
        rows = self.connection.execute(
            "SELECT id, account, time, data, fingerprint FROM records").fetchall()
        self.connection.execute("DROP INDEX IF EXISTS idx_records_import")
        self.connection.execute("DROP INDEX IF EXISTS idx_records_account_id")
        self.connection.execute("ALTER TABLE records RENAME TO records_v1")
        self.connection.executescript(_SCHEMA)
        for row in rows:
            try:
                data = json.loads(row["data"])
            except (TypeError, ValueError):
                raise HistoryDbError("旧版账号历史记录格式无效，原文件已保留") from None
            if type(data) is not dict:
                raise HistoryDbError("旧版账号历史记录格式无效，原文件已保留")
            _insert_record(self.connection, row["account"], row["time"], data,
                           row["fingerprint"], record_id=row["id"])
        self.connection.execute("DROP TABLE records_v1")
        self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _validate(self):
        if self.connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise HistoryDbError("账号历史数据库版本不受支持，原文件已保留")
        tables = {row["name"] for row in self.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables or not tables <= _EXPECTED_TABLES or "records" not in tables \
                or "accounts" not in tables or "live_records" not in tables:
            raise HistoryDbError("账号历史数据库结构不受支持，原文件已保留")
        for table, expected in _EXPECTED_COLUMNS.items():
            columns = [row["name"] for row in self.connection.execute(f"PRAGMA table_info({table})")]
            if columns != expected:
                raise HistoryDbError("账号历史数据库字段结构已变化，原文件已保留")
        if self.connection.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
            raise HistoryDbError("账号历史数据库未通过完整性检查，原文件已保留")
        if self.connection.execute("SELECT COUNT(*) FROM records").fetchone()[0] > MAX_TOTAL_ROWS:
            raise HistoryDbError("账号历史数据库超过记录预算，原文件已保留")
        if self.connection.execute("SELECT COUNT(*) FROM live_records").fetchone()[0] > MAX_LIVE_TOTAL_ROWS:
            raise HistoryDbError("账号历史数据库超过直播记录预算，原文件已保留")

    def _has_account(self, name):
        return self.connection.execute(
            "SELECT 1 FROM accounts WHERE name=?", (name,)).fetchone() is not None

    def _records_for(self, name):
        rows = self.connection.execute(
            "SELECT * FROM records WHERE account=? "
            "ORDER BY time DESC, id DESC LIMIT ?", (name, MAX_ROWS + 1)).fetchall()
        if len(rows) > MAX_ROWS:
            raise HistoryDbError("账号历史记录超过读取预算，原文件已保留")
        # 保留主记录的时间和 id 顺序，只查本账号本批的扩展字段。
        result = []
        for start in range(0, len(rows), 400):
            batch = {}
            for row in rows[start:start + 400]:
                item = {field: row[field] for field in _KNOWN_FIELDS}
                item["_time"] = str(row["time"] or "")
                result.append(item)
                batch[row["id"]] = item
            marks = ",".join("?" * len(batch))
            for rid, field, kind, text in self.connection.execute(
                    "SELECT record_id, field, value_type, value_text FROM record_extra "
                    f"WHERE record_id IN ({marks})", tuple(batch)):
                batch[rid][field] = _extra_value(kind, text)
        return result

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def _ensure_account(self, name, now):
        if self._has_account(name):
            self.connection.execute("UPDATE accounts SET updated_at=? WHERE name=?", (now, name))
        else:
            self.connection.execute(
                "INSERT INTO accounts (name, created_at, updated_at) VALUES (?, ?, ?)",
                (name, now, now))

    def append(self, record):
        if not self.write or self.owner is None or self.account is None:
            raise _error("历史会话只读")
        if type(record) is not dict:
            raise _error("采集失败，未写入指标历史")
        if record.get("error"):
            detail = str(record.get("error") or "")[:80]
            raise _error("采集失败，未写入指标历史" + (f"：{detail}" if detail else ""))
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        data = _record_data(record)
        try:
            self._ensure_account(self.account, now)
            count = self.connection.execute(
                "SELECT COUNT(*) FROM records WHERE account=?", (self.account,)).fetchone()[0]
            if count >= MAX_ROWS:
                raise _error("历史已达保留预算，原记录全部保留")
            record_id = _insert_record(self.connection, self.account, now, data, None)
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        if self._dolt_mode:
            # 账号存在或整库检查通过都不能证明本轮已入库。按本次主键读回，
            # 无法确认时不把记录加入页面、不报成功，也不重复提交。
            try:
                saved = self.connection.execute(
                    "SELECT 1 FROM records WHERE id=? AND account=? AND time=?",
                    (record_id, self.account, now)).fetchone()
            except Exception:
                raise _error("无法确认本轮采集是否已保存，请先核对账号历史") from None
            if saved is None:
                raise _error("未读到本轮采集记录，请核对账号历史")
        item = dict(data)
        item["_time"] = now
        self.records.insert(0, item)
        return self.commit()

    def live_rows(self):
        if self.account is None or self.connection is None:
            return []
        rows = self.connection.execute(
            "SELECT start, end, dur, title, room_id, hide FROM live_records WHERE account=?",
            (self.account,)).fetchall()
        result = []
        for row in rows:
            values = [row["start"], row["end"], row["dur"], row["title"], row["room_id"], row["hide"]]
            if not values[4] and not values[0]:
                continue
            result.append({"start": values[0] or "", "end": values[1] or "",
                           "dur": values[2] if values[2] is not None else "",
                           "title": values[3] or "", "room_id": str(values[4] or ""),
                           "hide": values[5] or "否"})
        def key(row):
            try:
                value = datetime.fromisoformat(str(row["start"]).strip())
                return (value.year, value.month, value.day, value.hour,
                        value.minute, value.second, value.microsecond)
            except (TypeError, ValueError):
                return (0,) * 7
        return sorted(result, key=key, reverse=True)

    def merge_live(self, rows, headers):
        if not self.write or self.owner is None or self.account is None:
            raise _error("历史会话只读")
        if type(rows) is not list or len(rows) > MAX_ROWS:
            raise _error("直播历史超过预算")
        added = 0
        try:
            self._ensure_account(self.account, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            for row in rows:
                if type(row) is not dict:
                    raise _error("直播历史条目无效")
                start = str(_cell(row.get("start", "")) or "")
                end = str(_cell(row.get("end", "")) or "")
                dur = _cell(row.get("dur", ""))
                title = str(_cell(row.get("title", "")) or "")
                room = str(_cell(row.get("room_id", "")) or "")
                hide = str(_cell(row.get("hide", "否")) or "否")
                if not room and not start:
                    continue
                exists = self.connection.execute(
                    "SELECT 1 FROM live_records WHERE account=? AND "
                    "((room_id<>'' AND room_id=?) OR (start=? AND title=?)) "
                    "LIMIT 1", (self.account, room, start, title)).fetchone()
                if exists is not None:
                    continue
                count = self.connection.execute(
                    "SELECT COUNT(*) FROM live_records WHERE account=?", (self.account,)).fetchone()[0]
                if count >= MAX_ROWS:
                    raise _error("直播历史超过保留预算")
                self.connection.execute(
                    "INSERT INTO live_records (account, start, end, dur, title, room_id, hide) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (self.account, start, end, str(dur or ""), title, room, hide))
                added += 1
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        if added:
            self.commit()
        return added

    def import_account(self, name, records, live_rows):
        """Bulk import records for one account without publishing yet."""
        if not self.write or self.account is not None:
            raise _error("历史迁移会话无效")
        if type(name) is not str or not name.strip() or len(name) > 300:
            raise _error("账号名称无效")
        if type(records) is not list or type(live_rows) is not list:
            raise _error("历史迁移数据无效")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            self._ensure_account(name, now)
            for item in records:
                if type(item) is not dict:
                    raise _error("历史迁移记录无效")
                if not str(item.get("_time") or item.get("time") or ""):
                    raise _error("历史迁移记录缺少时间")
            ordered = sorted(records, key=lambda item: str(item.get("_time") or item.get("time") or ""))
            existing_fingerprints = {
                row[0] for row in self.connection.execute(
                    "SELECT fingerprint FROM records WHERE account=? AND fingerprint IS NOT NULL",
                    (name,))}
            for record in ordered:
                time_text = str(record.get("_time") or record.get("time") or "")
                data = _record_data(record)
                fingerprint = _fingerprint(time_text, data)
                if fingerprint in existing_fingerprints:
                    continue
                _insert_record(self.connection, name, time_text, data, fingerprint)
                existing_fingerprints.add(fingerprint)
            existing = self.connection.execute(
                "SELECT start, title, room_id FROM live_records WHERE account=?", (name,)).fetchall()
            keys = set()
            for row in existing:
                room = str(row["room_id"] or "")
                fallback = f"{row['start'] or ''}|{row['title'] or ''}"
                keys.add(room or fallback)
                if room:
                    keys.add(fallback)
            for row in live_rows:
                if type(row) is not dict:
                    raise _error("历史迁移直播记录无效")
                start = str(_cell(row.get("start", "")) or "")
                title = str(_cell(row.get("title", "")) or "")
                room = str(_cell(row.get("room_id", "")) or "")
                key = room or f"{start}|{title}"
                fallback = f"{start}|{title}"
                if key in keys:
                    continue
                keys.add(key)
                keys.add(fallback)
                self.connection.execute(
                    "INSERT INTO live_records (account, start, end, dur, title, room_id, hide) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (name, start, str(_cell(row.get("end", "")) or ""),
                     str(_cell(row.get("dur", "")) or ""), title, room,
                     str(_cell(row.get("hide", "否")) or "否")))
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    def commit(self):
        if not self.write or self.owner is None or self.connection is None:
            raise _error("历史会话只读")
        if getattr(self, "_dolt_mode", False):
            self.connection.commit()
            if self.connection.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise _error("账号历史数据库未通过完整性检查，原文件已保留")
            self._validate()
            self.raw = b"dolt"
            self._dolt_token = time.time_ns()
            self.db_snapshot = self._dolt_snapshot()
            self.snapshot = self.db_snapshot
            if self.account is not None and not self._has_account(self.account):
                self.snapshot = None
            self.binding = {
                "directory": list(self.owner.identity) if self.owner else None,
                "snapshot": self.db_snapshot,
                "sha256": hashlib.sha256(f"dolt:{self._dolt_entry.db}:{self._dolt_token}".encode("utf-8")).hexdigest(),
                "context": self.binding["context"],
                "backend": "dolt",
            }
            self.last_receipt = {"status": "saved", "verified": True, "backend": "dolt", "db": self._dolt_entry.db}
            return dict(self.last_receipt)
        self.connection.commit()
        if self.connection.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
            raise _error("账号历史数据库未通过完整性检查，原文件已保留")
        data = self.connection.serialize()
        if len(data) > MAX_DB:
            raise _error("账号历史数据库超过大小预算，原文件已保留")
        try:
            prune_recoveries(self.owner, self.owner.names(10000))
        except Exception:
            raise _error("账号历史数据库恢复副本已达上限，请先核对已有备份") from None
        receipt = None
        for attempt in range(40):
            try:
                receipt = self.owner.backup_replace(DB_NAME, data, self.db_snapshot)
                break
            except RecordingPartialError:
                raise
            except RecordingStoreError:
                if attempt == 39:
                    raise
                time.sleep(0.02)
        try:
            self.db_snapshot = self.owner.snapshot(DB_NAME)
            if self.owner.read(DB_NAME, MAX_DB) != data:
                raise ValueError
        except Exception:
            raise RecordingPartialError(dict(receipt or {}, verified=False)) from None
        self.raw = data
        if self.account is not None:
            self.snapshot = self.db_snapshot if self._has_account(self.account) else None
        else:
            self.snapshot = self.db_snapshot
        self.binding = {
            "directory": list(self.owner.identity) if self.owner else None,
            "snapshot": self.db_snapshot,
            "sha256": hashlib.sha256(data).hexdigest(),
            "context": self.binding["context"],
            "backend": "db",
        }
        self.last_receipt = dict(receipt, verified=True, status="saved")
        return dict(self.last_receipt)
