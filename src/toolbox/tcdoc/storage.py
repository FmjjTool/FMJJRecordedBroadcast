"""腾讯文档监控 · SQLite 存档。

三张 canonical 表，每个账户采集代仅容纳一个文档；旧根不自动归属或迁移：
- daily     : 每次采集追加一行（同一天多次采集保留多行），增量相对上一次采集
- snapshots : 每次采集的成功/失败明细（失败原因留档，便于回溯）
- browsers  : 已查看浏览人明细，按 (doc_key, uid) 增量 upsert

增量计算口径：daily 与该文档「上一次成功采集」比较；浏览人按 uid 首次出现 /
最近浏览时间变化识别新增与更新。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import storage_guard as guard

DAILY_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_key        TEXT NOT NULL,
    ts             TEXT NOT NULL,
    date           TEXT NOT NULL,
    views          INTEGER,
    members        INTEGER,
    readers        INTEGER,
    views_delta    INTEGER,
    members_delta  INTEGER
)
"""

SNAPSHOT_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_key    TEXT NOT NULL,
    ts         TEXT NOT NULL,
    views      INTEGER,
    members    INTEGER,
    readers    INTEGER,
    ok         INTEGER NOT NULL,
    message    TEXT
)
"""

BROWSER_SCHEMA = """
CREATE TABLE IF NOT EXISTS browsers (
    doc_key     TEXT NOT NULL,
    uid         TEXT NOT NULL,
    nick        TEXT,
    avatar      TEXT,
    uid_source  INTEGER,
    last_ts     INTEGER,
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    PRIMARY KEY (doc_key, uid)
);
CREATE INDEX IF NOT EXISTS idx_browsers_doc_ts ON browsers (doc_key, last_ts DESC);
"""


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _owner():
    from . import metrics_generations
    return metrics_generations


def _validate_read_schema(conn, doc_key, *, canonical=True):
    schema = DAILY_SCHEMA + ";" + SNAPSHOT_SCHEMA + ";" + BROWSER_SCHEMA
    if canonical:
        if (conn.execute("PRAGMA user_version").fetchone()[0] != 2
                or guard._layout(conn) != guard._template(schema)):
            raise guard.StorageSchemaError("指标数据库结构不受支持")
        for table in ("daily", "snapshots", "browsers"):
            if conn.execute("SELECT 1 FROM " + table + " WHERE doc_key IS NULL OR doc_key<>? LIMIT 1", (doc_key,)).fetchone():
                raise guard.StorageSchemaError("指标采集代包含其它文档记录")
        # Check SQLite storage classes and byte lengths inside SQL before any
        # row/blob/text is materialized in Python. Hash-valid envelopes are not
        # substitutes for the canonical owner's row validation.
        layouts = {
            "daily": (("doc_key", "ts", "date"), (), ("id",),
                      ("views", "members", "readers", "views_delta", "members_delta")),
            "snapshots": (("doc_key", "ts"), ("message",), ("id", "ok"),
                          ("views", "members", "readers")),
            "browsers": (("doc_key", "uid", "first_seen", "last_seen"), ("nick", "avatar"), (),
                         ("uid_source", "last_ts")),
        }
        text_limits = {"doc_key": 256, "ts": 19, "date": 10, "uid": 256,
                       "first_seen": 19, "last_seen": 19, "nick": 32760,
                       "avatar": 8192, "message": 32760}
        for table, (texts, nullable_texts, ints, nullable_ints) in layouts.items():
            terms = []
            for field in texts + nullable_texts:
                kinds = "('text','null')" if field in nullable_texts else "('text')"
                terms.append("typeof(" + field + ") NOT IN " + kinds)
                terms.append("length(CAST(" + field + " AS BLOB))>" + str(text_limits[field]))
            for field in ints + nullable_ints:
                kinds = "('integer','null')" if field in nullable_ints else "('integer')"
                terms.append("typeof(" + field + ") NOT IN " + kinds)
            if conn.execute("SELECT 1 FROM " + table + " WHERE " + " OR ".join(terms) + " LIMIT 1").fetchone():
                raise guard.StorageSchemaError("指标记录类型或单元格大小不受支持")
        for table in ("daily", "snapshots"):
            if conn.execute("SELECT 1 FROM " + table + " WHERE views<0 OR members<0 OR readers<0 LIMIT 1").fetchone():
                raise guard.StorageSchemaError("指标记录数值无效")
        if conn.execute("SELECT 1 FROM snapshots WHERE ok NOT IN (0,1) LIMIT 1").fetchone():
            raise guard.StorageSchemaError("指标采集状态无效")
        if conn.execute("SELECT 1 FROM browsers WHERE uid='' OR uid_source<0 OR last_ts<0 LIMIT 1").fetchone():
            raise guard.StorageSchemaError("浏览人标识或时间无效")
    else:
        # Explicit legacy reads recognize only known schema 2 layouts. They
        # never attribute/migrate/recompute this standalone multi-doc store.
        current, _, variants = _schemas()
        guard.validate_schema(conn, (current, *variants), 2)


def _schemas():
    current = DAILY_SCHEMA + ";" + SNAPSHOT_SCHEMA + ";" + BROWSER_SCHEMA
    legacy, variants = [], []
    for daily_old in (False, True):
        for snapshot_old in (False, True):
            daily = DAILY_SCHEMA.replace("    readers        INTEGER,", "") if daily_old else DAILY_SCHEMA
            snapshot = SNAPSHOT_SCHEMA.replace("    readers    INTEGER,", "") if snapshot_old else SNAPSHOT_SCHEMA
            base = daily + ";" + snapshot + ";"
            legacy.extend((base, base + BROWSER_SCHEMA))
            upgraded = base + BROWSER_SCHEMA
            if daily_old:
                upgraded += "ALTER TABLE daily ADD COLUMN readers INTEGER;"
            if snapshot_old:
                upgraded += "ALTER TABLE snapshots ADD COLUMN readers INTEGER;"
            variants.append(upgraded)
    return current, tuple(legacy), tuple(variants)


@contextmanager
def _connect(db_path, doc_key=None):
    owner = _owner()
    work = owner.writer_connection(db_path, doc_key)
    conn = None
    try:
        with work.context._scope.effect():
            conn = guard.connect(db_path, timeout=5.0)
            conn.row_factory = sqlite3.Row
            guard.configure(conn)
            owner.configure_connection(conn)
        yield conn
        work.check()
    except BaseException:
        if conn is not None:
            conn.rollback()
        work.check()
        raise
    finally:
        if conn is not None:
            conn.close()
        work.check()


def _sql(conn, statement, parameters=()):
    work = _owner()._workspace()
    with work.context._scope.effect():
        work.check()
        result = conn.execute(statement, parameters)
    work.check()
    return result


def init_db(db_path):
    """Initialize only a new sealed candidate; never migrate/adopt an old root."""
    work = _owner().writer_connection(db_path)
    with _connect(db_path) as conn:
        if guard._layout(conn):
            _validate_read_schema(conn, work.doc_key)
            return
        if _sql(conn, "PRAGMA user_version").fetchone()[0] != 0:
            raise guard.StorageSchemaError("指标数据库版本不受支持")
        _sql(conn, "PRAGMA journal_mode=WAL")
        _sql(conn, "BEGIN IMMEDIATE")
        for statement in _schemas()[0].split(";"):
            if statement.strip():
                work.check()
                _sql(conn, statement)
        _sql(conn, "PRAGMA user_version=2")
        _validate_read_schema(conn, work.doc_key)
        guard.commit(conn)
        checkpoint = _sql(conn, "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if checkpoint and checkpoint[0]:
            raise guard.StorageSchemaError("指标数据库检查点未完成")


def _append(conn, doc_key, ts, day, views, members, readers):
    # Preserve the original previous-row rule, including a previous None.
    prev = _sql(conn, "SELECT * FROM daily WHERE doc_key=? ORDER BY ts DESC,id DESC LIMIT 1", (doc_key,)).fetchone()
    vd = views - prev["views"] if prev and views is not None and prev["views"] is not None else None
    md = members - prev["members"] if prev and members is not None and prev["members"] is not None else None
    _owner()._number(vd, signed=True)
    _owner()._number(md, signed=True)
    _sql(conn, "INSERT INTO daily (doc_key,ts,date,views,members,readers,views_delta,members_delta) VALUES (?,?,?,?,?,?,?,?)",
                 (doc_key,ts,day,views,members,readers,vd,md))


def _browsers(conn, doc_key, rows, ts):
    added = updated = 0
    for row in rows:
        _owner()._workspace(doc_key).check()
        uid, last_ts = row["uid"], row["last_ts"]
        prev = _sql(conn, "SELECT last_ts FROM browsers WHERE doc_key=? AND uid=?", (doc_key,uid)).fetchone()
        if prev is None:
            _sql(conn, "INSERT INTO browsers (doc_key,uid,nick,avatar,uid_source,last_ts,first_seen,last_seen) VALUES (?,?,?,?,?,?,?,?)",
                         (doc_key,uid,row["nick"],row["avatar"],row["uid_source"],last_ts,ts,ts))
            added += 1
        else:
            if last_ts is not None and (prev["last_ts"] is None or last_ts > prev["last_ts"]):
                updated += 1
            _sql(conn, "UPDATE browsers SET nick=?,avatar=?,uid_source=?,last_ts=MAX(COALESCE(last_ts,0),COALESCE(?,0)),last_seen=? WHERE doc_key=? AND uid=?",
                         (row["nick"],row["avatar"],row["uid_source"],last_ts,ts,doc_key,uid))
    return {"added":added,"updated":updated,"total":len(rows)}

def _signed(value):
    if value is not None and (type(value) is not int or not -(2**63) <= value < 2**63):
        raise guard.StorageSchemaError("指标记录数值无效")


def save_sample_local(db_path, doc_key, sample, ts, day):
    """本机库（schema 2 旧布局）单事务写入：无账户分区、无主体证明要求。

    与 save_sample 使用同一 SQL 与同一增量规则，但不经过账户 workspace；
    任何 SQL/schema/额度错误整体回滚，不发布半条记录。
    """
    conn = None
    stats = {"added": 0, "updated": 0, "total": 0}
    try:
        conn = guard.connect(db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        guard.configure(conn)
        _validate_read_schema(conn, doc_key, canonical=False)
        conn.execute("BEGIN IMMEDIATE")
        if sample["ok"] and sample["browse_state"] in ("success", "partial"):
            added = updated = 0
            for row in sample["rows"]:
                uid, last_ts = row["uid"], row["last_ts"]
                prev = conn.execute("SELECT last_ts FROM browsers WHERE doc_key=? AND uid=?",
                                    (doc_key, uid)).fetchone()
                if prev is None:
                    conn.execute("INSERT INTO browsers (doc_key,uid,nick,avatar,uid_source,last_ts,"
                                 "first_seen,last_seen) VALUES (?,?,?,?,?,?,?,?)",
                                 (doc_key, uid, row["nick"], row["avatar"], row["uid_source"],
                                  last_ts, ts, ts))
                    added += 1
                else:
                    if last_ts is not None and (prev["last_ts"] is None or last_ts > prev["last_ts"]):
                        updated += 1
                    conn.execute("UPDATE browsers SET nick=?,avatar=?,uid_source=?,"
                                 "last_ts=MAX(COALESCE(last_ts,0),COALESCE(?,0)),last_seen=? "
                                 "WHERE doc_key=? AND uid=?",
                                 (row["nick"], row["avatar"], row["uid_source"], last_ts, ts, doc_key, uid))
            stats = {"added": added, "updated": updated, "total": len(sample["rows"])}
        note = (sample["source"] if sample["ok"] and sample["views"] is None
                and "未读取到浏览量" in sample["source"] else "")
        conn.execute("INSERT INTO snapshots (doc_key,ts,views,members,readers,ok,message) "
                     "VALUES (?,?,?,?,?,?,?)",
                     (doc_key, ts, sample["views"], sample["members"], sample["readers"],
                      int(sample["ok"]), note if sample["ok"] else sample["error"]))
        if sample["ok"]:
            prev = conn.execute("SELECT * FROM daily WHERE doc_key=? ORDER BY ts DESC,id DESC LIMIT 1",
                                (doc_key,)).fetchone()
            views, members = sample["views"], sample["members"]
            vd = views - prev["views"] if prev and views is not None and prev["views"] is not None else None
            md = members - prev["members"] if prev and members is not None and prev["members"] is not None else None
            _signed(vd)
            _signed(md)
            conn.execute("INSERT INTO daily (doc_key,ts,date,views,members,readers,"
                         "views_delta,members_delta) VALUES (?,?,?,?,?,?,?,?)",
                         (doc_key, ts, day, views, members, sample["readers"], vd, md))
        guard.commit(conn)
        checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if checkpoint and checkpoint[0]:
            raise guard.StorageSchemaError("指标数据库检查点未完成")
    except BaseException:
        if conn is not None:
            conn.rollback()
        raise
    finally:
        if conn is not None:
            conn.close()
    return stats



def save_sample(db_path, doc_key, sample, ts, day):
    """One IMMEDIATE transaction: browsers, snapshot and successful daily row."""
    _owner().writer_connection(db_path, doc_key)
    with _connect(db_path, doc_key) as conn:
        _validate_read_schema(conn, doc_key)
        _sql(conn, "BEGIN IMMEDIATE")
        stats = {"added":0,"updated":0,"total":0}
        # No write-data degradation: every SQL/schema/quota/identity error
        # rolls this entire private transaction back and prevents publication.
        if sample["ok"] and sample["browse_state"] in ("success", "partial"):
            stats = _browsers(conn, doc_key, sample["rows"], ts)
        note = sample["source"] if sample["ok"] and sample["views"] is None and "未读取到浏览量" in sample["source"] else ""
        _sql(conn, "INSERT INTO snapshots (doc_key,ts,views,members,readers,ok,message) VALUES (?,?,?,?,?,?,?)",
                     (doc_key,ts,sample["views"],sample["members"],sample["readers"],int(sample["ok"]),note if sample["ok"] else sample["error"]))
        if sample["ok"]:
            _append(conn, doc_key, ts, day, sample["views"],sample["members"],sample["readers"])
        guard.commit(conn)
        checkpoint = _sql(conn, "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if checkpoint and checkpoint[0]:
            raise guard.StorageSchemaError("指标数据库检查点未完成")
    return stats


def refresh_deltas(db_path, doc_key):
    """Recompute only a private candidate, retaining last non-None semantics."""
    with _connect(db_path, doc_key) as conn:
        _validate_read_schema(conn, doc_key)
        _sql(conn, "BEGIN IMMEDIATE")
        prev_views = prev_members = None
        cursor = _sql(conn, "SELECT id,views,members FROM daily WHERE doc_key=? ORDER BY ts,id", (doc_key,))
        count = _sql(conn, "SELECT COUNT(*) FROM daily WHERE doc_key=?", (doc_key,)).fetchone()[0]
        _preflight(count, 3)
        while True:
            rows = cursor.fetchmany(128)
            if not rows:
                break
            for row in rows:
                _owner()._workspace(doc_key).check()
                views,members = row["views"],row["members"]
                vd = views-prev_views if views is not None and prev_views is not None else None
                md = members-prev_members if members is not None and prev_members is not None else None
                _owner()._number(vd,signed=True)
                _owner()._number(md,signed=True)
                _sql(conn, "UPDATE daily SET views_delta=?,members_delta=? WHERE id=?", (vd,md,row["id"]))
                if views is not None:
                    prev_views=views
                if members is not None:
                    prev_members=members
        guard.commit(conn)
        checkpoint = _sql(conn, "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if checkpoint and checkpoint[0]:
            raise guard.StorageSchemaError("指标数据库检查点未完成")


def add_snapshot(db_path, doc_key, *args, **kwargs):
    _owner().writer_connection(db_path, doc_key)
    raise _owner()._error()


def append_daily(db_path, doc_key, *args, **kwargs):
    _owner().writer_connection(db_path, doc_key)
    raise _owner()._error()


def save_browsers(db_path, doc_key, *args, **kwargs):
    _owner().writer_connection(db_path, doc_key)
    raise _owner()._error()


def clear_doc(db_path, doc_key):
    raise _owner()._error()


def import_legacy(legacy_db_path, target_db):
    raise _owner()._error()


def _budget():
    from . import tables
    scope = _owner()._scope()
    return scope._render_budget, tables


def _preflight(count, columns):
    budget,tables = _budget()
    if (type(count) is not int or count < 0 or count > 1000000
            or count*columns > tables.MAX_RENDER_OPERATIONS-budget.operations):
        budget.reject()
    budget.check()


def _rows(cursor, count, columns):
    _preflight(count,columns)
    budget,_ = _budget()
    out=[]
    while True:
        chunk=cursor.fetchmany(128)
        if not chunk:
            break
        for row in chunk:
            if len(out)>=count:
                budget.reject()
            value=dict(row)
            for cell in value.values():
                budget.step()
                if type(cell) is str:
                    budget.charge(len(cell.encode("utf-8")))
                elif cell is not None:
                    _owner()._number(cell,signed=True,nullable=False)
            out.append(value)
    return out


def _limit(value, maximum, *, zero=False):
    if type(value) is not int or not (0 if zero else 1)<=value<=maximum:
        raise ValueError("指标分页参数无效")
    return value


def _page(conn,doc_key,kind,limit,offset):
    layouts={"daily":("ts DESC,id DESC",10),"snapshots":("id DESC",9),"browsers":("COALESCE(last_ts,0) DESC,uid",8)}
    if type(kind) is not str or kind not in layouts:
        raise ValueError("指标记录类型无效")
    _limit(limit,5000 if kind=="snapshots" else 2000,zero=True)
    _limit(offset,1000000,zero=True)
    order,columns=layouts[kind]
    total=conn.execute("SELECT COUNT(*) FROM "+kind+" WHERE doc_key=?",(doc_key,)).fetchone()[0]
    count=max(0,min(limit,total-offset))
    _preflight(count,columns)
    rows=_rows(conn.execute("SELECT * FROM "+kind+" WHERE doc_key=? ORDER BY "+order+" LIMIT ? OFFSET ?",(doc_key,limit,offset)),count,columns)
    return {"rows":rows,"total":int(total),"limit":limit,"offset":offset}


def read_page(doc_key,kind,*,view,limit=2000,offset=0,legacy_unbound=False,path=None):
    _limit(limit,5000 if kind=="snapshots" else 2000)
    if type(legacy_unbound) is not bool:
        raise guard.StorageSchemaError("指标读取模式无效")
    with _owner().reader(doc_key,view=view,legacy_unbound=legacy_unbound,path=path) as conn:
        return _page(conn,doc_key,kind,limit,offset)


def read_snapshot(doc_key,*,view,daily_limit=30,snapshot_limit=0,offset=0,legacy_unbound=False,path=None):
    if type(legacy_unbound) is not bool:
        raise guard.StorageSchemaError("指标读取模式无效")
    _limit(daily_limit,2000,zero=True)
    _limit(snapshot_limit,5000,zero=True)
    _limit(offset,1000000,zero=True)
    with _owner().reader(doc_key,view=view,legacy_unbound=legacy_unbound,path=path) as conn:
        daily=_page(conn,doc_key,"daily",daily_limit,offset)
        snapshots=_page(conn,doc_key,"snapshots",snapshot_limit,offset)
        latest_rows=_rows(conn.execute("SELECT * FROM daily WHERE doc_key=? ORDER BY ts DESC,id DESC LIMIT 1",(doc_key,)),1,10)
        last=conn.execute("SELECT MAX(ts) FROM daily WHERE doc_key=?",(doc_key,)).fetchone()[0] or ""
        browser=conn.execute("SELECT COUNT(*),MAX(last_seen) FROM browsers WHERE doc_key=?",(doc_key,)).fetchone()
        for value in (str(last),str(browser[1] or "")):
            _owner()._text(value,32760)
            _budget()[0].charge(len(value.encode("utf-8")))
        return {"latest":latest_rows[0] if latest_rows else None,"daily":daily["rows"],"snapshots":snapshots["rows"],
                "counts":{"daily":daily["total"],"snapshots":snapshots["total"],"daily_last":str(last)},
                "browser_stats":{"total":int(browser[0]),"last":str(browser[1] or "")}}


def _all(doc_key,kind,*,view=None,path=None,legacy_unbound=False,limit=None):
    orders={"daily":"ts,id","snapshots":"id DESC","browsers":"COALESCE(last_ts,0) DESC,uid"}
    columns={"daily":10,"snapshots":9,"browsers":8}
    with _owner().reader(doc_key,view=view,path=path,legacy_unbound=legacy_unbound) as conn:
        total=conn.execute("SELECT COUNT(*) FROM "+kind+" WHERE doc_key=?",(doc_key,)).fetchone()[0]
        count=total if limit is None else min(total,_limit(limit,5000))
        _preflight(count,columns[kind])
        statement="SELECT * FROM "+kind+" WHERE doc_key=? ORDER BY "+orders[kind]
        args=(doc_key,) if limit is None else (doc_key,limit)
        rows=_rows(conn.execute(statement+(" LIMIT ?" if limit is not None else ""),args),count,columns[kind])
        return rows[::-1] if kind=="snapshots" else rows


def all_daily(doc_key,*,view=None,path=None,legacy_unbound=False):
    return _all(doc_key,"daily",view=view,path=path,legacy_unbound=legacy_unbound)


def all_snapshots(doc_key,limit=5000,*,view=None,path=None,legacy_unbound=False):
    return _all(doc_key,"snapshots",view=view,path=path,legacy_unbound=legacy_unbound,limit=limit)


def all_browsers(doc_key,*,view=None,path=None,legacy_unbound=False):
    return _all(doc_key,"browsers",view=view,path=path,legacy_unbound=legacy_unbound)


def latest(doc_key,*,view=None,path=None,legacy_unbound=False):
    with _owner().reader(doc_key,view=view,path=path,legacy_unbound=legacy_unbound) as conn:
        cursor=conn.execute("SELECT * FROM daily WHERE doc_key=? ORDER BY ts DESC,id DESC LIMIT 1",(doc_key,))
        rows=_rows(cursor,1,10)
        return rows[0] if rows else None


def previous_entry(doc_key,*,view=None,path=None,legacy_unbound=False):
    return latest(doc_key,view=view,path=path,legacy_unbound=legacy_unbound)


def browser_stats(doc_key,*,view=None,path=None,legacy_unbound=False):
    with _owner().reader(doc_key,view=view,path=path,legacy_unbound=legacy_unbound) as conn:
        row=conn.execute("SELECT COUNT(*),MAX(last_seen) FROM browsers WHERE doc_key=?",(doc_key,)).fetchone()
        return int(row[0]),str(row[1] or "")


def doc_stats(doc_key,*,view=None,path=None,legacy_unbound=False):
    with _owner().reader(doc_key,view=view,path=path,legacy_unbound=legacy_unbound) as conn:
        row=conn.execute("SELECT COUNT(*),MAX(ts) FROM daily WHERE doc_key=?",(doc_key,)).fetchone()
        return int(row[0]),str(row[1] or "")


def report_snapshot(doc_key,*,view=None,path=None,legacy_unbound=False):
    """Three tables from one fixed read transaction, bounded before allocation."""
    with _owner().reader(doc_key,view=view,path=path,legacy_unbound=legacy_unbound) as conn:
        counts=[conn.execute("SELECT COUNT(*) FROM "+name+" WHERE doc_key=?",(doc_key,)).fetchone()[0] for name in ("daily","snapshots","browsers")]
        counts[1]=min(counts[1],5000)
        _preflight(sum(n*c for n,c in zip(counts,(10,9,8))),1)
        daily=_rows(conn.execute("SELECT * FROM daily WHERE doc_key=? ORDER BY ts,id",(doc_key,)),counts[0],10)
        snaps=_rows(conn.execute("SELECT * FROM snapshots WHERE doc_key=? ORDER BY id DESC LIMIT 5000",(doc_key,)),counts[1],9)[::-1]
        browsers=_rows(conn.execute("SELECT * FROM browsers WHERE doc_key=? ORDER BY COALESCE(last_ts,0) DESC,uid",(doc_key,)),counts[2],8)
        return daily,snaps,browsers
