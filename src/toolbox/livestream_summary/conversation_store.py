"""直播总结历史的唯一 L5 writer。

Primary: config/livestream_summary_history.db (schema 1; UUID identity).
Readers and writers use conversations.py; TXT files are derived exports only.
No automatic expiry, deletion, credential storage or legacy TXT import. SQLite
uses short connections, WAL, full synchronous transactions and a process lock.
Unknown schema versions fail closed; version 0 is accepted only for an empty DB.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from toolbox.config_manager import get_config_dir_readonly
from toolbox.durable_io import exclusive_file_lock

SCHEMA_VERSION = 1


class StoreError(RuntimeError):
    pass


class RevisionConflict(StoreError):
    pass


def history_path() -> Path:
    return get_config_dir_readonly() / "livestream_summary_history.db"


def _now() -> str:
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="milliseconds")


def _identifier(value) -> str:
    try:
        parsed = uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise StoreError("会话标识无效") from exc
    if str(parsed) != str(value):
        raise StoreError("会话标识无效")
    return str(parsed)


class ConversationStore:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else history_path()

    def _safe_path(self):
        for entry in (self.path, *self.path.parents):
            if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
                raise StoreError("会话存储路径不安全")

    @contextmanager
    def _connection(self, write=False):
        self._safe_path()
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        elif not self.path.exists():
            yield None
            return
        db = None
        try:
            if write:
                db = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
            else:
                db = sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro",
                                     uri=True, timeout=10, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=10000")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and write:
                tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                if tables:
                    raise StoreError("会话数据库格式未知，已保留原文件")
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE conversations (id TEXT PRIMARY KEY, title TEXT NOT NULL, "
                           "source_name TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
                           "revision INTEGER NOT NULL, transcript TEXT NOT NULL, summary TEXT NOT NULL, "
                           "mode TEXT NOT NULL, context_json TEXT NOT NULL, export_name TEXT NOT NULL DEFAULT '', "
                           "export_error TEXT NOT NULL DEFAULT '')")
                db.execute("CREATE TABLE messages (conversation_id TEXT NOT NULL, seq INTEGER NOT NULL, "
                           "role TEXT NOT NULL CHECK(role IN ('user','assistant')), kind TEXT NOT NULL, "
                           "content TEXT NOT NULL, created_at TEXT NOT NULL, "
                           "PRIMARY KEY(conversation_id,seq), "
                           "FOREIGN KEY(conversation_id) REFERENCES conversations(id))")
                db.execute("CREATE INDEX conversations_updated ON conversations(updated_at DESC,id)")
                db.execute("PRAGMA user_version=1")
                db.commit()
            elif version != SCHEMA_VERSION:
                raise StoreError("会话数据库版本不受支持，已保留原文件")
            if write:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN IMMEDIATE")
            else:
                # Keep revision/messages and count/items in one read snapshot.
                db.execute("BEGIN")
            yield db
            if write:
                db.commit()
        except sqlite3.Error as exc:
            if db is not None and db.in_transaction:
                db.rollback()
            raise StoreError("会话数据库暂时无法读写，已有记录已保留") from exc
        except BaseException:
            if db is not None and db.in_transaction:
                db.rollback()
            raise
        finally:
            if db is not None:
                if db.in_transaction:
                    db.rollback()
                db.close()

    @contextmanager
    def _writer(self, check_cancel=None):
        self._safe_path()
        try:
            with exclusive_file_lock(self.path.with_suffix(".writer.lock"), timeout=10):
                with self._connection(write=True) as db:
                    if check_cancel is not None:
                        check_cancel()
                    yield db
                    if check_cancel is not None:
                        check_cancel()
        except (OSError, TimeoutError) as exc:
            if check_cancel is not None:
                check_cancel()
            raise StoreError("会话正在保存或存储不可用，请稍后重试") from exc

    @contextmanager
    def conversation_lock(self, conversation_id):
        identity = _identifier(conversation_id)
        lock_path = self.path.parent / "livestream_summary_history_locks" / (identity + ".lock")
        self._safe_path()
        for entry in (lock_path.parent, *lock_path.parent.parents):
            if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
                raise StoreError("会话锁路径不安全")
        try:
            with exclusive_file_lock(lock_path, timeout=0):
                yield
        except TimeoutError as exc:
            raise StoreError("这个会话正在回复，请等待完成后再提问") from exc
        except OSError as exc:
            raise StoreError("会话暂时无法锁定，请稍后重试") from exc

    def create(self, *, title, source_name, transcript, summary, mode, context,
               check_cancel=None):
        identity, now = str(uuid.uuid4()), _now()
        encoded = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        with self._writer(check_cancel=check_cancel) as db:
            db.execute("INSERT INTO conversations "
                       "(id,title,source_name,created_at,updated_at,revision,transcript,summary,mode,context_json) "
                       "VALUES (?,?,?,?,?,1,?,?,?,?)",
                       (identity, title, source_name, now, now, transcript, summary, mode, encoded))
            db.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?)", [
                (identity, 0, "user", "initial", transcript, now),
                (identity, 1, "assistant", "initial", summary, now),
            ])
        return self.get(identity)

    def get(self, conversation_id, *, include_context=False):
        identity = _identifier(conversation_id)
        with self._connection() as db:
            row = (db.execute("SELECT * FROM conversations WHERE id=?", (identity,)).fetchone()
                   if db is not None else None)
            if row is None:
                raise StoreError("找不到这个历史会话，请刷新列表")
            result = dict(row)
            result["conversation_id"] = result["id"]
            result["messages"] = [dict(item) for item in db.execute(
                "SELECT role,kind,content,created_at FROM messages WHERE conversation_id=? ORDER BY seq",
                (identity,))]
        raw = result.pop("context_json")
        if include_context:
            try:
                context = json.loads(raw)
            except (TypeError, ValueError) as exc:
                raise StoreError("会话上下文损坏，已保留原记录") from exc
            if not isinstance(context, dict):
                raise StoreError("会话上下文格式无效，已保留原记录")
            result["context"] = context
        result["message_count"] = len(result["messages"])
        result["turn_count"] = result["message_count"] // 2
        return result

    def list(self, query="", limit=50, offset=0):
        limit, offset = max(1, min(200, int(limit))), max(0, int(offset))
        query = str(query or "").strip()
        where, values = "", []
        if query:
            value = "%" + query.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
            where = (" WHERE title LIKE ? ESCAPE '!' OR source_name LIKE ? ESCAPE '!'"
                     " OR EXISTS (SELECT 1 FROM messages WHERE conversation_id=conversations.id"
                     " AND content LIKE ? ESCAPE '!')")
            values = [value, value, value]
        with self._connection() as db:
            if db is None:
                return {"items": [], "total": 0, "limit": limit, "offset": offset}
            total = db.execute("SELECT COUNT(*) FROM conversations" + where, values).fetchone()[0]
            rows = db.execute(
                "SELECT id,title,source_name,created_at,updated_at,revision,mode,export_name,export_error,"
                "(SELECT COUNT(*) FROM messages WHERE conversation_id=conversations.id) AS message_count,"
                "substr(summary,1,160) AS preview FROM conversations" + where +
                " ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?", [*values, limit, offset]).fetchall()
        items = [dict(row) for row in rows]
        for item in items:
            item["conversation_id"] = item["id"]
            item["turn_count"] = item["message_count"] // 2
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def append_turn(self, conversation_id, question, answer, expected_revision,
                    check_cancel=None):
        identity, now = _identifier(conversation_id), _now()
        with self._writer(check_cancel=check_cancel) as db:
            row = db.execute("SELECT revision FROM conversations WHERE id=?", (identity,)).fetchone()
            if row is None:
                raise StoreError("找不到这个历史会话，请刷新列表")
            if row[0] != expected_revision:
                raise RevisionConflict("会话已更新，请重新打开后再提问")
            seq = db.execute("SELECT COALESCE(MAX(seq),-1)+1 FROM messages WHERE conversation_id=?",
                             (identity,)).fetchone()[0]
            db.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?)", [
                (identity, seq, "user", "followup", question, now),
                (identity, seq + 1, "assistant", "followup", answer, now),
            ])
            db.execute("UPDATE conversations SET revision=revision+1,updated_at=? WHERE id=?", (now, identity))
        return self.get(identity)

    def set_export(self, conversation_id, name="", error=""):
        identity = _identifier(conversation_id)
        with self._writer() as db:
            db.execute("UPDATE conversations SET export_name=?,export_error=? WHERE id=?",
                       (name, error, identity))
        return self.get(identity)
