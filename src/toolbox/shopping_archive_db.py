"""SQLite archive for shopping JSON.

JSON sidecars remain the raw, owner-written source of truth.  This module keeps a
queryable mirror for cross-platform classification and safe re-indexing; it
never rewrites or deletes the source JSON or product images.  Existing archives
can be rebuilt idempotently with ``python -m toolbox.shopping_archive_db --apply``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
import sqlite3

from toolbox import config_manager

DB_NAME = "shopping_archive.db"
MAX_JSON = 8 * 1024**2
MAX_DB = 128 * 1024**2
PLATFORMS = {
    "taobao": "taobao_shop",
    "douyin": "douyin_shop",
    "bili": "bili_shop",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    platform    TEXT NOT NULL,
    item_id     TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    shop_id     TEXT NOT NULL DEFAULT '',
    shop_name   TEXT NOT NULL DEFAULT '',
    price       TEXT NOT NULL DEFAULT '',
    fetched_at  TEXT NOT NULL DEFAULT '',
    json_path   TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (platform, item_id)
);
CREATE INDEX IF NOT EXISTS idx_shopping_items_shop
    ON items (platform, shop_id);
CREATE TABLE IF NOT EXISTS shops (
    platform    TEXT NOT NULL,
    shop_id     TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    json_path   TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (platform, shop_id)
);
CREATE TABLE IF NOT EXISTS batches (
    platform    TEXT NOT NULL,
    batch_key   TEXT NOT NULL,
    json_path   TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (platform, batch_key)
);
"""


def db_path() -> Path:
    return config_manager.get_config_dir() / DB_NAME


def _connect(create: bool = True) -> sqlite3.Connection | None:
    path = db_path()
    if not create and not path.exists():
        return None
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(_SCHEMA)
    return conn


def _text(value, maximum=4096) -> str:
    if value is None:
        return ""
    if not isinstance(value, (str, int, float, bool)):
        return ""
    text = str(value)
    return text[:maximum]


def _payload_bytes(payload) -> bytes:
    try:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        raise ValueError("购物 JSON 归档内容无法序列化") from None
    if len(data) > MAX_JSON:
        raise ValueError("购物 JSON 归档超过大小预算")
    return data


def _item_values(platform: str, payload, relative: str):
    if not isinstance(payload, dict):
        return None
    if platform == "taobao":
        data = payload.get("data") if payload.get("kind") == "shop_item" else None
        if not isinstance(data, dict):
            return None
        item_id = _text(data.get("商品ID"), 128)
        if not item_id:
            return None
        return {
            "item_id": item_id, "title": _text(data.get("标题")),
            "shop_id": _text(data.get("店铺ID"), 128),
            "shop_name": _text(data.get("店铺")),
            "price": _text(data.get("价格"), 256),
            "fetched_at": _text(data.get("获取时间"), 64),
        }
    if platform == "douyin":
        item_id = _text(payload.get("product_id"), 128)
        if not item_id:
            return None
        return {
            "item_id": item_id, "title": _text(payload.get("title")),
            "shop_id": _text(payload.get("shop_id"), 128),
            "shop_name": "",
            "price": _text(payload.get("price_text"), 256),
            "fetched_at": _text(payload.get("parsed_at"), 64),
        }
    if platform == "bili":
        item = payload.get("item")
        if not isinstance(item, dict):
            return None
        item_id = _text(item.get("item_id"), 128)
        if not item_id:
            return None
        shop = payload.get("shop") if isinstance(payload.get("shop"), dict) else {}
        return {
            "item_id": item_id, "title": _text(item.get("title")),
            "shop_id": _text(shop.get("mid"), 128),
            "shop_name": _text(shop.get("name")),
            "price": _text(item.get("price_text"), 256),
            "fetched_at": _text(shop.get("parsed_at"), 64),
        }
    return None


def _shop_values(platform: str, payload):
    if not isinstance(payload, dict):
        return None
    if platform == "bili":
        shop = payload.get("shop")
        if isinstance(shop, dict) and _text(shop.get("mid"), 128):
            return {"shop_id": _text(shop.get("mid"), 128),
                    "name": _text(shop.get("name"))}
    return None


def _relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.name


_WRITES = {
    "item": (
        "INSERT INTO items (platform,item_id,title,shop_id,shop_name,price,"
        "fetched_at,json_path,payload_json,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(platform,item_id) DO UPDATE SET title=excluded.title,"
        "shop_id=excluded.shop_id,shop_name=excluded.shop_name,price=excluded.price,"
        "fetched_at=excluded.fetched_at,json_path=excluded.json_path,"
        "payload_json=excluded.payload_json,updated_at=excluded.updated_at"),
    "shop": (
        "INSERT INTO shops (platform,shop_id,name,json_path,payload_json,updated_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(platform,shop_id) DO UPDATE SET "
        "name=excluded.name,json_path=excluded.json_path,"
        "payload_json=excluded.payload_json,updated_at=excluded.updated_at"),
    "batch": (
        "INSERT INTO batches (platform,batch_key,json_path,payload_json,updated_at) "
        "VALUES(?,?,?,?,?) ON CONFLICT(platform,batch_key) DO UPDATE SET "
        "json_path=excluded.json_path,payload_json=excluded.payload_json,"
        "updated_at=excluded.updated_at"),
}


def _archive_row(platform: str, path, payload):
    if platform not in PLATFORMS:
        raise ValueError("未知购物平台，无法归档")
    path = Path(path)
    data = _payload_bytes(payload)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    root = config_manager.get_export_subdir_path(PLATFORMS[platform])
    relative = _relative(path, root)
    item = _item_values(platform, payload, relative)
    shop = _shop_values(platform, payload)
    if item:
        return "item", (platform, item["item_id"], item["title"], item["shop_id"],
                        item["shop_name"], item["price"], item["fetched_at"], relative,
                        data.decode("utf-8"), now)
    if shop:
        return "shop", (platform, shop["shop_id"], shop["name"], relative, data.decode("utf-8"), now)
    key = hashlib.sha256(relative.encode("utf-8")).hexdigest()
    return "batch", (platform, key, relative, data.decode("utf-8"), now)


def _store_batch(batch):
    """同类语句复用连接和事务，按源文件的遍历顺序处理同键覆盖。"""
    if not batch:
        return
    conn = _connect(create=True)
    if conn is None:
        raise OSError("购物归档数据库不可用")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for kind, sql in _WRITES.items():
            rows = [values for label, values in batch if kind == label]
            if rows:
                conn.executemany(sql, rows)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def archive_json(platform: str, path, payload) -> str:
    """Upsert one JSON sidecar into the archive; return its category label."""
    row = _archive_row(platform, path, payload)
    _store_batch([row])
    return row[0]


def _iter_json(root: Path, limit=20000):
    if not root.is_dir():
        return
    count = 0
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ("图片", "_backups") and not d.startswith(".archive-locks")]
        for name in files:
            if not name.lower().endswith(".json"):
                continue
            path = Path(base) / name
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_JSON:
                continue
            count += 1
            if count > limit:
                raise ValueError("购物 JSON 归档扫描超过目录预算")
            yield path


def reindex(export_root=None, *, dry_run=True) -> dict:
    """Scan existing JSON and report/apply an idempotent archive rebuild."""
    report = {"dry_run": bool(dry_run), "platforms": {}, "errors": []}
    for platform, category in PLATFORMS.items():
        root = (config_manager.export_category_path(category, Path(export_root))
                if export_root is not None else config_manager.get_export_subdir_path(category))
        stats = {"files": 0, "items": 0, "shops": 0, "batches": 0, "skipped": 0}
        batch = []
        batch_bytes = 0
        for path in _iter_json(root):
            stats["files"] += 1
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if dry_run:
                    _payload_bytes(payload)
                    item = _item_values(platform, payload, _relative(path, root))
                    shop = _shop_values(platform, payload)
                    stats["items" if item else "shops" if shop else "batches"] += 1
                else:
                    row = _archive_row(platform, path, payload)
                    size = len(row[1][-2].encode("utf-8"))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                stats["skipped"] += 1
                report["errors"].append({"platform": platform, "file": str(path),
                                         "error": str(exc)[:200]})
                continue
            if dry_run:
                continue
            # 数据库错误不可当作坏 JSON 跳过，也不能重试结果未知的提交。
            if batch and (len(batch) >= 64 or batch_bytes + size > MAX_JSON):
                _store_batch(batch)
                batch.clear()
                batch_bytes = 0
            batch.append(row)
            batch_bytes += size
            stats[{"item": "items", "shop": "shops", "batch": "batches"}[row[0]]] += 1
        _store_batch(batch)
        report["platforms"][platform] = stats
    report["total"] = {key: sum(int(item[key]) for item in report["platforms"].values())
                       for key in ("files", "items", "shops", "batches", "skipped")}
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="重建购物 JSON 的 SQLite 归档")
    parser.add_argument("--apply", action="store_true", help="写入归档（默认仅 dry-run）")
    parser.add_argument("--root", default="", help="仅用于隔离测试的导出根目录")
    args = parser.parse_args(argv)
    report = reindex(args.root or None, dry_run=not args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
