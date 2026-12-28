"""SQLite primary store for structured fan-group snapshots.

The old JSON snapshots remain as a one-time migration source and manual
rollback. New snapshots are written only here; avatars and downloadable Excel
files continue to use the existing directory owner. The schema keeps one row
per snapshot and one row per group so history can be queried without loading
whole JSON documents.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime
from pathlib import Path
import sqlite3

from toolbox import config_manager
from toolbox.convert_cache_store import config_readonly_session_probe

DB_NAME = "fan_groups.db"
MAX_JSON = 8 * 1024**2
MAX_HISTORY = 200
MAX_GROUPS = 1000
LABELS = {"douyin": "抖音", "weibo": "微博", "bilibili": "B站", "qqgroup": "QQ群"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    platform      TEXT NOT NULL,
    owner_id      TEXT NOT NULL,
    fetched_at    TEXT NOT NULL,
    recorded_ts   REAL NOT NULL,
    note          TEXT NOT NULL DEFAULT '',
    payload_hash  TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    UNIQUE (platform, owner_id, fetched_at, payload_hash)
);
CREATE INDEX IF NOT EXISTS idx_fan_snapshots_owner
    ON snapshots (platform, owner_id, recorded_ts DESC, id DESC);
CREATE TABLE IF NOT EXISTS groups (
    snapshot_id   INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    group_id      TEXT NOT NULL,
    name          TEXT NOT NULL DEFAULT '',
    group_no      TEXT NOT NULL DEFAULT '',
    owner_uid     TEXT NOT NULL DEFAULT '',
    member_count  INTEGER,
    member_limit  INTEGER,
    entry_limit   TEXT NOT NULL DEFAULT '',
    avatar        TEXT NOT NULL DEFAULT '',
    avatar_path   TEXT NOT NULL DEFAULT '',
    tags          TEXT NOT NULL DEFAULT '',
    notice        TEXT NOT NULL DEFAULT '',
    url           TEXT NOT NULL DEFAULT '',
    raw_json      TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (snapshot_id, group_id)
);
CREATE VIEW IF NOT EXISTS fan_group_rows AS
SELECT s.platform, s.owner_id, s.fetched_at, s.note, g.group_id, g.name,
       g.group_no, g.owner_uid, g.member_count, g.member_limit, g.entry_limit,
       g.avatar, g.avatar_path, g.tags, g.notice, g.url
FROM snapshots s JOIN groups g ON g.snapshot_id = s.id;
"""


def _category_dir(create: bool = False) -> Path:
    with config_manager.open_config_readonly_snapshot(config_readonly_session_probe) as document:
        raw = document.get("export_dir", "") if isinstance(document, dict) else ""
        root = Path(raw) if raw else config_manager.get_app_root() / "download"
        path = config_manager.export_category_path("fan_groups", root)
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def db_path(create: bool = False) -> Path:
    return _category_dir(create=create) / DB_NAME


def _connect(create: bool = True) -> sqlite3.Connection | None:
    path = db_path(create=create)
    if not create and not path.exists():
        return None
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.executescript(_SCHEMA)
    return conn


def _text(value, maximum=8192) -> str:
    if value is None:
        return ""
    if not isinstance(value, (str, int, float, bool)):
        raise ValueError("粉丝群归档字段无效")
    text = str(value)
    if len(text.encode("utf-8")) > maximum:
        raise ValueError("粉丝群归档字段超过预算")
    return text


def _group_row(group: dict, snapshot_id: int):
    if not isinstance(group, dict) or type(group.get("group_id")) is not str:
        raise ValueError("粉丝群归档条目无效")
    raw = group.get("raw")
    raw_json = json.dumps(raw, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")) if isinstance(raw, dict) else "{}"
    if len(raw_json.encode("utf-8")) > MAX_JSON:
        raise ValueError("粉丝群原文字段超过归档预算")
    return (snapshot_id, _text(group.get("group_id"), 128), _text(group.get("name")),
            _text(group.get("group_no")), _text(group.get("owner_uid")),
            group.get("member_count"), group.get("member_limit"),
            _text(group.get("entry_limit")), _text(group.get("avatar")),
            _text(group.get("avatar_path")), _text(group.get("tags")),
            _text(group.get("notice")), _text(group.get("url")), raw_json)


def _payload_hash(payload: dict) -> str:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      allow_nan=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def save_snapshot(platform: str, owner_id: str, payload: dict, *,
                  new_snapshot: bool = True) -> Path:
    """Insert a structured snapshot; same-time replacement is explicit."""
    if platform not in LABELS or type(owner_id) is not str or not owner_id:
        raise ValueError("粉丝群归档目标无效")
    if (not isinstance(payload, dict)
            or payload.get("platform") not in (None, platform)
            or payload.get("owner_id") not in (None, owner_id)):
        raise ValueError("粉丝群归档结构或归属无效")
    groups = payload.get("groups")
    fetched_at = payload.get("fetched_at")
    if (not isinstance(groups, list) or len(groups) > MAX_GROUPS
            or type(fetched_at) is not str or len(fetched_at) != 19):
        raise ValueError("粉丝群归档结构或时间无效")
    try:
        encoded_payload = json.dumps(payload, ensure_ascii=False, allow_nan=False,
                                     separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        raise ValueError("粉丝群归档内容无法序列化") from None
    if len(encoded_payload) > MAX_JSON:
        raise ValueError("粉丝群归档超过大小预算")
    try:
        recorded_ts = datetime.strptime(fetched_at, "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        raise ValueError("粉丝群归档时间无效") from None
    digest = _payload_hash(payload)
    conn = _connect(create=True)
    if conn is None:
        raise OSError("粉丝群归档数据库不可用")
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not new_snapshot:
            conn.execute("DELETE FROM snapshots WHERE platform=? AND owner_id=? AND fetched_at=?",
                         (platform, owner_id, fetched_at))
        cursor = conn.execute(
            "INSERT INTO snapshots (platform,owner_id,fetched_at,recorded_ts,note,"
            "payload_hash,created_at) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(platform,owner_id,fetched_at,payload_hash) DO NOTHING",
            (platform, owner_id, fetched_at, recorded_ts, _text(payload.get("note")),
             digest, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        if cursor.rowcount == 0:
            row = conn.execute(
                "SELECT id FROM snapshots WHERE platform=? AND owner_id=? AND fetched_at=? "
                "AND payload_hash=?", (platform, owner_id, fetched_at, digest)).fetchone()
            if row is None:
                raise ValueError("粉丝群归档写入后无法核实")
            snapshot_id = int(row["id"])
        else:
            snapshot_id = int(cursor.lastrowid)
        conn.execute("DELETE FROM groups WHERE snapshot_id=?", (snapshot_id,))
        conn.executemany(
            "INSERT INTO groups (snapshot_id,group_id,name,group_no,owner_uid,"
            "member_count,member_limit,entry_limit,avatar,avatar_path,tags,notice,url,raw_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_group_row(group, snapshot_id) for group in groups))
        conn.commit()
        return db_path()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _snapshot_payloads(conn: sqlite3.Connection, snapshots) -> list[dict]:
    """按小批次读取快照明细，保留快照顺序和空群组。"""
    payloads = []
    for start in range(0, len(snapshots), 8):
        chunk = snapshots[start:start + 8]
        by_id = {}
        for snapshot in chunk:
            payload = {"platform": snapshot["platform"],
                       "platform_label": LABELS.get(snapshot["platform"], snapshot["platform"]),
                       "owner_id": snapshot["owner_id"], "fetched_at": snapshot["fetched_at"],
                       "note": snapshot["note"], "groups": []}
            by_id[snapshot["id"]] = payload
            payloads.append(payload)
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
                "SELECT snapshot_id,group_id,name,group_no,owner_uid,member_count,member_limit,"
                "entry_limit,avatar,avatar_path,tags,notice,url,raw_json FROM groups "
                f"WHERE snapshot_id IN ({marks}) ORDER BY snapshot_id,group_id", tuple(by_id)):
            target = by_id[row["snapshot_id"]]
            try:
                raw = json.loads(row["raw_json"] or "{}")
            except ValueError:
                raw = {}
            target["groups"].append({
                "platform": target["platform"], "platform_label": LABELS.get(
                    target["platform"], target["platform"]),
                "group_id": row["group_id"], "name": row["name"], "group_no": row["group_no"],
                "owner_uid": row["owner_uid"], "member_count": row["member_count"],
                "member_limit": row["member_limit"], "entry_limit": row["entry_limit"],
                "avatar": row["avatar"], "avatar_path": row["avatar_path"],
                "tags": row["tags"], "notice": row["notice"], "url": row["url"],
                "raw": raw if isinstance(raw, dict) else {},
            })
    return payloads


def read_latest(platform: str, owner_id: str):
    if platform not in LABELS or type(owner_id) is not str or not owner_id:
        return None
    conn = _connect(create=False)
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT * FROM snapshots WHERE platform=? AND owner_id=? "
            "ORDER BY recorded_ts DESC, id DESC LIMIT 1", (platform, owner_id)).fetchone()
        return None if row is None else _snapshot_payloads(conn, [row])[0]
    finally:
        conn.close()


def read_latest_overall(platform: str | None = None):
    """读取最近一份快照；platform 为空时跨平台取最近一份。"""
    if platform is not None and platform not in LABELS:
        return None
    conn = _connect(create=False)
    if conn is None:
        return None
    try:
        sql = "SELECT * FROM snapshots"
        args = ()
        if platform is not None:
            sql += " WHERE platform=?"
            args = (platform,)
        sql += " ORDER BY recorded_ts DESC, id DESC LIMIT 1"
        row = conn.execute(sql, args).fetchone()
        return None if row is None else _snapshot_payloads(conn, [row])[0]
    finally:
        conn.close()


def read_history(platform: str, owner_id: str, *, limit: int = MAX_HISTORY) -> dict:
    if platform not in LABELS or type(owner_id) is not str or not owner_id:
        raise ValueError("粉丝群历史目标无效")
    limit = max(1, min(int(limit), MAX_HISTORY))
    conn = _connect(create=False)
    if conn is None:
        return {"snapshots": [], "truncated": False}
    try:
        rows = conn.execute(
            "SELECT * FROM snapshots WHERE platform=? AND owner_id=? "
            "ORDER BY recorded_ts DESC, id DESC LIMIT ?",
            (platform, owner_id, limit + 1)).fetchall()
        return {"snapshots": _snapshot_payloads(conn, rows[:limit]),
                "truncated": len(rows) > limit}
    finally:
        conn.close()


def import_json_snapshots(root=None, *, dry_run=True) -> dict:
    """Import legacy 快照_*.json / 最新.json files; source files stay untouched."""
    root = Path(root) if root is not None else _category_dir(create=False)
    report = {"dry_run": bool(dry_run), "files": 0, "snapshots": 0,
              "skipped": 0, "errors": []}
    if not root.is_dir():
        return report
    for platform, label in LABELS.items():
        platform_dir = root / label
        if not platform_dir.is_dir():
            continue
        for owner_dir in sorted(p for p in platform_dir.iterdir() if p.is_dir()):
            if owner_dir.is_symlink():
                continue
            owner_id = owner_dir.name
            for path in sorted(owner_dir.glob("快照_*.json")) + sorted(owner_dir.glob("最新.json")):
                if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_JSON:
                    report["skipped"] += 1
                    continue
                report["files"] += 1
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    if (not isinstance(payload, dict) or payload.get("platform") != platform
                            or payload.get("owner_id") != owner_id
                            or not isinstance(payload.get("groups"), list)):
                        raise ValueError("粉丝群旧快照结构或归属无效")
                    if dry_run:
                        report["snapshots"] += 1
                    else:
                        save_snapshot(platform, owner_id, payload)
                        report["snapshots"] += 1
                except Exception as exc:
                    report["skipped"] += 1
                    report["errors"].append({"file": str(path), "error": str(exc)[:200]})
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="导入旧版粉丝群 JSON 快照到 SQLite")
    parser.add_argument("--apply", action="store_true", help="写入数据库（默认仅 dry-run）")
    parser.add_argument("--root", default="", help="仅用于隔离测试的粉丝群导出目录")
    args = parser.parse_args(argv)
    report = import_json_snapshots(args.root or None, dry_run=not args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())