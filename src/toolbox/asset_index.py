# -*- coding: utf-8 -*-
"""资产管理「已获取资源」磁盘索引缓存（config/asset_index.db）。

归属：本库是可由源 json / 媒体目录重建的派生缓存，唯一写入方为本模块；
`download/.../video_data/_assets_index.json` 是本地扫描的增量缓存（另一类数据，
由 asset 页面写入），两者不互为副本，不存在跨库双写。


为什么需要：列表加载原本每次都把 download/已获取数据/ 下的全部 json（实测
6500+ 个 / 90MB）重新读一遍解析，再为算「预期图片数」把对应的 *_raw.json
再读一遍（另 78MB），最后还要做「条目 × 媒体组」的双循环匹配。单次加载 20s
起步，而切回资产管理页（on_show）每次都会触发一次。

这里把「json 解析结果 + 派生字段」按 (路径, mtime, size) 缓存进 sqlite：
- 未改动的 json 直接命中缓存（一条 SELECT 批量取回，无需逐个解析）；
- 新增/改动的 json 才重新解析，解析后回写；
- 关联的 *_raw.json 的 mtime/size 一并记录，raw 变了同样判失效
  （否则缓存的「预期图片数」会过期，影响「下载不完整」筛选与批量跳过判定）；
- 原始数据（「原始数据」字段，占 json 体积 95%）不进缓存，按需现读。
- 完成媒体匹配后的展示清单单独按来源目录入库；启动直接读取上一份完整清单，
  通知/选定子目录由 asset_delta 局部核对，完整扫描只由明确重建触发。
  局部记录变更和展示行在同一事务保存；未变行保留原排序键。
  下载、补图及删除回执同步保存清单，数据库读取不依赖逐文件扫描。

会被后台线程调用 → 每次操作短连接（开-关），禁止模块级共享连接。
"""

import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from contextlib import closing

_lock = threading.Lock()

# 缓存格式版本：派生字段口径变化时 +1，旧缓存自动全量重建
# v2：新增 _bili_bvid（B站动态指向的投稿 bvid，用于列表去重）
VER = 2
VIEW_VER = 1
SOURCE_EVENT_VER = 1
_SOURCE_EVENT_LIMIT = 50000

_db_path = None


def db_path():
    """索引库路径（进程内解析一次：get_config_dir 每次都要做写探针，不必反复解析）。"""
    global _db_path
    if _db_path is not None:
        return _db_path
    from toolbox.config_manager import get_config_dir
    _db_path = get_config_dir() / "asset_index.db"
    return _db_path


def _connect():
    p = db_path()
    os.makedirs(p.parent, exist_ok=True)
    conn = sqlite3.connect(p, timeout=15.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS asset_json ("
        "path TEXT PRIMARY KEY, mtime REAL, size INTEGER, "
        "raw_mtime REAL, raw_size INTEGER, payload TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS media_dir ("
        "dir TEXT PRIMARY KEY, mtime REAL, names TEXT, subs TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS asset_view_state ("
        "root TEXT, kind TEXT, version INTEGER, updated REAL, count INTEGER, "
        "metadata TEXT, PRIMARY KEY(root, kind))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS asset_view_row ("
        "root TEXT, kind TEXT, ordinal INTEGER, payload TEXT, "
        "PRIMARY KEY(root, kind, ordinal))")
    return conn


# ==================== 媒体目录内容缓存 ====================

def fetch_media_dirs() -> dict:
    """{目录路径: (mtime, [媒体文件名], [(子目录名, 子目录 mtime)])}"""
    out = {}
    try:
        with _lock:
            conn = _connect()
            try:
                for d, mtime, names, subs in conn.execute(
                        "SELECT dir, mtime, names, subs FROM media_dir"):
                    try:
                        out[d] = (mtime, json.loads(names), json.loads(subs))
                    except Exception:
                        continue
            finally:
                conn.close()
    except Exception:
        return {}
    return out


def upsert_media_dirs(rows):
    """rows: [(目录, mtime, [媒体文件名], [(子目录名, 子目录 mtime)])]"""
    if not rows:
        return
    data = [(_key(d), m, json.dumps(names, ensure_ascii=False),
             json.dumps(subs, ensure_ascii=False)) for d, m, names, subs in rows]
    try:
        with _lock:
            conn = _connect()
            try:
                conn.executemany(
                    "INSERT INTO media_dir(dir, mtime, names, subs) VALUES(?,?,?,?) "
                    "ON CONFLICT(dir) DO UPDATE SET mtime=excluded.mtime, "
                    "names=excluded.names, subs=excluded.subs", data)
                conn.commit()
            finally:
                conn.close()
    except Exception:
        pass


def prune_media_dirs(keep_dirs, root=None, *, cached=None):
    """只清理当前扫描根下的旧目录；空清单及未变的快照均不打开写连接。"""
    keep = {_key(d) for d in keep_dirs}
    if not keep:
        return 0
    scope = _key(os.path.abspath(root)) if root is not None else None
    return _prune(keep, cached, media=True, scope=scope)


def _key(path):
    """路径归一化为缓存键（Windows 大小写不敏感）。"""
    return os.path.normcase(str(path))


def _source_schema(conn):
    """可重建的发布路径日志；旧索引表不改动，版本不匹配拒绝。"""
    conn.execute(
        'CREATE TABLE IF NOT EXISTS asset_source_state ('
        'root TEXT PRIMARY KEY, version INTEGER, epoch TEXT, seq INTEGER, floor INTEGER)')
    conn.execute(
        'CREATE TABLE IF NOT EXISTS asset_source_event ('
        'root TEXT, seq INTEGER, path TEXT, published_ns INTEGER, PRIMARY KEY(root, seq))')


def _source_root(root):
    path = Path(root)
    from .media_file_guard import valid_name
    if (not path.is_absolute() or len(str(path)) > 16000 or len(path.parts) > 64
            or not all(valid_name(p) for p in path.parts[1:])):
        raise ValueError('asset_delta_path_invalid')
    return _key(path)


def _source_state(conn, root):
    state = conn.execute(
        'SELECT version, epoch, seq, floor FROM asset_source_state WHERE root=?', (root,)).fetchone()
    if state is None:
        state = (SOURCE_EVENT_VER, secrets.token_hex(16), 0, 0)
        conn.execute('INSERT INTO asset_source_state VALUES(?,?,?,?,?)', (root, *state))
    if (state[0] != SOURCE_EVENT_VER or type(state[1]) is not str or len(state[1]) != 32
            or any(c not in '0123456789abcdef' for c in state[1])
            or type(state[2]) is not int or type(state[3]) is not int
            or not 0 <= state[3] <= state[2] < 2**63 - 1):
        raise ValueError('asset_delta_recent_gap')
    return state


def append_source_event(root, relative_path, published_ns):
    """派生日志唯一写入入口；仅相对路径，事务序号，不保存正文。失败向上传递。"""
    root = _source_root(root)
    rel = Path(relative_path)
    from .media_file_guard import valid_name
    if (type(relative_path) is not str or rel.anchor or not rel.parts
            or len(relative_path) > 16000 or len(rel.parts) > 64
            or not all(valid_name(p) for p in rel.parts)
            or type(published_ns) is not int or not 0 <= published_ns < 2**63):
        raise ValueError('asset_delta_path_invalid')
    with _lock, closing(_connect()) as conn:
        _source_schema(conn)
        conn.execute('BEGIN IMMEDIATE')
        _, _, seq, floor = _source_state(conn, root)
        seq += 1
        conn.execute('INSERT INTO asset_source_event VALUES(?,?,?,?)',
                     (root, seq, os.path.normcase(rel.as_posix()).replace('\\', '/'), published_ns))
        floor = max(floor, seq - _SOURCE_EVENT_LIMIT)
        conn.execute('DELETE FROM asset_source_event WHERE root=? AND seq<=?', (root, floor))
        conn.execute('UPDATE asset_source_state SET seq=?, floor=? WHERE root=?', (seq, floor, root))
        conn.commit()


def read_source_events(root, marker=None, *, since_ns=0, limit=4097):
    """同一事务读取有界去重路径及位置；读取不消费日志，位置由展示事务保存。"""
    root = _source_root(root)
    if (type(since_ns) is not int or not 0 <= since_ns < 2**63
            or type(limit) is not int or not 1 <= limit <= 4097):
        raise ValueError('asset_delta_scope_changed')
    if marker is not None and (type(marker) is not dict or set(marker) != {'version', 'epoch', 'seq'}
            or marker.get('version') != SOURCE_EVENT_VER or type(marker.get('version')) is not int
            or type(marker.get('epoch')) is not str or len(marker['epoch']) != 32
            or any(c not in '0123456789abcdef' for c in marker['epoch'])
            or type(marker.get('seq')) is not int or not 0 <= marker['seq'] < 2**63):
        raise ValueError('asset_delta_recent_gap')
    with _lock, closing(_connect()) as conn:
        _source_schema(conn)
        conn.execute('BEGIN IMMEDIATE')
        version, epoch, seq, floor = _source_state(conn, root)
        after = 0 if marker is None else marker['seq']
        if (marker is not None and marker['epoch'] != epoch) or not floor <= after <= seq:
            raise ValueError('asset_delta_recent_gap')
        rows = conn.execute(
            'SELECT path, MAX(seq) FROM asset_source_event '
            'WHERE root=? AND seq>? AND seq<=? AND published_ns>=? '
            'GROUP BY path ORDER BY MAX(seq) LIMIT ?',
            (root, after, seq, since_ns, limit)).fetchall()
        conn.commit()
    return rows, {'version': version, 'epoch': epoch, 'seq': seq}


def source_cursor(root):
    """读取当前位置，不读取事件、不受裁剪缺口阻塞；用于完整核对开始时。"""
    root = _source_root(root)
    with _lock, closing(_connect()) as conn:
        _source_schema(conn)
        conn.execute('BEGIN IMMEDIATE')
        version, epoch, seq, _ = _source_state(conn, root)
        conn.commit()
    return {'version': version, 'epoch': epoch, 'seq': seq}


def fetch_view(root, kind="entries"):
    """读取完成的展示清单，不访问资源目录；缺失/损坏返回 None，空清单可命中。"""
    root = _key(os.path.abspath(root))
    try:
        with _lock:
            conn = _connect()
            try:
                conn.execute("BEGIN")
                state = conn.execute(
                    "SELECT version, updated, count, metadata FROM asset_view_state "
                    "WHERE root=? AND kind=?", (root, kind)).fetchone()
                if not state or state[0] != VIEW_VER:
                    return None
                items = [json.loads(row[0]) for row in conn.execute(
                    "SELECT payload FROM asset_view_row WHERE root=? AND kind=? "
                    "ORDER BY ordinal", (root, kind))]
                if len(items) != state[2] or any(not isinstance(it, dict) for it in items):
                    return None
                metadata = json.loads(state[3])
                if not isinstance(metadata, dict):
                    return None
                return {"items": items, "updated": state[1], "metadata": metadata}
            finally:
                conn.close()
    except Exception:
        return None


def _view_ordinals(old, payloads):
    """保留所有未变行的排序键；同数量的增删/改序也不改写中间整段。"""
    from difflib import SequenceMatcher
    matches = SequenceMatcher(None, [p for _, p in old], payloads, autojunk=False)
    anchors = [(b + i, old[a + i][0]) for a, b, size in matches.get_matching_blocks()
               for i in range(size)]
    # 兼容旧库连续编号。空位不足时只释放紧邻锚点，直到局部有空位。
    while True:
        bounded = [(-1, None), *anchors, (len(payloads), None)]
        crowded = next((i for i, (left, right) in enumerate(zip(bounded, bounded[1:]))
                        if left[1] is not None and right[1] is not None
                        and right[1] - left[1] < right[0] - left[0]), None)
        if crowded is None:
            break
        anchors.pop(crowded)
    order = []
    for (li, lo), (ri, ro) in zip(bounded, bounded[1:]):
        count = ri - li - 1
        step = (ro - lo) // (count + 1) if lo is not None and ro is not None else 1024
        start = lo + step if lo is not None else (ro - count * step if ro is not None else 0)
        order.extend(range(start, start + count * step, step))
        if ro is not None:
            order.append(ro)
    return order


def save_view(root, items, kind="entries", metadata=None, *, records=(), removed_records=()):
    """同一事务比较和更新展示清单；不变时保留版本时间，失败保留上一份清单。"""
    root = _key(os.path.abspath(root))
    try:
        payloads = [json.dumps({k: v for k, v in item.items() if k != "raw_data"},
                               ensure_ascii=False) for item in items]
        meta = json.dumps(metadata or {}, ensure_ascii=False)
        with _lock, closing(_connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = conn.execute(
                "SELECT version, count, metadata FROM asset_view_state WHERE root=? AND kind=?",
                (root, kind)).fetchone()
            old = conn.execute(
                "SELECT ordinal, payload FROM asset_view_row WHERE root=? AND kind=? ORDER BY ordinal",
                (root, kind)).fetchall()
            order = _view_ordinals(old, payloads)
            previous = dict(old)
            changed = [(root, kind, key, payload) for key, payload in zip(order, payloads)
                       if previous.get(key) != payload]
            removed = list(previous.keys() - set(order))
            if (not changed and not removed and not records and not removed_records
                    and state == (VIEW_VER, len(payloads), meta)):
                return True
            if removed_records:
                conn.executemany("DELETE FROM asset_json WHERE path=?",
                                 [(_key(p),) for p in removed_records])
            if records:
                conn.executemany(
                    "INSERT INTO asset_json(path,mtime,size,raw_mtime,raw_size,payload) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime,size=excluded.size,"
                    "raw_mtime=excluded.raw_mtime,raw_size=excluded.raw_size,payload=excluded.payload",
                    [(_key(p), m, s, rm, rs, pay) for p, m, s, rm, rs, pay in records])
            for i in range(0, len(removed), 400):
                keys = removed[i:i + 400]
                marks = ",".join("?" * len(keys))
                conn.execute("DELETE FROM asset_view_row WHERE root=? AND kind=? "
                             f"AND ordinal IN ({marks})", (root, kind, *keys))
            if changed:
                conn.executemany(
                    "INSERT INTO asset_view_row(root,kind,ordinal,payload) VALUES(?,?,?,?) "
                    "ON CONFLICT(root,kind,ordinal) DO UPDATE SET payload=excluded.payload", changed)
            conn.execute(
                "INSERT INTO asset_view_state(root,kind,version,updated,count,metadata) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(root,kind) DO UPDATE SET "
                "version=excluded.version, updated=excluded.updated, "
                "count=excluded.count, metadata=excluded.metadata",
                (root, kind, VIEW_VER, time.time(), len(payloads), meta))
            conn.commit()
        return True
    except Exception:
        return False


def fetch_all() -> dict:
    """{normcase(path): (mtime, size, raw_mtime, raw_size, payload_str)} 批量取回。"""
    out = {}
    try:
        with _lock:
            conn = _connect()
            try:
                cur = conn.execute(
                    "SELECT path, mtime, size, raw_mtime, raw_size, payload "
                    "FROM asset_json")
                for path, mtime, size, rm, rs, payload in cur:
                    if payload:
                        out[path] = (mtime, size, rm, rs, payload)
            finally:
                conn.close()
    except Exception:
        return {}
    return out


def fetch_paths(paths) -> dict:
    """精确读取关联来源的解析行；局部核对不加载整张 JSON 缓存表。"""
    keys = list({_key(p) for p in paths})
    out = {}
    if not keys:
        return out
    with _lock, closing(_connect()) as conn:
        for start in range(0, len(keys), 400):
            batch = keys[start:start + 400]
            marks = ','.join('?' for _ in batch)
            for path, *values in conn.execute(
                    'SELECT path,mtime,size,raw_mtime,raw_size,payload FROM asset_json '
                    f'WHERE path IN ({marks})', batch):
                out[path] = tuple(values)
    return out


def upsert_many(rows):
    """rows: [(path, mtime, size, raw_mtime, raw_size, payload_str), ...]"""
    if not rows:
        return
    data = [(_key(p), m, s, rm, rs, pay) for p, m, s, rm, rs, pay in rows]
    try:
        with _lock:
            conn = _connect()
            try:
                conn.executemany(
                    "INSERT INTO asset_json"
                    "(path, mtime, size, raw_mtime, raw_size, payload) "
                    "VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, "
                    "size=excluded.size, raw_mtime=excluded.raw_mtime, "
                    "raw_size=excluded.raw_size, payload=excluded.payload", data)
                conn.commit()
            finally:
                conn.close()
    except Exception:
        pass


def prune(keep_paths, *, cached=None):
    """删除已不存在的 json 的缓存行（keep_paths 为空时跳过，防目录临时不可读清空）。"""
    keep = {_key(p) for p in keep_paths}
    return _prune(keep, cached, media=False) if keep else 0


def _prune(keep, cached, *, media, scope=None):
    # 扫描已取过全量键时直接求差，避免每个根目录再读一次全表。
    table, column = ("media_dir", "dir") if media else ("asset_json", "path")

    def stale_keys(keys):
        return [key for key in keys if key not in keep and (scope is None or
                key == scope or key.startswith(scope + os.sep))]

    try:
        stale = stale_keys(cached) if cached is not None else None
        if stale == []:
            return 0
        with _lock, closing(_connect()) as conn:
            if stale is None:
                stale = stale_keys(r[0] for r in conn.execute(f"SELECT {column} FROM {table}"))
            removed = 0
            for i in range(0, len(stale), 400):
                keys = stale[i:i + 400]
                marks = ",".join("?" * len(keys))
                removed += conn.execute(
                    f"DELETE FROM {table} WHERE {column} IN ({marks})", keys).rowcount
            if stale:
                conn.commit()
            return removed
    except Exception:
        return 0


def clear():
    """清空缓存（用户手动「重建索引」或排查问题时用）。"""
    try:
        with _lock:
            conn = _connect()
            try:
                conn.execute("DELETE FROM asset_json")
                conn.execute("DELETE FROM media_dir")
                conn.execute("DELETE FROM asset_view_row")
                conn.execute("DELETE FROM asset_view_state")
                conn.commit()
            finally:
                conn.close()
        return True
    except Exception:
        return False


def invalidate_paths(paths, *, root=None, db_path=None) -> int:
    """使已改源 JSON 的派生缓存失效；不建库/表、不扫描或修改源文件。

    root 为「已获取数据」根时，同时失效父导出根目录的展示清单；资产页
    普通条目清单以该父目录为 root。显式 db_path 仅用于独立存储/隔离验证。
    """
    from pathlib import Path
    keys = set()
    scopes = set()
    boundary = _key(os.path.abspath(root)) if root is not None else None
    if boundary:
        scopes.update((boundary, _key(os.path.dirname(boundary))))
    for path in paths or []:
        key = _key(os.path.abspath(path))
        if boundary:
            try:
                if os.path.commonpath((boundary, key)) != boundary:
                    continue
            except ValueError:
                continue
        keys.add(key)
        if not boundary:
            parent = os.path.dirname(key)
            scopes.update((_key(parent), _key(os.path.dirname(parent)),
                           _key(os.path.dirname(os.path.dirname(parent)))))
    if not keys:
        return 0
    path = Path(db_path) if db_path is not None else globals()["db_path"]()
    if not path.is_file():
        return 0
    try:
        with _lock:
            conn = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=15)
            try:
                conn.execute("PRAGMA busy_timeout=15000")
                tables = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                with conn:
                    before = conn.total_changes
                    if "asset_json" in tables:
                        conn.executemany("DELETE FROM asset_json WHERE path=?",
                                         ((key,) for key in keys))
                    for table in ("asset_view_row", "asset_view_state"):
                        if table in tables:
                            conn.executemany(f"DELETE FROM {table} WHERE root=?",
                                             ((scope,) for scope in scopes))
                    invalidated = conn.total_changes - before
                return invalidated
            finally:
                conn.close()
    except (OSError, sqlite3.Error):
        return 0


def stats():
    """缓存概览：(json 缓存行数, 媒体目录缓存行数, 数据库文件字节数)。"""
    try:
        with _lock:
            conn = _connect()
            try:
                n1 = conn.execute("SELECT COUNT(*) FROM asset_json").fetchone()[0]
                n2 = conn.execute("SELECT COUNT(*) FROM media_dir").fetchone()[0]
            finally:
                conn.close()
        return n1, n2, db_path().stat().st_size
    except Exception:
        return 0, 0, 0


__all__ = ["VER", "VIEW_VER", "db_path", "fetch_all", "upsert_many", "prune", "clear", "invalidate_paths",
           "fetch_view", "save_view",
           "stats", "fetch_media_dirs", "upsert_media_dirs", "prune_media_dirs"]
