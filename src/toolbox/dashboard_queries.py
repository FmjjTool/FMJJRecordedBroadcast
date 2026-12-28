"""工作台固定统计查询。业务库仍由原 owner 写入，不创建表、迁移或持久化缓存。"""
from __future__ import annotations

import re
import time

from . import dolt_runtime
from .dashboard_store import DashboardReadError


# 两种引擎共用同一份查询。Dolt 只接受下列统计项，不接收任意 SQL。
_SELECTS = {
    "platform_items": "SELECT platform, COUNT(*) FROM videos GROUP BY platform LIMIT 10001",
    "platform_days": "SELECT date(created_at, 'unixepoch', '+8 hours'), COUNT(*) FROM videos"
                     " WHERE created_at >= ? GROUP BY date(created_at, 'unixepoch', '+8 hours') LIMIT 10001",
    "chaohua_posts": "SELECT COUNT(*) FROM posts",
    "chaohua_days": "SELECT date(first_seen, 'unixepoch', '+8 hours'), COUNT(*) FROM posts"
                    " WHERE first_seen >= ? GROUP BY date(first_seen, 'unixepoch', '+8 hours') LIMIT 10001",
    "tcdoc_rows": "SELECT COUNT(*) FROM rows",
    "tcdoc_days": "SELECT date(ts), COUNT(*) FROM changes WHERE kind='新增' AND ts >= ? GROUP BY date(ts) LIMIT 10001",
    "asset_files": "SELECT COUNT(*) FROM asset_json",
    "tcdoc_sheets": "SELECT COUNT(*) FROM sheets",
    "tcdoc_changes": "SELECT COUNT(*) FROM changes",
    "tcdoc_pages": "SELECT COUNT(*) FROM pages",
    "tcdoc_revisions": "SELECT COUNT(*) FROM revision_rows",
    "tcdoc_images": "SELECT COUNT(*) FROM images",
    "tcdoc_saved_members": "SELECT COUNT(*) FROM members WHERE active=1",
    "asset_media_dirs": "SELECT COUNT(*) FROM media_dir",
    "media_histories": "SELECT COUNT(*) FROM records",
    "music_histories": "SELECT COUNT(*) FROM records",
    "music_tag_history": "SELECT COUNT(*) FROM tag_history",
    "qq_groups": "SELECT COUNT(DISTINCT group_no) FROM group_snapshot",
    "qq_group_snapshots": "SELECT COUNT(*) FROM group_snapshot",
    "fan_groups": "SELECT COUNT(DISTINCT s.platform || '|' || s.owner_id || '|' || g.group_id) "
                  'FROM "groups" g JOIN snapshots s ON s.id = g.snapshot_id',
    "shopping_archive_items": "SELECT COUNT(*) FROM items",
    "collected_rows": "SELECT COUNT(*) FROM videos",
    "chaohua_topics": "SELECT COUNT(*) FROM topics",
    "netdisk_uploaded": "SELECT COUNT(*) FROM uploaded",
    "netdisk_runs": "SELECT COUNT(*) FROM runs",
    "site_scope": "SELECT visitors,sessions,pageviews,online,stat_date,fetched_at,scope FROM snapshots"
                  " WHERE scope=? ORDER BY stat_date DESC,fetched_at DESC LIMIT 1",
    "site_latest": "SELECT visitors,sessions,pageviews,online,stat_date,fetched_at,scope FROM snapshots"
                   " ORDER BY stat_date DESC,fetched_at DESC LIMIT 1",
    "archive_tables": "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name LIMIT 10001",
    "archive_count": 'SELECT COUNT(*) FROM "{table}"',
    "archive_days": 'SELECT date(fetched_at), COUNT(*) FROM "{table}"'
                    ' WHERE fetched_at >= ? GROUP BY date(fetched_at) LIMIT 10001',
    "archive_columns": 'PRAGMA table_info("{table}")',
}


def statement(key, table=None):
    sql = _SELECTS.get(key)
    if not sql:
        raise DashboardReadError()
    if "{table}" in sql:
        # increment_db 的平台表名约束；元数据也不能直接当 SQL 使用。
        if type(table) is not str or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", table) or table.startswith("sqlite_"):
            raise DashboardReadError()
        return sql.format(table=table)
    if table is not None:
        raise DashboardReadError()
    return sql


class DoltReads:
    """单次汇总、单线程、单物理连接。只消费已启动的本机服务。"""

    def __init__(self):
        self._connection = None
        self._config = None
        self._database = None
        self._failed = False
        # 只有派生归档按已有表名循环查询。沿用原兼容层每条语句两次进度检查的上限。
        self._archive_remaining = 3.0
        self._archive_queries = 0

    def _connect(self, cfg):
        import pymysql
        if cfg.host not in ("127.0.0.1", "::1", "localhost") or not 1 <= cfg.port <= 65535:
            raise DashboardReadError()
        connection = pymysql.connect(
            host=cfg.host, port=cfg.port, user=cfg.user, password=cfg.password,
            charset="utf8mb4", autocommit=True, connect_timeout=2, read_timeout=3, write_timeout=3,
        )
        try:
            dolt_runtime.init_session(connection, version_commits=False)
            with connection.cursor() as cursor:
                cursor.execute("SET SESSION TRANSACTION READ ONLY")
        except Exception:
            connection.close()
            raise
        self._config = cfg
        self._connection = connection

    def fetch(self, entry, key, params=(), table=None):
        from . import dolt_sql
        sql = statement(key, table)
        cfg = dolt_runtime.load_config()
        if (self._failed or not cfg or not cfg.enabled or entry not in cfg.entries
                or not re.fullmatch(r"[a-zA-Z0-9_]{1,64}", entry.db)
                or (self._config is not None and cfg is not self._config)):
            raise DashboardReadError()
        # 仅在主库缺失时查询派生表列。避免兼容层的元数据初始化和 DDL 回退。
        if key == "archive_columns":
            sql = ("SELECT ORDINAL_POSITION,COLUMN_NAME FROM information_schema.COLUMNS"
                   " WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? LIMIT 10001")
            params = (table,)
        archive = key.startswith("archive_")
        if archive and (self._archive_remaining <= 0 or self._archive_queries >= 1000):
            raise DashboardReadError()
        try:
            if self._connection is None:
                self._connect(cfg)
            connection = self._connection
            start = time.monotonic()
            try:
                if self._database != entry.db:
                    self._database = None
                    connection.select_db(entry.db)
                    self._database = entry.db
                query, args = dolt_sql.compile_execute(sql, params)
                with connection.cursor() as cursor:
                    cursor.execute(query, args)
                    rows = cursor.fetchmany(10001)
            finally:
                elapsed = time.monotonic() - start
                if archive:
                    self._archive_remaining -= elapsed
                    self._archive_queries += 1
            if len(rows) > 10000 or elapsed > 3 or (archive and self._archive_remaining < 0):
                raise DashboardReadError()
            return rows
        except Exception:
            # 建连或通道失效不在同一轮重复等待。单表错误仍允许读取其他来源。
            if self._connection is None or not self._connection.open:
                self._failed = True
            raise DashboardReadError() from None

    def close(self):
        connection, self._connection = self._connection, None
        self._failed = True
        if connection is not None and connection.open:
            connection.close()
