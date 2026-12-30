"""腾讯文档监控 · 正文本地存档。

链路：预览抓取 → 逐页正文落 SQLite（新增 / 修改 / 删除变更）→ 自动写 Markdown 快照。

与 tables.py 的表格同步保持同一套增量口径：
- 页面 id（AI 文档侧栏的 data-block-id）作为主键；
- 内容哈希变化 = 修改；本地有、本次完整抓取里没有 = 删除；
- 页面树没展开全 / 单页回退等不完整抓取，绝不删除本地历史，避免误删。

本模块是 pages.db 的唯一写入方；schema v3 追加 page_formats，不改旧正文表。
page_assets 是当前页面的图片清单（派生文件在正文图片/），不是历史版本库。
page_formats 是按文档/页面主键保存的已验证惰性 HTML 排版片段；历史版本仍由 versions 写入。
旧正文没有图片清单时仍可读取，重新抓取后才补图；旧图片文件不自动删除。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone, timedelta
from pathlib import Path

from . import config as cfg_mod
from . import storage_guard as guard
from .resource_guard import ResourceLimitError, reserve_output

CST = timezone(timedelta(hours=8))
CHANGE_TEXT_LIMIT = 4000   # 变更记录里的正文摘录上限，避免历史版本把库撑大

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    doc_key TEXT, page_id TEXT, title TEXT, level INTEGER, page_order INTEGER,
    page_url TEXT, content TEXT, content_hash TEXT, fetched_at TEXT,
    PRIMARY KEY (doc_key, page_id));
CREATE TABLE IF NOT EXISTS page_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT,
    doc_key TEXT, page_id TEXT, page_title TEXT,
    kind TEXT, summary TEXT, before_text TEXT, after_text TEXT);
CREATE INDEX IF NOT EXISTS idx_pages_doc ON pages (doc_key, page_order);
CREATE INDEX IF NOT EXISTS idx_page_changes_doc ON page_changes (doc_key, ts);
CREATE TABLE IF NOT EXISTS page_assets (
    doc_key TEXT NOT NULL, page_id TEXT NOT NULL, images_json TEXT NOT NULL,
    PRIMARY KEY (doc_key, page_id));
CREATE TABLE IF NOT EXISTS archive_meta (key TEXT PRIMARY KEY, value TEXT);
"""
_SCHEMA_V2 = _SCHEMA
_SCHEMA += """
CREATE TABLE IF NOT EXISTS page_formats (
    doc_key TEXT NOT NULL, page_id TEXT NOT NULL, html TEXT NOT NULL,
    PRIMARY KEY (doc_key, page_id));
"""


def now_str() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")


def db_path() -> Path:
    return cfg_mod.pages_db_path()


def _legacy_schemas():
    core = _SCHEMA.split("CREATE TABLE IF NOT EXISTS page_assets")[0]
    return (core, core + "CREATE TABLE IF NOT EXISTS archive_meta (key TEXT PRIMARY KEY, value TEXT);")


@guard.serialized(db_path)
def init_db(path=None) -> Path:
    _check_active()
    path = guard.checked_path(path or db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(guard.connect(path)) as conn:
        guard.initialize(conn, path, _SCHEMA + guard.CAPTURE_SCHEMA, version=3,
            legacy=(_SCHEMA, _SCHEMA_V2, _SCHEMA_V2 + guard.CAPTURE_SCHEMA, *_legacy_schemas()),
            suffix=".pre-body-layout-v3.bak", meta_version=True, versioned_backup=True)
    _check_active()
    return path


@guard.capture_input()
@guard.serialized(db_path, 1)
def capture_ticket(doc_key: str, path=None) -> int:
    path = init_db(path)
    with closing(guard.connect(path)) as conn, conn:
        guard.configure(conn)
        conn.execute("BEGIN IMMEDIATE")
        ticket = guard.issue_ticket(conn, doc_key)
        guard.commit(conn)
    return ticket




# ==================== 写入 ====================

def _check_active() -> None:
    # 本地浏览/导出不建立会话；采集链路内沿用已固定的身份。
    from .browser_identity import check_active
    check_active()


def _hash(title: str, content: str) -> str:
    return hashlib.md5(f"{title}\n{content}".encode("utf-8")).hexdigest()


def _clip(text: str, limit: int = CHANGE_TEXT_LIMIT) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


def _first_line(text: str, limit: int = 60) -> str:
    for line in str(text or "").splitlines():
        line = line.strip()
        if line:
            return line[:limit]
    return "（空白页）"


def _page_url(doc: dict, page_id: str) -> str:
    url = str(doc.get("url") or "")
    if (doc.get("kind") or "").lower() == "aio" and page_id != "main":
        return f"{url.split('?', 1)[0]}?p={page_id}"
    return url


def _decode_images(value: str) -> list[dict]:
    try:
        rows = json.loads(value)
    except (TypeError, ValueError):
        return []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _image_json(images) -> str:
    """仅持久化约定的展示字段；不保存来源票据、原始 URL 或浏览器状态。"""
    fields = ("key", "name", "path", "status", "error", "width", "height")
    rows = [{key: image.get(key, 0 if key in ("width", "height") else "")
             for key in fields} for image in images if isinstance(image, dict)]
    return json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _keep_downloaded_images(images: list[dict], previous: str | None) -> list[dict]:
    """来源相同而本次下载失败时，保留仍有效的旧文件，并明确显示本次失败。"""
    prior = {row.get("key"): row for row in _decode_images(previous)}
    result = []
    for image in images:
        image = dict(image)
        old = prior.get(image.get("key")) or {}
        if image.get("status") == "failed" and old.get("status") == "downloaded":
            try:
                from .body_images import safe_image_path
                safe_image_path(old.get("path") or "")
            except (OSError, ValueError):
                pass
            else:
                image = {**old, "error": "本次下载失败，保留已有图片"}
        result.append(image)
    return result


@guard.serialized(db_path, 4)
def save_preview(doc: dict, pages: list[dict], text: str, complete: bool = True,
                 path=None, *, expected_generation: int | None = None,
                 directory_order: bool = False) -> dict:
    """把本次预览的逐页正文落库，并返回增量统计 + 自动快照路径。"""
    _check_active()
    doc_key = str(doc.get("key") or "")
    if not doc_key:
        raise ValueError("文档缺少 key，无法存档")
    from . import body_preview as limits
    if type(pages) is not list or len(pages) > limits.MAX_PAGES:
        limits.quota()
    if (type(directory_order) is not bool
            or (directory_order and str(doc.get("kind") or "").lower() != "aio")):
        limits._fail('input')
    if directory_order:
        # A fully read HTTP directory can establish order without authorizing
        # deletion. Partial/cancelled browser windows never opt into this path.
        directory_ids = set()
        if not pages:
            limits._fail('input')
        for index, item in enumerate(pages, 1):
            _check_active()
            if (type(item) is not dict or type(item.get('id')) is not str
                    or limits._KEY.fullmatch(item['id']) is None
                    or item['id'] in directory_ids
                    or type(item.get('order')) is not int or item['order'] != index
                    or type(item.get('level')) is not int or not 0 <= item['level'] <= 32):
                limits._fail('input')
            directory_ids.add(item['id'])
    html_total = 0
    for item in pages:
        _check_active()
        if type(item) is not dict:
            limits._fail()
        html_total += limits.html_bytes(item.get('html', ''),
            image_count=len(item.get('images') or []), check=_check_active)
        if html_total > limits.MAX_HTML_BYTES:
            limits.quota()
    # AIO 页面树可折叠、可虚拟化；DOM 中未返回的页不能据此判定云端已删除。
    # 在存储边界再次保护，避免旧采集器误报 complete=True 导致批量丢页。
    complete = bool(complete and str(doc.get("kind") or "").lower() != "aio")
    _check_active()
    path = init_db(path)
    _check_active()
    now = now_str()
    stats = {"pages": len(pages), "chars": len(text or ""),
             "added": 0, "updated": 0, "removed": 0, "skipped": 0,
             "complete": bool(complete)}
    with closing(guard.connect(path)) as conn, conn:
        _check_active()
        guard.configure(conn)
        conn.execute("BEGIN IMMEDIATE")
        guard.assert_ticket(conn, doc_key, expected_generation)
        old_formats = _preview_read_limits(conn, doc_key)
        old = {row[0]: {"title": row[1], "level": row[2], "order": row[3],
                        "content": row[4], "hash": row[5]}
               for row in conn.execute(
                   "SELECT page_id, title, level, page_order, content, content_hash "
                   "FROM pages WHERE doc_key=?", (doc_key,))}
        old_assets = {row[0]: row[1] for row in conn.execute(
            "SELECT page_id, images_json FROM page_assets WHERE doc_key=?", (doc_key,))}
        if directory_order and len(set(old) | directory_ids) > limits.MAX_PAGES:
            limits.quota()
        next_order = max((int(item.get("order") or 0) for item in old.values()), default=0) + 1
        seen: set[str] = set()
        for index, item in enumerate(pages, 1):
            _check_active()
            page_id = str(item.get("id") or f"p{index}")
            title = str(item.get("title") or f"第 {index} 篇")
            seen.add(page_id)
            if item.get("error"):
                if directory_order and page_id in old:
                    # Failed content stays intact; its validated directory
                    # position is independent of the body download result.
                    conn.execute(
                        "UPDATE pages SET level=?, page_order=? WHERE doc_key=? AND page_id=?",
                        (item['level'], index, doc_key, page_id))
                stats["skipped"] += 1      # 本篇抓取失败：保留旧正文，不覆盖
                continue
            content = str(item.get("text") or "")
            h = _hash(title, content)
            prev = old.get(page_id)
            if directory_order:
                page_order = index
            elif not complete:
                # 部分目录的序号只是当前窗口内的位置，不能覆盖已存全局顺序。
                page_order = int(prev.get("order") or index) if prev else next_order
                if prev is None:
                    next_order += 1
            else:
                page_order = int(item.get("order") or index)
            previous_images = old_assets.get(page_id)
            images_json = (_image_json(_keep_downloaded_images(
                               item.get("images") or [], previous_images))
                           if "images" in item else previous_images)
            images_changed = images_json != previous_images
            page_html = item.get('html', '')
            format_changed = page_html != old_formats.get(page_id, '')
            _check_active()
            if prev is None:
                stats["added"] += 1
                conn.execute(
                    "INSERT INTO pages VALUES (?,?,?,?,?,?,?,?,?)",
                    (doc_key, page_id, title, int(item.get("level") or 0), page_order,
                     _page_url(doc, page_id), content, h, now))
                conn.execute(
                    "INSERT INTO page_changes (ts,doc_key,page_id,page_title,kind,"
                    "summary,before_text,after_text) VALUES (?,?,?,?,?,?,?,?)",
                    (now, doc_key, page_id, title, "新增",
                     _first_line(content), "", _clip(content)))
            elif prev["hash"] != h or images_changed or format_changed:
                stats["updated"] += 1
                if prev["title"] != title:
                    summary = f"标题变更：{prev['title']} → {title}"[:120]
                elif prev["hash"] != h:
                    summary = f"正文 {len(prev['content'])} → {len(content)} 字"
                elif images_changed:
                    summary = "正文图片清单变更"
                else:
                    summary = "正文排版变更"
                conn.execute(
                    "UPDATE pages SET title=?, level=?, page_order=?, page_url=?, "
                    "content=?, content_hash=?, fetched_at=? "
                    "WHERE doc_key=? AND page_id=?",
                    (title, int(item.get("level") or 0), page_order,
                     _page_url(doc, page_id), content, h, now, doc_key, page_id))
                conn.execute(
                    "INSERT INTO page_changes (ts,doc_key,page_id,page_title,kind,"
                    "summary,before_text,after_text) VALUES (?,?,?,?,?,?,?,?)",
                    (now, doc_key, page_id, title, "修改", summary,
                     _clip(prev["content"]), _clip(content)))
            else:
                conn.execute(
                    "UPDATE pages SET title=?, level=?, page_order=?, page_url=?, "
                    "fetched_at=? WHERE doc_key=? AND page_id=?",
                    (title, int(item.get("level") or 0), page_order,
                     _page_url(doc, page_id), now, doc_key, page_id))
            if images_json is not None:
                conn.execute(
                    "INSERT INTO page_assets VALUES (?,?,?) "
                    "ON CONFLICT(doc_key,page_id) DO UPDATE SET images_json=excluded.images_json",
                    (doc_key, page_id, images_json))
            conn.execute(
                "INSERT INTO page_formats VALUES (?,?,?) "
                "ON CONFLICT(doc_key,page_id) DO UPDATE SET html=excluded.html",
                (doc_key, page_id, page_html))
            _check_active()

        if directory_order:
            # Pages missing from this directory remain archived after the
            # current tree, in their previous relative order. No deletion
            # receipt is implied by the directory's ordering evidence.
            retained = sorted(set(old) - seen, key=lambda key: (old[key]['order'], key))
            for index, page_id in enumerate(retained, len(pages) + 1):
                _check_active()
                conn.execute(
                    "UPDATE pages SET page_order=? WHERE doc_key=? AND page_id=?",
                    (index, doc_key, page_id))
        stats["retained"] = len(set(old) - seen) if not complete else 0
        if complete:
            for page_id, prev in old.items():
                _check_active()
                if page_id in seen:
                    continue
                stats["removed"] += 1
                conn.execute("DELETE FROM pages WHERE doc_key=? AND page_id=?",
                             (doc_key, page_id))
                conn.execute("DELETE FROM page_assets WHERE doc_key=? AND page_id=?",
                             (doc_key, page_id))
                conn.execute("DELETE FROM page_formats WHERE doc_key=? AND page_id=?",
                             (doc_key, page_id))
                conn.execute(
                    "INSERT INTO page_changes (ts,doc_key,page_id,page_title,kind,"
                    "summary,before_text,after_text) VALUES (?,?,?,?,?,?,?,?)",
                    (now, doc_key, page_id, prev["title"], "删除",
                     prev["title"], _clip(prev["content"]), ""))
        _preview_read_limits(conn, doc_key)
        _check_active()
        guard.commit(conn)
        _check_active()

    try:
        _check_active()
        # 不完整抓取时从已提交库生成快照，失败页面继续保留上次成功内容。
        saved_pages = preview_pages(doc_key, path=path)
        from .preview_content import markdown_for_pages
        target = snapshot_path(doc)
        stats["file"] = str(export_snapshot(
            doc, markdown_for_pages(saved_pages, relative_to=target.parent), path=target))
        _check_active()
        stats["images"] = sum(len(page.get("images") or []) for page in saved_pages)
    except ResourceLimitError:
        from . import http_api
        scope = http_api._JOB_IDENTITY.get()
        if scope is not None:
            scope.stop()
        raise
    except Exception as exc:  # noqa: BLE001 - 快照失败不影响预览
        from .http_api import SessionStopped
        from .job_runtime import JobRuntimeError
        if isinstance(exc, (SessionStopped, JobRuntimeError)):
            raise
        _check_active()
        stats["file_error"] = "当前正文已保存，但自动快照保存失败，请检查磁盘空间后重试"
    try:
        _check_active()
        from . import versions
        stats["version"] = versions.capture_body(
            doc, path=path, complete=bool(complete and not stats["skipped"]))
        _check_active()
    except ResourceLimitError:
        from . import http_api
        scope = http_api._JOB_IDENTITY.get()
        if scope is not None:
            scope.stop()
        raise
    except Exception as exc:  # noqa: BLE001 - 版本失败不能丢失刚提交的正文，调用方单独展示
        from .http_api import SessionStopped
        from .job_runtime import JobRuntimeError
        if isinstance(exc, (SessionStopped, JobRuntimeError)):
            raise
        _check_active()
        stats["version_error"] = "当前正文已保存，但采集版本保存失败，请检查磁盘空间后重试"
    _check_active()
    return stats


def snapshot_path(doc: dict) -> Path:
    return cfg_mod.docs_dir() / f"{cfg_mod.doc_stem(doc)}.md"


def export_snapshot(doc: dict, text: str, path=None) -> Path:
    """写一份自动更新的 Markdown 快照（每次预览覆盖，历史变化在 page_changes 里）。"""
    _check_active()
    target = guard.checked_path(path) if path else None
    ts = now_str()
    body = (f"# {doc.get('name') or doc.get('key')}\n\n"
            f"> 来源：{doc.get('url') or ''}  \n"
            f"> 自动存档：{ts}\n\n"
            f"{str(text or '').strip()}\n")
    _check_active()
    peak = len(body.encode("utf-8-sig")) + body.count("\n") * (len(os.linesep) - 1)
    with reserve_output(target, peak, check=_check_active):
        target = guard.checked_path(target or snapshot_path(doc))
        _check_active()
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
        failed = False
        try:
            _check_active()
            with os.fdopen(fd, "w", encoding="utf-8-sig") as stream:
                fd = None
                _check_active()
                stream.write(body)
                _check_active()
                stream.flush()
                os.fsync(stream.fileno())
            _check_active()
            with guard.effect():
                guard.checked_path(target)
                os.replace(temporary, target)
                guard.sync_parent(target)
            _check_active()
        except BaseException:
            failed = True
            raise
        finally:
            try:
                if fd is not None:
                    os.close(fd)
                if os.path.exists(temporary):
                    os.unlink(temporary)
            except OSError:
                if not failed:
                    raise
    return target


# ==================== 读取 ====================

def _local_body_files(path):
    """Observe a closed DB; this is not handle-level TOCTOU isolation."""
    from . import local_access as local
    result = []
    for suffix in ('', '-wal', '-shm', '-journal'):
        local.active_operation().step()
        candidate = local._local_path(path.with_name(path.name + suffix), file=True)
        try:
            info = candidate.stat()
        except FileNotFoundError:
            result.append(None)
            continue
        if suffix in ('-wal', '-journal') and info.st_size:
            local._reject('busy')
        result.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
    return tuple(result)


def _local_body_schema(conn):
    from . import local_access as local
    local.active_operation().check()
    declared = conn.execute('PRAGMA user_version').fetchone()[0]
    if type(declared) is not int or declared not in (0, 1, 2, 3):
        local._reject()
    bounds = conn.execute("SELECT COUNT(*),COALESCE(MAX(length(CAST(sql AS BLOB))),0),"
        "COALESCE(SUM(length(CAST(sql AS BLOB))),0) FROM sqlite_master "
        "WHERE name NOT GLOB 'sqlite_autoindex_*' AND name!='sqlite_sequence'").fetchone()
    if not bounds or bounds[0] > 32 or bounds[1] > 65536 or bounds[2] > 262144:
        local._reject('resources')
    rows = conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master "
                        "WHERE name NOT GLOB 'sqlite_autoindex_*' AND name!='sqlite_sequence' LIMIT 33").fetchmany(33)
    if any(any(type(value) is not str for value in row) for row in rows):
        local._reject()
    actual = {(row[0], row[1]): (row[2], guard._normalize(row[3])) for row in rows}
    if not actual and declared == 0:
        return False, False, False
    known = (_SCHEMA, _SCHEMA + guard.CAPTURE_SCHEMA, _SCHEMA_V2,
             _SCHEMA_V2 + guard.CAPTURE_SCHEMA, *_legacy_schemas())
    if not any(actual == guard._template(script) for script in known):
        local._reject()
    if ('table', 'archive_meta') in actual:
        row = conn.execute("SELECT typeof(value),length(CAST(value AS BLOB)) "
                           "FROM archive_meta WHERE key='schema_version' LIMIT 1").fetchone()
        if row:
            if row[0] != 'text' or row[1] != 1:
                local._reject()
            value = conn.execute("SELECT value FROM archive_meta WHERE key='schema_version' LIMIT 1").fetchone()[0]
            if value not in ('1', '2', '3'):
                local._reject()
    return True, ('table', 'page_assets') in actual, ('table', 'page_formats') in actual


def _local_body_pages(conn, doc_key, has_assets, has_formats=False):
    from . import local_access as local, body_cache, body_preview as limits
    operation = local.active_operation()
    operation.check()
    # Quota/type SQL and bounded materialization use the same read transaction.
    row = conn.execute("SELECT COUNT(*),COALESCE(SUM(length(CAST(content AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(content AS BLOB))),0),COALESCE(MAX(length(CAST(title AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(page_id AS BLOB))),0),COALESCE(MAX(length(CAST(fetched_at AS BLOB))),0) "
        "FROM pages WHERE doc_key=?", (doc_key,)).fetchone()
    if (not row or row[0] > limits.MAX_PAGES or row[1] > limits.MAX_PAGE_TEXT_BYTES
            or row[2] > limits.MAX_PAGE_BYTES or row[3] > 2048 or row[4] > 256 or row[5] > 19):
        local._reject('resources')
    invalid = conn.execute("SELECT COUNT(*) FROM pages WHERE doc_key=? AND ("
        "typeof(page_id)!='text' OR typeof(title)!='text' OR typeof(content)!='text' OR "
        "typeof(fetched_at)!='text' OR typeof(level)!='integer' OR level<0 OR level>32 OR "
        "typeof(page_order)!='integer' OR page_order<0 OR page_order>?)", (doc_key, limits.MAX_PAGES)).fetchone()
    if not invalid or invalid[0]:
        local._reject()
    assets, nodes, total_images = {}, 0, 0
    if has_assets:
        row = conn.execute("SELECT COUNT(*),COALESCE(SUM(length(CAST(images_json AS BLOB))),0),"
            "COALESCE(MAX(length(CAST(images_json AS BLOB))),0),COALESCE(MAX(length(CAST(page_id AS BLOB))),0) "
            "FROM page_assets WHERE doc_key=?", (doc_key,)).fetchone()
        if (not row or row[0] > limits.MAX_PAGES or row[1] > limits.MAX_IMAGE_JSON_TOTAL
                or row[2] > limits.MAX_IMAGE_JSON_BYTES or row[3] > 256):
            local._reject('resources')
        invalid = conn.execute("SELECT COUNT(*) FROM page_assets a WHERE doc_key=? AND ("
            "typeof(page_id)!='text' OR typeof(images_json)!='text' OR NOT EXISTS "
            "(SELECT 1 FROM pages p WHERE p.doc_key=a.doc_key AND p.page_id=a.page_id))", (doc_key,)).fetchone()
        if not invalid or invalid[0]:
            local._reject()
        cursor = conn.execute('SELECT page_id,images_json FROM page_assets WHERE doc_key=? LIMIT ?',
                              (doc_key, limits.MAX_PAGES + 1))
        def pairs(values):
            result = {}
            for key, value in values:
                if key in result:
                    local._reject()
                result[key] = value
            return result
        while True:
            operation.check()
            rows = cursor.fetchmany(16)
            if not rows:
                break
            for page_id, encoded in rows:
                operation.step()
                if not body_cache._key(page_id):
                    local._reject()
                nodes = body_cache._guarded(limits.json_preflight, encoded, nodes=nodes)
                try:
                    images = json.loads(encoded, object_pairs_hook=pairs,
                                        parse_constant=lambda _: local._reject())
                except (ValueError, UnicodeError, RecursionError, OverflowError):
                    local._reject()
                if type(images) is not list or len(images) > 200:
                    local._reject('resources')
                total_images += len(images)
                if total_images > limits.MAX_IMAGES:
                    local._reject('resources')
                body_cache._guarded(limits._pages, {'key': doc_key}, [{'id': page_id,
                    'title': '', 'level': 0, 'order': 0, 'text': '', 'html': '', 'error': '', 'fetched_at': '',
                    'images_captured': True, 'images': images}])
                assets[page_id] = images
    formats = body_cache._guarded(_format_records, conn, doc_key,
        check=operation.check) if has_formats else {}
    pages = []
    cursor = conn.execute('SELECT page_id,title,level,page_order,content,fetched_at FROM pages '
        'WHERE doc_key=? ORDER BY page_order,page_id LIMIT ?', (doc_key, limits.MAX_PAGES + 1))
    while True:
        operation.check()
        rows = cursor.fetchmany(16)
        if not rows:
            break
        for row in rows:
            operation.step()
            pages.append({'id': row[0], 'title': row[1], 'level': row[2], 'order': row[3],
                'text': row[4], 'html': formats.get(row[0], ''), 'fetched_at': row[5], 'error': '',
                'images': assets.get(row[0], []), 'images_captured': row[0] in assets})
    return pages


def _local_body_asset(root, cache, page_id, image_key, expected_stamp, offset, limit):
    import base64
    from . import local_access as local, body_cache
    operation = local.active_operation()
    if cache['cache_stamp'] != expected_stamp:
        local._reject('changed')
    page = next((page for page in cache['pages'] if page['id'] == page_id), None)
    image = next((image for image in (page or {}).get('images', []) if image['key'] == image_key), None)
    if image is None or image['status'] != 'downloaded':
        local._reject('input')
    path = root / '正文图片' / hashlib.sha256(cache['doc_key'].encode('ascii')).hexdigest()
    path = path / hashlib.sha256(page_id.encode('ascii')).hexdigest() / (image['asset_id'] + '.' + image['ext'])
    path = local._local_path(path, file=True)
    before = path.stat()
    if not 0 < before.st_size <= body_cache.MAX_ASSET_BYTES or offset > before.st_size:
        local._reject('resources')
    digest, selected, total = hashlib.sha256(), bytearray(), 0
    with path.open('rb') as stream:
        while True:
            operation.check()
            chunk = stream.read(min(65536, body_cache.MAX_ASSET_BYTES + 1 - total))
            if not chunk:
                break
            start, end = max(0, offset - total), min(len(chunk), offset + limit - total)
            if end > start:
                selected.extend(chunk[start:end])
            total += len(chunk)
            if total > body_cache.MAX_ASSET_BYTES:
                local._reject('resources')
            digest.update(chunk)
    local._local_path(path, file=True)
    after = path.stat()
    if (total != before.st_size or digest.hexdigest() != image['asset_id']
            or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) !=
               (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
        local._reject('changed')
    operation.check()
    return {'cache_stamp': expected_stamp, 'page_id': page_id, 'image_key': image_key,
        'asset_id': image['asset_id'], 'mime': body_cache._EXT_MIMES[image['ext']],
        'sha256': image['asset_id'], 'total_bytes': total, 'offset': offset,
        'next_offset': offset + len(selected), 'data_base64': base64.b64encode(selected).decode('ascii'),
        'complete': offset + len(selected) == total}


def _local_body_read(doc_key, *, asset=None):
    from . import local_access as local, body_cache
    operation = local.active_operation()
    doc, root = local.current_document(), local.current_root()
    if doc['key'] != doc_key:
        local._reject('input')
    body_cache._guarded(body_cache._limits().validate_doc, doc)
    path = root / 'pages.db'
    before = _local_body_files(path)
    try:
        pages = []
        if before[0] is not None and before[0][2]:
            # Immutable is used only for observed closed standalone legacy DBs.
            # Nonempty WAL/journal is rejected, never silently ignored.
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True, timeout=.1)) as conn:
                conn.set_progress_handler(lambda: (operation.check(), 0)[1], 1000)
                if hasattr(conn, 'setlimit'):
                    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2 * 1024 * 1024)
                    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 65536)
                conn.execute('PRAGMA query_only=ON')
                conn.execute('PRAGMA trusted_schema=OFF')
                conn.execute('PRAGMA temp_store=MEMORY')
                conn.execute('PRAGMA busy_timeout=100')
                conn.execute('BEGIN')
                populated, has_assets, has_formats = _local_body_schema(conn)
                if populated:
                    pages = _local_body_pages(conn, doc_key, has_assets, has_formats)
                cache = body_cache.from_owner(doc, pages)
                result = _local_body_asset(root, cache, **asset) if asset is not None else cache
                operation.check()
        else:
            cache = body_cache.from_owner(doc, pages)
            result = _local_body_asset(root, cache, **asset) if asset is not None else cache
        if before != _local_body_files(path):
            local._reject('changed')
        if asset is None:
            relative = '正文存档/' + cfg_mod.doc_stem(doc) + '.md'
            snapshot = local._local_path(root / relative, file=True)
            result['snapshot'] = relative if snapshot.is_file() else ''
        operation.check()
        return result
    except local.LocalAccessError:
        raise
    except (OSError, sqlite3.Error, ValueError, UnicodeError, OverflowError, RecursionError):
        operation.check()
        local._reject('operation')


def _local_body_cache(doc_key):
    return _local_body_read(doc_key)


def _local_body_asset_chunk(doc_key, page_id, image_key, expected_stamp, offset, limit):
    return _local_body_read(doc_key, asset={'page_id': page_id, 'image_key': image_key,
        'expected_stamp': expected_stamp, 'offset': offset, 'limit': limit})


def _preview_read_limits(conn, doc_key):
    """Bound selected columns before Python/JSON materialization.

    This online-preview check does not migrate/account-bind legacy data or
    change the separate offline reader contract. Native SQL still lives within
    its caller's owned worker deadline.
    """
    from . import body_preview as limits, job_runtime
    _check_active()
    row = conn.execute(
        "SELECT COUNT(*),COALESCE(SUM(length(CAST(content AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(content AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(title AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(page_id AS BLOB))),0) FROM pages WHERE doc_key=?",
        (doc_key,)).fetchone()
    if (not row or row[0] > limits.MAX_PAGES or row[1] > limits.MAX_PAGE_TEXT_BYTES
            or row[2] > limits.MAX_PAGE_BYTES or row[3] > 2048 or row[4] > 256):
        limits.quota()
    invalid = conn.execute(
        "SELECT COUNT(*) FROM pages WHERE doc_key=? AND ("
        "typeof(page_id)!='text' OR typeof(title)!='text' OR typeof(content)!='text' OR "
        "typeof(content_hash)!='text' OR length(CAST(content_hash AS BLOB))!=32 OR "
        "typeof(fetched_at)!='text' OR length(CAST(fetched_at AS BLOB))!=19 OR "
        "typeof(level)!='integer' OR level<0 OR level>32 OR "
        "typeof(page_order)!='integer' OR page_order<0 OR page_order>?)",
        (doc_key, limits.MAX_PAGES)).fetchone()
    if not invalid or invalid[0]:
        limits._fail()
    image = conn.execute(
        "SELECT COUNT(*),COALESCE(SUM(length(CAST(images_json AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(images_json AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(page_id AS BLOB))),0) FROM page_assets WHERE doc_key=?",
        (doc_key,)).fetchone()
    if (not image or image[0] > limits.MAX_PAGES or image[1] > limits.MAX_IMAGE_JSON_TOTAL
            or image[2] > limits.MAX_IMAGE_JSON_BYTES or image[3] > 256):
        limits.quota()
    invalid = conn.execute(
        "SELECT COUNT(*) FROM page_assets WHERE doc_key=? AND "
        "(typeof(page_id)!='text' OR typeof(images_json)!='text')", (doc_key,)).fetchone()
    if not invalid or invalid[0]:
        limits._fail()
    # Both save_preview's old-image merge and preview_pages decode only after
    # this snapshot-scoped, cumulative structure and image budget has passed.
    nodes = images = 0
    cursor = conn.execute('SELECT page_id,images_json FROM page_assets WHERE doc_key=? LIMIT ?',
                          (doc_key, limits.MAX_PAGES + 1))
    while True:
        _check_active()
        rows = cursor.fetchmany(16)
        if not rows:
            break
        for page_id, encoded in rows:
            if type(page_id) is not str or limits._KEY.fullmatch(page_id) is None:
                limits._fail()
            nodes = limits.json_preflight(encoded, nodes=nodes)
            try:
                entries = json.loads(encoded, object_pairs_hook=job_runtime._pairs,
                                     parse_constant=job_runtime._constant)
            except (ValueError, UnicodeError, RecursionError, OverflowError):
                limits._fail()
            if type(entries) is not list or len(entries) > 200:
                limits.quota()
            images += len(entries)
            if images > limits.MAX_IMAGES:
                limits.quota()
            limits._pages({'key': doc_key}, [{'id': page_id, 'title': '', 'level': 0,
                'order': 0, 'text': '', 'html': '', 'error': '', 'fetched_at': '',
                'images_captured': True, 'images': entries}])
    _check_active()
    return _format_records(conn, doc_key, check=_check_active)


def _format_records(conn, doc_key, *, check):
    """Preflight all selected HTML in SQL, then validate bounded inert fragments."""
    from . import body_preview as limits
    check()
    row = conn.execute("SELECT COUNT(*),COALESCE(SUM(length(CAST(html AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(html AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(page_id AS BLOB))),0) FROM page_formats WHERE doc_key=?",
        (doc_key,)).fetchone()
    if (not row or row[0] > limits.MAX_PAGES or row[1] > limits.MAX_HTML_BYTES
            or row[2] > limits.MAX_PAGE_HTML_BYTES or row[3] > 256):
        limits.quota()
    invalid = conn.execute("SELECT COUNT(*) FROM page_formats f WHERE doc_key=? AND ("
        "typeof(page_id)!='text' OR typeof(html)!='text' OR NOT EXISTS "
        "(SELECT 1 FROM pages p WHERE p.doc_key=f.doc_key AND p.page_id=f.page_id))",
        (doc_key,)).fetchone()
    if not invalid or invalid[0]:
        limits._fail()
    result = {}
    cursor = conn.execute('SELECT page_id,html FROM page_formats WHERE doc_key=? LIMIT ?',
                          (doc_key, limits.MAX_PAGES + 1))
    while True:
        check()
        rows = cursor.fetchmany(16)
        if not rows:
            break
        for page_id, fragment in rows:
            check()
            if type(page_id) is not str or not limits._KEY.fullmatch(page_id):
                limits._fail()
            limits.html_bytes(fragment, check=check)
            result[page_id] = fragment
    check()
    return result


def preview_pages(doc_key: str, path=None) -> list[dict]:
    """Bounded readback for the owned online preview, never a new writer."""
    from . import body_preview as limits, job_runtime
    if not job_runtime.is_worker():
        limits._fail('input')
    if type(doc_key) is not str or limits._KEY.fullmatch(doc_key) is None:
        limits._fail('input')
    path = init_db(path)
    with closing(guard.connect(path)) as conn:
        conn.execute('BEGIN')
        formats = _preview_read_limits(conn, doc_key)
        assets, total_images = {}, 0
        cursor = conn.execute('SELECT page_id,images_json FROM page_assets WHERE doc_key=? LIMIT ?',
                              (doc_key, limits.MAX_PAGES + 1))
        while True:
            _check_active()
            rows = cursor.fetchmany(16)
            if not rows:
                break
            for page_id, encoded in rows:
                # SQL preflight and this transaction share a snapshot; still
                # validate concrete bytes/types before invoking a JSON decoder.
                limits.text_bytes(encoded, limits.MAX_IMAGE_JSON_BYTES, multiline=True)
                try:
                    images = json.loads(encoded, object_pairs_hook=job_runtime._pairs,
                                        parse_constant=job_runtime._constant)
                except (ValueError, UnicodeError, RecursionError, OverflowError):
                    limits._fail()
                if type(images) is not list or len(images) > 200:
                    limits.quota()
                total_images += len(images)
                if total_images > limits.MAX_IMAGES:
                    limits.quota()
                assets[page_id] = images
        pages, total_text = [], 0
        cursor = conn.execute(
            'SELECT page_id,title,level,page_order,content,fetched_at FROM pages '
            'WHERE doc_key=? ORDER BY page_order,page_id LIMIT ?', (doc_key, limits.MAX_PAGES + 1))
        while True:
            _check_active()
            rows = cursor.fetchmany(16)
            if not rows:
                break
            for row in rows:
                if len(pages) >= limits.MAX_PAGES:
                    limits.quota()
                total_text += limits.text_bytes(row[4], limits.MAX_PAGE_BYTES, multiline=True)
                if total_text > limits.MAX_PAGE_TEXT_BYTES:
                    limits.quota()
                pages.append({'id': row[0], 'title': row[1], 'level': row[2], 'order': row[3],
                    'text': row[4], 'html': formats.get(row[0], ''), 'fetched_at': row[5], 'error': '',
                    'images': assets.get(row[0], []), 'images_captured': row[0] in assets})
                limits.html_bytes(pages[-1]['html'], image_count=len(pages[-1]['images']),
                                  check=_check_active)
        _check_active()
    return pages



def recent_changes(doc_key: str, limit: int = 100, path=None) -> list[dict]:
    """最近的正文变更（新增 / 修改 / 删除）。"""
    path = init_db(path)
    with closing(guard.connect(path)) as conn:
        rows = conn.execute(
            "SELECT ts, page_title, kind, page_id, summary FROM page_changes "
            "WHERE doc_key=? ORDER BY id DESC LIMIT ?", (doc_key, limit)).fetchall()
    return [{"ts": r[0], "page_title": r[1], "kind": r[2],
             "page_id": r[3], "summary": r[4]} for r in rows]


def stats(doc_key: str, path=None) -> dict:
    path = init_db(path)
    with closing(guard.connect(path)) as conn:
        conn.execute("BEGIN")
        n_pages, n_chars = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(LENGTH(content)),0) FROM pages WHERE doc_key=?",
            (doc_key,)).fetchone()
        last = conn.execute(
            "SELECT MAX(fetched_at) FROM pages WHERE doc_key=?", (doc_key,)).fetchone()[0]
    return {"pages": n_pages, "chars": n_chars, "last": last or ""}


def clear_doc(doc_key: str, path=None) -> int:
    """删除该文档的全部正文存档与变更记录，返回删除的页数。"""
    path = init_db(path)
    with closing(guard.connect(path)) as conn:
        guard.configure(conn)
        conn.execute("BEGIN IMMEDIATE")
        n = conn.execute("SELECT COUNT(*) FROM pages WHERE doc_key=?", (doc_key,)).fetchone()[0]
        conn.execute("DELETE FROM pages WHERE doc_key=?", (doc_key,))
        conn.execute("DELETE FROM page_changes WHERE doc_key=?", (doc_key,))
        conn.execute("DELETE FROM page_assets WHERE doc_key=?", (doc_key,))
        conn.execute("DELETE FROM page_formats WHERE doc_key=?", (doc_key,))
        guard.commit(conn)
    return n
