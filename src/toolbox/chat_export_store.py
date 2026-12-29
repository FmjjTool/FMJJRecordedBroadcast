"""SQLite storage owner for chat export records (L5).

One ``chat_export.db`` lives in each platform output directory. This module is
the only writer: schema validation, atomic transaction replacement, legacy
``raw.json`` reading helpers, conversation summaries and paged message queries.
All connections are short-lived and per-call; callers go through L3
``toolbox.chat_export`` or ``chat_export_common`` wrappers.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path

from .chat_export_douyin_source import safe_pictures, storage_message

DB_NAME = "chat_export.db"
SCHEMA_VERSION = 1
MAX_DB_BYTES = 512 * 1024 * 1024
AVATAR_LOOKBACK = 512


class StoreError(RuntimeError):
    """Storage failure with a safe user-facing message (no paths/raw data)."""


class StoreNotFound(StoreError):
    """Requested conversation does not exist in the local store."""


class StoreCancelled(StoreError):
    """A superseded viewer read was cancelled without changing stored data."""


def _connect(path: Path, *, write: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    if write:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    else:
        conn.execute("PRAGMA query_only = ON")
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS conversations (
            position INTEGER NOT NULL,
            uid TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            is_group INTEGER NOT NULL DEFAULT 0,
            avatar TEXT NOT NULL DEFAULT '',
            count INTEGER NOT NULL DEFAULT 0,
            last_ts INTEGER NOT NULL DEFAULT 0,
            data_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS messages (
            conv_uid TEXT NOT NULL,
            seq INTEGER NOT NULL,
            msg_id TEXT NOT NULL,
            ts INTEGER NOT NULL DEFAULT 0,
            text_search TEXT NOT NULL DEFAULT '',
            from_search TEXT NOT NULL DEFAULT '',
            data_json TEXT NOT NULL,
            PRIMARY KEY (conv_uid, seq),
            FOREIGN KEY (conv_uid) REFERENCES conversations(uid) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_messages_conv_seq
            ON messages(conv_uid, seq);
        """
    )
    version = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
    if version not in (0, SCHEMA_VERSION):
        raise StoreError("本地聊天记录数据库版本不受支持")
    if version != SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _timestamp_ms(value) -> int:
    try:
        if isinstance(value, bool):
            return 0
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            return 0
        ts = int(value or 0)
        # Unknown timestamps sort before dated messages and must not become
        # the conversation's latest date. The ISO year has four digits.
        return ts if 0 < ts < 253402300800000 else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def _json_text(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError, OverflowError):
        raise StoreError("本地聊天记录数据结构不合法") from None


def _write_meta(conn: sqlite3.Connection, payload: dict) -> None:
    platform = str(payload.get("platform") or "")
    if not platform:
        raise StoreError("本地聊天记录缺少平台信息")
    me_json = _json_text(payload.get("me") if isinstance(payload.get("me"), dict) else {})
    rows = [
        ("schema_version", str(SCHEMA_VERSION)),
        ("platform", platform),
        ("platformName", str(payload.get("platformName") or "")),
        ("exportedAt", str(payload.get("exportedAt") or "")),
        ("me_json", me_json),
        ("fixed", "1" if payload.get("fixed") is True else "0"),
    ]
    conn.executemany("INSERT INTO meta(key, value) VALUES (?, ?)", rows)


def _read_meta(conn: sqlite3.Connection, platform: str) -> dict:
    try:
        rows = {str(row["key"]): str(row["value"]) for row in conn.execute("SELECT key, value FROM meta")}
    except sqlite3.Error:
        raise StoreError("本地聊天记录数据库结构不合法") from None
    try:
        version = int(rows.get("schema_version") or 0)
    except ValueError:
        version = 0
    if version != SCHEMA_VERSION:
        raise StoreError("本地聊天记录数据库版本不受支持")
    stored_platform = rows.get("platform") or ""
    if stored_platform != platform:
        raise StoreError("本地聊天记录不属于当前平台")
    try:
        me = json.loads(rows.get("me_json") or "{}")
    except ValueError:
        raise StoreError("本地聊天记录数据库结构不合法") from None
    if not isinstance(me, dict):
        raise StoreError("本地聊天记录数据库结构不合法")
    return {
        "schema_version": SCHEMA_VERSION,
        "platform": stored_platform,
        "platformName": rows.get("platformName") or "",
        "exportedAt": rows.get("exportedAt") or "",
        "me": me,
        "fixed": rows.get("fixed") == "1",
    }


def write_payload(out_dir: Path, payload: dict, *,
                  check_progress: Callable[[], None] | None = None,
                  before_commit: Callable[[], None] | None = None) -> None:
    """Replace the baseline, rolling back if a cancellation or publish hook fails."""
    out_dir = Path(out_dir)
    if not isinstance(payload, dict):
        raise StoreError("本地聊天记录数据结构不合法")
    platform = str(payload.get("platform") or "")
    if not platform:
        raise StoreError("本地聊天记录缺少平台信息")
    convs = payload.get("convs")
    if not isinstance(convs, list):
        raise StoreError("本地聊天记录结构不合法")
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / DB_NAME
    created = not db_path.exists()
    conn = None
    try:
        conn = _connect(db_path, write=True)
        _ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM messages")
        conn.execute("DELETE FROM conversations")
        conn.execute("DELETE FROM meta")
        _write_meta(conn, payload)
        seen_uids: set[str] = set()
        for position, conv in enumerate(convs):
            if not isinstance(conv, dict):
                continue
            uid = str(conv.get("uid") or "").strip()
            if not uid:
                continue
            if uid in seen_uids:
                continue
            seen_uids.add(uid)
            raw_messages = [m for m in (conv.get("messages") or []) if isinstance(m, dict)]
            raw_messages.sort(key=lambda m: (_timestamp_ms(m.get("ts")), str(m.get("id") or "")))
            name = str(conv.get("name") or uid)
            base = {k: v for k, v in conv.items() if k != "messages"}
            base["uid"] = uid
            base["name"] = name
            base["isGroup"] = bool(conv.get("isGroup"))
            base["avatar"] = str(conv.get("avatar") or "")
            base["count"] = len(raw_messages)
            last_ts = _timestamp_ms(raw_messages[-1].get("ts")) if raw_messages else 0
            conn.execute(
                "INSERT INTO conversations(position, uid, name, is_group, avatar, count, last_ts, data_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    position, uid, name, 1 if conv.get("isGroup") else 0,
                    str(conv.get("avatar") or ""), len(raw_messages), last_ts,
                    _json_text(base),
                ),
            )
            # 消息仍按排序后的序号落库。限定单批行数和文本量，保持整次
            # 替换在同一事务，取消、发布钩子和容量检查仍可回滚全部批次。
            insert_message = (
                "INSERT INTO messages(conv_uid, seq, msg_id, ts, text_search, from_search, data_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
            )
            batch = []
            characters = 0
            for seq, message in enumerate(raw_messages):
                if check_progress and seq % 512 == 0:
                    check_progress()
                if platform == "douyin":
                    message = storage_message(message)
                text = str(message.get("text") or "")
                from_name = str(message.get("fromName") or "")
                encoded = _json_text(message)
                batch.append((uid, seq, str(message.get("id") or ""),
                              _timestamp_ms(message.get("ts")), text.lower(), from_name.lower(),
                              encoded))
                characters += len(encoded)
                if len(batch) >= 128 or characters >= 256 * 1024:
                    conn.executemany(insert_message, batch)
                    batch.clear()
                    characters = 0
            if batch:
                conn.executemany(insert_message, batch)
        # Include uncheckpointed WAL pages. Do not replace a readable baseline
        # with one that exceeds the reader's size limit after adding sources.
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        if pages * conn.execute("PRAGMA page_size").fetchone()[0] > MAX_DB_BYTES:
            raise StoreError("本地聊天记录超过数据库大小限制")
        if before_commit:
            before_commit()
        conn.execute("COMMIT")
        created = False
    except (sqlite3.Error, OSError, ValueError, TypeError):
        raise StoreError("本地聊天记录数据库写入失败") from None
    finally:
        if conn is not None:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            try:
                conn.close()
            except sqlite3.Error:
                pass
        if created:
            _remove_db_files(db_path)


def _remove_db_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        target = Path(str(db_path) + suffix)
        try:
            if target.exists():
                target.unlink()
        except OSError:
            pass


def _open_read(out_dir: Path) -> sqlite3.Connection:
    db_path = Path(out_dir) / DB_NAME
    if not db_path.exists():
        raise StoreNotFound("本机暂无导出记录")
    try:
        if db_path.stat().st_size > MAX_DB_BYTES:
            raise StoreError("本地聊天记录数据库无法读取")
    except OSError:
        raise StoreError("本地聊天记录数据库无法读取") from None
    try:
        return _connect(db_path, write=False)
    except sqlite3.Error:
        raise StoreError("本地聊天记录数据库无法读取") from None


def read_payload(out_dir: Path, platform: str) -> dict:
    """Read the complete legacy-compatible payload (used by export baseline)."""
    conn = _open_read(out_dir)
    try:
        meta = _read_meta(conn, platform)
        conv_rows = conn.execute(
            "SELECT position, uid, name, is_group, avatar, count, last_ts, data_json"
            " FROM conversations ORDER BY position"
        ).fetchall()
        messages_by_uid: dict[str, list[dict]] = {}
        for row in conn.execute(
            "SELECT conv_uid, data_json FROM messages ORDER BY conv_uid, seq"
        ):
            try:
                item = json.loads(row["data_json"])
            except (TypeError, ValueError, UnicodeError):
                raise StoreError("本地聊天记录数据库结构不合法") from None
            if not isinstance(item, dict):
                raise StoreError("本地聊天记录数据库结构不合法")
            if platform == "douyin" and item.get("pics"):
                item["pics"] = safe_pictures(item["pics"])
            messages_by_uid.setdefault(str(row["conv_uid"]), []).append(item)
        convs: list[dict] = []
        total = 0
        for row in conv_rows:
            try:
                data = json.loads(row["data_json"])
            except (TypeError, ValueError, UnicodeError):
                raise StoreError("本地聊天记录数据库结构不合法") from None
            if not isinstance(data, dict):
                raise StoreError("本地聊天记录数据库结构不合法")
            uid = str(row["uid"])
            messages = messages_by_uid.get(uid, [])
            data["uid"] = uid
            data["name"] = str(row["name"])
            data["isGroup"] = bool(row["is_group"])
            data["avatar"] = str(row["avatar"])
            data["count"] = len(messages)
            data["messages"] = messages
            convs.append(data)
            total += len(messages)
        return {
            "schema_version": SCHEMA_VERSION,
            "platform": meta["platform"],
            "platformName": meta["platformName"],
            "exportedAt": meta["exportedAt"],
            "me": meta["me"],
            "fixed": meta["fixed"],
            "total": total,
            "convs": convs,
        }
    except StoreError:
        raise
    except sqlite3.Error:
        raise StoreError("本地聊天记录数据库无法读取") from None
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def read_panel(out_dir: Path, platform: str) -> dict:
    """Lightweight viewer payload: conversation summaries without messages."""
    conn = _open_read(out_dir)
    try:
        meta = _read_meta(conn, platform)
        rows = conn.execute(
            "SELECT uid, name, is_group, avatar, count, last_ts"
            " FROM conversations ORDER BY position"
        ).fetchall()
        convs = [{
            "uid": str(row["uid"]),
            "name": str(row["name"]),
            "isGroup": bool(row["is_group"]),
            "avatar": str(row["avatar"]),
            "count": int(row["count"] or 0),
            "last_ts": int(row["last_ts"] or 0),
        } for row in rows]
        return {
            **meta,
            "total": sum(item["count"] for item in convs),
            "convs": convs,
        }
    except StoreError:
        raise
    except sqlite3.Error:
        raise StoreError("本地聊天记录数据库无法读取") from None
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


@contextmanager
def document_messages(directory, platform: str, conv_uid: str, *,
                      start_ms: int | None, end_ms: int | None):
    """Stream one ordered conversation from a pinned, read-only local database.

    The directory owner pins every ancestor. The file handle prevents any
    concurrent writer, so immutable mode never creates WAL/SHM sidecars. Do
    not silently ignore an existing journal with uncheckpointed changes.
    """
    with directory.file(DB_NAME) as source:
        if not 0 < os.fstat(source.fileno()).st_size <= MAX_DB_BYTES:
            raise StoreError("本地聊天记录数据库大小不合法")
        for suffix in ("-wal", "-journal"):
            try:
                with directory.file(DB_NAME + suffix) as journal:
                    if os.fstat(journal.fileno()).st_size:
                        raise StoreError("聊天记录尚未写入完成，请刷新记录后重试")
            except FileNotFoundError:
                pass
        uri = (directory.path / DB_NAME).as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA trusted_schema = OFF")
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16 * 1024 * 1024)
            meta = _read_meta(conn, platform)
            if not meta["fixed"]:
                raise StoreError("本机聊天记录不完整，请刷新记录后重试")
            conv = conn.execute("SELECT uid, name, is_group, avatar, count FROM conversations WHERE uid = ?",
                                (conv_uid,)).fetchone()
            if conv is None:
                raise StoreNotFound("未找到该会话，请刷新记录后重试")
            where, params = "conv_uid = ?", (conv_uid,)
            if start_ms is not None and end_ms is not None:
                where += " AND ts >= ? AND ts < ?"
                params += (start_ms, end_ms)
            total = conn.execute(f"SELECT count(*) FROM messages WHERE {where}", params).fetchone()[0]
            if start_ms is None and total != conv["count"]:
                raise StoreError("本机会话条数不一致，请刷新记录后重试")

            def messages(*, entire_conversation=False):
                # A quoted original can fall outside the selected date range.
                clause, args = ("conv_uid = ?", (conv_uid,)) if entire_conversation else (where, params)
                rows = conn.execute(f"SELECT ts, data_json FROM messages WHERE {clause} ORDER BY seq", args)
                for number, row in enumerate(rows, 1):
                    try:
                        message = json.loads(row["data_json"])
                        if not isinstance(message, dict):
                            raise ValueError
                        message["ts"] = _timestamp_ms(row["ts"])
                    except (ValueError, TypeError, RecursionError):
                        raise StoreError(f"第 {number} 条消息格式无效，请刷新记录后重试") from None
                    yield message

            summary = dict(conv, owner_avatar=meta["me"].get("avatar"))
            yield summary, str(meta["me"].get("uid") or ""), total, messages


def conversation_avatar_fallbacks(out_dir: Path, platform: str,
                                  conv_uids: list[str]) -> dict[str, str]:
    """Return the most common incoming local avatar for each requested conversation."""
    uids = [str(uid) for uid in conv_uids if isinstance(uid, str) and uid]
    if not uids:
        return {}
    conn = _open_read(out_dir)
    try:
        _read_meta(conn, platform)
        result: dict[str, str] = {}
        for offset in range(0, len(uids), 200):
            chunk = uids[offset:offset + 200]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT conv_uid, json_extract(data_json, '$.avatar') AS avatar,"
                " COUNT(*) AS n"
                " FROM messages"
                f" WHERE conv_uid IN ({placeholders})"
                " AND json_extract(data_json, '$.direction') = 'incoming'"
                " AND data_json LIKE '%\"avatar\":\"avatars/%'"
                " GROUP BY conv_uid, avatar"
                " ORDER BY conv_uid, n DESC",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                uid = str(row["conv_uid"])
                if uid in result:
                    continue
                avatar = str(row["avatar"] or "")
                if avatar.startswith("avatars/"):
                    result[uid] = avatar
        return result
    except StoreError:
        raise
    except sqlite3.Error:
        raise StoreError("本地聊天记录数据库无法读取") from None
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _sender_avatar_index(conn: sqlite3.Connection, conv_uid: str, *,
                         before_seq: int | None = None) -> dict:
    """Build fallback avatars from a bounded window near the requested page.

    Never scan the whole history before returning the first visible messages.
    Older pages provide their own window; the viewer merges these fallbacks.
    """
    from_counts: dict[str, dict[str, int]] = {}
    name_counts: dict[str, dict[str, int]] = {}
    cursor = " AND seq < ?" if before_seq is not None else ""
    params = ((conv_uid, before_seq, AVATAR_LOOKBACK) if before_seq is not None
              else (conv_uid, AVATAR_LOOKBACK))
    rows = conn.execute(
        "SELECT data_json FROM messages WHERE conv_uid = ?" + cursor
        + " ORDER BY seq DESC LIMIT ?", params,
    ).fetchall()
    for row in rows:
        message = json.loads(row["data_json"])
        if not isinstance(message, dict):
            raise StoreError("本地聊天记录数据库结构不合法")
        avatar = str(message.get("avatar") or "")
        if message.get("direction") == "outgoing" or not avatar.startswith("avatars/"):
            continue
        sender = str(message.get("from") or "")
        if sender:
            bucket = from_counts.setdefault(sender, {})
            bucket[avatar] = bucket.get(avatar, 0) + 1
        sender_name = str(message.get("fromName") or "")
        if sender_name:
            bucket = name_counts.setdefault(sender_name, {})
            bucket[avatar] = bucket.get(avatar, 0) + 1

    def best(mapping: dict[str, dict[str, int]]) -> dict[str, str]:
        result: dict[str, str] = {}
        for key, counts in mapping.items():
            result[key] = max(counts.items(), key=lambda item: item[1])[0]
        return result

    return {"byFrom": best(from_counts), "byName": best(name_counts)}


def load_messages(out_dir: Path, platform: str, conv_uid: str, *,
                  limit: int, search: str = "", max_results: int = 200,
                  before_seq: int | None = None,
                  cancel_event: threading.Event | None = None) -> dict:
    """Read one conversation's message window, optionally filtered by keyword.

    ``before_seq`` pages older messages by conversation sequence number.
    """
    if (type(conv_uid) is not str or not conv_uid or len(conv_uid) > 200
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in conv_uid)):
        raise StoreError("会话 ID 格式不正确")
    if (type(limit) is not int or not 1 <= limit <= 2000
            or type(max_results) is not int or not 1 <= max_results <= 2000):
        raise StoreError("消息读取数量格式不正确")
    if (type(search) is not str or len(search) > 200
            or any(ord(ch) < 32 and ch != "\t" or ord(ch) == 127 for ch in search)):
        raise StoreError("搜索关键词格式不正确")
    if before_seq is not None and (type(before_seq) is not int or before_seq < 0):
        raise StoreError("消息分页位置格式不正确")
    if cancel_event is not None and not isinstance(cancel_event, threading.Event):
        raise StoreError("消息读取参数格式不正确")

    def check_cancelled():
        if cancel_event is not None and cancel_event.is_set():
            raise StoreCancelled("消息读取已取消")

    check_cancelled()
    conn = _open_read(out_dir)
    try:
        if cancel_event is not None:
            conn.set_progress_handler(lambda: int(cancel_event.is_set()), 1000)
        check_cancelled()
        # Count, rows and cursor must refer to the same export snapshot.
        conn.execute("BEGIN")
        _read_meta(conn, platform)
        row = conn.execute(
            "SELECT count FROM conversations WHERE uid = ?", (conv_uid,)
        ).fetchone()
        if row is None:
            raise StoreNotFound("未找到该会话")
        total = int(row["count"] or 0)
        oldest_seq: int | None = None
        remaining = 0
        if search:
            lowered = search.lower()
            escaped = (lowered.replace("\\", "\\\\")
                       .replace("%", "\\%").replace("_", "\\_"))
            pattern = f"%{escaped}%"
            where = ("conv_uid = ? AND (text_search LIKE ? ESCAPE '\\'"
                     " OR from_search LIKE ? ESCAPE '\\')")
            matched = int(conn.execute(
                f"SELECT COUNT(*) FROM messages WHERE {where}", (conv_uid, pattern, pattern)
            ).fetchone()[0] or 0)
            rows = conn.execute(
                f"SELECT data_json FROM messages WHERE {where} ORDER BY seq ASC LIMIT ?",
                (conv_uid, pattern, pattern, max_results),
            ).fetchall()
            truncated = matched > len(rows)
        else:
            matched = total
            if before_seq is not None:
                rows = conn.execute(
                    "SELECT seq, data_json FROM messages WHERE conv_uid = ? AND seq < ?"
                    " ORDER BY seq DESC LIMIT ?", (conv_uid, before_seq, limit)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT seq, data_json FROM messages WHERE conv_uid = ?"
                    " ORDER BY seq DESC LIMIT ?", (conv_uid, limit)
                ).fetchall()
            rows = list(reversed(rows))
            if rows:
                oldest_seq = int(rows[0]["seq"])
                # The sole writer replaces each conversation atomically and
                # assigns dense, zero-based seq values. No history COUNT needed.
                remaining = oldest_seq
            truncated = False
        messages: list[dict] = []
        for item in rows:
            check_cancelled()
            try:
                value = json.loads(item["data_json"])
            except (TypeError, ValueError, UnicodeError):
                raise StoreError("本地聊天记录数据库结构不合法") from None
            if not isinstance(value, dict):
                raise StoreError("本地聊天记录数据库结构不合法")
            messages.append(value)
        avatar_index = _sender_avatar_index(conn, conv_uid, before_seq=before_seq) if messages else {}
        check_cancelled()
        return {
            "messages": messages,
            "total": total,
            "matched": matched,
            "truncated": truncated,
            "oldest_seq": oldest_seq,
            "remaining": remaining,
            "avatarIndex": avatar_index,
        }
    except StoreError:
        raise
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise StoreError("本地聊天记录数据库结构不合法") from None
    except sqlite3.Error:
        check_cancelled()
        raise StoreError("本地聊天记录数据库无法读取") from None
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass
