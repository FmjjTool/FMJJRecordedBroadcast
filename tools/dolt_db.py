"""完整 Dolt（dolt sql-server）隔离迁移/版本控制/导出 CLI。

用法（在隔离 worktree 根或任意目录，指定本文件）：
    python tools/dolt_db.py init-config [--force]
    python tools/dolt_db.py start
    python tools/dolt_db.py migrate [--only REL ...] [--reset]
    python tools/dolt_db.py verify [--only REL ...]
    python tools/dolt_db.py status
    python tools/dolt_db.py commit -m "消息"
    python tools/dolt_db.py log [--db DB]
    python tools/dolt_db.py tag NAME
    python tools/dolt_db.py branches
    python tools/dolt_db.py reset REF [--hard]
    python tools/dolt_db.py export-sqlite --out OUTDIR [--only REL ...]
    python tools/dolt_db.py stop

迁移只读真实项目中的原始 SQLite（真实项目文件不做任何写入）；隔离 worktree 中
的 mapped 路径是占位文件，所有读写经 dolt_compat 指向 Dolt。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

TOOL_ROOT = Path(__file__).resolve().parents[1]
SRC = TOOL_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# 迁移/校验读取源 SQLite 时必须保持原生 sqlite3；即便外部设置了 FMJJ_DOLT_CONFIG，
# 也不让 toolbox/__init__ 自动安装兼容层（导出阶段会显式临时安装）。
os.environ["FMJJ_DOLT_NO_AUTO_INSTALL"] = "1"

from toolbox import dolt_ddl as D  # noqa: E402
from toolbox import dolt_runtime as rt  # noqa: E402


def _default_source_root() -> Path:
    override = os.environ.get("FMJJ_DOLT_SOURCE_ROOT", "").strip()
    if override:
        return Path(override)
    # 隔离 worktree（<repo>/_smoking/isolated/<name>）的迁移源默认为真实主仓库，
    # 正式位于主仓库时两者都是 TOOL_ROOT。
    if TOOL_ROOT.parent.name == "isolated" and TOOL_ROOT.parent.parent.name == "_smoking":
        return TOOL_ROOT.parent.parent.parent
    return TOOL_ROOT


REAL_ROOT = _default_source_root()

# (rel relative to project root, dolt database name)
DB_MANIFEST: list[tuple[str, str]] = [
    ("config/asset_image_vectors.db", "config_asset_image_vectors"),
    ("config/asset_index.db", "config_asset_index"),
    ("config/collected.db", "config_collected"),
    ("config/increment.db", "config_increment"),
    ("config/livestream_summary_history.db", "config_livestream_summary_history"),
    ("config/music_tag_history.db", "config_music_tag_history"),
    ("config/quark_backup.db", "config_quark_backup"),
    ("config/quiz/quiz.db", "config_quiz_quiz"),
    ("config/shopping_archive.db", "config_shopping_archive"),
    ("config/wechat_library.db", "config_wechat_library"),
    ("config/weibo_chaohua.db", "config_weibo_chaohua"),
    ("download/本地工具/聊天记录/bilibili/chat_export.db", "chat_bilibili"),
    ("download/本地工具/聊天记录/douyin/chat_export.db", "chat_douyin"),
    ("download/本地工具/聊天记录/taobao/chat_export.db", "chat_taobao"),
    ("download/本地工具/聊天记录/weibo/chat_export.db", "chat_weibo"),
    ("download/站点监控数据/访问统计.db", "site_visit_stats"),
    ("download/腾讯文档数据/members.db", "tcdoc_members"),
    ("download/腾讯文档数据/pages.db", "tcdoc_pages"),
    ("download/腾讯文档数据/revisions.db", "tcdoc_revisions"),
    ("download/腾讯文档数据/tcdoc.db", "tcdoc_main"),
    ("download/账号追踪/粉丝群/fan_groups.db", "fan_groups"),
    ("download/账号追踪/粉丝群/QQ群/qq_groups.db", "qq_groups"),
    ("download/账号追踪/网媒账号/账号历史.db", "tracker_web_accounts"),
    ("download/账号追踪/音乐账号/账号历史.db", "tracker_music_accounts"),
]

KEEP_STOCK = [
    "config/bili_upload.db",
    "config/image_sorter/cache.db",
    "download/本地资料站/mandisa-miniprogram-api/data/wxapi.db",
    "download/本地资料站/webwiki-api/data/tcdoc/tables.db",
    "download/本地资料站/webwiki-api/data/webwiki.db",
    "download/腾讯文档数据/tables.db",
]

DEFAULT_PORT = 14517


def default_dolt_exe() -> Path | None:
    override = os.environ.get("FMJJ_DOLT_EXE", "").strip()
    if override:
        return Path(override)
    for candidate in (
        TOOL_ROOT / "tools" / "dolt" / "dolt.exe",
        TOOL_ROOT / "tools" / "dolt" / "bin" / "dolt.exe",
        TOOL_ROOT / "runtime" / "dolt" / "dolt-windows-amd64" / "bin" / "dolt.exe",
    ):
        if candidate.is_file():
            return candidate
    return None


def _q(value: str) -> str:
    return '"' + str(value).replace('"', '""') + '"'


def _bq(value: str) -> str:
    return "`" + str(value).replace("`", "``") + "`"


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def config_path() -> Path:
    return TOOL_ROOT / "config" / "dolt_engine.json"


def load_cfg(force: bool = False):
    try:
        cfg = rt.load_config(force=force)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc
    if cfg is None or not cfg.enabled:
        raise SystemExit("未找到启用的 Dolt 配置，请先执行 init-config")
    return cfg


def write_config(force: bool = False, dolt_exe: Path | None = None) -> Path:
    path = config_path()
    if path.exists() and not force:
        raise SystemExit(f"配置已存在：{path}（使用 --force 覆盖）")
    exe = Path(dolt_exe) if dolt_exe is not None else default_dolt_exe()
    if exe is None:
        raise SystemExit("未找到 Dolt 可执行文件，请用 --dolt-exe 指定 dolt.exe 路径")
    if not exe.is_file():
        raise SystemExit(f"Dolt 可执行文件不存在：{exe}")
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "enabled": True,
        "root": str(TOOL_ROOT),
        "dolt_exe": str(exe),
        "data_dir": str(TOOL_ROOT / "dolt_data"),
        "host": "127.0.0.1",
        "port": DEFAULT_PORT,
        "user": "root",
        "password": "",
        "log_file": str(TOOL_ROOT / "dolt_server.log"),
        "pid_file": str(TOOL_ROOT / "dolt_server.pid"),
        "databases": [{"rel": rel, "db": db} for rel, db in DB_MANIFEST],
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    rt.load_config(force=True)
    return path


def _connect(cfg, db=None, autocommit=True):
    return rt.admin_connect(cfg, db=db, autocommit=autocommit, foreign_keys=0)


def _exec(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.rowcount


def _fetchall_sqlite(path: Path, sql: str, params=()):
    uri = path.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _source_meta(path: Path) -> dict:
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        master = [dict(r) for r in conn.execute(
            "SELECT rowid, type, name, tbl_name, rootpage, sql FROM sqlite_master ORDER BY rowid"
        )]
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = []
        views = []
        indexes = []
        for row in master:
            typ = row["type"]
            name = row["name"]
            if typ == "table":
                tinfo = [list(r) for r in conn.execute(f"PRAGMA table_info({_q(name)})")]
                txinfo = [list(r) for r in conn.execute(f"PRAGMA table_xinfo({_q(name)})")]
                ilist = [list(r) for r in conn.execute(f"PRAGMA index_list({_q(name)})")]
                iinfo = {}
                for idx in ilist:
                    iname = idx[1]
                    iinfo[iname] = [list(r) for r in conn.execute(f"PRAGMA index_info({_q(iname)})")]
                count = conn.execute(f"SELECT COUNT(*) FROM {_q(name)}").fetchone()[0]
                tables.append({
                    "name": name, "sql": row["sql"], "rootpage": row["rootpage"],
                    "table_info": tinfo, "table_xinfo": txinfo,
                    "index_list": ilist, "index_info": iinfo, "count": count,
                })
            elif typ == "view":
                views.append({"name": name, "sql": row["sql"], "rootpage": row["rootpage"]})
            elif typ == "index":
                indexes.append({"name": name, "tbl_name": row["tbl_name"], "sql": row["sql"],
                                "rootpage": row["rootpage"]})
        return {"master": master, "user_version": user_version, "tables": tables,
                "views": views, "indexes": indexes}
    finally:
        conn.close()


def _table_columns(meta_table: dict) -> list[str]:
    return [row[1] for row in meta_table["table_info"]]


def _text_max_lengths(path: Path, table: str, tdef, indexed_cols: set[tuple[str, str]]) -> dict:
    result = {}
    cat_by_lower = {}
    for col in tdef.columns:
        cat_by_lower[col.name.lower()] = D.sqlite_type_category(col.raw_type or "")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        for col in tdef.columns:
            key = (table.lower(), col.name.lower())
            if key not in indexed_cols and not col.pk and not col.unique:
                continue
            if cat_by_lower.get(col.name.lower()) != "text":
                continue
            try:
                row = conn.execute(
                    f"SELECT MAX(LENGTH(CAST({_q(col.name)} AS TEXT))) FROM {_q(table)}"
                ).fetchone()
                maxlen = int(row[0] or 0)
            except Exception:
                maxlen = 0
            if maxlen > 0:
                result[key] = maxlen
    finally:
        conn.close()
    return result


def _infer_untyped(path: Path, table: str, tdef) -> dict[tuple[str, str], str]:
    result = {}
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        for col in tdef.columns:
            if (col.raw_type or "").strip():
                continue
            try:
                rows = conn.execute(
                    f"SELECT DISTINCT typeof({_q(col.name)}) FROM {_q(table)} "
                    f"WHERE {_q(col.name)} IS NOT NULL LIMIT 8"
                ).fetchall()
                kinds = [r[0] for r in rows if r and r[0]]
            except Exception:
                kinds = []
            if not kinds:
                inferred = "text"
            elif kinds == ["integer"] or all(k == "integer" for k in kinds):
                inferred = "integer"
            elif all(k in ("integer", "real") for k in kinds):
                inferred = "real"
            elif all(k == "blob" for k in kinds):
                inferred = "blob"
            else:
                inferred = "text"
            result[(table.lower(), col.name.lower())] = inferred
    finally:
        conn.close()
    return result


def _table_order(tables: list[dict], parsed: dict[str, object]) -> list[dict]:
    by_lower = {t["name"].lower(): t for t in tables}
    output: list[dict] = []
    done: set[str] = set()
    visiting: set[str] = set()

    def visit(name: str):
        low = name.lower()
        if low in done:
            return
        if low in visiting:
            return
        visiting.add(low)
        tdef = parsed.get(low)
        if tdef is not None:
            for fk in tdef.fks:
                ref = (fk.get("ref_table") or "").lower()
                if ref and ref in by_lower:
                    visit(ref)
        visiting.discard(low)
        done.add(low)
        output.append(by_lower[low])

    for table in tables:
        visit(table["name"])
    return output


def _internal_sql(name: str) -> str:
    if name == "__sqlite_master":
        return (f"CREATE TABLE IF NOT EXISTS `{name}` (`__id` BIGINT AUTO_INCREMENT PRIMARY KEY, "
                "`type` VARCHAR(32) NOT NULL, `name` VARCHAR(255) NOT NULL, "
                "`tbl_name` VARCHAR(255) DEFAULT '', `rootpage` BIGINT DEFAULT 0, `sql` LONGTEXT)")
    return f"CREATE TABLE IF NOT EXISTS `{name}` (`k` VARCHAR(255) PRIMARY KEY, `v` LONGTEXT)"


def _insert_rows(conn, table: str, columns: list[str], rows, batch: int = 1000):
    if not rows:
        return 0
    cols = ",".join(_bq(c) for c in columns)
    marks = ",".join(["%s"] * len(columns))
    sql = f"INSERT INTO {_bq(table)} ({cols}) VALUES ({marks})"
    total = 0
    with conn.cursor() as cur:
        for i in range(0, len(rows), batch):
            chunk = rows[i:i + batch]
            cur.executemany(sql, chunk)
            total += len(chunk)
    return total


def migrate_one(cfg, rel: str, db_name: str, *, reset: bool = False) -> dict:
    src = REAL_ROOT / rel
    if not src.is_file():
        raise RuntimeError(f"源库不存在：{src}")
    started = time.time()
    meta = _source_meta(src)
    tables = meta["tables"]
    # 解析所有表
    parsed: dict[str, object] = {}
    for t in tables:
        if t["name"].startswith("sqlite_"):
            continue
        if t["sql"] is None:
            raise RuntimeError(f"{rel}: 表 {t['name']} 无 CREATE SQL")
        tdef = D.parse_create_table(t["sql"])
        parsed[t["name"].lower()] = tdef
    table_defs = {k: v for k, v in parsed.items()}

    # 管理库与重建
    admin = _connect(cfg, db=None)
    try:
        exists = False
        with admin.cursor() as cur:
            cur.execute("SHOW DATABASES")
            exists = any(_bq(row[0]) == _bq(db_name) for row in cur.fetchall())
        if exists and reset:
            _exec(admin, f"DROP DATABASE {_bq(db_name)}")
            exists = False
        if not exists:
            _exec(admin, f"CREATE DATABASE {_bq(db_name)} COLLATE utf8mb4_0900_bin")
    finally:
        admin.close()

    conn = _connect(cfg, db=db_name, autocommit=True)
    try:
        # 使用单事务导入：先关闭 autocommit，最后 DOLT_COMMIT 形成一个初始提交
        conn.autocommit(False)
        _exec(conn, _internal_sql("__sqlite_master"))
        _exec(conn, _internal_sql("__sqlite_meta"))
        # 物理表 DDL
        created_tables = set()
        for t in _table_order(tables, parsed):
            name = t["name"]
            if name.startswith("sqlite_"):
                continue
            tdef = parsed[name.lower()]
            key = (name.lower(),)
            indexed_cols: set[tuple[str, str]] = set()
            for idx in meta["indexes"]:
                if (idx["tbl_name"] or "").lower() != name.lower() or not idx["sql"]:
                    continue
                try:
                    pidx = D.parse_create_index(idx["sql"])
                except Exception as exc:
                    raise RuntimeError(f"{rel}: 解析索引 {idx['name']} 失败：{exc}") from exc
                for part in pidx.get("parts") or []:
                    col = part.get("column")
                    if col and not part.get("is_expression"):
                        indexed_cols.add((name.lower(), col.lower()))
            hidden = rt.needs_hidden_rowid(rel, name)
            max_lengths = _text_max_lengths(src, name, tdef, indexed_cols)
            inferred = _infer_untyped(src, name, tdef)
            try:
                ddl, info = D.build_mysql_create(
                    tdef, indexed_columns=indexed_cols, max_lengths=max_lengths,
                    inferred_types=inferred, hidden_rowid=hidden,
                    known_tables=set(parsed.keys()) | {"sqlite_sequence"}, table_defs=table_defs,
                )
            except Exception as exc:
                raise RuntimeError(f"{rel}: 生成表 {name} DDL 失败：{exc}") from exc
            try:
                _exec(conn, ddl)
            except Exception as exc:
                raise RuntimeError(f"{rel}: 创建表 {name} 失败：{exc}\nDDL:\n{ddl}") from exc
            created_tables.add(name.lower())

        # 全量精确复制 sqlite_master（保持源 rowid 顺序，含自动索引/视图/sqlite_sequence）
        for r in meta["master"]:
            _exec(conn, "INSERT INTO `__sqlite_master` (`type`,`name`,`tbl_name`,`rootpage`,`sql`) "
                        "VALUES (%s,%s,%s,%s,%s)",
                  (r["type"], r["name"], r["tbl_name"], r["rootpage"], r["sql"]))
        # sqlite_sequence 物理表（仅当源库存在）
        seq_table = next((t for t in tables if t["name"] == "sqlite_sequence"), None)
        if seq_table is not None:
            _exec(conn, "CREATE TABLE `sqlite_sequence` (`name` LONGTEXT, `seq` BIGINT)")

        # 显式索引
        for idx in meta["indexes"]:
            if not idx["sql"]:
                continue
            tbl = idx["tbl_name"]
            if tbl.lower() not in created_tables:
                continue
            try:
                pidx = D.parse_create_index(idx["sql"])
            except Exception as exc:
                raise RuntimeError(f"{rel}: 解析索引 {idx['name']} 失败：{exc}") from exc
            tinfo = next(t["table_info"] for t in tables if t["name"].lower() == tbl.lower())
            mtypes = _mysql_types_cache.get((rel, tbl.lower()), {})
            if not mtypes:
                raise RuntimeError(f"{rel}: 缺少表 {tbl} 的类型缓存")
            try:
                built = D.build_mysql_index(pidx, table_info=tinfo, mysql_types=mtypes)
                _exec(conn, built["mysql_sql"])
            except Exception as exc:
                raise RuntimeError(f"{rel}: 创建索引 {idx['name']} 失败：{exc}") from exc

        # 视图
        view_sqls = []
        for v in meta["views"]:
            try:
                translated = _translate_view_sql(v["sql"])
            except Exception as exc:
                raise RuntimeError(f"{rel}: 转换视图 {v['name']} 失败：{exc}") from exc
            try:
                _exec(conn, translated)
            except Exception as exc:
                raise RuntimeError(f"{rel}: 创建视图 {v['name']} 失败：{exc}\nSQL:\n{translated}") from exc
            view_sqls.append((v["name"], translated))

        # 元数据 + 数据
        rowid_map = {}
        for t in tables:
            name = t["name"]
            tl = name.lower()
            _exec(conn, "REPLACE INTO `__sqlite_meta` (`k`,`v`) VALUES (%s,%s)",
                  (f"table_info:{tl}", _json(t["table_info"])))
            _exec(conn, "REPLACE INTO `__sqlite_meta` (`k`,`v`) VALUES (%s,%s)",
                  (f"table_xinfo:{tl}", _json(t["table_xinfo"])))
            _exec(conn, "REPLACE INTO `__sqlite_meta` (`k`,`v`) VALUES (%s,%s)",
                  (f"index_list:{tl}", _json(t["index_list"])))
            for iname, rows in (t["index_info"] or {}).items():
                _exec(conn, "REPLACE INTO `__sqlite_meta` (`k`,`v`) VALUES (%s,%s)",
                      (f"index_info:{iname}", _json(rows)))
            if name.startswith("sqlite_"):
                # sqlite_sequence 物理表：原样复制 name/seq
                if name == "sqlite_sequence":
                    sconn = sqlite3.connect(src.as_uri() + "?mode=ro", uri=True, timeout=10)
                    try:
                        srows = [list(r) for r in sconn.execute("SELECT name, seq FROM sqlite_sequence")]
                    finally:
                        sconn.close()
                    _exec(conn, "DELETE FROM `sqlite_sequence`")
                    _insert_rows(conn, "sqlite_sequence", ["name", "seq"], srows)
                continue
            tdef = parsed[tl]
            hidden = rt.needs_hidden_rowid(rel, name)
            inferred = _infer_untyped(src, name, tdef)
            bmeta = D.build_sqlite_metadata(tdef, inferred_types=inferred, hidden_rowid=hidden)
            _exec(conn, "REPLACE INTO `__sqlite_meta` (`k`,`v`) VALUES (%s,%s)",
                  (f"inferred:{tl}", _json(bmeta["inferred_types"])))
            mtypes = _mysql_types_cache.get((rel, tl), {})
            if not mtypes:
                raise RuntimeError(f"{rel}: 缺少表 {name} mysql_types")
            _exec(conn, "REPLACE INTO `__sqlite_meta` (`k`,`v`) VALUES (%s,%s)",
                  (f"mysql_types:{tl}", _json(mtypes)))
            if hidden:
                rowid_map[tl] = "__dolt_rowid"
            elif bmeta["rowid_map"].get(tl):
                rowid_map[tl] = bmeta["rowid_map"][tl]

            cols = _table_columns(t)
            select_cols = [_q(c) for c in cols]
            if hidden:
                select_cols = ["rowid"] + select_cols
                target_cols = ["__dolt_rowid"] + cols
            else:
                target_cols = cols
            sc = sqlite3.connect(src.as_uri() + "?mode=ro", uri=True, timeout=30)
            try:
                sc.text_factory = str
                cur = sc.execute(f"SELECT {','.join(select_cols)} FROM {_q(name)} ORDER BY rowid")
                batch = []
                total = 0
                while True:
                    chunk = cur.fetchmany(1000)
                    if not chunk:
                        break
                    for row in chunk:
                        batch.append(list(row))
                    if len(batch) >= 2000:
                        total += _insert_rows(conn, name, target_cols, batch)
                        batch = []
                if batch:
                    total += _insert_rows(conn, name, target_cols, batch)
                if total != t["count"]:
                    raise RuntimeError(f"{rel}: 表 {name} 迁移行数不一致 {total} != {t['count']}")
            finally:
                sc.close()

        if rowid_map:
            _exec(conn, "REPLACE INTO `__sqlite_meta` (`k`,`v`) VALUES (%s,%s)",
                  ("rowid_map", _json(rowid_map)))
        _exec(conn, "REPLACE INTO `__sqlite_meta` (`k`,`v`) VALUES (%s,%s)",
              ("user_version", str(meta["user_version"])))

        # 单次提交为一个初始 Dolt 版本
        msg = f"migrate {rel} from sqlite ({len(tables)} tables)"
        try:
            with conn.cursor() as cur:
                cur.execute("CALL DOLT_ADD('-A')")
                cur.fetchall()
                cur.execute("CALL DOLT_COMMIT('-m', %s)", (msg,))
                cur.fetchall()
        except Exception:
            conn.commit()
        elapsed = round(time.time() - started, 2)
        return {"rel": rel, "db": db_name, "tables": len([t for t in tables if not t['name'].startswith('sqlite_')]),
                "rows": sum(t["count"] for t in tables if not t["name"].startswith("sqlite_")),
                "seconds": elapsed}
    finally:
        try:
            conn.autocommit(True)
        except Exception:
            pass
        conn.close()


_mysql_types_cache: dict[tuple[str, str], dict[str, str]] = {}
_translated_views: dict[str, str] = {}


def _translate_view_sql(sql: str) -> str:
    from toolbox import dolt_compat as C
    return C.translate_create_view_sql(sql)


def prepare_one(rel: str, db_name: str) -> tuple[dict, dict]:
    """解析+计算 DDL 与 mysql_types，供 migrate_one 使用（缓存）。"""
    src = REAL_ROOT / rel
    meta = _source_meta(src)
    tables = [t for t in meta["tables"] if not t["name"].startswith("sqlite_")]
    parsed = {t["name"].lower(): D.parse_create_table(t["sql"]) for t in tables}
    # 将索引列集合纳入创建表，确保 text 索引列使用 VARCHAR
    result = {}
    for t in tables:
        name = t["name"]
        tdef = parsed[name.lower()]
        indexed_cols = set()
        for idx in meta["indexes"]:
            if (idx["tbl_name"] or "").lower() != name.lower() or not idx["sql"]:
                continue
            pidx = D.parse_create_index(idx["sql"])
            for part in pidx.get("parts") or []:
                col = part.get("column")
                if col and not part.get("is_expression"):
                    indexed_cols.add((name.lower(), col.lower()))
        hidden = rt.needs_hidden_rowid(rel, name)
        max_lengths = _text_max_lengths(src, name, tdef, indexed_cols)
        inferred = _infer_untyped(src, name, tdef)
        ddl, info = D.build_mysql_create(
            tdef, indexed_columns=indexed_cols, max_lengths=max_lengths,
            inferred_types=inferred, hidden_rowid=hidden,
            known_tables=set(parsed.keys()) | {"sqlite_sequence"}, table_defs=parsed,
        )
        result[name.lower()] = {"ddl": ddl, "info": info, "tdef": tdef}
    return meta, result


def migrate(cfg, only: list[str] | None = None, reset: bool = False) -> list[dict]:
    global _mysql_types_cache
    results = []
    entries = [(rel, db) for rel, db in DB_MANIFEST if not only or rel in only]
    for rel, db in entries:
        print(f"[migrate] {rel} -> {db} ...", flush=True)
        meta, prepared = prepare_one(rel, db)
        _mysql_types_cache = {(rel, tl): v["info"]["mysql_types"] for tl, v in prepared.items()}
        res = migrate_one(cfg, rel, db, reset=reset)
        results.append(res)
        print(f"[ok] {rel}: {res['tables']} tables / {res['rows']} rows / {res['seconds']}s", flush=True)
    return results


def verify(cfg, only: list[str] | None = None) -> list[dict]:
    entries = [(rel, db) for rel, db in DB_MANIFEST if not only or rel in only]
    output = []
    for rel, db in entries:
        src = REAL_ROOT / rel
        smeta = _source_meta(src)
        conn = _connect(cfg, db=db)
        try:
            # master rows compare
            with conn.cursor() as cur:
                cur.execute("SELECT `type`,`name`,`tbl_name`,`rootpage`,`sql` FROM `__sqlite_master` ORDER BY `__id`")
                dm = [list(r) for r in cur.fetchall()]
            sm = [[r["type"], r["name"], r["tbl_name"], r["rootpage"], r["sql"]] for r in smeta["master"]]
            # remove possibly duplicate master insertion (we filtered by tbl_name or table)
            ok_master = dm == sm
            row_counts = {}
            with conn.cursor() as cur:
                cur.execute("SELECT `k`,`v` FROM `__sqlite_meta` WHERE `k` IN ('user_version','rowid_map')")
                metas = {str(k): v for k, v in cur.fetchall()}
                for t in smeta["tables"]:
                    name = t["name"]
                    if name.startswith("sqlite_"):
                        cur.execute(f"SELECT COUNT(*) FROM {_bq(name)}")
                        dcount = cur.fetchone()[0]
                    else:
                        cur.execute(f"SELECT COUNT(*) FROM {_bq(name)}")
                        dcount = cur.fetchone()[0]
                    row_counts[name] = dcount - t["count"]
            ok_rows = all(v == 0 for v in row_counts.values())
            ok_user_version = str(metas.get("user_version")) == str(smeta["user_version"])
            item = {"rel": rel, "db": db, "master_ok": ok_master, "rows_ok": ok_rows,
                    "user_version_ok": ok_user_version,
                    "master_counts": [len(sm), len(dm)],
                    "row_diffs": {k: v for k, v in row_counts.items() if v}}
            output.append(item)
            print(f"[verify] {rel}: master={ok_master} rows={ok_rows} version={ok_user_version} "
                  f"{'' if ok_master else f'src={len(sm)} dolt={len(dm)}'} {item['row_diffs'] or ''}", flush=True)
        finally:
            conn.close()
    return output


def export_sqlite(cfg, out_dir: Path, only: list[str] | None = None):
    """用兼容层把各 Dolt 库导出为原生 SQLite 文件（用于离线备份/回滚演练）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    entries = [(rel, db) for rel, db in DB_MANIFEST if not only or rel in only]
    results = []
    for rel, db in entries:
        target = out_dir / (Path(rel).stem + "_" + db + ".sqlite")
        result = _export_via_compat(cfg, rel, target)
        results.append(result)
        print(f"[export] {rel} -> {target} ({target.stat().st_size} bytes)", flush=True)
    return results


def _export_via_compat(cfg, rel: str, target: Path) -> dict:
    from toolbox import dolt_compat as C
    # 仅本进程临时安装兼容层，通过占位路径连接 mapped DB，再 backup 到目标原生 SQLite。
    if not C.install():
        raise RuntimeError("Dolt 兼容层未安装成功，拒绝导出占位文件")
    path = TOOL_ROOT / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(b"")
    conn = sqlite3.connect(str(path), timeout=5)
    try:
        dst = sqlite3.connect(str(target))
        try:
            conn.backup(dst)
        finally:
            dst.close()
    finally:
        conn.close()
    return {"rel": rel, "target": str(target), "size": target.stat().st_size}


def _each_db_conn(cfg, with_db=True):
    for rel, db in DB_MANIFEST:
        yield rel, db


def dolt_call(cfg, db: str, sql: str, params=None):
    conn = _connect(cfg, db=db)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            try:
                rows = cur.fetchall()
            except Exception:
                rows = []
            cols = [d[0] for d in (cur.description or [])]
            return cols, rows
    finally:
        conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init-config")
    p.add_argument("--force", action="store_true")
    p.add_argument("--dolt-exe", default=None, help="dolt.exe 路径；省略时从环境变量 FMJJ_DOLT_EXE 或常用目录查找")
    sub.add_parser("start")
    sub.add_parser("stop")
    p = sub.add_parser("migrate")
    p.add_argument("--only", action="append", default=[])
    p.add_argument("--reset", action="store_true")
    p = sub.add_parser("verify")
    p.add_argument("--only", action="append", default=[])
    sub.add_parser("status")
    p = sub.add_parser("commit")
    p.add_argument("-m", "--message", required=True)
    p = sub.add_parser("log")
    p.add_argument("--db", default=None)
    p = sub.add_parser("tag")
    p.add_argument("name")
    p = sub.add_parser("branches")
    p = sub.add_parser("reset")
    p.add_argument("ref")
    p.add_argument("--hard", action="store_true")
    p.add_argument("--db", action="append", default=[], help="只重置指定 Dolt 库，可重复；省略则遍历全部库")
    p = sub.add_parser("export-sqlite")
    p.add_argument("--out", required=True)
    p.add_argument("--only", action="append", default=[])

    args = parser.parse_args(argv)
    if args.cmd == "init-config":
        p = write_config(args.force, Path(args.dolt_exe) if args.dolt_exe else None)
        print(f"config written: {p}")
        return 0
    cfg = load_cfg()
    if args.cmd == "start":
        # 维护命令显式常驻：不绑定本进程 Job，退出不自动关闭；由 stop 子命令停止。
        # 软件主程序启动时会把无主服务清掉并改由主程序持有。
        rt.ensure_server(cfg, persistent=True)
        print(json.dumps(rt.status(cfg), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "stop":
        print("stopped" if rt.stop_server(cfg) else "no server/pid")
        return 0
    if args.cmd == "status":
        print(json.dumps(rt.status(cfg), ensure_ascii=False, indent=2))
        if rt.server_responding(cfg):
            for rel, db in DB_MANIFEST:
                try:
                    cols, rows = dolt_call(cfg, db, "SELECT * FROM dolt_status")
                    print(f"{db}: {len(rows)} uncommitted")
                except Exception as exc:
                    print(f"{db}: ERR {exc}")
        return 0
    if args.cmd == "migrate":
        rt.ensure_server(cfg)
        results = migrate(cfg, only=args.only or None, reset=args.reset)
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "verify":
        rt.ensure_server(cfg)
        results = verify(cfg, only=args.only or None)
        print(json.dumps([r for r in results if not (r["master_ok"] and r["rows_ok"] and r["user_version_ok"])],
                         ensure_ascii=False, indent=2) or "all ok")
        return 0 if all(r["master_ok"] and r["rows_ok"] and r["user_version_ok"] for r in results) else 1
    if args.cmd == "commit":
        rt.ensure_server(cfg)
        for rel, db in DB_MANIFEST:
            conn = _connect(cfg, db=db)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT * FROM dolt_status")
                    dirty = cur.fetchall()
                if dirty:
                    with conn.cursor() as cur:
                        cur.execute("CALL DOLT_ADD('-A')")
                        cur.fetchall()
                        cur.execute("CALL DOLT_COMMIT('-m', %s)", (args.message,))
                        cur.fetchall()
                    print(f"{db}: committed {len(dirty)} changes")
                else:
                    print(f"{db}: clean")
            finally:
                conn.close()
        return 0
    if args.cmd == "log":
        rt.ensure_server(cfg)
        entries = [(rel, db) for rel, db in DB_MANIFEST if not args.db or db == args.db]
        for rel, db in entries:
            cols, rows = dolt_call(cfg, db, "SELECT commit_hash, message, date FROM dolt_log LIMIT 5")
            print(f"== {db} ==")
            for row in rows:
                print("  ", row[0][:10], str(row[2])[:19], str(row[1])[:100])
        return 0
    if args.cmd == "tag":
        rt.ensure_server(cfg)
        for rel, db in DB_MANIFEST:
            cols, rows = dolt_call(cfg, db, "CALL DOLT_TAG(%s)", (args.name,))
            print(f"{db}: tag {args.name}")
        return 0
    if args.cmd == "branches":
        rt.ensure_server(cfg)
        for rel, db in DB_MANIFEST:
            cols, rows = dolt_call(cfg, db, "SELECT name, commit_hash FROM dolt_branches")
            print(f"{db}: " + ", ".join(f"{r[0]}@{str(r[1])[:8]}" for r in rows))
        return 0
    if args.cmd == "reset":
        rt.ensure_server(cfg)
        known = {db for _rel, db in DB_MANIFEST}
        unknown = [db for db in args.db if db not in known]
        if unknown:
            print("未知 Dolt 库：" + ", ".join(unknown))
            return 2
        targets = [(rel, db) for rel, db in DB_MANIFEST if not args.db or db in args.db]
        failed = []
        for rel, db in targets:
            try:
                if args.hard:
                    dolt_call(cfg, db, "CALL DOLT_RESET('--hard', %s)", (args.ref,))
                else:
                    dolt_call(cfg, db, "CALL DOLT_RESET(%s)", (args.ref,))
                print(f"{db}: reset {args.ref}")
            except Exception as exc:
                failed.append(db)
                print(f"{db}: reset failed: {exc}")
        return 1 if failed else 0
    if args.cmd == "export-sqlite":
        rt.ensure_server(cfg)
        results = export_sqlite(cfg, Path(args.out), only=args.only or None)
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())