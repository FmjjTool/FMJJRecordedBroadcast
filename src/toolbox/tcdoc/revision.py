"""腾讯文档 · 修订记录（纯 HTTP 直连，全量翻页拉取）。

2026-11-10 实测（Chrome 抓包 + Python 直连双验证）：

- 文档骨架 `dop-api/opendoc` 取 padId（domain$padId 的 domain 部分即 domainId）；
- 修订列表 `GET https://docs.qq.com/dop-api/get/history?padId=<domain$padId>&page=N&xsrf=TOK`
  → `authors`（uid → 昵称 / 头像）+ `history.items`（每页固定 20 个版本，
  `history.pages` 是总页数，如「封茗囧菌数据汇总库」4430 版 = 222 页）。
- 版本 item：`v` 界面版本号（第 N 版）、`i` 修订号、`t` 毫秒时间戳、
  `a` 本版作者 uid、`l` 子记录（每次编辑的 `i` / `t` / `a`）。
- **没有一次拉全的参数**：`page_size` / `limit` 都会被忽略，全量 = 顺序翻完 pages 页。
- 需要登录 Cookie（TOK 作 xsrf）；修订记录的可见范围跟会员等级有关，
  接口返回的 `policy.view_days` 决定能看多少天。
- 智能表格同样走这套接口；v6 的 `/api/v6/file/record/revision/get_list`
  只对普通表格可用。智能文档另走只读 `POST /api/smartdoc/get/snapshots`，
  首页 version=0，后续取末项 displayVersion（缺失时取 version）为游标，
  到第 1 版结束；实际 version 保持为稳定修订号，多位作者逐人保留。

落盘：SQLite `修订记录/revisions.db`（按「修订号 + 子修订号 + 编辑人」去重）
+ 每文档一份 JSON（完整结构，含作者头像）+ Excel（时间 / 版本 / 编辑人 / 修订号）。

增量策略：默认从第 1 页开始翻，遇到上次已拉取且内容一致（修订号 + 编辑人 +
时间）的记录即停止；同版本 / 同修订号但编辑人不同的记录全部保留。只有首次
拉取或显式「全量重拉」时才翻完所有页面。
"""

from __future__ import annotations

import json
import os
import random
import sqlite3
import stat
import tempfile
import time
import zipfile
from contextlib import contextmanager, nullcontext
from functools import wraps
from urllib.parse import urlencode
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import http_api
from . import history_generations as history_store
from . import pull_layers
from . import storage_guard as guard
from . import tables as t

CST = timezone(timedelta(hours=8))
HISTORY_URL = "https://docs.qq.com/dop-api/get/history"
AIO_HISTORY_URL = "https://docs.qq.com/api/smartdoc/get/snapshots"
USER_INFO_URL = "https://docs.qq.com/cgi-bin/online_docs/user_info"
REV_TYPES = {0: "编辑", 1: "保存版本", 2: "还原"}
_MAX_EXPORT_BYTES = 128 * 1024 * 1024
_MAX_STORAGE_ROWS = 1_000_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS revision_rows (
    doc_key TEXT, rev INTEGER, sub_rev INTEGER, version INTEGER,
    ts_ms INTEGER, author_uid TEXT, author_name TEXT, rev_type INTEGER,
    fetched_at TEXT,
    PRIMARY KEY (doc_key, rev, sub_rev, author_uid));
CREATE INDEX IF NOT EXISTS idx_rev_rows_ts ON revision_rows (doc_key, ts_ms DESC);
CREATE TABLE IF NOT EXISTS revision_meta (
    doc_key TEXT PRIMARY KEY, title TEXT, pad_id TEXT, pages INTEGER,
    versions INTEGER, total INTEGER, authors_json TEXT, login_user TEXT,
    last_ts_ms INTEGER, complete INTEGER, fetched_at TEXT);
"""


class RevisionError(RuntimeError):
    """修订记录拉取失败（登录态 / 权限 / 接口结构异常）。"""


def _check_active():
    # 历史本地读取/导出不创建任务；采集链内只复用启动时的身份。
    scope = http_api._JOB_IDENTITY.get()
    if scope is not None:
        scope.check()


def _storage_step(func):
    @wraps(func)
    def guarded(*args, **kwargs):
        _check_active()
        try:
            result = func(*args, **kwargs)
        except http_api.SessionStopped as exc:
            scope = http_api._JOB_IDENTITY.get()
            if scope is not None:
                scope.stop(type(exc))
            raise
        except Exception:
            _check_active()
            raise
        _check_active()
        return result
    return guarded


def _latch_stop(exc):
    if not isinstance(exc, http_api.SessionStopped):
        return False
    scope = http_api._JOB_IDENTITY.get()
    if scope is not None:
        try:
            scope.stop(type(exc))
        except http_api.SessionStopped:
            pass
    return True


class _CheckedCursor:
    def __init__(self, cursor):
        self.cursor = cursor
        self.count = 0

    @property
    def rowcount(self):
        _check_active()
        return self.cursor.rowcount

    def _count_rows(self, size):
        self.count += size
        if self.count > _MAX_STORAGE_ROWS:
            raise RevisionError("本地记录数超出单次处理限制")

    def fetchone(self):
        _check_active()
        value = self.cursor.fetchone()
        _check_active()
        if value is not None:
            self._count_rows(1)
        return value

    def fetchall(self):
        # 整批返回前不对外暴露单行。分段复核身份，避免大名单逐行重复访问账户管理器。
        rows = []
        while True:
            _check_active()
            remaining = max(0, _MAX_STORAGE_ROWS - self.count)
            try:
                batch = self.cursor.fetchmany(min(128, remaining + 1))
            finally:
                # SQLite 可能把进度回调中的身份变更转成 interrupted。
                _check_active()
            self._count_rows(len(batch))
            if not batch:
                return rows
            rows.extend(batch)

    def __iter__(self):
        while True:
            value = self.fetchone()
            if value is None:
                return
            yield value
            _check_active()


def _sql(conn, statement, parameters=()):
    _check_active()
    with guard.effect():
        cursor = conn.execute(statement, parameters)
    _check_active()
    return _CheckedCursor(cursor)


def _sql_many(conn, statement, rows):
    """每个有限批次都沿用单条写入的任务检查和身份租约。"""
    if not rows:
        return
    _check_active()
    with guard.effect():
        conn.executemany(statement, rows)
    _check_active()


def _commit(conn):
    _check_active()
    with guard.effect():
        conn.commit()
    _check_active()


@contextmanager
def _connection(path, *, write=False):
    conn = None
    failed = False
    try:
        _check_active()
        path = _output_path(path)
        history_store.writer_connection(path)
        with guard.effect():
            conn = guard.connect(path)
            history_store.configure_connection(conn)
        _check_active()
        _sql(conn, "PRAGMA busy_timeout=10000")
        _sql(conn, "PRAGMA synchronous=FULL")
        if write:
            _sql(conn, "BEGIN IMMEDIATE")
        yield conn
        _check_active()
    except BaseException:
        failed = True
        if conn is not None:
            try:
                conn.rollback()
            except Exception as exc:
                if _latch_stop(exc):
                    raise
        _check_active()
        raise
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:
                stopped = _latch_stop(exc)
                _check_active()
                if stopped or not failed:
                    raise
        _check_active()


def _output_path(target):
    _check_active()
    value = Path(target)
    if ".." in value.parts or str(value).startswith(("\\\\", "//")):
        raise ValueError("导出路径无效")
    value = value.absolute()
    for part in value.parts[1:]:
        stem = part.split(".", 1)[0].upper()
        if (not part or part[-1:] in (" ", ".")
                or any(ord(ch) < 32 or ord(ch) == 127 or ch in '<>:"|?*' for ch in part)
                or stem in {"CON", "PRN", "AUX", "NUL",
                            *(f"COM{i}" for i in range(1, 10)),
                            *(f"LPT{i}" for i in range(1, 10))}):
            raise ValueError("导出路径无效")
    cursor = Path(value.anchor)
    for part in value.parts[1:]:
        cursor /= part
        try:
            info = cursor.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024)):
            raise ValueError("导出路径不允许链接")
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            raise ValueError("导出路径不允许硬链接")
    _check_active()
    return value


def _history_dir(name="") -> Path:
    # 复用全局路径口径，仅解析；建目录必须留在验证后的存储边界。
    from toolbox.config_manager import EXPORT_CATEGORIES, get_export_dir_readonly
    _check_active()
    root = Path(get_export_dir_readonly()) / EXPORT_CATEGORIES["tcdoc"]
    return _output_path(root / name if name else root)


class _CheckedOutput:
    def __init__(self, stream):
        self.stream = stream
        self.cleanup = False
        self.written = 0

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, value):
        if not self.cleanup:
            _check_active()
        if type(value) is str:
            size = len(value.encode("utf-8"))
            if os.name == "nt":
                size += value.count("\n")
        else:
            size = len(value)
        if self.written + size > _MAX_EXPORT_BYTES:
            raise RevisionError("导出文件超出单次大小限制")
        # The lease spans the actual write. ZIP finalization after a failed
        # operation is confined to its unpublished owned temporary stream.
        with (nullcontext() if self.cleanup else guard.effect()):
            written = self.stream.write(value)
        self.written += size
        if not self.cleanup:
            _check_active()
        return written


@contextmanager
def _atomic_output(target, *, binary=False):
    target = _output_path(target)
    _check_active()
    with history_store.output_reservation(target):
        fd = temporary = stream = None
        failed = False
        try:
            with guard.effect():
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
                stream = os.fdopen(fd, "w+b" if binary else "w", **({} if binary else {"encoding": "utf-8"}))
                fd = None
            _check_active()
            yield _CheckedOutput(stream)
            _check_active()
            with guard.effect():
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                stream = None
            _check_active()
            _output_path(target)
            with guard.effect():
                os.replace(temporary, target)
                guard.sync_parent(target)
            _check_active()
        except BaseException:
            failed = True
            raise
        finally:
            cleanup_error = None
            for resource, cleanup in ((stream, lambda item: item.close()),
                                      (fd, os.close),
                                      (temporary, lambda item: os.unlink(item) if os.path.exists(item) else None)):
                try:
                    if resource is not None:
                        cleanup(resource)
                except Exception as exc:
                    stopped = _latch_stop(exc)
                    if cleanup_error is None or stopped:
                        cleanup_error = exc
            _check_active()
            if cleanup_error is not None and (isinstance(cleanup_error, http_api.SessionStopped) or not failed):
                raise cleanup_error


@_storage_step
def _json_snapshot(target, data):
    with _atomic_output(target) as stream:
        for chunk in json.JSONEncoder(ensure_ascii=False, indent=1).iterencode(data):
            _check_active()
            stream.write(chunk)
    _check_active()


@_storage_step
def _save_workbook(wb, target):
    from openpyxl.writer.excel import ExcelWriter
    from openpyxl.worksheet._writer import WorksheetWriter

    class _HistoryExcelWriter(ExcelWriter):
        def write_worksheet(self, sheet):
            # These owner-created workbooks contain plain worksheets only.
            # Stream bounded XML directly into the unpublished ZIP: the
            # default writer would create an unreserved OS temporary file.
            if self.workbook.write_only or sheet._charts or sheet._images:
                raise RevisionError("历史工作簿结构不可用")
            with self._archive.open(sheet.path[1:], "w") as entry:
                output = _CheckedOutput(entry)
                writer = WorksheetWriter(sheet, out=output)
                try:
                    writer.write()
                    _check_active()
                finally:
                    output.cleanup = True
                    writer.close()
                sheet._rels = writer._rels
            self.manifest.append(sheet)

    failed = False
    try:
        with _atomic_output(target, binary=True) as stream:
            package = zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED,
                                      allowZip64=True)
            writing_failed = False
            try:
                _HistoryExcelWriter(wb, package).write_data()
                _check_active()
            except BaseException:
                writing_failed = True
                raise
            finally:
                # 取消后仍允许向未发布的临时包写结束记录以关闭 ZIP；不发布。
                stream.cleanup = True
                try:
                    package.close()
                except Exception as exc:
                    stopped = _latch_stop(exc)
                    _check_active()
                    if stopped or not writing_failed:
                        raise
                _check_active()
            _check_active()
    except BaseException:
        failed = True
        raise
    finally:
        try:
            wb.close()
        except Exception as exc:
            stopped = _latch_stop(exc)
            _check_active()
            if stopped or not failed:
                raise
        _check_active()


def _append(sheet, values):
    _check_active()
    row_number = sheet._current_row + 1
    sheet.append(values)
    for index, value in enumerate(values, 1):
        if type(value) is str:
            cell = sheet.cell(row=row_number, column=index)
            cell.data_type = "s"  # 平台昵称/标题只能作为文字，不能生成 Excel 公式。
    _check_active()




def _legacy_schema():
    return _SCHEMA.replace("PRIMARY KEY (doc_key, rev, sub_rev, author_uid)",
                           "PRIMARY KEY (doc_key, rev, sub_rev)")


def _emit(on_status, text: str) -> None:
    if on_status:
        try:
            on_status(text)
        except http_api.SessionStopped as exc:
            scope = http_api._JOB_IDENTITY.get()
            if scope is not None:
                scope.stop(type(exc))
            raise
        except Exception:  # noqa: BLE001 - 状态回调不许影响采集
            _check_active()


def _ts_text(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, CST).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return str(ms or "")


def _fetch_page(client, doc: dict, global_pad: str, page: int, xsrf: str) -> dict:
    url = f"{HISTORY_URL}?{urlencode({'u': '', 'padId': global_pad, 'page': page, '_r': random.randint(1, 9999), 'xsrf': xsrf, 'uid_only': 0})}"
    try:
        data = http_api._get_json(client, url, doc)
    except http_api.SessionStopped:
        raise
    except http_api.HttpError:
        raise RevisionError(f"第 {page} 页拉取失败") from None
    code = data.get("retcode")
    if code not in (0, None):
        code = http_api._integer(code, minimum=-(2 ** 31), maximum=2 ** 31 - 1)
        raise RevisionError(f"第 {page} 页修订接口返回错误（代码 {code}）")
    return data


def _aio_number(value, *, minimum=1, maximum=2 ** 53 - 1):
    if type(value) is not int:
        raise http_api.SessionStopped("智能文档修订记录数值不可用")
    return http_api._integer(value, minimum=minimum, maximum=maximum)


def _fetch_aio_page(client, doc: dict, global_pad: str, cursor: int,
                    page: int, xsrf: str) -> tuple[list, dict]:
    url = f"{AIO_HISTORY_URL}?{urlencode({'xsrf': xsrf})}"
    try:
        data = http_api._post_json(
            client, url, doc, {"padId": global_pad, "version": cursor})
    except http_api.SessionStopped:
        raise
    except http_api.HttpError:
        raise RevisionError(f"智能文档修订记录第 {page} 页拉取失败") from None
    code = data.get("retcode")
    if type(code) is not int:
        raise http_api.SessionStopped("智能文档修订记录状态不可用")
    code = http_api._integer(code, minimum=-(2 ** 31), maximum=2 ** 31 - 1)
    if code != 0:
        raise RevisionError(f"智能文档修订接口第 {page} 页返回错误（代码 {code}）")
    result = data.get("result")
    if (type(result) is not dict or type(result.get("items")) is not list
            or type(result.get("authors")) is not dict):
        raise http_api.SessionStopped("智能文档修订记录结构不可用")
    if (len(result["items"]) > _MAX_STORAGE_ROWS
            or len(result["authors"]) > _MAX_STORAGE_ROWS):
        raise RevisionError("智能文档修订记录数超出单次处理限制")
    authors = {}
    for uid, author in result["authors"].items():
        _check_active()
        if (type(uid) is not str or not uid or len(uid) > 512
                or type(author) is not dict
                or any(field in author and type(author[field]) is not str
                       for field in ("name", "userPic"))):
            raise http_api.SessionStopped("智能文档修订作者结构不可用")
        authors[uid] = {field: author[field] for field in ("name", "userPic")
                        if field in author}
    return result["items"], authors


def _collect_aio_pages(client, doc: dict, global_pad: str, xsrf: str,
                       known: dict, last_ts: int, max_pages: int | None,
                       on_status) -> tuple[int, list, dict, int]:
    """快照游标分页先完整校验，再复用旧 DTO 与增量去重。"""
    if (max_pages is not None
            and (type(max_pages) is not int or not 1 <= max_pages <= http_api.MAX_REQUESTS)):
        raise RevisionError("智能文档修订记录页数限制无效")
    limit = max_pages if max_pages is not None else http_api.MAX_REQUESTS
    page, cursor, row_count = 0, 0, 0
    previous_rev = previous_version = None
    seen_revisions = set()
    items, authors = [], {}
    while page < limit:
        client.check()
        page += 1
        _emit(on_status, f"拉取智能文档修订记录第 {page} 页…")
        raw_items, page_authors = _fetch_aio_page(
            client, doc, global_pad, cursor, page, xsrf)
        authors.update(page_authors)
        if len(authors) > _MAX_STORAGE_ROWS:
            raise RevisionError("智能文档修订作者数超出单次处理限制")
        if not raw_items:
            if page != 1:
                raise RevisionError("智能文档修订记录尚未读完，接口返回空页")
            return page, items, authors, 0
        page_items = []
        for item in raw_items:
            client.check()
            if type(item) is not dict:
                raise http_api.SessionStopped("智能文档修订记录条目不可用")
            rev = _aio_number(item["version"])
            display_version = item.get("displayVersion")
            version = _aio_number(rev if display_version is None else display_version)
            ts_ms = _aio_number(item["time"], maximum=253402300799999)
            author_ids = item["authors"]
            if (type(author_ids) is not list
                    or any(type(uid) is not str or not uid or len(uid) > 512
                           for uid in author_ids)):
                raise http_api.SessionStopped("智能文档修订作者列表不可用")
            if len(set(author_ids)) != len(author_ids):
                raise RevisionError("智能文档修订记录包含重复作者")
            if (rev in seen_revisions or (previous_rev is not None and rev >= previous_rev)
                    or (previous_version is not None and version >= previous_version)):
                raise RevisionError("智能文档修订记录重复或顺序异常，采集已停止")
            seen_revisions.add(rev)
            previous_rev, previous_version = rev, version
            row_count += max(1, len(author_ids))
            if row_count > _MAX_STORAGE_ROWS:
                raise RevisionError("智能文档修订记录数超出单次处理限制")
            # 前端 revision=0 只是占位；实际 snapshot.version 才是稳定记录标识。
            # 每名作者都建子项，沿用原有 (修订号, 编辑人) 去重键。
            page_items.append({
                "i": rev, "v": version, "t": ts_ms, "a": author_ids,
                "l": [{"i": rev, "t": ts_ms, "a": uid}
                      for uid in (author_ids or [""])],
            })
        cut = _cut_index(page_items, known, last_ts)
        if cut is not None:
            items.extend(page_items[:cut])
            _emit(on_status, f"已到上次拉取位置（第 {page} 页），停止翻页")
            return page, items, authors, page
        items.extend(page_items)
        if previous_version == 1:
            return page, items, authors, 0
        cursor = previous_version
    raise RevisionError("智能文档修订记录尚未读完，已达到页数限制")


def _login_user(client, doc: dict, xsrf: str) -> dict:
    try:
        data = http_api._get_json(
            client, f"{USER_INFO_URL}?{urlencode({'u': '', 'xsrf': xsrf, 'get_vip_info': 1})}", doc)
        nick = str(data.get("nick") or data.get("qq_nick") or "").strip()
        return {"uid": str(data.get("uid") or ""), "name": nick}
    except http_api.SessionStopped:
        raise
    except Exception:  # noqa: BLE001 - 登录用户名只是附加信息
        return {}


def _item_parts(item: dict) -> dict | None:
    """版本 item → 统一结构；字段异常返回 None。"""
    if not isinstance(item, dict):
        return None
    try:
        version_rev = int(item.get("i") or 0)
        version_no = int(item.get("v") or 0)
    except (TypeError, ValueError):
        return None
    if not version_rev:
        return None
    version_authors = [str(a) for a in (item.get("a") or []) if a]
    try:
        version_time = int(item.get("t") or 0)
    except (TypeError, ValueError):
        version_time = 0
    sub_rows = []
    for sub in item.get("l") or []:
        if not isinstance(sub, dict):
            continue
        try:
            rev = int(sub.get("i") or version_rev)
            ts_ms = int(sub.get("t") or version_time)
        except (TypeError, ValueError):
            continue
        sub_rows.append({
            "rev": rev,
            "ts_ms": ts_ms,
            "author_uid": str(sub.get("a") or
                              (version_authors[0] if version_authors else "")),
        })
    if not sub_rows:
        sub_rows.append({
            "rev": version_rev,
            "ts_ms": version_time,
            "author_uid": version_authors[0] if version_authors else "",
        })
    return {
        "version": version_no,
        "rev": version_rev,
        "time_ms": version_time,
        "author_uids": version_authors,
        "rev_type": item.get("rev_type"),
        "restored": bool(item.get("r")),
        "rows": sub_rows,
    }


def _item_known(parts: dict, known: dict[tuple[int, str], int]) -> bool:
    """逐条校验内容：修订号 + 编辑人 + 时间都一致才算已拉取。

    同修订号但编辑人不同、或时间/内容变了，都视为新记录继续保留。
    """
    for sub in parts.get("rows") or []:
        key = (int(sub["rev"]), str(sub["author_uid"] or ""))
        if key not in known or int(known[key]) != int(sub["ts_ms"] or 0):
            return False
    return True


def _cut_index(items: list[dict], known: dict[tuple[int, str], int],
               last_ts: int) -> int | None:
    """本页从哪条开始全部是「已拉取且时间不晚于上次」的记录；没有返回 None。"""
    if not known or not items:
        return None
    for index, item in enumerate(items):
        parts = _item_parts(item)
        if not parts:
            continue
        if not _item_known(parts, known):
            continue
        rest = items[index:]
        rest_parts = [_item_parts(other) for other in rest]
        if any(part is None or not _item_known(part, known) for part in rest_parts):
            continue
        newest = max((part["time_ms"] for part in rest_parts if part), default=0)
        if newest <= last_ts:
            return index
    return None


@_storage_step
def _load_known_local(doc_key: str) -> tuple[dict[tuple[int, str], int], int]:
    """本机旧库的增量位点：只读同一 revisions.db，不要求账户视图。"""
    path = db_path()
    if not Path(path).is_file():
        return {}, 0
    with guard.connect(path) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"revision_rows", "revision_meta"} <= names:
            return {}, 0
        rows = conn.execute("SELECT rev, author_uid, ts_ms FROM revision_rows WHERE doc_key=?",
                            (str(doc_key),)).fetchall()
        meta = conn.execute("SELECT last_ts_ms FROM revision_meta WHERE doc_key=?",
                            (str(doc_key),)).fetchone()
    known = {(int(row[0]), str(row[1] or "")): int(row[2] or 0) for row in rows}
    return known, int(meta[0] or 0) if meta else 0


def _load_known(doc_key: str, *, view) -> tuple[dict[tuple[int, str], int], int]:
    """本地已拉取的 (修订号, 编辑人) → 时间，以及上次最近修订时间。"""
    if view is None:
        return {}, 0
    with history_store.reader("revisions", doc_key, view=view) as conn:
        rows = _sql(conn,
            "SELECT rev, author_uid, ts_ms FROM revision_rows WHERE doc_key=?",
            (str(doc_key),)).fetchall()
        meta = _sql(conn,
            "SELECT last_ts_ms FROM revision_meta WHERE doc_key=?",
            (str(doc_key),)).fetchone()
    known = {(int(row[0]), str(row[1] or "")): int(row[2] or 0) for row in rows}
    return known, int(meta[0] or 0) if meta else 0


@http_api._response_boundary
def collect(doc: dict, on_status=None, max_pages: int | None = None,
            incremental: bool = True, *, base_view=None) -> dict:
    """拉取该文档修订记录。

    incremental=True（默认）：先从本地库读上次拉取位置，从第 1 页开始翻，
      遇到「修订号 + 编辑人 + 时间」都一致的记录就停止继续翻页；同版本
      不同编辑人、同修订号不同编辑人都会保留。首次拉取或强制全量时翻完
      history.pages 页；智能文档从快照游标 0 开始，到第 1 版结束。
    max_pages 仅用于调试/冒烟；正式拉取传 None。
    """
    pull_layers.require("revision.collect", pull_layers.HTTP)
    jar, xsrf = http_api._login_fields()

    name = doc.get("name") or doc.get("key")
    key = str(doc.get("key") or t.doc_key_of(doc.get("url")) or "")
    if type(incremental) is not bool:
        raise RevisionError("修订拉取模式无效")
    if incremental and base_view is None and history_store.local_target() is not None:
        known, last_ts = _load_known_local(key)
    else:
        known, last_ts = _load_known(key, view=base_view) if incremental else ({}, 0)
    if incremental:
        _emit(on_status, f"增量拉取「{name}」：本地已有 {len(known)} 条，"
                         f"翻到上次拉取位置即停")
    else:
        _emit(on_status, f"全量拉取「{name}」：将翻完全部页面")

    _emit(on_status, f"读取文档版本：{name}")
    with http_api._client(jar) as client:
        sk = http_api.doc_skeleton(client, doc)
        pad_id = sk.get("pad_id") or ""
        if not pad_id:
            raise RevisionError("文档骨架里没有 padId（可能无权限 / 文档已删除）")
        global_pad = f"{sk.get('domain_id') or '300000000'}${pad_id}"
        login_user = _login_user(client, doc, xsrf)

        if str(doc.get("kind") or "").lower() == "aio":
            pages, items, authors, stopped_at = _collect_aio_pages(
                client, doc, global_pad, xsrf, known, last_ts, max_pages, on_status)
            complete = True
        else:
            first = _fetch_page(client, doc, global_pad, 1, xsrf)
            history = first["history"]
            if type(history) is not dict or type(history.get("items")) is not list:
                raise http_api.SessionStopped("修订记录结构不可用")
            pages = http_api._integer(history["pages"], maximum=http_api.MAX_REQUESTS)
            page_items = history["items"]
            authors = dict(first.get("authors") or {})
            items = []
            complete = True
            stopped_at = 0

            if not pages and not page_items:
                _emit(on_status, f"「{name}」没有修订记录（或当前账号无权查看）")
            for page in range(1, pages + 1):
                if max_pages and page > max_pages:
                    complete = False
                    break
                if page > 1:
                    if page % 5 == 0 or page == pages:
                        _emit(on_status, f"拉取修订记录 {page}/{pages} 页…")
                    last_err: Exception | None = None
                    page_items = []
                    for attempt in range(3):
                        try:
                            data = _fetch_page(client, doc, global_pad, page, xsrf)
                            page_items = data["history"]["items"]
                            if type(page_items) is not list:
                                raise http_api.SessionStopped("修订记录结构不可用")
                            authors.update(data.get("authors") or {})
                            last_err = None
                            break
                        except RevisionError as exc:
                            last_err = exc
                            time.sleep(0.8 * (attempt + 1))
                    if last_err is not None:
                        raise last_err
                    time.sleep(0.05)   # 222 页连发时稍微让一下，避免触发限流

                cut = _cut_index(page_items, known, last_ts)
                if cut is not None:
                    items.extend(page_items[:cut])
                    stopped_at = page
                    _emit(on_status, f"已到上次拉取位置（第 {page} 页），停止翻页")
                    break
                items.extend(page_items)

    versions: list[dict] = []
    rows: list[dict] = []
    seen_rows: set[tuple[int, str]] = set()
    seen_versions: set[tuple[int, tuple[str, ...]]] = set()
    for item in items:
        parts = _item_parts(item)
        if not parts:
            continue
        version_key = (parts["rev"], tuple(parts["author_uids"]))
        if version_key in seen_versions:
            continue
        seen_versions.add(version_key)
        versions.append(parts)
        for sub in parts["rows"]:
            row_key = (int(sub["rev"]), str(sub["author_uid"] or ""))
            if row_key in seen_rows:
                continue
            seen_rows.add(row_key)
            rows.append({
                "version": parts["version"],
                "rev": sub["rev"],
                "sub_rev": sub["rev"],
                "ts_ms": sub["ts_ms"],
                "author_uid": sub["author_uid"],
                "rev_type": parts["rev_type"],
            })

    for row in rows:
        _check_active()
        author = authors.get(row["author_uid"]) or {}
        row["author_name"] = str(author.get("name") or row["author_uid"] or "")
        row["author_pic"] = str(author.get("userPic") or "")
        row["ts"] = _ts_text(row["ts_ms"])
        row["version_text"] = f"第{row['version']}版" if row["version"] else ""
        row["rev_type_text"] = REV_TYPES.get(row["rev_type"], "编辑")
    for version in versions:
        _check_active()
        version["author_names"] = [
            str((authors.get(uid) or {}).get("name") or uid)
            for uid in version["author_uids"]]
        version["time"] = _ts_text(version["time_ms"])

    rows.sort(key=lambda r: r["ts_ms"], reverse=True)
    versions.sort(key=lambda v: v["version"], reverse=True)
    new_last_ts = max((r["ts_ms"] for r in rows), default=0)
    client.check()
    return {
        "doc_key": key, "name": name, "title": sk.get("title") or name,
        "pad_id": pad_id, "pages": pages, "versions": versions, "rows": rows,
        "authors": authors, "login_user": login_user, "complete": complete,
        "fetched_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
        "last_ts_ms": max(last_ts, new_last_ts),
        "incremental": bool(known),
        "stopped_at_page": stopped_at,
        "known_rows": len(known),
    }


# ==================== 存储 ====================

def db_path() -> Path:
    return _history_dir() / "revisions.db"


@_storage_step
def init_db(path=None) -> Path:
    """Initialize only the current sealed private generation workspace."""
    path = history_store.writer_path("revisions", supplied=path)
    work = history_store.writer_connection(path)
    if work.initialized:
        return path
    if history_store.local_target() is not None and Path(path).is_file():
        # 本机旧库已存在：只读校验布局，不迁移、不重建、不改版本。
        with _connection(path) as conn:
            _validate_read_schema(conn, None, canonical=False)
        work.initialized = True
        return path
    with _connection(path) as conn:
        with guard.effect():
            guard.initialize(conn, path, _SCHEMA + guard.CAPTURE_SCHEMA, version=2)
    work.initialized = True
    return path


@_storage_step
def capture_ticket(doc_key: str, path=None) -> int:
    """Removed mutable-current protocol; callers must use history.capture."""
    raise RevisionError("修订记录须通过完整采集代保存")


def _validate_read_schema(conn, doc_key, *, canonical):
    current = _SCHEMA + guard.CAPTURE_SCHEMA
    if canonical:
        if (conn.execute("PRAGMA user_version").fetchone()[0] != 2
                or guard._layout(conn) != guard._template(current)):
            raise guard.StorageSchemaError("修订采集代结构不可用")
        for table in ("revision_rows", "revision_meta", "_tcdoc_capture_state"):
            if conn.execute("SELECT 1 FROM " + table + " WHERE doc_key IS NULL OR doc_key<>? LIMIT 1",
                            (doc_key,)).fetchone() is not None:
                raise guard.StorageSchemaError("修订采集代目标不一致")
    else:
        guard.validate_schema(conn, (current, _SCHEMA, _legacy_schema(),
            _legacy_schema() + guard.CAPTURE_SCHEMA), version=2)


@_storage_step
def _write_json_snapshot(doc_key: str, result: dict, db: Path, target: Path) -> None:
    """从完整库导出 JSON（增量拉取时也保持全量快照，不会被本次部分数据覆盖）。"""
    with _connection(db) as conn:
        conn.row_factory = sqlite3.Row
        # 两次查询固定在同一快照，避免并发保存混入新元数据。
        _sql(conn, "BEGIN")
        rows = [dict(row) for row in _sql(conn,
            "SELECT version, rev, ts_ms, author_uid, author_name, rev_type "
            "FROM revision_rows WHERE doc_key=? ORDER BY ts_ms DESC, rev DESC",
            (doc_key,))]
        meta_row = _sql(conn,
            "SELECT title, pad_id, pages, versions, total, authors_json, login_user,"
            " last_ts_ms, complete, fetched_at FROM revision_meta WHERE doc_key=?",
            (doc_key,)).fetchone()
    for row in rows:
        _check_active()
        row["ts"] = _ts_text(row.get("ts_ms"))
        row["version_text"] = f"第{row['version']}版" if row.get("version") else ""
        row["rev_type_text"] = REV_TYPES.get(row.get("rev_type"), "编辑")
    groups: dict[int, dict] = {}
    for row in rows:
        _check_active()
        version_no = int(row.get("version") or 0)
        group = groups.setdefault(version_no, {
            "version": version_no, "rev": 0, "time_ms": 0,
            "author_uids": [], "author_names": [], "rev_type": row.get("rev_type"),
            "restored": False, "rows": [],
        })
        group["rev"] = max(group["rev"], int(row.get("rev") or 0))
        group["time_ms"] = max(group["time_ms"], int(row.get("ts_ms") or 0))
        uid = str(row.get("author_uid") or "")
        if uid not in group["author_uids"]:
            group["author_uids"].append(uid)
        name = str(row.get("author_name") or uid)
        if name not in group["author_names"]:
            group["author_names"].append(name)
        group["rows"].append({"rev": row.get("rev"), "ts_ms": row.get("ts_ms"),
                              "author_uid": uid})
    versions = sorted(groups.values(), key=lambda item: item["version"], reverse=True)
    for version in versions:
        _check_active()
        version["time"] = _ts_text(version["time_ms"])
    try:
        authors = json.loads(meta_row["authors_json"] or "{}") if meta_row else {}
    except (TypeError, json.JSONDecodeError):
        authors = {}
    data = {
        "doc_key": doc_key,
        "name": result.get("name"),
        "title": (meta_row["title"] if meta_row else "") or result.get("title"),
        "pad_id": (meta_row["pad_id"] if meta_row else "") or result.get("pad_id"),
        "pages": (meta_row["pages"] if meta_row else 0) or result.get("pages") or 0,
        "versions": versions,
        "rows": rows,
        "authors": authors,
        "login_user": {"name": meta_row["login_user"]} if meta_row and meta_row["login_user"] else {},
        "complete": bool(meta_row["complete"]) if meta_row else True,
        "fetched_at": (meta_row["fetched_at"] if meta_row else "")
        or result.get("fetched_at"),
        "last_ts_ms": int(meta_row["last_ts_ms"] or 0) if meta_row else 0,
        "incremental": bool(result.get("incremental")),
        "stopped_at_page": int(result.get("stopped_at_page") or 0),
    }
    _json_snapshot(target, data)


def _save_revision_rows(conn, doc_key, rows, now):
    added = updated = 0
    # 旧三列主键不能用四列冲突目标。仅在本机标准布局启用批写，
    # 不改变旧库冲突判定、账户分代事务或它们的写入入口。
    if (history_store.local_target() is None or not isinstance(rows, list)
            or not any(r[1] == "author_uid" and r[5] for r in _sql(
                conn, "PRAGMA table_info(revision_rows)"))):
        for row in rows:
            _check_active()
            cur = _sql(conn,
                "INSERT OR IGNORE INTO revision_rows (doc_key, rev, sub_rev, version, "
                "ts_ms, author_uid, author_name, rev_type, fetched_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (doc_key, int(row["rev"]), int(row["sub_rev"]), int(row["version"]),
                 int(row["ts_ms"]), row["author_uid"], row["author_name"],
                 row.get("rev_type"), now))
            if cur.rowcount:
                added += 1
                continue
            previous_row = _sql(conn,
                "SELECT version, ts_ms, author_name, rev_type FROM revision_rows"
                " WHERE doc_key=? AND rev=? AND sub_rev=? AND author_uid=?",
                (doc_key, int(row["rev"]), int(row["sub_rev"]),
                 row["author_uid"])).fetchone()
            new_values = (int(row["version"]), int(row["ts_ms"]),
                          row["author_name"], row.get("rev_type"))
            if previous_row and tuple(previous_row) == new_values:
                continue
            _sql(conn,
                "UPDATE revision_rows SET version=?, ts_ms=?, author_name=?,"
                " rev_type=?, fetched_at=? WHERE doc_key=? AND rev=? AND sub_rev=?"
                " AND author_uid=?",
                (*new_values, now, doc_key, int(row["rev"]),
                 int(row["sub_rev"]), row["author_uid"]))
            updated += 1
        return added, updated

    for start in range(0, len(rows), 128):
        batch = rows[start:start + 128]
        keys = [(int(row["rev"]), int(row["sub_rev"]), row["author_uid"]) for row in batch]
        marks = ",".join("(?,?,?)" for _ in keys)
        previous = {tuple(r[:3]): tuple(r[3:]) for r in _sql(conn,
            "SELECT rev,sub_rev,author_uid,version,ts_ms,author_name,rev_type "
            "FROM revision_rows WHERE doc_key=? "
            f"AND (rev,sub_rev,author_uid) IN ({marks})",
            (doc_key, *(field for key in keys for field in key)))}
        changes = {}
        for key, row in zip(keys, batch):
            _check_active()
            values = (int(row["version"]), int(row["ts_ms"]), row["author_name"], row.get("rev_type"))
            if key not in previous:
                added += 1
            elif previous[key] != values:
                updated += 1
            else:
                continue
            previous[key] = values
            changes[key] = (doc_key, *key, *values, now)
        _sql_many(conn,
            "INSERT INTO revision_rows (doc_key,rev,sub_rev,author_uid,version,ts_ms,"
            "author_name,rev_type,fetched_at) VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(doc_key,rev,sub_rev,author_uid) DO UPDATE SET "
            "version=excluded.version,ts_ms=excluded.ts_ms,author_name=excluded.author_name,"
            "rev_type=excluded.rev_type,fetched_at=excluded.fetched_at", list(changes.values()))
    return added, updated


@_storage_step
def save(result: dict, path=None, *, expected_generation: int | None = None) -> dict:
    """增量写入 SQLite，并导出 JSON / Excel。

    去重键 = (修订号, 子修订号, 编辑人)：同版本/同修订号但编辑人不同都会保留；
    已存在且内容一致的行不重复插入，内容有变化则更新时间和昵称。
    """
    if expected_generation is not None:
        raise RevisionError("旧修订保存票据已停用")
    if type(result) is not dict:
        raise RevisionError("修订结果结构不可用")
    doc_key = guard.validate_capture_key(result.get("doc_key"))
    history_store.writer_path("revisions", doc_key, supplied=path)
    if len(result.get("rows") or []) > _MAX_STORAGE_ROWS:
        raise RevisionError("修订记录数超出单次处理限制")
    path = init_db()
    now = result.get("fetched_at") or datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    with _connection(path, write=True) as conn:
        added, updated = _save_revision_rows(conn, doc_key, result.get("rows") or [], now)
        previous = _sql(conn,
            "SELECT authors_json FROM revision_meta WHERE doc_key=?",
            (doc_key,)).fetchone()
        try:
            authors = json.loads(previous[0] or "{}") if previous else {}
        except (TypeError, json.JSONDecodeError):
            authors = {}
        authors.update(result.get("authors") or {})
        total = int(_sql(conn,
            "SELECT COUNT(*) FROM revision_rows WHERE doc_key=?",
            (doc_key,)).fetchone()[0])
        versions_total = int(_sql(conn,
            "SELECT COUNT(DISTINCT version) FROM revision_rows WHERE doc_key=?",
            (doc_key,)).fetchone()[0])
        last_ts = int(_sql(conn,
            "SELECT MAX(ts_ms) FROM revision_rows WHERE doc_key=?",
            (doc_key,)).fetchone()[0] or 0)
        _sql(conn,
            "INSERT OR REPLACE INTO revision_meta (doc_key, title, pad_id, pages, "
            "versions, total, authors_json, login_user, last_ts_ms, complete, fetched_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (doc_key, result.get("title") or result.get("name"), result.get("pad_id"),
             int(result.get("pages") or 0), versions_total, total,
             json.dumps(authors, ensure_ascii=False),
             (result.get("login_user") or {}).get("name") or "",
             last_ts, 1 if result.get("complete") else 0, now))
        _commit(conn)

    out = {"doc_key": doc_key, "added": added, "updated": updated, "db": path,
           "versions": versions_total, "total": total, "json": None, "excel": None,
           "excel_error": "", "incremental": bool(result.get("incremental")),
           "stopped_at_page": result.get("stopped_at_page") or 0}
    if history_store.local_target() is not None:
        # 本机旧库只保留 SQLite 数据；账户代次的 JSON/Excel 产物不生成。
        return out
    # Every published generation carries a matching complete DB/JSON/Excel set,
    # including an incremental network fetch that found no new rows.
    target = history_store.artifact_path("revisions", "snapshot.json")
    _write_json_snapshot(doc_key, result, path, target)
    out["json"] = target
    out["excel"] = export_excel(doc_key, result.get("name") or doc_key)
    return out


def _read_rows(conn, doc_key: str, limit: int, offset: int) -> tuple[list[dict], int]:
    """在调用方的读快照中读取记录和总数。"""
    total = _sql(conn,
        "SELECT COUNT(*) FROM revision_rows WHERE doc_key=?", (str(doc_key),)
    ).fetchone()[0]
    data = _sql(conn,
        "SELECT version, rev, ts_ms, author_name, rev_type "
        "FROM revision_rows WHERE doc_key=?"
        " ORDER BY ts_ms DESC, rev DESC LIMIT ? OFFSET ?",
        (str(doc_key), int(limit), max(0, int(offset)))).fetchall()
    rows = [{"version": r[0], "rev": r[1], "ts": _ts_text(r[2]),
             "author": r[3] or "", "type": REV_TYPES.get(r[4], "编辑")} for r in data]
    return rows, total


def _read_meta(conn, doc_key: str) -> dict:
    row = _sql(conn,
        "SELECT title, pages, versions, total, authors_json, login_user, "
        "last_ts_ms, complete, fetched_at FROM revision_meta WHERE doc_key=?",
        (str(doc_key),)).fetchone()
    if not row:
        return {}
    try:
        authors = list((json.loads(row[4] or "{}")).values())
    except json.JSONDecodeError:
        authors = []
    names = [str(a.get("name") or "") for a in authors if isinstance(a, dict)]
    return {"title": row[0], "pages": row[1], "versions": row[2], "total": row[3],
            "authors": names, "login_user": row[5], "last_ts_ms": row[6],
            "last_ts": _ts_text(row[6]) if row[6] else "",
            "complete": bool(row[7]), "fetched_at": row[8]}




@_storage_step
def load_rows_with_meta(doc_key: str, limit: int = 2000, offset: int = 0,
                        path=None, *, view=None, legacy_unbound=False) -> tuple[list[dict], int, dict]:
    """在一次读快照中取得修订记录、总数与元数据。"""
    _read_limits(limit, offset)
    with history_store.reader("revisions", doc_key, view=view, path=path,
                              legacy_unbound=legacy_unbound) as conn:
        if conn is None:
            return [], 0, {"storage_mode": "legacy-unbound"}
        rows, total = _read_rows(conn, doc_key, limit, offset)
        meta_info = _read_meta(conn, doc_key)
        meta_info["storage_mode"] = "legacy-unbound" if legacy_unbound else "account-generation"
        if view is not None:
            meta_info["generation"] = view.generation
        return rows, total, meta_info


@_storage_step
def meta(doc_key: str, path=None, *, view=None, legacy_unbound=False) -> dict:
    return load_rows_with_meta(doc_key, limit=0, path=path, view=view,
                               legacy_unbound=legacy_unbound)[2]


def _read_limits(limit, offset=0):
    if (type(limit) is not int or not 0 <= limit <= _MAX_STORAGE_ROWS
            or type(offset) is not int or not 0 <= offset <= _MAX_STORAGE_ROWS):
        raise RevisionError("历史分页范围无效")


# ==================== 导出 ====================

@_storage_step
def export_excel(doc_key: str, doc_name: str, path=None, target=None, *,
                 view=None, legacy_unbound=False) -> Path:
    """把本地修订记录导出成 Excel（时间倒序，含编辑人昵称）。"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    if history_store._ACTIVE.get() is not None:
        path = history_store.writer_path("revisions", doc_key, supplied=path)
        if target is not None or view is not None or legacy_unbound:
            raise RevisionError("修订导出目标无效")
        connection = _connection(path)
        target = history_store.artifact_path("revisions", "export.xlsx")
    else:
        if target is None:
            raise RevisionError("请明确选择导出目标")
        connection = history_store.reader("revisions", doc_key, view=view, path=path,
                                           legacy_unbound=legacy_unbound)
    with connection as conn:
        if conn is None:
            raise RevisionError("本地暂无修订记录")
        rows, _total = _read_rows(conn, doc_key, 1_000_000, 0)
        meta_info = _read_meta(conn, doc_key)
    target = Path(target)
    _check_active()

    wb = Workbook()
    ws = wb.active
    ws.title = "修订记录"
    head_fill = PatternFill("solid", fgColor="1F2937")
    head_font = Font(color="FFFFFF", bold=True)
    headers = ["时间", "版本", "编辑人", "修订号", "类型"]
    _append(ws, headers)
    for cell in ws[1]:
        _check_active()
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = Alignment(vertical="center")
    for row in rows:
        _check_active()
        _append(ws, [row["ts"], f"第{row['version']}版" if row["version"] else "",
                   row["author"], row["rev"], row["type"]])
    widths = (21, 10, 16, 10, 10)
    for idx, width in enumerate(widths):
        _check_active()
        ws.column_dimensions[chr(65 + idx)].width = width
    ws.freeze_panes = "A2"

    if meta_info:
        info = wb.create_sheet("说明")
        _append(info, ["文档", meta_info.get("title") or doc_name])
        _append(info, ["当前登录账号", meta_info.get("login_user") or ""])
        _append(info, ["编辑人", "、".join(meta_info.get("authors") or [])])
        _append(info, ["版本数", meta_info.get("versions")])
        _append(info, ["编辑记录数", meta_info.get("total")])
        _append(info, ["最近修订", meta_info.get("last_ts")])
        _append(info, ["拉取时间", meta_info.get("fetched_at")])
        _append(info, ["是否全量", "是" if meta_info.get("complete") else "否（部分页）"])
        info.column_dimensions["A"].width = 16
        info.column_dimensions["B"].width = 40
    _save_workbook(wb, target)
    return target
