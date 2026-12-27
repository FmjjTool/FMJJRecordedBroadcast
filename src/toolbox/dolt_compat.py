"""sqlite3 → Dolt/MySQL 兼容层（仅隔离 Dolt 引擎启用）。

通过 monkeypatch 标准库 sqlite3.connect/Connection/Row，把隔离配置中登记的
SQLite 数据库路径路由到 Dolt 服务端；未登记路径继续走原生 SQLite。
元数据表：
  __sqlite_master (__id, type, name, tbl_name, rootpage, sql)
  __sqlite_meta   (k, v)
"""
from __future__ import annotations

import json
import os
import re
import sqlite3 as _sqlite3
import tempfile
from typing import Any

from . import dolt_ddl as D
from . import dolt_runtime as rt
from . import dolt_sql as S

_NATIVE_MODULE = _sqlite3
_NATIVE_CONNECT = _sqlite3.connect
_NATIVE_CONNECTION = _sqlite3.Connection
_INSTALLED = False
_INTERNAL_MASTER = "__sqlite_master"
_INTERNAL_META = "__sqlite_meta"


class _NotSupported(Exception):
    pass


# ---------------------------------------------------------------------------
# 原生 sqlite3 错误类型引用（安装前保存，安装后模块属性不变）
# ---------------------------------------------------------------------------
_OperationalError = _sqlite3.OperationalError
_IntegrityError = _sqlite3.IntegrityError
_ProgrammingError = _sqlite3.ProgrammingError
_InterfaceError = _sqlite3.InterfaceError
_NotSupportedError = _sqlite3.NotSupportedError
_DatabaseError = _sqlite3.DatabaseError
_InternalError = _sqlite3.InternalError
_DataError = _sqlite3.DataError


def _map_mysql_error(exc: Exception) -> Exception:
    try:
        import pymysql
        code = None
        args = getattr(exc, "args", ())
        if args and isinstance(args[0], int):
            code = args[0]
        msg = str(args[1]) if len(args) > 1 else str(exc)
        if isinstance(exc, pymysql.err.IntegrityError) or code in (1022, 1048, 1062, 1169, 1216, 1217, 1364, 1451, 1452, 3819, 4025):
            return _IntegrityError(code, msg)
        if code == 1062:
            return _IntegrityError(code, msg)
        if code in (1064, 1054, 1146, 1050, 1051, 1091, 1142, 1227, 1044, 1045, 1292, 1366, 1406, 1172, 1265):
            if code == 1146:
                return _OperationalError("no such table: " + msg)
            if code == 1054:
                return _OperationalError("no such column: " + msg)
            return _OperationalError(code, msg)
        if isinstance(exc, pymysql.err.ProgrammingError):
            return _ProgrammingError(code, msg)
        if isinstance(exc, pymysql.err.OperationalError):
            return _OperationalError(code, msg)
        if isinstance(exc, pymysql.err.InterfaceError):
            return _InterfaceError(code, msg)
        if isinstance(exc, Exception):
            return _DatabaseError(code, msg)
    except Exception:
        pass
    return exc


def _split_table_names_from_drop(tokens: list[S.Tok]) -> tuple[list[str], bool]:
    words = [t for t in tokens if t.kind not in ("ws", "comment")]
    # tokens: DROP TABLE [IF EXISTS] name [, name...]
    idx = 0
    if_exists = False
    while idx < len(words):
        t = words[idx]
        if t.kind == "word" and t.text.upper() == "DROP":
            idx += 1
            continue
        break
    if idx < len(words) and words[idx].kind == "word" and words[idx].text.upper() == "TABLE":
        idx += 1
    if idx + 2 < len(words) and words[idx].kind == "word" and words[idx].text.upper() == "IF" \
            and words[idx + 1].kind == "word" and words[idx + 1].text.upper() == "EXISTS":
        if_exists = True
        idx += 3
    names: list[str] = []
    # parse comma separated identifiers with optional schema
    i = idx
    while i < len(words):
        t = words[i]
        if t.kind in ("word", "backtick", "dquote", "bracket"):
            name = S.unquote_ident(t)
            i += 1
            if i < len(words) and words[i].kind == "punct" and words[i].text == ".":
                i += 1
                if i < len(words):
                    name = S.unquote_ident(words[i])
                    i += 1
            names.append(name)
            continue
        i += 1
    return names, if_exists


def _split_create_index_if_not_exists_text(original_sql: str) -> str:
    return original_sql


# ---------------------------------------------------------------------------
# Row 兼容
# ---------------------------------------------------------------------------
class Row:
    __slots__ = ("_names", "_values", "_index")

    def __init__(self, cursor_or_names, row_or_values=()):
        if hasattr(cursor_or_names, "description"):
            desc = cursor_or_names.description or []
            names = [str(d[0]) for d in desc]
            values = tuple(row_or_values)
        elif isinstance(cursor_or_names, (list, tuple)):
            names = [str(x) for x in cursor_or_names]
            values = tuple(row_or_values)
        else:
            raise TypeError("Row 需要 cursor 或列名序列")
        object.__setattr__(self, "_names", names)
        object.__setattr__(self, "_values", values)
        index = {}
        for i, n in enumerate(names):
            if n not in index:
                index[n] = i
        object.__setattr__(self, "_index", index)

    @classmethod
    def _make(cls, names: list[str], values: tuple) -> "Row":
        return cls(names, values)

    def keys(self) -> list[str]:
        return list(self._names)

    def __getitem__(self, key):
        if isinstance(key, str):
            i = self._index.get(key)
            if i is None:
                raise IndexError("No item with that key")
            return self._values[i]
        if isinstance(key, (int, slice)):
            return self._values[key]
        raise TypeError("Row indices must be integers, slices, or strings")

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __contains__(self, key):
        if isinstance(key, str):
            return key in self._index
        return key in self._values

    def __repr__(self):
        return f"Row({self._values!r})"

    def __eq__(self, other):
        if isinstance(other, Row):
            return self._values == other._values and self._names == other._names
        if isinstance(other, tuple):
            return self._values == other
        return NotImplemented

    def __hash__(self):
        return hash(self._values)


# ---------------------------------------------------------------------------
# 值转换
# ---------------------------------------------------------------------------
def _to_sqlite_value(value):
    if value is None or isinstance(value, (int, float, str, bytes)):
        return value
    if isinstance(value, memoryview):
        return bytes(value)
    if isinstance(value, bytearray):
        return bytes(value)
    try:
        import decimal
        if isinstance(value, decimal.Decimal):
            if value.is_finite() and value == value.to_integral_value():
                return int(value)
            return float(value)
    except Exception:
        pass
    try:
        import datetime
        if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
            return value.isoformat(sep=" ") if isinstance(value, datetime.datetime) else value.isoformat()
        if isinstance(value, datetime.timedelta):
            return str(value)
    except Exception:
        pass
    return value


def _to_mysql_value(value):
    if value is None or isinstance(value, (int, float, str, bytes)):
        return value
    if isinstance(value, memoryview):
        return bytes(value)
    if isinstance(value, bytearray):
        return bytes(value)
    try:
        import decimal
        if isinstance(value, decimal.Decimal):
            if value.is_finite() and value == value.to_integral_value():
                return int(value)
            return float(value)
    except Exception:
        pass
    try:
        import datetime
        if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
            return value.isoformat(sep=" ") if isinstance(value, datetime.datetime) else value.isoformat()
    except Exception:
        pass
    return value


def _is_delete_all_sql(tokens: list[S.Tok]) -> str | None:
    sig = [t for t in tokens if t.kind not in ("ws", "comment")]
    if len(sig) == 2 and sig[0].kind == "word" and sig[0].text.upper() == "DELETE" \
            and sig[1].kind == "word" and sig[1].text.upper() == "FROM":
        return None
    if len(sig) >= 3 and sig[0].kind == "word" and sig[0].text.upper() == "DELETE" \
            and sig[1].kind == "word" and sig[1].text.upper() == "FROM":
        if any(t.kind == "word" and t.text.upper() == "WHERE" for t in sig[2:]):
            return None
        # 仅允许单个标识符作为表名
        name_tokens = sig[2:]
        if len(name_tokens) == 1 and name_tokens[0].kind in ("word", "backtick", "dquote", "bracket"):
            return S.unquote_ident(name_tokens[0])
    return None


def _is_truncate_sql(tokens: list[S.Tok]) -> str | None:
    sig = [t for t in tokens if t.kind not in ("ws", "comment")]
    if len(sig) == 2 and sig[0].kind == "word" and sig[0].text.upper() == "TRUNCATE" \
            and sig[1].kind == "word" and sig[1].text.upper() == "TABLE":
        return None
    if len(sig) == 3 and sig[0].kind == "word" and sig[0].text.upper() == "TRUNCATE" \
            and sig[1].kind == "word" and sig[1].text.upper() == "TABLE" \
            and sig[2].kind in ("word", "backtick", "dquote", "bracket"):
        return S.unquote_ident(sig[2])
    return None


def _classify(tokens: list[S.Tok]) -> str:
    sig = [t for t in tokens if t.kind not in ("ws", "comment")]
    if not sig:
        return "EMPTY"
    first = sig[0].text.upper() if sig[0].kind == "word" else sig[0].text.upper()
    if first == "WITH":
        # CTE 开头的 SELECT / DML
        for t in sig:
            if t.kind == "word" and t.text.upper() in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                return t.text.upper()
        return "SELECT"
    if first == "CREATE":
        for t in sig[1:]:
            if t.kind == "word" and t.text.upper() in ("TABLE", "INDEX", "VIEW", "TRIGGER", "VIRTUAL"):
                return "CREATE_" + t.text.upper()
        return "CREATE"
    if first == "DROP":
        for t in sig[1:]:
            if t.kind == "word" and t.text.upper() in ("TABLE", "INDEX", "VIEW", "TRIGGER"):
                return "DROP_" + t.text.upper()
        return "DROP"
    if first == "ALTER":
        return "ALTER"
    if first == "PRAGMA":
        return "PRAGMA"
    if first in ("BEGIN", "START"):
        return "BEGIN"
    if first in ("COMMIT", "END"):
        return "COMMIT"
    if first == "ROLLBACK":
        if any(t.kind == "word" and t.text.upper() == "TO" for t in sig[1:3]):
            return "ROLLBACK_TO"
        return "ROLLBACK"
    if first == "SAVEPOINT":
        return "SAVEPOINT"
    if first == "RELEASE":
        return "RELEASE"
    if first in ("VACUUM", "ANALYZE", "REINDEX"):
        return "NOOP"
    if first == "ATTACH":
        return "ATTACH"
    if first == "DETACH":
        return "DETACH"
    return first


def _is_dml_keyword(kw: str) -> bool:
    return kw in ("INSERT", "UPDATE", "DELETE", "REPLACE")


class _SavepointStack:
    def __init__(self):
        self.names: list[str] = []


class _ConnectionMeta(type):
    def __instancecheck__(cls, obj):
        if issubclass(type(obj), _NATIVE_CONNECTION):
            return True
        return type.__instancecheck__(cls, obj)

    def __subclasscheck__(cls, sub):
        if isinstance(sub, type) and issubclass(sub, _NATIVE_CONNECTION):
            return True
        return type.__subclasscheck__(cls, sub)


class Connection(metaclass=_ConnectionMeta):
    def __init__(self, entry: rt.DatabaseEntry, *, timeout: float = 5.0, isolation_level="",
                 cfg=None):
        self.entry = entry
        self._cfg = cfg or rt.load_config()
        if self._cfg is None:
            raise _OperationalError("Dolt 隔离配置不存在")
        self._closed = False
        self._timeout = timeout
        self._isolation_level = "" if isolation_level is None else isolation_level
        self._autocommit_mode = isolation_level is None
        self._in_tx = False
        self._explicit_tx = False
        self._savepoints: list[str] = []
        self._ddl_depth = 0
        self._script_index_hints: list[set[tuple[str, str]]] = []
        self._progress_handler = None
        self._progress_n = 100
        self._authorizer = None
        self._functions: dict[str, Any] = {}
        self._limits: dict[int, int] = {}
        self.total_changes = 0
        self._local_offset = rt.local_offset_seconds()
        self._foreign_keys = 0
        self._query_only = 0
        self._settings: dict[str, Any] = {
            "trusted_schema": 0,
            "journal_mode": "delete",
            "synchronous": 2,
            "busy_timeout": 5000,
            "temp_store": 0,
            "cache_size": -2000,
            "cache_spill": 1,
            "wal_autocheckpoint": 1000,
            "page_size": 4096,
            "max_page_count": 1073741823,
            "recursive_triggers": 0,
            "reverse_unordered_selects": 0,
            "cell_size_check": 0,
            "ignore_check_constraints": 0,
            "defer_foreign_keys": 0,
            "case_sensitive_like": 0,
            "read_uncommitted": 0,
            "automatic_index": 1,
            "secure_delete": 0,
            "legacy_file_format": 0,
            "encoding": "UTF-8",
            "application_id": 0,
            "schema_version": 0,
        }
        try:
            import pymysql
        except Exception as exc:  # pragma: no cover
            raise _OperationalError(f"缺少 PyMySQL：{exc}") from exc
        self._pymysql = pymysql
        self._raw = rt.admin_connect(self._cfg, db=entry.db, autocommit=True, foreign_keys=0)
        self.row_factory = None
        self.text_factory = str
        self.detect_types = 0
        self._meta_loaded = False
        self._meta: dict[str, str] = {}
        self._rowid_map: dict[str, str] = {}
        self._inferred: dict[str, dict[str, str]] = {}
        self._mysql_types: dict[str, dict[str, str]] = {}
        self._table_info: dict[str, list[list]] = {}
        self._index_list: dict[str, list[list]] = {}
        self._index_info: dict[str, list[list]] = {}
        self._meta_exists = False
        self._check_meta_exists()

    # ---- 基础属性 -----------------------------------------------------
    @property
    def isolation_level(self):
        return None if self._autocommit_mode else self._isolation_level

    @isolation_level.setter
    def isolation_level(self, value):
        if value is None:
            self._autocommit_mode = True
        else:
            if value not in ("", "DEFERRED", "IMMEDIATE", "EXCLUSIVE"):
                raise _ProgrammingError("isolation_level must be one of '', 'DEFERRED', 'IMMEDIATE', 'EXCLUSIVE' or None")
            self._autocommit_mode = False
            self._isolation_level = value

    @property
    def in_transaction(self) -> bool:
        return bool(self._in_tx)

    @property
    def local_offset(self) -> int:
        return self._local_offset

    def _ensure_open(self):
        if self._closed:
            raise _ProgrammingError("Cannot operate on a closed database.")

    def _raw_cursor(self):
        return self._raw.cursor()

    def _raw_exec(self, sql: str, args=None):
        cur = self._raw.cursor()
        try:
            if args is None:
                cur.execute(sql)
            else:
                cur.execute(sql, args)
            return cur
        except Exception:
            try:
                cur.close()
            except Exception:
                pass
            raise

    def _raw_query(self, sql: str, args=None):
        cur = None
        try:
            cur = self._raw.cursor()
            if args is None:
                cur.execute(sql)
            else:
                cur.execute(sql, args)
            return cur.fetchall()
        finally:
            if cur is not None:
                try:
                    cur.close()
                except Exception:
                    pass

    # ---- 元数据 -------------------------------------------------------
    def _check_meta_exists(self):
        try:
            rows = self._raw_query(
                "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",
                (_INTERNAL_META,),
            )
            exists = bool(rows and rows[0][0])
            rows2 = self._raw_query(
                "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",
                (_INTERNAL_MASTER,),
            )
            self._meta_exists = bool(exists and rows2 and rows2[0][0])
        except Exception:
            self._meta_exists = False
            return
        if not self._meta_exists:
            return
        try:
            self._load_meta()
        except Exception:
            self._meta_loaded = False

    def _ensure_internal_tables(self):
        cur = self._raw.cursor()
        try:
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS `{_INTERNAL_MASTER}` ("
                "`__id` BIGINT AUTO_INCREMENT PRIMARY KEY, "
                "`type` VARCHAR(32) NOT NULL, `name` VARCHAR(255) NOT NULL, "
                "`tbl_name` VARCHAR(255) DEFAULT '', `rootpage` BIGINT DEFAULT 0, `sql` LONGTEXT)"
            )
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS `{_INTERNAL_META}` ("
                "`k` VARCHAR(255) PRIMARY KEY, `v` LONGTEXT)"
            )
        finally:
            try:
                cur.close()
            except Exception:
                pass
        self._meta_exists = True

    def _load_meta(self):
        try:
            rows = self._raw_query(f"SELECT `k`,`v` FROM `{_INTERNAL_META}`")
        except Exception:
            self._ensure_internal_tables()
            rows = self._raw_query(f"SELECT `k`,`v` FROM `{_INTERNAL_META}`")
        self._meta = {str(k): (None if v is None else str(v)) for k, v in rows}
        self._inferred = {}
        self._mysql_types = {}
        self._table_info = {}
        self._index_list = {}
        self._index_info = {}
        self._rowid_map = {}
        try:
            self._rowid_map = json.loads(self._meta.get("rowid_map") or "{}")
        except Exception:
            self._rowid_map = {}
        for k, v in self._meta.items():
            if k.startswith("inferred:"):
                try:
                    self._inferred[k.split(":", 1)[1].lower()] = json.loads(v or "{}")
                except Exception:
                    pass
            elif k.startswith("mysql_types:"):
                try:
                    self._mysql_types[k.split(":", 1)[1].lower()] = json.loads(v or "{}")
                except Exception:
                    pass
            elif k.startswith("table_info:"):
                try:
                    self._table_info[k.split(":", 1)[1].lower()] = json.loads(v or "[]")
                except Exception:
                    pass
            elif k.startswith("index_list:"):
                try:
                    self._index_list[k.split(":", 1)[1].lower()] = json.loads(v or "[]")
                except Exception:
                    pass
            elif k.startswith("index_info:"):
                self._index_info[k.split(":", 1)[1]] = json.loads(v or "[]") if v else []
        self._meta_loaded = True

    def _ensure_meta_loaded(self):
        if not self._meta_loaded:
            if not self._meta_exists:
                self._ensure_internal_tables()
            self._load_meta()

    def _reload_meta(self):
        self._meta_loaded = False
        self._meta_exists = True
        self._load_meta()

    def _meta_get(self, key: str, default=None):
        self._ensure_meta_loaded()
        return self._meta.get(key, default)

    def _meta_set_raw(self, key: str, value: str | None):
        if value is None:
            self._raw_exec(f"DELETE FROM `{_INTERNAL_META}` WHERE `k`=%s", (key,))
            self._meta.pop(key, None)
        else:
            self._raw_exec(f"REPLACE INTO `{_INTERNAL_META}` (`k`,`v`) VALUES (%s,%s)", (key, value))
            self._meta[key] = value

    def _meta_set(self, key: str, value: str | None):
        self._ensure_meta_loaded()
        self._meta_set_raw(key, value)

    def _get_table_info(self, table: str) -> list[list]:
        self._ensure_meta_loaded()
        return self._table_info.get(str(table).lower(), [])

    def _get_index_list(self, table: str) -> list[list]:
        self._ensure_meta_loaded()
        return self._index_list.get(str(table).lower(), [])

    def _get_mysql_types(self, table: str) -> dict[str, str]:
        self._ensure_meta_loaded()
        return dict(self._mysql_types.get(str(table).lower(), {}))

    # ---- dolt_sql context --------------------------------------------
    def get_column_type(self, table: str | None, column: str) -> str | None:
        self._ensure_meta_loaded()
        col = str(column).lower()
        if table:
            t = str(table).lower()
            mp = self._inferred.get(t)
            if mp and col in mp:
                return mp[col]
            # 退化：从 table_info 推断
            for row in self._table_info.get(t, []):
                if str(row[1]).lower() == col:
                    return D.sqlite_type_category(str(row[2] or ""), mp.get(col) if mp else None)
        for t, mp in self._inferred.items():
            if col in mp:
                return mp[col]
        for t, rows in self._table_info.items():
            for row in rows:
                if str(row[1]).lower() == col:
                    return D.sqlite_type_category(str(row[2] or ""), None)
        return None

    def get_rowid_target(self, table: str) -> str | None:
        self._ensure_meta_loaded()
        t = str(table).lower()
        if t in self._rowid_map:
            return self._rowid_map[t]
        rows = self._table_info.get(t)
        if rows:
            pks = [r for r in rows if int(r[5] or 0) > 0]
            if len(pks) == 1 and str(pks[0][2] or "").strip().upper() == "INTEGER":
                return str(pks[0][1])
        return None

    # ---- 事务 --------------------------------------------------------
    def _start_tx_sql(self):
        return "START TRANSACTION"

    def _begin(self, explicit: bool = False):
        if self._in_tx:
            raise _OperationalError("cannot start a transaction within a transaction")
        self._raw_exec(self._start_tx_sql())
        self._in_tx = True
        self._explicit_tx = explicit

    def _ensure_implicit_tx(self, kw: str):
        if kw in ("INSERT", "UPDATE", "DELETE", "REPLACE"):
            if self._autocommit_mode:
                return
            if not self._in_tx:
                self._begin(explicit=False)

    def commit(self):
        self._ensure_open()
        if self._in_tx:
            try:
                self._raw_exec("COMMIT")
            finally:
                self._in_tx = False
                self._explicit_tx = False
                self._savepoints = []
        else:
            # 没有显式事务时，确保之前自动提交模式已落盘
            try:
                self._raw.commit()
            except Exception:
                pass

    def rollback(self):
        self._ensure_open()
        if self._in_tx:
            try:
                self._raw_exec("ROLLBACK")
            finally:
                self._in_tx = False
                self._explicit_tx = False
                self._savepoints = []
        else:
            try:
                self._raw.rollback()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

    # ---- 连接 API ----------------------------------------------------
    def cursor(self, factory=None):
        self._ensure_open()
        return DoltCursor(self)

    def execute(self, sql, parameters=None):
        cur = self.cursor()
        return cur.execute(sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        cur = self.cursor()
        return cur.executemany(sql, seq_of_parameters)

    def executescript(self, sql_script):
        self._ensure_open()
        if self._in_tx:
            self.commit()
        statements = S.split_statements(sql_script)
        hints: set[tuple[str, str]] = set()
        for stmt in statements:
            try:
                toks = S.tokenize(stmt)
                kw = _classify(toks)
                if kw == "CREATE_INDEX":
                    idx = D.parse_create_index(stmt)
                    for part in idx.get("parts") or []:
                        if part.get("column"):
                            hints.add((idx["table"].lower(), part["column"].lower()))
            except Exception:
                continue
        self._script_index_hints.append(hints)
        try:
            for stmt in statements:
                if not stmt.strip():
                    continue
                if _classify(S.tokenize(stmt)) == "PRAGMA":
                    cur = self.cursor()
                    try:
                        cur.execute(stmt)
                    finally:
                        cur.close()
                    continue
                cur = self.cursor()
                try:
                    cur._execute_internal(stmt, None, script_mode=True)
                finally:
                    cur.close()
        finally:
            self._script_index_hints.pop()
        return self

    def close(self):
        if self._closed:
            return
        try:
            if self._in_tx:
                try:
                    self._raw_exec("ROLLBACK")
                except Exception:
                    pass
        finally:
            self._in_tx = False
            self._closed = True
            try:
                self._raw.close()
            except Exception:
                pass

    def interrupt(self):
        pass

    def enable_load_extension(self, enabled):
        if enabled:
            raise _NotSupportedError("Dolt 兼容层不支持加载扩展")

    def load_extension(self, path, *args):
        raise _NotSupportedError("Dolt 兼容层不支持加载扩展")

    def create_function(self, name, num_params, func, *, deterministic=False):
        self._functions[str(name).lower()] = func

    def create_aggregate(self, name, num_params, aggregate_class):
        pass

    def create_collation(self, name, callable_):
        pass

    def set_progress_handler(self, handler, n):
        self._progress_handler = handler
        self._progress_n = n

    def set_authorizer(self, callback):
        self._authorizer = callback

    def set_trace_callback(self, callback):
        pass

    def setlimit(self, category, value):
        if value < 0:
            raise _ProgrammingError("limit must be non-negative")
        self._limits[int(category)] = int(value)

    def getlimit(self, category):
        return self._limits.get(int(category), 2147483646)

    @property
    def row_factory(self):
        return self._row_factory

    @row_factory.setter
    def row_factory(self, value):
        self._row_factory = value

    def _convert_row(self, cursor, values):
        vals = tuple(_to_sqlite_value(v) for v in values)
        rf = self._row_factory
        if rf is None:
            return vals
        if rf is Row or (isinstance(rf, type) and issubclass(rf, Row)):
            names = cursor._column_names()
            return Row._make(names, vals)
        try:
            return rf(cursor, vals)
        except Exception:
            return rf(cursor, vals)

    def _call_progress(self):
        handler = self._progress_handler
        if handler is None:
            return
        try:
            rc = handler()
        except Exception:
            rc = 0
        if rc:
            raise _OperationalError("interrupted")

    # ---- 序列化/备份 -------------------------------------------------
    def serialize(self, *, name="main"):
        self._ensure_open()
        fd, tmp = tempfile.mkstemp(prefix="dolt_serialize_", suffix=".db")
        os.close(fd)
        try:
            native = _NATIVE_CONNECT(tmp)
            try:
                self._export_to_sqlite(native)
            finally:
                native.close()
            with open(tmp, "rb") as fh:
                return fh.read()
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def deserialize(self, data, /, *, name="main"):
        raise _NotSupportedError("Dolt 兼容层不支持 deserialize，请使用迁移/回退工具")

    def backup(self, target, *, pages=-1, progress=None, name="main", sleep=0.250):
        self._ensure_open()
        self._export_to_sqlite(target, progress=progress)

    def iterdump(self):
        raise _NotSupportedError("Dolt 兼容层不支持 iterdump")

    def _export_to_sqlite(self, target, progress=None):
        # target 必须是原生 sqlite3.Connection（未映射路径）
        raw_cur = self._raw.cursor()
        try:
            try:
                master = raw_cur.execute(
                    f"SELECT `type`,`name`,`tbl_name`,`sql` FROM `{_INTERNAL_MASTER}` ORDER BY `__id`"
                )
                master_rows = list(raw_cur.fetchall())
            except Exception:
                master_rows = []
            # 清理目标库对象
            try:
                target.execute("PRAGMA foreign_keys=OFF")
            except Exception:
                pass
            try:
                existing = target.execute(
                    "SELECT type, name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
                for t, n in reversed(existing):
                    q = '"' + str(n).replace('"', '""') + '"'
                    try:
                        if t == "view":
                            target.execute(f"DROP VIEW IF EXISTS {q}")
                        else:
                            target.execute(f"DROP TABLE IF EXISTS {q}")
                    except Exception:
                        pass
            except Exception:
                pass
            # 1) 表
            table_rows = [r for r in master_rows if str(r[0]) == "table" and r[3] and not str(r[1]).startswith("sqlite_")]
            for r in table_rows:
                sql = str(r[3]).rstrip().rstrip(";")
                try:
                    target.execute(sql)
                except Exception as exc:
                    raise _OperationalError(f"导出 SQLite 表结构失败 {r[1]}: {exc}") from exc
            # 2) 索引
            index_rows = [r for r in master_rows if str(r[0]) == "index" and r[3] and not str(r[1]).startswith("sqlite_")]
            for r in index_rows:
                sql = str(r[3]).rstrip().rstrip(";")
                try:
                    target.execute(sql)
                except Exception:
                    # 视图/部分索引依赖可能已在前面；忽略失败不影响数据
                    pass
            # 3) 视图
            view_rows = [r for r in master_rows if str(r[0]) == "view" and r[3]]
            for r in view_rows:
                sql = str(r[3]).rstrip().rstrip(";")
                try:
                    target.execute(sql)
                except Exception:
                    pass
            # 4) 数据
            total_tables = len(table_rows)
            for ti, r in enumerate(table_rows):
                tname = str(r[1])
                tinfo = self._get_table_info(tname)
                cols = [str(x[1]) for x in tinfo]
                if not cols:
                    continue
                col_sql = ", ".join('"' + c.replace('"', '""') + '"' for c in cols)
                cur = self._raw.cursor()
                try:
                    cur.execute(f"SELECT {', '.join('`' + c.replace('`', '``') + '`' for c in cols)} FROM `{tname.replace('`', '``')}`")
                    insert_sql = (
                        f"INSERT INTO \"{tname.replace(chr(34), chr(34) * 2)}\" ({col_sql}) VALUES ("
                        + ", ".join("?" for _ in cols) + ")"
                    )
                    while True:
                        batch = cur.fetchmany(256)
                        if not batch:
                            break
                        rows = [tuple(_to_sqlite_value(v) for v in row) for row in batch]
                        target.executemany(insert_sql, rows)
                        if progress is not None:
                            try:
                                rc = progress(0, total_tables - ti, total_tables)
                            except Exception:
                                rc = 0
                            if rc:
                                raise _OperationalError("backup aborted")
                finally:
                    try:
                        cur.close()
                    except Exception:
                        pass
            target.commit()
            # user_version 同步
            uv = self._meta.get("user_version")
            if uv is not None:
                try:
                    target.execute(f"PRAGMA user_version = {int(uv)}")
                except Exception:
                    pass
            try:
                target.commit()
            except Exception:
                pass
        finally:
            try:
                raw_cur.close()
            except Exception:
                pass

    # ---- PRAGMA ------------------------------------------------------
    def _pragma_value_text(self, tokens: list[S.Tok]) -> str:
        sig = [t for t in tokens if t.kind not in ("ws", "comment")]
        if not sig:
            return ""
        if len(sig) == 1:
            t = sig[0]
            if t.kind in ("string", "dquote"):
                return str(t.value if t.value is not None else t.text[1:-1])
            if t.kind == "number":
                return t.text
            if t.kind == "word":
                return t.text
            return S.unquote_ident(t)
        return S.render(tokens).strip()

    def _execute_pragma(self, cursor: DoltCursor, tokens: list[S.Tok]):
        self._ensure_open()
        sig_idx = [i for i, t in enumerate(tokens) if t.kind not in ("ws", "comment")]
        # PRAGMA 后可能带 schema 前缀 main.xxx
        pos = 1
        if pos >= len(sig_idx):
            return
        # 解析名称
        name_tok = tokens[sig_idx[pos]]
        name = S.unquote_ident(name_tok) if name_tok.kind != "word" else name_tok.text
        pos += 1
        if pos < len(sig_idx) and tokens[sig_idx[pos]].kind == "punct" and tokens[sig_idx[pos]].text == ".":
            pos += 1
            if pos < len(sig_idx):
                name_tok = tokens[sig_idx[pos]]
                name = S.unquote_ident(name_tok) if name_tok.kind != "word" else name_tok.text
                pos += 1
        pname = name.lower()
        has_assignment = False
        arg_tokens: list[S.Tok] = []
        if pos < len(sig_idx):
            t = tokens[sig_idx[pos]]
            if t.kind == "punct" and t.text == "(":
                open_index = sig_idx[pos]
                try:
                    close = S.matching_paren(tokens, open_index)
                except ValueError:
                    close = len(tokens) - 1
                arg_tokens = tokens[open_index + 1:close]
                has_assignment = True
            elif t.kind == "punct" and t.text == "=":
                rest = tokens[sig_idx[pos] + 1:]
                arg_tokens = rest
                has_assignment = True
        arg_text = self._pragma_value_text(arg_tokens).strip() if has_assignment else ""
        arg_unquoted = arg_text.strip()
        if len(arg_unquoted) >= 2 and arg_unquoted[0] in ('"', "'", "`", "[") and arg_unquoted[-1] in ('"', "'", "`", "]"):
            if arg_unquoted[0] == "[":
                arg_unquoted = arg_unquoted[1:-1]
            elif arg_unquoted[0] == arg_unquoted[-1]:
                arg_unquoted = arg_unquoted[1:-1].replace(arg_unquoted[0] * 2, arg_unquoted[0])
        low_arg = arg_unquoted.strip().lower()
        if pname == "user_version":
            if has_assignment:
                try:
                    self._meta_set("user_version", str(int(low_arg or 0)))
                except ValueError:
                    raise _OperationalError("user_version 必须为整数")
                cursor._set_empty()
            else:
                val = int(self._meta_get("user_version", "0") or 0)
                cursor._set_synthetic([(val,)], ["user_version"])
            return
        if pname == "foreign_keys":
            if has_assignment:
                on = low_arg in ("1", "on", "true", "yes")
                self._foreign_keys = 1 if on else 0
                try:
                    self._raw_exec(f"SET FOREIGN_KEY_CHECKS={self._foreign_keys}")
                except Exception:
                    pass
                cursor._set_empty()
            else:
                cursor._set_synthetic([(self._foreign_keys,)], ["foreign_keys"])
            return
        if pname == "query_only":
            if has_assignment:
                self._query_only = 1 if low_arg in ("1", "on", "true", "yes") else 0
                cursor._set_empty()
            else:
                cursor._set_synthetic([(self._query_only,)], ["query_only"])
            return
        if pname == "journal_mode":
            if has_assignment:
                mode = (low_arg or "delete").lower()
                self._settings["journal_mode"] = mode
                cursor._set_synthetic([(mode,)], ["journal_mode"])
            else:
                cursor._set_synthetic([(self._settings.get("journal_mode", "delete"),)], ["journal_mode"])
            return
        if pname == "wal_checkpoint":
            cursor._set_synthetic([(0, 0, 0)], ["busy", "log", "checkpointed"])
            return
        if pname == "table_info":
            tname = arg_unquoted
            rows = self._get_table_info(tname)
            cursor._set_synthetic([tuple(r[:6]) for r in rows], ["cid", "name", "type", "notnull", "dflt_value", "pk"])
            return
        if pname == "table_xinfo":
            tname = arg_unquoted
            self._ensure_meta_loaded()
            rows = self._table_info.get(tname.lower(), [])
            xrows = []
            for r in rows:
                xrows.append(tuple(list(r[:6]) + [0]))
            cursor._set_synthetic(xrows, ["cid", "name", "type", "notnull", "dflt_value", "pk", "hidden"])
            return
        if pname == "index_list":
            rows = self._get_index_list(arg_unquoted)
            cursor._set_synthetic([tuple(r[:5]) for r in rows], ["seq", "name", "unique", "origin", "partial"])
            return
        if pname == "index_info":
            self._ensure_meta_loaded()
            rows = self._index_info.get(arg_unquoted)
            if rows is None:
                rows = self._index_info.get(arg_unquoted.lower(), [])
            cursor._set_synthetic([tuple(r[:3]) for r in rows], ["seqno", "cid", "name"])
            return
        if pname == "foreign_key_list":
            cursor._set_synthetic([], ["id", "seq", "table", "from", "to", "on_update", "on_delete", "match"])
            return
        if pname in ("quick_check", "integrity_check"):
            label = "quick_check" if pname == "quick_check" else "integrity_check"
            try:
                self._raw_query("SELECT 1")
                cursor._set_synthetic([("ok",)], [label])
            except Exception:
                cursor._set_synthetic([("error",)], [label])
            return
        if pname == "page_count":
            cursor._set_synthetic([(1,)], ["page_count"])
            return
        if pname == "page_size":
            if has_assignment:
                try:
                    self._settings["page_size"] = int(low_arg)
                except ValueError:
                    self._settings["page_size"] = 4096
                cursor._set_empty()
            else:
                cursor._set_synthetic([(int(self._settings.get("page_size", 4096)),)], ["page_size"])
            return
        if pname == "max_page_count":
            if has_assignment:
                try:
                    val = int(low_arg)
                except ValueError:
                    val = 1073741823
                self._settings["max_page_count"] = val
                cursor._set_synthetic([(val,)], ["max_page_count"])
            else:
                cursor._set_synthetic([(int(self._settings.get("max_page_count", 1073741823)),)], ["max_page_count"])
            return
        if pname == "encoding":
            cursor._set_synthetic([("UTF-8",)], ["encoding"])
            return
        if pname == "printf" or pname == "optimize" or pname == "shrink_memory" or pname == "threads":
            cursor._set_empty()
            return
        if pname in ("wal_autocheckpoint", "busy_timeout", "cache_size", "synchronous", "temp_store",
                     "trusted_schema", "automatic_index", "recursive_triggers", "cache_spill",
                     "secure_delete", "cell_size_check", "ignore_check_constraints", "defer_foreign_keys",
                     "case_sensitive_like", "reverse_unordered_selects", "read_uncommitted",
                     "legacy_file_format", "application_id", "schema_version"):
            if pname == "wal_autocheckpoint" and has_assignment:
                # SQLite 的 PRAGMA wal_autocheckpoint = N 无返回值
                try:
                    self._settings[pname] = int(low_arg)
                except ValueError:
                    pass
                cursor._set_empty()
                return
            if has_assignment:
                raw_val = low_arg
                if raw_val in ("on", "yes", "true"):
                    val: Any = 1
                elif raw_val in ("off", "no", "false"):
                    val = 0
                else:
                    try:
                        val = int(raw_val)
                    except ValueError:
                        val = raw_val
                self._settings[pname] = val
                cursor._set_empty()
                return
            val = self._settings.get(pname, 0)
            cursor._set_synthetic([(val,)], [pname])
            return
        # 未识别 PRAGMA：返回空结果避免界面崩溃
        cursor._set_empty()

    # ---- DDL ---------------------------------------------------------
    def _current_index_hints(self) -> set[tuple[str, str]]:
        hints: set[tuple[str, str]] = set()
        for layer in self._script_index_hints:
            hints |= layer
        return hints

    def _introspect_table_defs(self) -> dict[str, D.TableDef]:
        self._ensure_meta_loaded()
        defs: dict[str, D.TableDef] = {}
        for row in self._raw_query(f"SELECT `name`,`type` FROM `{_INTERNAL_MASTER}` WHERE `type`='table'"):
            name = str(row[0])
            tinfo = self._table_info.get(name.lower(), [])
            pks = sorted([r for r in tinfo if int(r[5] or 0) > 0], key=lambda r: int(r[5]))
            defs[name.lower()] = D.TableDef(name=name, primary=[str(r[1]) for r in pks])
        return defs

    def _table_exists(self, name: str) -> bool:
        self._ensure_meta_loaded()
        rows = self._raw_query(
            f"SELECT 1 FROM `{_INTERNAL_MASTER}` WHERE `type` IN ('table','view') AND LOWER(`name`)=LOWER(%s) LIMIT 1",
            (name,),
        )
        return bool(rows)

    def _index_exists(self, name: str) -> bool:
        self._ensure_meta_loaded()
        rows = self._raw_query(
            f"SELECT `sql`, `tbl_name`, `type` FROM `{_INTERNAL_MASTER}` WHERE `type`='index' AND LOWER(`name`)=LOWER(%s) LIMIT 1",
            (name,),
        )
        return bool(rows)

    def _master_insert(self, type_: str, name: str, tbl_name: str, rootpage: int, sql: str | None):
        self._raw_exec(
            f"INSERT INTO `{_INTERNAL_MASTER}` (`type`,`name`,`tbl_name`,`rootpage`,`sql`) VALUES (%s,%s,%s,%s,%s)",
            (type_, name, tbl_name, rootpage, sql),
        )

    def _master_delete(self, where_sql: str, args=()):
        self._raw_exec(f"DELETE FROM `{_INTERNAL_MASTER}` WHERE {where_sql}", args)

    def _execute_ddl(self, cursor: DoltCursor, tokens: list[S.Tok], raw_sql: str):
        self._ensure_open()
        if self._query_only:
            raise _OperationalError("attempt to write a readonly database")
        kw = _classify(tokens)
        if kw == "CREATE_VIRTUAL":
            raise _OperationalError("not authorized")
        if kw == "CREATE_TABLE":
            self._ddl_create_table(cursor, raw_sql)
            return
        if kw == "CREATE_INDEX":
            self._ddl_create_index(cursor, raw_sql)
            return
        if kw == "CREATE_VIEW":
            self._ddl_create_view(cursor, raw_sql, tokens)
            return
        if kw == "DROP_TABLE":
            self._ddl_drop_table(cursor, tokens, raw_sql)
            return
        if kw == "DROP_INDEX":
            self._ddl_drop_index(cursor, tokens, raw_sql)
            return
        if kw == "DROP_VIEW":
            self._ddl_drop_generic(cursor, tokens, raw_sql, "view")
            return
        if kw == "ALTER":
            self._ddl_alter(cursor, tokens, raw_sql)
            return
        if kw == "CREATE_TRIGGER" or kw == "DROP_TRIGGER":
            raise _NotSupportedError("Dolt 兼容层不支持触发器")
        raise _OperationalError(f"不支持的 DDL：{kw}")

    def _ddl_create_table(self, cursor: DoltCursor, raw_sql: str):
        try:
            tdef = D.parse_create_table(raw_sql)
        except Exception as exc:
            raise _OperationalError(f"解析 CREATE TABLE 失败：{exc}") from exc
        if self._table_exists(tdef.name):
            if tdef.if_not_exists:
                cursor._set_empty()
                self._raw_exec("COMMIT") if self._in_tx else None
                self._in_tx = False
                return
            raise _OperationalError(f"table {tdef.name} already exists")
        hints = self._current_index_hints()
        prev = set()
        for layer in self._script_index_hints:
            prev |= layer
        prev = set().union(*self._script_index_hints) if self._script_index_hints else set()
        indexed_cols = set(prev)
        indexed_cols |= hints
        for col in tdef.columns:
            if col.pk or col.unique:
                indexed_cols.add((tdef.name.lower(), col.name.lower()))
        table_defs = self._introspect_table_defs()
        table_defs[tdef.name.lower()] = tdef
        known_tables = set(table_defs.keys())
        hidden = rt.needs_hidden_rowid(self.entry.rel, tdef.name)
        try:
            mysql_ddl, info = D.build_mysql_create(
                tdef,
                indexed_columns=indexed_cols,
                max_lengths={},
                inferred_types={},
                hidden_rowid=hidden,
                known_tables=known_tables,
                table_defs=table_defs,
            )
            self._raw_exec(mysql_ddl)
        except Exception as exc:
            if isinstance(exc, (_OperationalError, _IntegrityError, _ProgrammingError)):
                raise
            raise _map_mysql_error(exc)
        meta = D.build_sqlite_metadata(tdef, hidden_rowid=hidden)
        # 写 master
        self._master_insert("table", tdef.name, tdef.name, 0, tdef.original_sql)
        for r in meta["master_index_rows"]:
            self._master_insert("index", r[1], r[2], r[3], r[4])
        if meta["sqlite_autoincrement"]:
            exists = self._raw_query(
                f"SELECT 1 FROM `{_INTERNAL_MASTER}` WHERE `type`='table' AND `name`='sqlite_sequence' LIMIT 1"
            )
            if not exists:
                self._master_insert("table", "sqlite_sequence", "sqlite_sequence", 0,
                                    "CREATE TABLE sqlite_sequence(name,seq)")
                self._raw_exec("CREATE TABLE IF NOT EXISTS `sqlite_sequence` (`name` LONGTEXT, `seq` BIGINT)")
                self._raw_query(f"SELECT 1 FROM `{_INTERNAL_MASTER}` LIMIT 1")
        # 写 meta
        tl = tdef.name.lower()
        self._meta_set_raw(f"table_info:{tl}", json.dumps(meta["table_info"], ensure_ascii=False))
        self._meta_set_raw(f"table_xinfo:{tl}", json.dumps(meta["table_xinfo"], ensure_ascii=False))
        self._meta_set_raw(f"index_list:{tl}", json.dumps(meta["index_list"], ensure_ascii=False))
        self._meta_set_raw(f"inferred:{tl}", json.dumps(meta["inferred_types"], ensure_ascii=False))
        self._meta_set_raw(f"mysql_types:{tl}", json.dumps(info["mysql_types"], ensure_ascii=False))
        for idx_name, info_rows in meta["index_info"].items():
            self._meta_set_raw(f"index_info:{idx_name}", json.dumps(info_rows, ensure_ascii=False))
        # rowid_map
        self._ensure_meta_loaded()
        rmap = dict(self._rowid_map)
        if hidden:
            rmap[tl] = "__dolt_rowid"
        else:
            rmap.pop(tl, None)
            if meta["rowid_map"].get(tl):
                rmap[tl] = meta["rowid_map"][tl]
        self._meta_set_raw("rowid_map", json.dumps(rmap, ensure_ascii=False))
        cursor._set_empty()
        if self._in_tx:
            # DDL 已隐式提交 MySQL 事务
            self._in_tx = False
            self._explicit_tx = False
        self._reload_meta()
        # mypy/类型提示占位
        _ = hints

    def _ddl_create_index(self, cursor: DoltCursor, raw_sql: str):
        try:
            idx = D.parse_create_index(raw_sql)
        except Exception as exc:
            raise _OperationalError(f"解析 CREATE INDEX 失败：{exc}") from exc
        if self._index_exists(idx["name"]):
            if idx.get("if_not_exists"):
                cursor._set_empty()
                return
            raise _OperationalError(f"index {idx['name']} already exists")
        if not self._table_exists(idx["table"]):
            raise _OperationalError(f"no such table: {idx['table']}")
        tinfo = self._get_table_info(idx["table"])
        mysql_types = self._get_mysql_types(idx["table"])
        if not mysql_types:
            inferred = self._inferred.get(idx["table"].lower(), {})
            for row in tinfo:
                mt = D._mysql_type_for(
                    D.ColumnDef(name=str(row[1]), raw_type=str(row[2] or "")),
                    idx["table"], indexed=False, max_lengths={}, inferred_types={(idx["table"].lower(), str(row[1]).lower()): inferred.get(str(row[1]).lower())},
                )
                mysql_types[str(row[1]).lower()] = mt
        try:
            built = D.build_mysql_index(idx, table_info=tinfo, mysql_types=mysql_types)
            self._raw_exec(built["mysql_sql"])
        except Exception as exc:
            if isinstance(exc, (_OperationalError, _IntegrityError, _ProgrammingError)):
                raise
            # 尝试把非唯一索引的长文本列升级为 VARCHAR(512) 后重试
            if not idx.get("unique"):
                try:
                    for part in idx.get("parts") or []:
                        col = part.get("column")
                        if not col:
                            continue
                        if mysql_types.get(col.lower(), "").startswith(("LONG", "TEXT", "BLOB")):
                            q = self._raw_query(
                                f"SELECT COALESCE(MAX(CHAR_LENGTH(`{col}`)),0) FROM `{idx['table']}`"
                            )
                            maxlen = int(q[0][0] or 0) if q else 0
                            if maxlen <= 512:
                                self._raw_exec(
                                    f"ALTER TABLE `{idx['table']}` MODIFY `{col}` VARCHAR(512) COLLATE utf8mb4_0900_bin"
                                )
                                mysql_types[col.lower()] = "varchar(512)"
                    # 去掉前缀长度重建
                    rebuilt = D.build_mysql_index(idx, table_info=tinfo, mysql_types=mysql_types)
                    rebuilt_sql = rebuilt["mysql_sql"]
                    rebuilt_sql = re.sub(r"`([^`]+)`\(191\)", r"`\1`", rebuilt_sql)
                    self._raw_exec(rebuilt_sql)
                    built = rebuilt
                    self._meta_set_raw(f"mysql_types:{idx['table'].lower()}", json.dumps(mysql_types, ensure_ascii=False))
                except Exception as exc2:
                    raise _map_mysql_error(exc2)
            else:
                raise _map_mysql_error(exc)
        self._master_insert("index", idx["name"], idx["table"], 0, idx["original_sql"])
        ilist = list(self._get_index_list(idx["table"]))
        entry = list(built["index_list_entry"])
        entry[0] = len(ilist)
        ilist.append(entry)
        self._meta_set_raw(f"index_list:{idx['table'].lower()}", json.dumps(ilist, ensure_ascii=False))
        self._meta_set_raw(f"index_info:{idx['name']}", json.dumps(built["index_info_rows"], ensure_ascii=False))
        cursor._set_empty()
        if self._in_tx:
            self._in_tx = False
            self._explicit_tx = False
        self._reload_meta()

    def _ddl_create_view(self, cursor: DoltCursor, raw_sql: str, tokens: list[S.Tok]):
        parsed = _parse_view_sql(raw_sql)
        if parsed is None:
            raise _OperationalError("无法解析 CREATE VIEW")
        name, if_not_exists, select_sql, original_sql = parsed
        self._ensure_meta_loaded()
        rows = self._raw_query(
            f"SELECT `type` FROM `{_INTERNAL_MASTER}` WHERE `type` IN ('table','view') AND LOWER(`name`)=LOWER(%s) LIMIT 1",
            (name,),
        )
        if rows:
            if if_not_exists:
                cursor._set_empty()
                return
            raise _OperationalError(f"table {name} already exists")
        mysql_view = translate_create_view_sql(raw_sql)
        try:
            self._raw_exec(mysql_view)
        except Exception as exc:
            raise _map_mysql_error(exc)
        self._master_insert("view", name, name, 0, original_sql)
        cursor._set_empty()
        if self._in_tx:
            self._in_tx = False
            self._explicit_tx = False
        self._reload_meta()

    def _ddl_drop_table(self, cursor: DoltCursor, tokens: list[S.Tok], raw_sql: str):
        names, if_exists = _split_table_names_from_drop(tokens)
        if not names:
            raise _OperationalError("DROP TABLE 缺少表名")
        for name in names:
            if not self._table_exists(name):
                if if_exists:
                    continue
                raise _OperationalError(f"no such table: {name}")
            # 禁止 DROP 内部表
            if name.lower().startswith("__sqlite_"):
                raise _OperationalError("not authorized")
            try:
                self._raw_exec(f"DROP TABLE IF EXISTS `{name}`")
            except Exception as exc:
                raise _map_mysql_error(exc)
            self._master_delete("(`type`='table' AND LOWER(`name`)=LOWER(%s)) OR (`tbl_name`=LOWER(%s) AND `type`='index')", (name, name.lower()))
            tl = name.lower()
            self._meta_delete_prefix(f"table_info:{tl}")
            self._meta_delete_prefix(f"table_xinfo:{tl}")
            self._meta_delete_prefix(f"index_list:{tl}")
            self._meta_delete_prefix(f"inferred:{tl}")
            self._meta_delete_prefix(f"mysql_types:{tl}")
            for k in list(self._index_info.keys()):
                if k.lower().startswith(tl):
                    pass
            # 清理自动索引对应的 index_info
            self._ensure_meta_loaded()
            for k in list(self._index_info.keys()):
                if k.startswith(f"sqlite_autoindex_{name}_") or k.lower().startswith(f"sqlite_autoindex_{tl}_"):
                    self._meta_set_raw(f"index_info:{k}", None)
            rmap = dict(self._rowid_map)
            rmap.pop(tl, None)
            self._meta_set_raw("rowid_map", json.dumps(rmap, ensure_ascii=False))
        cursor._set_empty()
        if self._in_tx:
            self._in_tx = False
            self._explicit_tx = False
        self._reload_meta()

    def _meta_delete_prefix(self, prefix: str):
        keys = self._raw_query(f"SELECT `k` FROM `{_INTERNAL_META}` WHERE `k` LIKE %s", (prefix + "%",))
        for (k,) in keys:
            self._meta_set_raw(str(k), None)

    def _ddl_drop_index(self, cursor: DoltCursor, tokens: list[S.Tok], raw_sql: str):
        sig = [t for t in tokens if t.kind not in ("ws", "comment")]
        if_exists = False
        p = 2
        if p + 2 < len(sig) and sig[p].kind == "word" and sig[p].text.upper() == "IF" \
                and sig[p + 1].kind == "word" and sig[p + 1].text.upper() == "EXISTS":
            if_exists = True
            p += 3
        # 跳过 IF EXISTS 后取名字（可能带 schema）
        idx_name = None
        for t in sig[p:]:
            if t.kind in ("word", "backtick", "dquote", "bracket"):
                idx_name = S.unquote_ident(t)
            elif idx_name is not None and t.kind == "punct" and t.text == ".":
                idx_name = None
                continue
            if idx_name is not None:
                break
        if not idx_name:
            raise _OperationalError("DROP INDEX 缺少索引名")
        rows = self._raw_query(
            f"SELECT `tbl_name`, `sql` FROM `{_INTERNAL_MASTER}` WHERE `type`='index' AND LOWER(`name`)=LOWER(%s) LIMIT 1",
            (idx_name,),
        )
        if not rows:
            if if_exists:
                cursor._set_empty()
                return
            raise _OperationalError(f"no such index: {idx_name}")
        table = str(rows[0][0])
        if idx_name.lower().startswith("sqlite_autoindex_") or not rows[0][1]:
            raise _OperationalError("index associated with UNIQUE or PRIMARY KEY constraint cannot be dropped")
        try:
            self._raw_exec(f"DROP INDEX `{idx_name}` ON `{table}`")
        except Exception as exc:
            raise _map_mysql_error(exc)
        self._master_delete("`type`='index' AND LOWER(`name`)=LOWER(%s)", (idx_name,))
        ilist = [e for e in self._get_index_list(table) if str(e[1]).lower() != idx_name.lower()]
        for i, e in enumerate(ilist):
            e[0] = i
        self._meta_set_raw(f"index_list:{table.lower()}", json.dumps(ilist, ensure_ascii=False))
        self._meta_set_raw(f"index_info:{idx_name}", None)
        self._ensure_meta_loaded()
        for k in list(self._index_info.keys()):
            if k.lower() == idx_name.lower():
                self._meta_set_raw(f"index_info:{k}", None)
        cursor._set_empty()
        if self._in_tx:
            self._in_tx = False
            self._explicit_tx = False
        self._reload_meta()

    def _ddl_drop_generic(self, cursor: DoltCursor, tokens: list[S.Tok], raw_sql: str, kind: str):
        sig = [t for t in tokens if t.kind not in ("ws", "comment")]
        # DROP VIEW [IF EXISTS] name
        if_exists = False
        idx = 2
        if idx + 2 < len(sig) and sig[idx].kind == "word" and sig[idx].text.upper() == "IF" \
                and sig[idx + 1].kind == "word" and sig[idx + 1].text.upper() == "EXISTS":
            if_exists = True
            idx += 3
        if idx >= len(sig):
            raise _OperationalError(f"DROP {kind.upper()} 缺少名称")
        name = S.unquote_ident(sig[idx])
        rows = self._raw_query(
            f"SELECT 1 FROM `{_INTERNAL_MASTER}` WHERE `type`=%s AND LOWER(`name`)=LOWER(%s) LIMIT 1",
            (kind, name),
        )
        if not rows:
            if if_exists:
                cursor._set_empty()
                return
            raise _OperationalError(f"no such {kind}: {name}")
        try:
            self._raw_exec(f"DROP {kind.upper()} IF EXISTS `{name}`")
        except Exception as exc:
            raise _map_mysql_error(exc)
        self._master_delete("`type`=%s AND LOWER(`name`)=LOWER(%s)", (kind, name))
        cursor._set_empty()
        if self._in_tx:
            self._in_tx = False
            self._explicit_tx = False
        self._reload_meta()

    # ---- ALTER TABLE -------------------------------------------------
    def _nt3_alter_ident(self, tokens: list[S.Tok], sig_pos: int) -> tuple[str | None, int]:
        """解析 ALTER TABLE 的表名（支持 schema.name）。"""
        if sig_pos >= len(tokens):
            return None, sig_pos
        t = tokens[sig_pos]
        if t.kind not in ("word", "backtick", "dquote", "bracket"):
            return None, sig_pos
        name = S.unquote_ident(t)
        p = sig_pos + 1
        j = S.next_sig(tokens, p)
        if j is not None and tokens[j].kind == "punct" and tokens[j].text == ".":
            k = S.next_sig(tokens, j + 1)
            if k is not None:
                name = S.unquote_ident(tokens[k])
                p = k + 1
            else:
                p = j + 1
        return name, p

    def _ddl_alter(self, cursor: DoltCursor, tokens: list[S.Tok], raw_sql: str):
        sig_pos = [i for i, t in enumerate(tokens) if t.kind not in ("ws", "comment")]
        if len(sig_pos) < 4:
            raise _OperationalError("ALTER 语句不完整")
        # tokens[sig_pos[0]]=ALTER, [1]=TABLE
        table, p1 = self._nt3_alter_ident(tokens, sig_pos[2])
        if not table:
            raise _OperationalError("ALTER TABLE 缺少表名")
        if not self._table_exists(table):
            raise _OperationalError(f"no such table: {table}")
        nxt = S.next_sig(tokens, p1)
        if nxt is None:
            raise _OperationalError("ALTER TABLE 不完整")
        verb_tok = tokens[nxt]
        verb = verb_tok.text.upper() if verb_tok.kind == "word" else verb_tok.text.upper()
        if verb == "RENAME":
            n2 = S.next_sig(tokens, nxt + 1)
            if n2 is not None and tokens[n2].kind == "word" and tokens[n2].text.upper() == "TO":
                n3 = S.next_sig(tokens, n2 + 1)
                if n3 is None:
                    raise _OperationalError("ALTER TABLE RENAME TO 缺少新表名")
                new_name = S.unquote_ident(tokens[n3])
                self._alter_rename_table(table, new_name)
            elif n2 is not None and tokens[n2].kind == "word" and tokens[n2].text.upper() == "COLUMN":
                n3 = S.next_sig(tokens, n2 + 1)
                n4 = S.next_sig(tokens, n3 + 1) if n3 is not None else None
                n5 = S.next_sig(tokens, n4 + 1) if n4 is not None else None
                if n3 is None or n4 is None or n5 is None:
                    raise _OperationalError("ALTER TABLE RENAME COLUMN 语法错误")
                old_col = S.unquote_ident(tokens[n3])
                new_col = S.unquote_ident(tokens[n5])
                self._alter_rename_column(table, old_col, new_col)
            else:
                # RENAME 新表名（SQLite 也接受 RENAME TO；其他形式不支持）
                raise _OperationalError("不支持的 ALTER TABLE RENAME 语法")
            cursor._set_empty()
            if self._in_tx:
                self._in_tx = False
                self._explicit_tx = False
            self._reload_meta()
            return
        if verb == "ADD":
            n2 = S.next_sig(tokens, nxt + 1)
            pos = n2
            if n2 is not None and tokens[n2].kind == "word" and tokens[n2].text.upper() == "COLUMN":
                pos = S.next_sig(tokens, n2 + 1)
            if pos is None:
                raise _OperationalError("ALTER TABLE ADD COLUMN 缺少列定义")
            col_tokens = tokens[pos:]
            self._alter_add_column(table, col_tokens)
            cursor._set_empty()
            if self._in_tx:
                self._in_tx = False
                self._explicit_tx = False
            self._reload_meta()
            return
        if verb == "DROP":
            n2 = S.next_sig(tokens, nxt + 1)
            pos = n2
            if n2 is not None and tokens[n2].kind == "word" and tokens[n2].text.upper() == "COLUMN":
                pos = S.next_sig(tokens, n2 + 1)
            if pos is None:
                raise _OperationalError("ALTER TABLE DROP COLUMN 缺少列名")
            col = S.unquote_ident(tokens[pos])
            self._alter_drop_column(table, col)
            cursor._set_empty()
            if self._in_tx:
                self._in_tx = False
                self._explicit_tx = False
            self._reload_meta()
            return
        if verb == "RENAME_COLUMN" or verb == "RENAMECOL":
            pass
        raise _OperationalError(f"不支持的 ALTER TABLE 操作：{verb}")

    def _alter_rename_table(self, table: str, new_name: str):
        if self._table_exists(new_name) and new_name.lower() != table.lower():
            raise _OperationalError(f"table {new_name} already exists")
        try:
            self._raw_exec(f"RENAME TABLE `{table}` TO `{new_name}`")
        except Exception as exc:
            raise _map_mysql_error(exc)
        self._ensure_meta_loaded()
        tinfo = self._get_table_info(table)
        ilist = self._get_index_list(table)
        inferred = dict(self._inferred.get(table.lower(), {}))
        mtypes = dict(self._mysql_types.get(table.lower(), {}))
        # 更新 master
        rows = self._raw_query(
            f"SELECT `__id`,`type`,`name`,`sql` FROM `{_INTERNAL_MASTER}` WHERE `tbl_name`=LOWER(%s) OR LOWER(`name`)=LOWER(%s)",
            (table.lower(), table),
        )
        for rid, typ, name, sql in rows:
            new_sql = sql
            if typ == "table" and sql:
                new_sql = _replace_first_ident_in_sql(str(sql), table, new_name)
            self._raw_exec(
                f"UPDATE `{_INTERNAL_MASTER}` SET `name`=%s, `tbl_name`=%s, `sql`=%s WHERE `__id`=%s",
                (new_name if str(name).lower() == table.lower() else str(name), new_name, new_sql, rid),
            )
        for prefix in ("table_info:", "table_xinfo:", "index_list:", "inferred:", "mysql_types:"):
            old_key = prefix + table.lower()
            new_key = prefix + new_name.lower()
            if old_key in self._meta:
                self._meta_set_raw(new_key, self._meta.pop(old_key))
                self._raw_exec(f"DELETE FROM `{_INTERNAL_META}` WHERE `k`=%s", (old_key,))
        rmap = dict(self._rowid_map)
        if table.lower() in rmap:
            rmap[new_name.lower()] = rmap.pop(table.lower())
        elif new_name.lower() in rmap:
            pass
        self._meta_set_raw("rowid_map", json.dumps(rmap, ensure_ascii=False))

    def _alter_rename_column(self, table: str, old_col: str, new_col: str):
        try:
            self._raw_exec(f"ALTER TABLE `{table}` RENAME COLUMN `{old_col}` TO `{new_col}`")
        except Exception as exc:
            raise _map_mysql_error(exc)
        tinfo = [list(r) for r in self._get_table_info(table)]
        found = False
        for r in tinfo:
            if str(r[1]).lower() == old_col.lower():
                r[1] = new_col
                found = True
        if not found:
            raise _OperationalError(f"no such column: {old_col}")
        self._meta_set_raw(f"table_info:{table.lower()}", json.dumps(tinfo, ensure_ascii=False))
        for r in tinfo:
            r.append(0) if False else None
        # 更新 xinfo（保留 hidden 列）
        self._ensure_meta_loaded()
        sql_row = self._raw_query(
            f"SELECT `sql` FROM `{_INTERNAL_MASTER}` WHERE `type`='table' AND LOWER(`name`)=LOWER(%s) LIMIT 1",
            (table,),
        )
        orig_sql = str(sql_row[0][0]) if sql_row and sql_row[0][0] else ""
        try:
            tdef = D.parse_create_table(orig_sql)
            meta = D.build_sqlite_metadata(tdef)
            # 用最新列名修正
            for row in meta["table_info"]:
                if str(row[1]).lower() == old_col.lower():
                    row[1] = new_col
            for row in meta["table_xinfo"]:
                if str(row[1]).lower() == old_col.lower():
                    row[1] = new_col
            meta["table_info"] = tinfo
            self._meta_set_raw(f"table_xinfo:{table.lower()}", json.dumps(meta["table_xinfo"], ensure_ascii=False))
        except Exception:
            pass
        inferred = dict(self._inferred.get(table.lower(), {}))
        if old_col.lower() in inferred:
            inferred[new_col.lower()] = inferred.pop(old_col.lower())
            self._meta_set_raw(f"inferred:{table.lower()}", json.dumps(inferred, ensure_ascii=False))
        mtypes = dict(self._mysql_types.get(table.lower(), {}))
        if old_col.lower() in mtypes:
            mtypes[new_col.lower()] = mtypes.pop(old_col.lower())
            self._meta_set_raw(f"mysql_types:{table.lower()}", json.dumps(mtypes, ensure_ascii=False))
        rmap = dict(self._rowid_map)
        if rmap.get(table.lower(), "").lower() == old_col.lower():
            rmap[table.lower()] = new_col
            self._meta_set_raw("rowid_map", json.dumps(rmap, ensure_ascii=False))

    def _alter_add_column(self, table: str, col_tokens: list[S.Tok]):
        fake_sql = "CREATE TABLE __tmp_alter (" + S.render(col_tokens).strip() + ")"
        try:
            fake = D.parse_create_table(fake_sql)
        except Exception as exc:
            raise _OperationalError(f"解析 ADD COLUMN 失败：{exc}") from exc
        if not fake.columns:
            raise _OperationalError("ADD COLUMN 缺少列定义")
        col = fake.columns[0]
        # 生成列定义（借用 CREATE TABLE 单列 SQL）
        single = D.TableDef(name=table, columns=[col])
        mysql_ddl, info = D.build_mysql_create(single, indexed_columns=set(), hidden_rowid=False)
        # 取出第一条列定义
        inner = mysql_ddl.split("(\n", 1)[1].rsplit("\n)", 1)[0]
        col_line = inner.split(",\n")[0].strip()
        try:
            self._raw_exec(f"ALTER TABLE `{table}` ADD COLUMN {col_line}")
        except Exception as exc:
            raise _map_mysql_error(exc)
        tinfo = [list(r) for r in self._get_table_info(table)]
        cid = len(tinfo)
        dflt = D.default_raw_text(col)
        new_row = [cid, col.name, (col.raw_type or "").strip(), 1 if col.notnull else 0, dflt, col.pk]
        tinfo.append(new_row)
        self._meta_set_raw(f"table_info:{table.lower()}", json.dumps(tinfo, ensure_ascii=False))
        xrows = [list(r) + [0] for r in tinfo]
        self._meta_set_raw(f"table_xinfo:{table.lower()}", json.dumps(xrows, ensure_ascii=False))
        inferred = dict(self._inferred.get(table.lower(), {}))
        inferred[col.name.lower()] = D.sqlite_type_category(col.raw_type)
        self._meta_set_raw(f"inferred:{table.lower()}", json.dumps(inferred, ensure_ascii=False))
        mtypes = dict(self._mysql_types.get(table.lower(), {}))
        mtypes[col.name.lower()] = info["mysql_types"].get(col.name.lower(), "LONGTEXT")
        self._meta_set_raw(f"mysql_types:{table.lower()}", json.dumps(mtypes, ensure_ascii=False))
        # 更新原始 sqlite_master sql（去掉 IF NOT EXISTS 后插入列文本）
        sql_row = self._raw_query(
            f"SELECT `sql` FROM `{_INTERNAL_MASTER}` WHERE `type`='table' AND LOWER(`name`)=LOWER(%s) LIMIT 1",
            (table,),
        )
        if sql_row and sql_row[0][0]:
            orig = str(sql_row[0][0])
            raw_col = S.render(col_tokens).strip()
            new_sql = _insert_table_column_sql(orig, raw_col)
            self._raw_exec(
                f"UPDATE `{_INTERNAL_MASTER}` SET `sql`=%s WHERE `type`='table' AND LOWER(`name`)=LOWER(%s)",
                (new_sql, table),
            )

    def _alter_drop_column(self, table: str, col: str):
        try:
            self._raw_exec(f"ALTER TABLE `{table}` DROP COLUMN `{col}`")
        except Exception as exc:
            raise _map_mysql_error(exc)
        tinfo = [list(r) for r in self._get_table_info(table) if str(r[1]).lower() != col.lower()]
        for i, r in enumerate(tinfo):
            r[0] = i
        self._meta_set_raw(f"table_info:{table.lower()}", json.dumps(tinfo, ensure_ascii=False))
        self._meta_set_raw(f"table_xinfo:{table.lower()}", json.dumps([r + [0] for r in tinfo], ensure_ascii=False))
        inferred = dict(self._inferred.get(table.lower(), {}))
        inferred.pop(col.lower(), None)
        self._meta_set_raw(f"inferred:{table.lower()}", json.dumps(inferred, ensure_ascii=False))
        mtypes = dict(self._mysql_types.get(table.lower(), {}))
        mtypes.pop(col.lower(), None)
        self._meta_set_raw(f"mysql_types:{table.lower()}", json.dumps(mtypes, ensure_ascii=False))

    # ---- 查询执行辅助 ------------------------------------------------
    def _translate_for_context(self, sql: str, ctx=None):
        if ctx is None:
            ctx = self
        return S.translate_tokens(S.tokenize(sql), ctx)

    def _begin_if_legacy(self, kw: str):
        self._ensure_implicit_tx(kw)


def _replace_first_ident_in_sql(sql: str, old: str, new: str) -> str:
    pattern = re.compile(r'(?i)(CREATE\s+(?:TEMP(?:ORARY)?\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)(?:"' + re.escape(old) + r'"|`' + re.escape(old) + r'`|\[' + re.escape(old) + r'\]|' + re.escape(old) + r')(?=\s|\()')
    return pattern.sub(lambda m: m.group(1) + new, sql, count=1)


def _insert_table_column_sql(sql: str, col_text: str) -> str:
    try:
        tokens = S.tokenize(sql)
        sig_pos = [i for i, t in enumerate(tokens) if t.kind not in ("ws", "comment")]
        open_pos = None
        for p in sig_pos:
            if tokens[p].kind == "punct" and tokens[p].text == "(":
                open_pos = p
                break
        if open_pos is None:
            return sql
        close_pos = S.matching_paren(tokens, open_pos)
        prefix = S.render(tokens[:close_pos]).rstrip()
        suffix = S.render(tokens[close_pos:]).strip()
        return prefix + ", " + col_text + " " + suffix
    except Exception:
        return sql


# ---------------------------------------------------------------------------
# CREATE VIEW 翻译
# ---------------------------------------------------------------------------
def _parse_view_sql(sql: str):
    tokens = S.tokenize(sql)
    sig_pos = [i for i, t in enumerate(tokens) if t.kind not in ("ws", "comment")]
    if len(sig_pos) < 4 or not (tokens[sig_pos[0]].kind == "word" and tokens[sig_pos[0]].text.upper() == "CREATE"):
        return None
    p = 1
    if p < len(sig_pos) and tokens[sig_pos[p]].kind == "word" and tokens[sig_pos[p]].text.upper() in ("TEMP", "TEMPORARY"):
        p += 1
    if p >= len(sig_pos) or tokens[sig_pos[p]].kind != "word" or tokens[sig_pos[p]].text.upper() != "VIEW":
        return None
    p += 1
    if_not_exists = False
    if p + 2 < len(sig_pos) and tokens[sig_pos[p]].text.upper() == "IF" and tokens[sig_pos[p + 1]].text.upper() == "NOT" and tokens[sig_pos[p + 2]].text.upper() == "EXISTS":
        if_not_exists = True
        p += 3
    if p >= len(sig_pos):
        return None
    name_tok = tokens[sig_pos[p]]
    name = S.unquote_ident(name_tok)
    p += 1
    # 跳过可选的 (col1, col2, ...)
    while p < len(sig_pos) and not (tokens[sig_pos[p]].kind == "word" and tokens[sig_pos[p]].text.upper() == "AS"):
        p += 1
    if p >= len(sig_pos):
        return None
    as_token_pos = sig_pos[p]
    select_tokens = tokens[as_token_pos + 1:]
    select_sql = S.render(select_tokens).strip()
    # 去掉 IF NOT EXISTS 的原始 SQL
    orig_tokens = S.tokenize(sql)
    orig_sig = [i for i, t in enumerate(orig_tokens) if t.kind not in ("ws", "comment")]
    if len(orig_sig) >= 5 and orig_tokens[orig_sig[2]].kind == "word" and orig_tokens[orig_sig[2]].text.upper() == "IF":
        for idx in orig_sig[2:5]:
            orig_tokens[idx] = S.Tok("ws", "")
    original_sql = S.render(orig_tokens).strip().rstrip(";").strip()
    return name, if_not_exists, select_sql, original_sql


def translate_create_view_sql(sql: str, ctx=None) -> str:
    parsed = _parse_view_sql(sql)
    if parsed is None:
        raise ValueError("无法解析 CREATE VIEW 语句")
    name, _if_not_exists, select_sql, _orig = parsed
    if ctx is None:
        ctx = S.DefaultContext()
    translated = S.render(S.translate_tokens(S.tokenize(select_sql), ctx)).strip()
    return f"CREATE OR REPLACE VIEW `{name.replace('`', '``')}` AS {translated}"


# ---------------------------------------------------------------------------
# Cursor
# ---------------------------------------------------------------------------
class DoltCursor:
    def __init__(self, conn: Connection):
        self.connection = conn
        self._raw = conn._raw.cursor()
        self.arraysize = 1
        self._closed = False
        self._mode = None  # 'syn' | 'raw' | 'empty'
        self._syn_rows: list[tuple] = []
        self._syn_desc: list[tuple] | None = None
        self._syn_pos = 0
        self._empty = False
        self._lastrowid = 0
        self._rowcount = -1

    @property
    def description(self):
        if self._mode == "syn":
            return self._syn_desc
        if self._mode == "raw":
            return self._raw.description
        return None

    @property
    def rowcount(self):
        if self._mode == "raw" and self._raw.description:
            return -1
        if self._mode == "raw":
            rc = self._raw.rowcount
            return -1 if rc is None else int(rc)
        if self._mode == "empty":
            return -1
        return self._rowcount

    @property
    def lastrowid(self):
        return self._lastrowid

    @property
    def closed(self):
        return self._closed

    def _column_names(self) -> list[str]:
        desc = self.description or []
        return [str(d[0]) for d in desc]

    def _set_empty(self):
        self._mode = "empty"
        self._empty = True
        self._syn_rows = []
        self._syn_desc = None
        self._syn_pos = 0
        self._rowcount = -1

    def _set_synthetic(self, rows, columns):
        self._mode = "syn"
        self._empty = False
        self._syn_rows = [tuple(r) for r in rows]
        self._syn_desc = [(c, None, None, None, None, None, None) for c in columns]
        self._syn_pos = 0
        self._rowcount = -1

    def _ensure_open(self):
        if self._closed:
            raise _ProgrammingError("Cannot operate on a closed cursor.")

    def _check_authorizer(self):
        conn = self.connection
        cb = conn._authorizer
        if cb is None:
            return
        # 仅做最小权限拒绝：ATTACH/DETACH 等已在执行阶段拦截
        return

    def _execute_internal(self, sql: str, parameters, script_mode: bool = False):
        conn = self.connection
        conn._ensure_open()
        self._ensure_open()
        if parameters is None:
            params = None
        elif isinstance(parameters, dict):
            raise _ProgrammingError("不支持的命名参数")
        else:
            params = tuple(parameters)
        tokens = S.tokenize(sql)
        kw = _classify(tokens)
        if kw == "EMPTY":
            self._set_empty()
            return self
        if kw in ("ATTACH", "DETACH"):
            raise _OperationalError("not authorized")
        if kw == "PRAGMA":
            try:
                conn._execute_pragma(self, tokens)
            except Exception as exc:
                if isinstance(exc, (_OperationalError, _ProgrammingError, _IntegrityError, _NotSupportedError, _DatabaseError)):
                    raise
                raise _map_mysql_error(exc)
            return self
        if kw == "BEGIN":
            self._set_empty()
            if script_mode:
                return self
            # SAVEPOINT? BEGIN [DEFERRED|IMMEDIATE|EXCLUSIVE] [TRANSACTION]
            try:
                conn._begin(explicit=True)
            except Exception as exc:
                raise _map_mysql_error(exc)
            return self
        if kw == "COMMIT":
            if script_mode:
                self._set_empty()
                return self
            try:
                conn.commit()
            except Exception as exc:
                raise _map_mysql_error(exc)
            self._set_empty()
            return self
        if kw == "ROLLBACK":
            if script_mode:
                self._set_empty()
                return self
            try:
                conn.rollback()
            except Exception as exc:
                raise _map_mysql_error(exc)
            self._set_empty()
            return self
        if kw == "SAVEPOINT":
            sig = [t for t in tokens if t.kind not in ("ws", "comment")]
            if len(sig) >= 2:
                sp = S.unquote_ident(sig[1])
                try:
                    conn._raw_exec(f"SAVEPOINT `{sp}`")
                    conn._in_tx = True
                    conn._savepoints.append(sp)
                except Exception as exc:
                    raise _map_mysql_error(exc)
            self._set_empty()
            return self
        if kw == "RELEASE":
            sig = [t for t in tokens if t.kind not in ("ws", "comment")]
            sp = None
            for t in sig[1:]:
                if t.kind == "word" and t.text.upper() == "SAVEPOINT":
                    continue
                sp = S.unquote_ident(t)
                break
            if sp:
                try:
                    conn._raw_exec(f"RELEASE SAVEPOINT `{sp}`")
                    if sp in conn._savepoints:
                        idx = len(conn._savepoints) - 1 - conn._savepoints[::-1].index(sp)
                        conn._savepoints = conn._savepoints[:idx]
                    if not conn._savepoints and not conn._explicit_tx:
                        conn._in_tx = False
                except Exception as exc:
                    raise _map_mysql_error(exc)
            self._set_empty()
            return self
        if kw == "ROLLBACK_TO":
            sig = [t for t in tokens if t.kind not in ("ws", "comment")]
            sp = None
            seen_to = False
            for t in sig[1:]:
                if t.kind == "word" and t.text.upper() == "TO":
                    seen_to = True
                    continue
                if not seen_to:
                    continue
                if t.kind == "word" and t.text.upper() == "SAVEPOINT":
                    continue
                sp = S.unquote_ident(t)
                break
            if sp:
                try:
                    conn._raw_exec(f"ROLLBACK TO SAVEPOINT `{sp}`")
                except Exception as exc:
                    raise _map_mysql_error(exc)
            self._set_empty()
            return self
        if kw == "NOOP":
            self._set_empty()
            return self
        if kw.startswith("CREATE_") or kw.startswith("DROP_") or kw == "ALTER":
            try:
                conn._execute_ddl(self, tokens, sql)
            except Exception as exc:
                if isinstance(exc, (_OperationalError, _ProgrammingError, _IntegrityError, _NotSupportedError, _DatabaseError)):
                    raise
                raise _map_mysql_error(exc)
            return self
        if kw == "EXPLAIN":
            # 转给 Dolt 执行；若失败返回空
            try:
                query, args = S.compile_execute(sql, params, conn)
                with conn._raw.cursor() as cur:
                    cur.execute(query, args)
                    rows = cur.fetchall()
                    desc = [(d[0], None, None, None, None, None, None) for d in (cur.description or [])]
                self._set_synthetic(rows, [d[0] for d in desc])
            except Exception:
                self._set_empty()
            return self
        if kw in ("SHOW", "DESCRIBE", "DESC", "SET", "USE", "CALL"):
            # 仅供内部工具/查询兼容；按普通语句发送
            pass
        # 写入检查
        if conn._query_only and kw in ("INSERT", "UPDATE", "DELETE", "REPLACE"):
            raise _OperationalError("attempt to write a readonly database")
        if not script_mode:
            conn._ensure_implicit_tx(kw)
        # DELETE FROM table 无 WHERE 时兼容 Dolt 需要 ORDER BY
        exec_sql = sql
        full_delete_table = None
        if kw == "DELETE":
            full_delete_table = _is_delete_all_sql(tokens)
            if full_delete_table:
                exec_sql = sql.rstrip().rstrip(";").strip() + " ORDER BY 1"
        truncate_table = None
        if kw == "TRUNCATE":
            truncate_table = _is_truncate_sql(tokens)
            if truncate_table:
                exec_sql = f"DELETE FROM `{truncate_table}`"
                kw = "DELETE"
                if not script_mode:
                    conn._ensure_implicit_tx("DELETE")
        try:
            query, args = S.compile_execute(exec_sql, params, conn)
        except S.BindingError as exc:
            raise _ProgrammingError(str(exc))
        except Exception as exc:
            raise _ProgrammingError(str(exc))
        if script_mode and kw in ("INSERT", "UPDATE", "DELETE", "REPLACE"):
            # executescript 内 DML 在 SQLite 中同样参与隐式提交；保持自动提交
            pass
        try:
            conn._call_progress()
        except Exception:
            raise
        try:
            if args is None:
                self._raw.execute(query)
            else:
                self._raw.execute(query, args)
        except Exception as exc:
            mapped = _map_mysql_error(exc) if not isinstance(exc, (_OperationalError, _ProgrammingError, _IntegrityError, _DatabaseError, _NotSupportedError)) else exc
            raise mapped
        self._syn_rows = []
        self._syn_desc = None
        self._syn_pos = 0
        self._mode = "raw" if self._raw.description else None
        if self._raw.description:
            self._rowcount = -1
        else:
            rc = self._raw.rowcount
            rc = 0 if rc is None or rc < 0 else int(rc)
            # ON DUPLICATE KEY UPDATE 无变化时 0、更新时 2，SQLite 按 1 计
            lower_q = query.lower()
            if "on duplicate key update" in lower_q and rc > 0:
                # 若设置了时无法逐行区分，保留 MySQL rowcount 会对 total_changes 略有差异
                pass
            self._rowcount = rc
            if _is_dml_keyword(kw):
                conn.total_changes += rc
                if kw in ("INSERT", "REPLACE"):
                    try:
                        self._lastrowid = int(self._raw.lastrowid or 0)
                    except Exception:
                        pass
                if full_delete_table is not None:
                    self._lastrowid = 0
        try:
            conn._call_progress()
        except Exception:
            raise
        return self

    def execute(self, sql, parameters=None):
        return self._execute_internal(sql, parameters, script_mode=False)

    def executemany(self, sql, seq_of_parameters):
        conn = self.connection
        conn._ensure_open()
        self._ensure_open()
        tokens = S.tokenize(sql)
        kw = _classify(tokens)
        if kw in ("ATTACH", "DETACH"):
            raise _OperationalError("not authorized")
        if conn._query_only and kw in ("INSERT", "UPDATE", "DELETE", "REPLACE"):
            raise _OperationalError("attempt to write a readonly database")
        rows = list(seq_of_parameters)
        if not rows:
            self._set_empty()
            return self
        conn._ensure_implicit_tx(kw)
        try:
            query, args_list = S.compile_executemany(sql, rows, conn)
        except S.BindingError as exc:
            raise _ProgrammingError(str(exc))
        except Exception as exc:
            raise _ProgrammingError(str(exc))
        if args_list is None:
            # 无参数 executemany：逐条执行
            total = 0
            for _ in rows:
                self.execute(sql)
                total += max(self.rowcount, 0)
            self._rowcount = total
            return self
        try:
            conn._call_progress()
        except Exception:
            raise
        try:
            self._raw.executemany(query, args_list)
        except Exception as exc:
            raise _map_mysql_error(exc)
        self._syn_rows = []
        self._syn_desc = None
        self._syn_pos = 0
        self._mode = None
        rc = self._raw.rowcount
        rc = 0 if rc is None or rc < 0 else int(rc)
        # PyMySQL executemany 的 rowcount 通常是最后一条或累计；做一次校正
        if rc == 0 and args_list:
            # 某些版本返回 0；尝试读取受影响行数不可行，保持 0
            pass
        self._rowcount = rc
        if _is_dml_keyword(kw):
            conn.total_changes += rc
            if kw in ("INSERT", "REPLACE"):
                try:
                    self._lastrowid = int(self._raw.lastrowid or 0)
                except Exception:
                    pass
        try:
            conn._call_progress()
        except Exception:
            raise
        return self

    def _fetch_rows(self, n=None):
        conn = self.connection
        if self._mode == "syn":
            if n is None:
                rows = self._syn_rows[self._syn_pos:]
                self._syn_pos = len(self._syn_rows)
                return rows
            if n < 0:
                rows = self._syn_rows[self._syn_pos:]
                self._syn_pos = len(self._syn_rows)
                return rows
            rows = self._syn_rows[self._syn_pos:self._syn_pos + n]
            self._syn_pos += len(rows)
            return rows
        if self._mode == "raw":
            if n is None or n < 0:
                raw_rows = self._raw.fetchall()
            else:
                raw_rows = self._raw.fetchmany(n)
            names = [str(d[0]) for d in (self._raw.description or [])]
            results = []
            for r in raw_rows:
                results.append(conn._convert_row(self, r) if conn._row_factory is None or conn._row_factory is Row or True else tuple(r))
            # Row 转换需要列名：当 row_factory 为 None 时返回 tuple；否则 _convert_row 使用 cursor._column_names()
            return results
        return []

    def fetchone(self):
        self._ensure_open()
        if self._mode == "syn":
            if self._syn_pos >= len(self._syn_rows):
                return None
            conn = self.connection
            vals = self._syn_rows[self._syn_pos]
            self._syn_pos += 1
            return self._convert_synthetic(vals, conn)
        if self._mode == "raw":
            r = self._raw.fetchone()
            if r is None:
                return None
            return self.connection._convert_row(self, r)
        return None

    def _convert_synthetic(self, vals, conn):
        vals = tuple(_to_sqlite_value(v) for v in vals)
        rf = conn._row_factory
        if rf is None:
            return vals
        if rf is Row or (isinstance(rf, type) and issubclass(rf, Row)):
            return Row._make(self._column_names(), vals)
        return rf(self, vals)

    def fetchmany(self, size=None):
        self._ensure_open()
        if size is None:
            size = self.arraysize
        rows = []
        if self._mode == "syn":
            conn = self.connection
            end = min(self._syn_pos + size, len(self._syn_rows))
            for i in range(self._syn_pos, end):
                rows.append(self._convert_synthetic(self._syn_rows[i], conn))
            self._syn_pos = end
            return rows
        if self._mode == "raw":
            for _ in range(size):
                r = self.fetchone()
                if r is None:
                    break
                rows.append(r)
        return rows

    def fetchall(self):
        self._ensure_open()
        if self._mode == "syn":
            conn = self.connection
            rows = [self._convert_synthetic(v, conn) for v in self._syn_rows[self._syn_pos:]]
            self._syn_pos = len(self._syn_rows)
            return rows
        if self._mode == "raw":
            raw_rows = self._raw.fetchall()
            return [self.connection._convert_row(self, r) for r in raw_rows]
        return []

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._raw.close()
        except Exception:
            pass
        self._syn_rows = []
        self._syn_desc = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def setinputsizes(self, sizes):
        pass

    def setoutputsize(self, size, column=None):
        pass


# ---------------------------------------------------------------------------
# 原生 sqlite3.connect 包装
# ---------------------------------------------------------------------------
def connect(database, timeout=5.0, detect_types=0, isolation_level="", check_same_thread=True,
            factory=None, cached_statements=128, uri=False, **kwargs):
    entry = rt.get_entry_for_path(database)
    if entry is not None:
        result = Connection(entry, timeout=timeout, isolation_level=isolation_level)
        result.detect_types = detect_types
        return result
    native_factory = factory if factory is not None and factory is not Connection else _NATIVE_CONNECTION
    native_kwargs = {}
    if kwargs:
        native_kwargs.update(kwargs)
    return _NATIVE_CONNECT(
        database, timeout=timeout, detect_types=detect_types, isolation_level=isolation_level,
        check_same_thread=check_same_thread, factory=native_factory,
        cached_statements=cached_statements, uri=uri, **native_kwargs,
    )


def install() -> bool:
    global _INSTALLED
    if _INSTALLED:
        return True
    # 显式配置损坏/缺失由 load_config 直接抛出；已启用时缺 pymysql 也拒绝启动，
    # 不能在 Dolt 模式下静默回落原生 SQLite 写占位文件。
    if not rt.enabled():
        return False
    try:
        import pymysql  # noqa: F401
    except Exception as exc:
        raise RuntimeError("Dolt 引擎已启用，但当前 Python 缺少 pymysql 依赖") from exc
    _sqlite3.connect = connect
    _sqlite3.Connection = Connection
    _sqlite3.Row = Row
    _INSTALLED = True
    return True


def installed() -> bool:
    return _INSTALLED