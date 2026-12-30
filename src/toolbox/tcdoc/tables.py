"""腾讯文档监控 · 智能表格数据同步到本地。

链路：dop-api/opendoc 取工作表清单（纯 HTTP，只需 Referer）→ 逐表取数 →
解码结构化 → 落本地 SQLite（增量对比新增/修改/删除）→ 每个文档一份 Excel；
图片字段的 URL 同步登记到 images 表，由 images 模块增量下载到 图片/。

协议要点（都是实测踩出来的，别改）：
1. 接口返回 JSONP，要剥壳；HTTP 直连只校验 Referer，浏览器版靠页面上下文带 credentials。
2. 载荷两种形态：小响应 base64+zlib（腾讯不给 `=` padding），大响应直接是 JSON 文本。
3. 键名两套：`{"1":..}` 与 `{"k1":..}`，统一用 deep_unkey 归一化。
4. 列顺序在 `view["3"]["2"]`，行顺序在 `view["3"]["1"]`。
5. 关联字段（类型 18/21）值是对方 recordId，要全部表解析完再翻译（resolve_links）。
6. 大文档（几百 MB）首次 meta 可能空 header，必须重试几轮。

已知限制：
- 类型 19 公式列服务端不返回计算结果，只能留空。
- grid（普通表格，protobuf）使用独立适配器；dashboard、smartcanvas（新版文章页）跳过。
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import threading
import zlib
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone, timedelta
from functools import wraps
from pathlib import Path

from . import config as cfg_mod
from . import storage_guard as guard
from .task_progress import Steps

API_BASE = ("https://docs.qq.com/dop-api/opendoc?u=&noEscape=1&enableSmartsheetSplit=1"
            "&supportOptimizedVer=4&chunkCellSize=15000&enableChunkRank=1"
            "&id={key}&normal=1&outformat=1&wb=1&nowb=0")
PAGE_TIMEOUT = 90_000
BATCH = 5000          # 单次请求行数上限，超大表靠分段拉全（截断会导致假删除）
SYNC_KINDS = ("sheet", "smartsheet")
TABLE_KINDS = SYNC_KINDS + ("grid",)
MAX_TAB_ORDER = 2000
MAX_SOURCE_RECORDS = 300_000
CST = timezone(timedelta(hours=8))

FIELD_TYPES = {1: "文本", 2: "数字", 3: "复选框", 4: "日期", 5: "图片", 6: "附件",
               7: "电话", 8: "链接", 9: "单选", 10: "创建人", 11: "成员",
               12: "创建时间", 13: "最后编辑时间", 16: "邮箱", 17: "多选",
               18: "关联", 19: "公式", 21: "关联", 25: "自动编号"}

# 链接字段先落 recordId，等全部表解析完再换成可读文本（分隔符不能是逗号，
# 关联值可能是带逗号的 dict repr）
LINK_TAG = "\x00link:"
LINK_SEP = "\x01"
# 链接字段的「显示文本 + URL」两级结构：落库用 STX 分隔（正常文本里不会出现）
LINK_FIELD_SEP = "\x02"

# Count rendered UTF-8, including repeated references, before joining fragments.
# The task budget is conservative: intermediate cells and resolved cells both count.
MAX_CELL_TEXT_BYTES = 256 * 1024
MAX_TABLE_TEXT_BYTES = 16 * 1024 * 1024
MAX_RENDER_TEXT_BYTES = 64 * 1024 * 1024
MAX_RENDER_OPERATIONS = 2_000_000
_RENDER_SCOPE = ContextVar("tcdoc_render_scope", default=None)
_RENDER_TABLE = ContextVar("tcdoc_render_table", default=None)


class RenderLimitError(ValueError):
    """Sticky output-budget failure; never contains platform data."""


class RenderBudget:
    def __init__(self):
        self.total = 0
        self.tables = {}
        self.operations = 0
        self.failed = False
        self._worker_owned = False
        self._lock = threading.RLock()

    def reject(self):
        self.failed = True
        raise RenderLimitError("表格文本资源限制校验失败，采集已停止") from None

    def check(self):
        if self.failed:
            self.reject()

    def delegate_to_worker(self):
        """Transfer an unused budget once; parent checks may still publish."""
        with self._lock:
            self.check()
            if self._worker_owned or self.total or self.tables or self.operations:
                self.reject()
            self._worker_owned = True

    def _require_local(self):
        self.check()
        if self._worker_owned:
            self.reject()

    def step(self):
        with self._lock:
            self._require_local()
            self.operations += 1
            if self.operations > MAX_RENDER_OPERATIONS:
                self.reject()

    def remaining(self):
        with self._lock:
            self._require_local()
            table = self.tables.get(_RENDER_TABLE.get(), 0)
            return min(MAX_CELL_TEXT_BYTES, MAX_RENDER_TEXT_BYTES - self.total,
                       MAX_TABLE_TEXT_BYTES - table)

    def charge(self, size):
        with self._lock:
            if size > self.remaining():
                self.reject()
            key = _RENDER_TABLE.get()
            self.total += size
            self.tables[key] = self.tables.get(key, 0) + size


@contextmanager
def render_scope(budget=None):
    """Share one task budget across documents/pages; nesting cannot reset it."""
    active = _RENDER_SCOPE.get()
    selected = active or budget or RenderBudget()
    if active is not None and budget is not None and budget is not active:
        active.reject()
    token = _RENDER_SCOPE.set(selected)
    try:
        selected.check()
        yield selected
    finally:
        _RENDER_SCOPE.reset(token)


def _render_limited(func):
    @wraps(func)
    def guarded(*args, **kwargs):
        with render_scope() as budget:
            result = func(*args, **kwargs)
            budget.check()
            return result
    return guarded


@contextmanager
def _table_scope(key):
    token = _RENDER_TABLE.set(key)
    try:
        yield
    finally:
        _RENDER_TABLE.reset(token)


def _bounded_join(parts, sep=""):
    budget = _RENDER_SCOPE.get()
    budget.check()
    out, size = [], 0
    for part in parts:
        budget.step()
        if type(part) is not str:
            budget.reject()
        prefix = sep if out else ""
        capacity = budget.remaining() - size - len(prefix.encode("utf-8"))
        if len(part) > capacity:
            budget.reject()
        try:
            part_size = len(part.encode("utf-8"))
        except UnicodeError:
            budget.reject()
        if part_size > capacity:
            budget.reject()
        size += len(prefix.encode("utf-8")) + part_size
        out.append(part)
    return sep.join(out)


def _scalar(value):
    """Bound Python-style fallback conversion without invoking foreign hooks."""
    active = set()

    def fragments(item, depth=0, nested=False):
        budget = _RENDER_SCOPE.get()
        budget.step()
        if depth > 64:
            budget.reject()
        kind = type(item)
        if kind is str:
            if len(item) > budget.remaining():
                budget.reject()
            yield repr(item) if nested else item
        elif item is None or kind is bool:
            yield str(item)
        elif kind is int:
            if item.bit_length() > 4096:
                budget.reject()
            yield str(item)
        elif kind is float:
            if not math.isfinite(item):
                budget.reject()
            yield str(item)
        elif kind in (list, dict):
            if id(item) in active:
                budget.reject()
            active.add(id(item))
            try:
                yield "[" if kind is list else "{"
                for index, key in enumerate(item):
                    if index:
                        yield ", "
                    yield from fragments(key, depth + 1, True)
                    if kind is dict:
                        yield ": "
                        yield from fragments(item[key], depth + 1, True)
                yield "]" if kind is list else "}"
            finally:
                active.remove(id(item))
        else:
            budget.reject()
    return _bounded_join(fragments(value))


def _render_text(text):
    value = _bounded_join((text,))
    _RENDER_SCOPE.get().charge(len(value.encode("utf-8")))
    return value


def _rendered(func):
    @wraps(func)
    def guarded(*args, **kwargs):
        with render_scope():
            return _render_text(func(*args, **kwargs))
    return guarded


def join_link(text: str, url: str) -> str:
    """显示文本 + URL → 落库字符串；文本为空或等于 URL 时退化为纯 URL。"""
    url = str(url or "").strip()
    text = str(text or "").strip()
    if url and text and text != url:
        return f"{text}{LINK_FIELD_SEP}{url}"
    return url or text


def split_link(value) -> tuple[str, str]:
    """落库字符串 → (显示文本, URL)；不是两级结构时文本为空、URL 为原值。"""
    raw = str(value or "")
    if LINK_FIELD_SEP in raw:
        text, _, url = raw.partition(LINK_FIELD_SEP)
        return text.strip(), url.strip()
    return "", raw.strip()


def link_text(value) -> str:
    """表格/界面展示用：两级结构显示文本，否则原样。"""
    text, url = split_link(value)
    return text or url


def link_url(value) -> str:
    """比对/写回用：两级结构取 URL。"""
    return split_link(value)[1]
_ID_RE = re.compile(r"^r[0-9A-Za-z]{4,12}$")   # 腾讯记录 id 形如 r83LFJ

_TAG_RE = re.compile(r"^k(\d+)$")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS sheets (
    doc_key TEXT, tab_id TEXT, tab_name TEXT, kind TEXT, cols_json TEXT,
    n_rows INTEGER, skipped INTEGER DEFAULT 0, fetched_at TEXT,
    PRIMARY KEY (doc_key, tab_id));
CREATE TABLE IF NOT EXISTS rows (
    doc_key TEXT, tab_id TEXT, record_id TEXT, row_no INTEGER,
    data_json TEXT, row_hash TEXT, updated_ts TEXT, synced_at TEXT,
    PRIMARY KEY (doc_key, tab_id, record_id));
CREATE TABLE IF NOT EXISTS changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT,
    doc_key TEXT, tab_id TEXT, tab_name TEXT,
    kind TEXT, record_id TEXT, summary TEXT, before_json TEXT, after_json TEXT);
CREATE TABLE IF NOT EXISTS doc_meta (
    doc_key TEXT PRIMARY KEY, rev TEXT DEFAULT '', updated_at TEXT);
CREATE INDEX IF NOT EXISTS idx_rows_page ON rows (doc_key, tab_id, row_no);
CREATE INDEX IF NOT EXISTS idx_changes_doc ON changes (doc_key, ts);
"""

# tables is the sole writer. Source directory order is primary capture metadata;
# previews, exports and immutable versions consume it without reordering data.
# Keep the legacy tables intact; schema 3 adds only this bounded index.
_ORDER_SCHEMA = """
CREATE TABLE IF NOT EXISTS _tcdoc_sheet_order (
    doc_key TEXT NOT NULL, tab_id TEXT NOT NULL, position INTEGER NOT NULL,
    PRIMARY KEY (doc_key, tab_id));
"""
_CURRENT_SCHEMA = _SCHEMA + guard.CAPTURE_SCHEMA + _ORDER_SCHEMA


def _validate_tab_order(value):
    if (type(value) is not list or not value or len(value) > MAX_TAB_ORDER
            or any(type(tab) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,256}", tab) is None
                   for tab in value) or len(set(value)) != len(value)):
        raise ValueError("工作表来源顺序无效，未保存")
    return value


def _ordered_tab_ids(conn, doc_key):
    """Read source order in the caller's transaction, with a legacy fallback.

    An empty index means no source evidence yet; migration never invents it.
    Retained sheets absent from a later source directory remain at the end.
    """
    bound = conn.execute(
        "SELECT COUNT(*),COALESCE(MAX(length(CAST(tab_id AS BLOB))),0),"
        "COALESCE(MAX(length(CAST(tab_name AS BLOB))),0),"
        "COALESCE(SUM(typeof(tab_id)!='text' OR typeof(tab_name) NOT IN ('text','null')),0) "
        "FROM (SELECT tab_id,tab_name FROM sheets WHERE doc_key=? LIMIT ?)",
        (doc_key, MAX_TAB_ORDER + 1)).fetchone()
    if bound[0] > MAX_TAB_ORDER or bound[1] > 256 or bound[2] > 8192 or bound[3]:
        raise ValueError("本地工作表目录超出限制")
    rows = conn.execute(
        "SELECT tab_id,tab_name FROM sheets WHERE doc_key=? ORDER BY rowid LIMIT ?",
        (doc_key, MAX_TAB_ORDER + 1)).fetchall()
    if rows:
        _validate_tab_order([row[0] for row in rows])
    sheets = [{"tab_id": row[0], "tab_name": row[1]} for row in rows]
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_tcdoc_sheet_order'").fetchone()
    if exists:
        bound = conn.execute(
            "SELECT COUNT(*),COALESCE(MAX(length(CAST(tab_id AS BLOB))),0),"
            "COALESCE(SUM(typeof(tab_id)!='text' OR typeof(position)!='integer'),0) "
            "FROM (SELECT tab_id,position FROM _tcdoc_sheet_order WHERE doc_key=? LIMIT ?)",
            (doc_key, MAX_TAB_ORDER + 1)).fetchone()
        if bound[0] > MAX_TAB_ORDER or bound[1] > 256 or bound[2]:
            raise ValueError("本地工作表顺序索引超出限制")
    positions = conn.execute(
        "SELECT tab_id,position FROM _tcdoc_sheet_order WHERE doc_key=? "
        "ORDER BY position LIMIT ?", (doc_key, MAX_TAB_ORDER + 1)).fetchall() if exists else []
    if positions:
        _validate_tab_order([row[0] for row in positions])
        if ([row[1] for row in positions] != list(range(1, len(positions) + 1))
                or any(type(row[1]) is not int for row in positions)
                or not set(row[0] for row in positions) <= set(row[0] for row in rows)):
            raise ValueError("本地工作表顺序索引无效")
    from .sheet_order import order_sheets
    return [sheet["tab_id"] for sheet in order_sheets(
        doc_key, sheets, source_order=[row[0] for row in positions] or None)]


def _save_tab_order(conn, doc_key, source_order):
    retained = _ordered_tab_ids(conn, doc_key)
    known = set(retained)
    ordered = [tab for tab in source_order if tab in known]
    present = set(ordered)
    ordered.extend(tab for tab in retained if tab not in present)
    previous = conn.execute(
        "SELECT tab_id FROM _tcdoc_sheet_order WHERE doc_key=? ORDER BY position",
        (doc_key,)).fetchall()
    if [row[0] for row in previous] == ordered:
        return False
    conn.execute("DELETE FROM _tcdoc_sheet_order WHERE doc_key=?", (doc_key,))
    for position, tab in enumerate(ordered, 1):
        guard.check_active()
        conn.execute("INSERT INTO _tcdoc_sheet_order VALUES (?,?,?)",
                     (doc_key, tab, position))
    # An interrupted/failed derived export must not leave an equal revision
    # eligible for skip forever. Invalidate it atomically with the order change;
    # the workflow restores it only after a successful complete Excel export.
    conn.execute("UPDATE doc_meta SET rev='' WHERE doc_key=?", (doc_key,))
    return True


# ==================== 解码 ====================

def doc_key_of(url: str) -> str:
    """从 URL 取文档 key：必须剥掉 ?tab=xxx / #anchor，否则接口拿不到数据。"""
    path = str(url or "").split("#", 1)[0].split("?", 1)[0].rstrip("/")
    return path.split("/")[-1]


def strip_jsonp(text: str) -> str:
    s = (text or "").strip()
    if s[:1] in "{[":
        return s
    i, j = s.find("("), s.rfind(")")
    return s[i + 1:j] if i != -1 and j > i else s


def unblob(value):
    """腾讯的载荷有两种形态：大响应内联 JSON 文本，小响应 base64 + zlib。"""
    if not isinstance(value, str):
        return value
    s = value.lstrip()
    if s[:1] in "[{":
        return json.loads(s)
    raw = base64.b64decode(value + "=" * (-len(value) % 4))
    return json.loads(zlib.decompress(raw).decode("utf-8"))


def deep_unkey(node):
    """键名归一化：{"k1":..} → {"1":..}（两套协议键名统一）。"""
    if isinstance(node, list):
        return [deep_unkey(x) for x in node]
    if isinstance(node, dict):
        out = {}
        for key, val in node.items():
            hit = _TAG_RE.match(key) if isinstance(key, str) else None
            out[hit.group(1) if hit else key] = deep_unkey(val)
        return out
    return node


def blocks_of(chunk) -> list:
    """chunk 里的 smartsheet 载荷 → block 列表。"""
    blob = (chunk or {}).get("smartsheet")
    if not blob:
        return []
    data = unblob(blob)
    return data[0] if isinstance(data, list) and data and isinstance(data[0], list) else data


def _get(node, *keys):
    cur = node
    for k in keys:
        if not isinstance(cur, dict):
            return None
        if k in cur:
            cur = cur[k]
        elif f"k{k}" in cur:
            cur = cur[f"k{k}"]
        else:
            return None
    return cur


# ==================== 解析 ====================

def parse_meta_block(blk):
    """t=3005：字段定义 / 人员映射 / 视图。"""
    fields, users, views = {}, {}, []
    holder = _get(blk, "c", "3") or {}
    for fid, meta in (holder.get("3") or {}).items():
        if not isinstance(meta, dict):
            continue
        ftype = meta.get("31")
        opts = {}
        for container in (meta.get("9"), meta.get("17")):
            if isinstance(container, dict):
                for opt in container.get("3") or []:
                    if isinstance(opt, dict) and "1" in opt:
                        opts[opt["1"]] = opt.get("2") or opt["1"]
        fields[fid] = {"id": fid, "name": meta.get("30") or fid, "type": ftype,
                       "typeName": FIELD_TYPES.get(ftype, str(ftype)), "options": opts}
    for uid, info in (holder.get("5") or {}).items():
        if isinstance(info, dict):
            users[uid] = info.get("2") or uid
    for view in holder.get("4") or []:
        if isinstance(view, dict):
            views.append({"name": view.get("31"),
                          "recordOrder": _get(view, "3", "1") or [],
                          "fieldOrder": _get(view, "3", "2") or []})
    return fields, users, views


def parse_records_block(blk):
    """t=3028：记录本体 + 记录元信息（修改时间 / 修改人）。"""
    records, meta = {}, {}
    container = _get(blk, "c", "2") or {}
    for rid, wrap in (container.get("1") or {}).items():
        cell_map = wrap.get("1") if isinstance(wrap, dict) else None
        if isinstance(cell_map, dict):
            records[rid] = cell_map
    for rid, info in (container.get("2") or {}).items():
        if isinstance(info, dict):
            meta[rid] = {"updated_ts": info.get("1"), "editor": info.get("2")}
    return records, meta


def _iter_ids(val):
    """抽出关联字段引用的 recordId。

    关联值形态很不统一，实测见过三种：
      - 纯 id：`"rAbCd1"`
      - id 列表：`["rAbCd1", "rXyZ23"]`
      - 包装结构：`{"1": [{"1":1, "3":"r83LFJ", "2":0}]}`（外层 1 = 记录数组，
        内层 3 = recordId、2 = 序号）
    **绝不能 str(dict) 当 id**：腾讯返回的 dict 键顺序每次响应都不同，
    repr 一变就会被判成「修改」（实测一次误报 300 行）。
    """
    found = False
    active = set()

    def walk(node, depth=0):
        nonlocal found
        budget = _RENDER_SCOPE.get()
        budget.step()
        if depth > 64:
            budget.reject()
        if isinstance(node, str):
            if _ID_RE.match(node):
                found = True
                yield node
        elif type(node) in (dict, list):
            if id(node) in active:
                budget.reject()
            active.add(id(node))
            try:
                for value in (node.values() if type(node) is dict else node):
                    yield from walk(value, depth + 1)
            finally:
                active.remove(id(node))

    yield from walk(val)
    if not found and type(val) is str and val:
        yield val




def _to_date(ms, with_time=False) -> str:
    fmt = "%Y-%m-%d %H:%M" if with_time else "%Y-%m-%d"
    try:
        return datetime.fromtimestamp(int(ms) / 1000, CST).strftime(fmt)
    except (TypeError, ValueError):
        return str(ms)


@_rendered
def render_cell(cell, field, users) -> str:
    """单元格 → 可读文本。cell = {30:类型, 31:创建人, 32:时间, <类型码>:值}。"""
    if not isinstance(cell, dict):
        return ""
    ftype = field["type"]
    val = cell.get(str(ftype)) if ftype is not None else None
    if val is None and ftype is not None:
        val = cell.get(ftype)
    if val is None or val == "" or val == []:
        return ""

    if ftype in (1, 16):  # 文本 / 邮箱电话
        if isinstance(val, list):
            return _bounded_join(seg.get("2", "") for seg in val if isinstance(seg, dict)).strip()
        if isinstance(val, dict):
            return _scalar(val.get("2") or val.get("1") or "").strip()
        return _scalar(val)
    if ftype == 2:  # 数字
        return _scalar(val.get("1", "")) if isinstance(val, dict) else _scalar(val)
    if ftype == 3:  # 复选框
        return "是" if val in (True, "true", 1, "1") else ""
    if ftype == 4:  # 日期
        return _to_date(_scalar(val))
    if ftype in (12, 13):  # 创建时间 / 最后编辑时间
        return _to_date(_scalar(val), with_time=True)
    if ftype == 5:  # 图片
        return _bounded_join((item.get("3") or item.get("1") or ""
                              for item in val if isinstance(item, dict)), " ")
    if ftype == 6:  # 附件
        return _bounded_join((item.get("1") or "" for item in val if isinstance(item, dict)), " ")
    if ftype == 8:  # 链接：保留「显示文本 + URL」两级（STX 分隔）
        def links():
            for item in (val if isinstance(val, list) else [val]):
                if isinstance(item, dict):
                    url = _scalar(item.get("3") or "")
                    label = _scalar(item.get("2") or "")
                    if url.startswith("http") and label and not label.startswith("http"):
                        label, url = label.strip(), url.strip()
                        yield (_bounded_join((label, url), LINK_FIELD_SEP)
                               if label and url and label != url else url or label)
                    elif url or label:
                        yield url or label
                elif item:
                    yield _scalar(item)
        return _bounded_join(links(), " ")
    if ftype in (9, 17):  # 单选 / 多选
        ids = val if isinstance(val, list) else [val]
        return _bounded_join((field["options"].get(i, i) for i in ids if i), "、")
    if ftype == 10:  # 创建人
        return users[val] if val in users else _scalar(val)
    if ftype == 11:  # 成员
        ids = val if isinstance(val, list) else [val]
        return _bounded_join((users.get(i, i) for i in ids if i), "、")
    if ftype in (18, 21):  # 关联其它表（两阶段）
        return _bounded_join((_bounded_join((LINK_TAG, i)) for i in _iter_ids(val)), LINK_SEP)
    if ftype == 25:  # 自动编号
        return _scalar(val.get("2") or val.get("1") or "") if isinstance(val, dict) else _scalar(val)
    if ftype == 19:  # 公式：服务端不给计算值
        return ""
    if isinstance(val, list):
        return _bounded_join((_scalar(x) for x in val if type(x) in (str, int, float)), "、")
    return _scalar(val)


@_render_limited
def parse_chunk(chunk, tab, *, include_order=False) -> dict:
    with _table_scope((_RENDER_TABLE.get(), tab["id"])):
        return _parse_chunk(chunk, tab, include_order=include_order)


def _parse_chunk(chunk, tab, *, include_order=False) -> dict:
    """一页数据 chunk → {tab_id, tab_name, columns[], rows[]}。"""
    fields, users, views = {}, {}, []
    records, rec_meta = {}, {}
    for blk in blocks_of(chunk):
        if not isinstance(blk, dict):
            continue
        kind = str(blk.get("t"))
        body = deep_unkey(blk.get("c"))
        if not isinstance(body, dict):
            continue
        if kind == "3005":
            fields, users, views = parse_meta_block({"c": body})
        elif kind == "3028":
            records, rec_meta = parse_records_block({"c": body})

    # Both axes belong to one source view. Choosing their first nonempty lists
    # independently can silently combine columns from one view with another's rows.
    selected = next(((index, view) for index, view in enumerate(views)
                     if view["fieldOrder"] or view["recordOrder"]), (None, {}))
    view_index, view = selected
    view_name = view.get("name") or ""
    if type(view_name) is not str or len(view_name) > 2048:
        raise ValueError("表格视图名称无效")
    field_order = view.get("fieldOrder", [])
    record_order = view.get("recordOrder", [])
    for values, maximum in ((field_order, 2048), (record_order, MAX_SOURCE_RECORDS)):
        if (type(values) is not list or len(values) > maximum
                or any(type(value) is not str or not value or len(value) > 256
                       for value in values) or len(set(values)) != len(values)):
            raise ValueError("表格视图顺序无效")
    order = field_order or list(fields)
    order = [fid for fid in order if fid in fields]
    for fid in fields:
        if fid not in order:
            order.append(fid)
    rec_order = record_order or list(records)
    source_records = set(rec_order)
    rec_order = [rid for rid in rec_order if rid in records] + \
                [rid for rid in records if rid not in source_records]

    columns = [dict(fields[fid], index=i) for i, fid in enumerate(order)]
    rows = []
    for pos, rid in enumerate(rec_order, start=1):
        cells = records[rid]
        values = {}
        for fid in order:
            name = _render_text(fields[fid]["name"])
            values[name] = render_cell(cells.get(fid), fields[fid], users)
        rows.append({
            "record_id": _render_text(rid),
            "row_no": pos,
            "values": values,
            "updated_ts": (rec_meta.get(rid) or {}).get("updated_ts"),
        })
    result = {"tab_id": _render_text(tab["id"]), "tab_name": _render_text(tab.get("name") or tab["id"]),
            "kind": tab.get("type"),
            "columns": [{k: (_render_text(c[k]) if type(c[k]) is str else c[k])
                         for k in ("id", "name", "type", "typeName")} for c in columns],
            "rows": rows}
    if include_order:
        result["source_order"] = {"view_index": view_index,
            "view_name": view_name,
            "field_order": list(field_order), "record_order": list(record_order)}
    return result


@_render_limited
def resolve_links(sheets) -> list:
    """全部表解析完后，把关联字段的 recordId 换成目标行的主字段文本。"""
    prefer = ("演出名称", "名称", "标题", "歌曲名称", "无料名", "奖项", "活动名称", "直播标题")
    index = {}
    for sheet in sheets:
        with _table_scope((_RENDER_TABLE.get(), sheet["tab_id"])):
            _RENDER_SCOPE.get().step()
            for row in sheet["rows"]:
                _render_text(row["record_id"])
                values = row["values"]
                for name, value in values.items():
                    _render_text(name)
                    _render_text(value)
                text = next((values[n] for n in prefer
                             if values.get(n) and LINK_TAG not in values[n]), "")
                if not text:
                    text = next((v for v in values.values() if v and LINK_TAG not in v), "")
                index[row["record_id"]] = text or row["record_id"]
    pending = []
    for sheet in sheets:
        with _table_scope((_RENDER_TABLE.get(), sheet["tab_id"])):
            for row in sheet["rows"]:
                for name, value in row["values"].items():
                    if LINK_TAG in value:
                        names = (index.get(part[len(LINK_TAG):], part[len(LINK_TAG):])
                                 for part in value.split(LINK_SEP) if part.startswith(LINK_TAG))
                        resolved = _render_text(_bounded_join(names, "、"))
                        pending.append((row["values"], name, resolved))
    _RENDER_SCOPE.get().check()
    for values, name, resolved in pending:
        values[name] = resolved
    return sheets


def _validate_column_json(column):
    """Count every persisted column field, including compatible extra metadata."""
    budget = _RENDER_SCOPE.get()
    active = set()

    def check(value, depth=0):
        budget.step()
        if depth > 64:
            budget.reject()
        kind = type(value)
        if kind is str:
            if len(value) > budget.remaining():
                budget.reject()
            try:
                if len(value.encode("utf-8")) > budget.remaining():
                    budget.reject()
            except UnicodeError:
                budget.reject()
        elif value is None or kind is bool:
            return
        elif kind is int:
            if value.bit_length() > 4096:
                budget.reject()
        elif kind is float:
            if not math.isfinite(value):
                budget.reject()
        elif kind in (dict, list):
            if id(value) in active:
                budget.reject()
            active.add(id(value))
            try:
                for key in value:
                    if kind is dict:
                        if type(key) is not str:
                            budget.reject()
                        check(key, depth + 1)
                        check(value[key], depth + 1)
                    else:
                        check(key, depth + 1)
            finally:
                active.remove(id(value))
        else:
            budget.reject()

    if type(column) is not dict:
        budget.reject()
    check(column)
    for key in ("id", "name", "typeName"):
        if key in column and type(column[key]) is not str:
            budget.reject()
    # Match the actual JSON encoding, including escaped controls and field names.
    # Check the exact tree first so the encoder cannot invoke foreign hooks.
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False)
    _render_text(_bounded_join(encoder.iterencode(column)))


def _validate_storage_shape(result):
    """Reject non-DTO SQLite values before init_db can create or change files."""
    budget = _RENDER_SCOPE.get()

    def mapping(value):
        if type(value) is not dict:
            budget.reject()
        for key in value:
            budget.step()
            if type(key) is not str:
                budget.reject()

    mapping(result)
    if type(result.get("doc_key")) is not str:
        budget.reject()
    guard.validate_capture_key(result["doc_key"])
    if "tab_order" in result:
        order = _validate_tab_order(result["tab_order"])
        if result.get("ok") is not True:
            raise ValueError("未成功采集的目录顺序不能保存")
        claimed = []
        for name in ("sheets", "skipped"):
            items = result.get(name, [])
            if type(items) is not list:
                budget.reject()
            for item in items:
                mapping(item)
                tab = item.get("tab_id")
                if type(tab) is not str or tab not in order or tab in claimed:
                    raise ValueError("工作表结果与来源目录不一致")
                claimed.append(tab)
        if result.get("unchanged") is True and result.get("sheets"):
            raise ValueError("未变化采集不能附带替换数据")
    for name in ("sheets", "skipped"):
        if type(result.get(name, [])) is not list:
            budget.reject()
    for sheet in result.get("sheets", []):
        budget.step()
        mapping(sheet)
        if (type(sheet.get("tab_id")) is not str
                or type(sheet.get("tab_name")) is not str
                or type(sheet.get("columns")) is not list
                or type(sheet.get("rows")) is not list):
            budget.reject()
        expected = sheet.get("expected_rows")
        if expected is not None and (type(expected) is not int
                                     or not 0 <= expected < 2 ** 63):
            budget.reject()
        grid = type(sheet.get("kind")) is str and sheet["kind"] == "grid"
        if grid and (type(expected) is not int or expected != len(sheet["rows"])):
            # A grid snapshot includes every logical row, including blank rows.
            # Unknown coverage must never reach the complete-snapshot delete path.
            budget.reject()
        grid_positions, grid_records, grid_columns = set(), set(), set()
        if grid:
            if len(sheet["columns"]) > 2048:
                budget.reject()
            for index, column in enumerate(sheet["columns"], start=1):
                budget.step()
                number, coordinate = index, ""
                while number:
                    number, digit = divmod(number - 1, 26)
                    coordinate = chr(65 + digit) + coordinate
                if (type(column) is not dict or type(column.get("name")) is not str
                        or column["name"] != coordinate):
                    budget.reject()
                grid_columns.add(coordinate)
        with _table_scope((_RENDER_TABLE.get(), sheet["tab_id"])):
            for row in sheet["rows"]:
                budget.step()
                mapping(row)
                if type(row.get("record_id")) is not str:
                    budget.reject()
                mapping(row.get("values"))
                if grid and set(row["values"]) != grid_columns:
                    budget.reject()
                position = row.get("row_no")
                if type(position) is not int or not -(2 ** 63) <= position < 2 ** 63:
                    budget.reject()
                if grid:
                    record_id = row["record_id"]
                    if (not 1 <= position <= expected or position in grid_positions
                            or not record_id or record_id in grid_records):
                        budget.reject()
                    grid_positions.add(position)
                    grid_records.add(record_id)
                _render_text(str(position))
                timestamp = row.get("updated_ts")
                kind = type(timestamp)
                if timestamp is not None:
                    if kind is int:
                        if not -(2 ** 63) <= timestamp < 2 ** 63:
                            budget.reject()
                    elif kind is float:
                        if not math.isfinite(timestamp):
                            budget.reject()
                    elif kind is not str:
                        budget.reject()
                    if kind is not str:
                        _render_text(str(timestamp))
    for item in result.get("skipped", []):
        budget.step()
        mapping(item)
        if type(item.get("tab_id")) is not str:
            budget.reject()


@_render_limited
def validate_rendered_sheets(sheets):
    """Validate direct storage callers before opening/creating any database."""
    for sheet in sheets:
        with _table_scope((_RENDER_TABLE.get(), sheet["tab_id"])):
            _RENDER_SCOPE.get().step()
            for key in ("doc_key", "tab_id", "tab_name", "kind"):
                value = sheet.get(key)
                if value is not None:
                    _render_text(value)
            columns = sheet.get("columns", [])
            if type(columns) is not list:
                _RENDER_SCOPE.get().reject()
            _render_text("[]")
            for index, column in enumerate(columns):
                if index:
                    _render_text(", ")
                _validate_column_json(column)
            for row in sheet["rows"]:
                _RENDER_SCOPE.get().step()
                _render_text(row["record_id"])
                if type(row.get("updated_ts")) is str:
                    _render_text(row["updated_ts"])
                for name, value in row["values"].items():
                    _render_text(name)
                    _render_text(value)


@_render_limited
def validate_rendered_document(result):
    """Include skipped-table and document metadata before publishing/storage."""
    for key in ("doc_key", "name", "rev", "error"):
        value = result.get(key)
        if value is not None:
            _render_text(value)
    if "tab_order" in result:
        for tab in _validate_tab_order(result["tab_order"]):
            _RENDER_SCOPE.get().step()
            _render_text(tab)
    for item in result.get("skipped", []):
        _RENDER_SCOPE.get().step()
        for key in ("tab_id", "name", "kind"):
            value = item.get(key)
            if value is not None:
                _render_text(value)
    validate_rendered_sheets(result.get("sheets", []))


# ==================== 抓取 ====================



def _emit(on_status, text: str) -> None:
    from .http_api import SessionStopped
    guard.check_active()
    if on_status:
        try:
            on_status(text)
        except SessionStopped:
            raise
        except Exception:
            guard.check_active()
    guard.check_active()


def _fetch_json(page, url: str) -> dict:
    from .browser_identity import require_browser_context
    identity = require_browser_context(page.context)
    identity.check()
    js = ("async (u) => { const r = await fetch(u, {credentials:'include'});"
          " return [r.status, await r.text()]; }")
    status, text = page.evaluate(js, url)
    identity.check()
    if status != 200:
        raise RuntimeError(f"接口返回 HTTP {status}")
    value = json.loads(strip_jsonp(text))
    identity.check()
    return value






@_render_limited
def _fetch_sheet(page, base: str, tab: dict) -> dict:
    """分段拉完整张表：表可能超过单批上限，截断会导致本地误判「删除」。"""
    columns: list[dict] | None = None
    merged: dict[str, dict] = {}
    expected = None
    start = 0
    for _ in range(60):  # 60 批 × BATCH 行，足够兜住超大表
        url = f"{base}&tab={tab['id']}&startrow={start}&endrow={start + BATCH}"
        data = _fetch_json(page, url)
        cc = (data.get("clientVars") or {}).get("collab_client_vars") or {}
        chunk = (cc.get("initialAttributedText") or {}).get("text", [{}])[0]
        part = parse_chunk(chunk, tab)
        if columns is None:
            columns = part["columns"]
        for pos, row in enumerate(part["rows"]):
            row["row_no"] = start + pos + 1     # 分段后行号要接上
            merged[row["record_id"]] = row
        max_row = chunk.get("max_row")
        last = chunk.get("end_row_index")
        expected = int(max_row) if max_row is not None else None
        if not part["rows"] or last is None:
            break
        if expected is not None and int(last) + 1 >= expected:
            break
        start = int(last) + 1
    rows = sorted(merged.values(), key=lambda r: r["row_no"])
    return {"tab_id": tab["id"], "tab_name": tab.get("name") or tab["id"],
            "kind": tab.get("type"), "columns": columns or [], "rows": rows,
            "expected_rows": expected}






# ==================== 存储 ====================

def db_path() -> Path:
    return cfg_mod.tables_db_path()


# tables.db 也由 images owner 使用；只识别其已知结构，不代它建表/迁移。
_IMAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS images (
    doc_key TEXT NOT NULL,
    tab_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    field TEXT NOT NULL,
    idx INTEGER NOT NULL,
    tab_name TEXT,
    row_no INTEGER,
    summary TEXT,
    url TEXT,
    image_key TEXT,
    local_path TEXT DEFAULT '',
    file_size INTEGER DEFAULT 0,
    status TEXT DEFAULT 'pending',
    error TEXT DEFAULT '',
    updated_at TEXT,
    PRIMARY KEY (doc_key, tab_id, record_id, field, idx));
CREATE INDEX IF NOT EXISTS idx_images_doc ON images (doc_key, tab_id, row_no);
"""


@guard.serialized(db_path)
def init_db(path=None) -> Path:
    path = guard.checked_path(path or db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(guard.connect(path)) as conn:
        guard.initialize(conn, path, _CURRENT_SCHEMA, version=3,
                         legacy=(_SCHEMA, _SCHEMA + guard.CAPTURE_SCHEMA),
                         optional=(_IMAGE_SCHEMA,),
                         suffix=".pre-source-order-v3.bak", versioned_backup=True)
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


@guard.capture_input(generation=True)
@guard.serialized(db_path, 2)
def assert_capture_ticket(doc_key: str, generation: int, path=None) -> None:
    """只读复验采集代次；调用方可持 workflow_gate 覆盖后续派生发布。"""
    path = guard.checked_path(path or db_path())
    with closing(guard.connect(path, readonly=True)) as conn:
        conn.execute("BEGIN")
        guard.validate_schema(conn, (_CURRENT_SCHEMA,), 3,
                              optional_scripts=(_IMAGE_SCHEMA,))
        guard.assert_ticket(conn, doc_key, generation)
        guard.check_active()


def get_rev(doc_key: str, path=None) -> str:
    """该文档可复用的同步版本号；旧版跳过的普通表格必须补采。"""
    path = init_db(path)
    with closing(guard.connect(path)) as conn, conn:
        row = conn.execute(
            "SELECT rev FROM doc_meta WHERE doc_key=? AND NOT EXISTS "
            "(SELECT 1 FROM sheets WHERE doc_key=? AND skipped=1 AND kind='grid')",
            (str(doc_key), str(doc_key))).fetchone()
    return str(row[0] or "") if row else ""


def set_rev(doc_key: str, rev: str, path=None) -> None:
    path = init_db(path)
    now = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    with closing(guard.connect(path)) as conn, conn:
        guard.configure(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT OR REPLACE INTO doc_meta (doc_key, rev, updated_at) "
                     "VALUES (?,?,?)", (str(doc_key), str(rev or ""), now))
        guard.commit(conn)


def has_data(doc_key: str, path=None) -> bool:
    """本地是否已有该文档的表格数据（rev 跳过必须以此为前提）。"""
    path = init_db(path)
    with closing(guard.connect(path)) as conn, conn:
        return conn.execute(
            "SELECT 1 FROM sheets WHERE doc_key=? AND skipped=0 LIMIT 1",
            (str(doc_key),)).fetchone() is not None


def _row_hash(values: dict) -> str:
    return hashlib.md5(json.dumps(values, ensure_ascii=False, sort_keys=True)
                       .encode("utf-8")).hexdigest()


def row_summary(values: dict) -> str:
    for key in ("歌曲名称", "演出名称", "无料名", "标题", "奖项", "活动名称", "直播标题", "名称"):
        if values.get(key):
            return str(values[key])[:60]
    for value in values.values():
        if value:
            return str(value)[:60]
    return ""


def tab_ids_for(doc_key: str, names: list | None, path=None) -> set | None:
    """子表名 → tab_id（用本地 sheets 表映射）；names=None 表示全部子表。"""
    if names is None:
        return None
    path = init_db(path)
    out: set = set()
    with closing(guard.connect(path)) as conn:
        for tab_id, tab_name in conn.execute(
                "SELECT tab_id, tab_name FROM sheets WHERE doc_key=? "
                "AND (skipped=0 OR (skipped=1 AND kind='grid'))",
                (str(doc_key),)):
            if tab_name in names:
                out.add(tab_id)
    return out


def _upsert_sheet(conn, values):
    # REPLACE deletes/reinserts and changes legacy rowid even for one-table refresh.
    doc_key, tab_id, *metadata = values
    cursor = conn.execute(
        "UPDATE sheets SET tab_name=?,kind=?,cols_json=?,n_rows=?,skipped=?,fetched_at=? "
        "WHERE doc_key=? AND tab_id=?", (*metadata, doc_key, tab_id))
    if not cursor.rowcount:
        conn.execute("INSERT INTO sheets VALUES (?,?,?,?,?,?,?,?)", values)


@_render_limited
@guard.serialized(db_path, 1)
def save_doc(result: dict, path=None, tab_ids: set | None = None, *,
             expected_generation: int | None = None) -> dict:
    """落库并返回增量统计 {tab_name: (rows, added, updated, removed)}。

    tab_ids：只落这些子表（自动维护按勾选范围同步）；None = 全部子表。
    未选中的子表正文既不写入也不删除；已核验的完整来源目录可更新顺序索引。
    unchanged 结果只保存目录顺序，不改表格正文或同步时间。
    """
    _validate_storage_shape(result)
    validate_rendered_document(result)
    path = init_db(path)
    now = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    doc_key = result["doc_key"]
    sheets = [s for s in result.get("sheets", [])
              if tab_ids is None or s["tab_id"] in tab_ids]
    stats = []
    with closing(guard.connect(path)) as conn, conn:
        guard.configure(conn)
        conn.execute("BEGIN IMMEDIATE")
        guard.assert_ticket(conn, doc_key, expected_generation)
        if result.get("unchanged") is True:
            changed = (_save_tab_order(conn, doc_key, result["tab_order"])
                       if "tab_order" in result else False)
            guard.commit(conn)
            return {"doc_key": doc_key, "name": result.get("name"), "tabs": [],
                    "order_changed": changed}
        for sheet in sheets:
            tab_id, tab_name = sheet["tab_id"], sheet["tab_name"]
            old = {row[0]: (row[1], row[2]) for row in conn.execute(
                "SELECT record_id, row_hash, data_json FROM rows "
                "WHERE doc_key=? AND tab_id=?", (doc_key, tab_id))}
            added = updated = removed = pending = 0
            expected = sheet.get("expected_rows")
            complete = expected is None or len(sheet["rows"]) == int(expected)
            seen = set()
            for row in sheet["rows"]:
                rid, h = row["record_id"], _row_hash(row["values"])
                seen.add(rid)
                prev = old.get(rid)
                payload = json.dumps(row["values"], ensure_ascii=False)
                if prev is None:
                    added += 1
                    conn.execute(
                        "INSERT OR REPLACE INTO rows VALUES (?,?,?,?,?,?,?,?)",
                        (doc_key, tab_id, rid, row["row_no"], payload, h,
                         row.get("updated_ts"), now))
                    conn.execute(
                        "INSERT INTO changes (ts,doc_key,tab_id,tab_name,kind,record_id,"
                        "summary,before_json,after_json) VALUES (?,?,?,?,?,?,?,?,?)",
                        (now, doc_key, tab_id, tab_name, "新增", rid,
                         row_summary(row["values"]), "", payload))
                elif prev[0] != h:
                    updated += 1
                    changed = [k for k in row["values"]
                               if json.loads(prev[1]).get(k) != row["values"][k]]
                    conn.execute(
                        "UPDATE rows SET row_no=?, data_json=?, row_hash=?, updated_ts=?, "
                        "synced_at=? WHERE doc_key=? AND tab_id=? AND record_id=?",
                        (row["row_no"], payload, h, row.get("updated_ts"), now,
                         doc_key, tab_id, rid))
                    conn.execute(
                        "INSERT INTO changes (ts,doc_key,tab_id,tab_name,kind,record_id,"
                        "summary,before_json,after_json) VALUES (?,?,?,?,?,?,?,?,?)",
                        (now, doc_key, tab_id, tab_name, "修改", rid,
                         "、".join(changed[:4]) + ("…" if len(changed) > 4 else ""),
                         prev[1], payload))
                else:
                    conn.execute(
                        "UPDATE rows SET row_no=?, synced_at=? "
                        "WHERE doc_key=? AND tab_id=? AND record_id=?",
                        (row["row_no"], now, doc_key, tab_id, rid))
            for rid in old:
                if rid in seen:
                    continue
                if not complete:
                    # 这次没拉全（分段失败 / 接口截断），绝不删除本地数据
                    pending += 1
                    continue
                removed += 1
                before = old[rid][1]
                conn.execute("DELETE FROM rows WHERE doc_key=? AND tab_id=? AND record_id=?",
                             (doc_key, tab_id, rid))
                conn.execute(
                    "INSERT INTO changes (ts,doc_key,tab_id,tab_name,kind,record_id,"
                    "summary,before_json,after_json) VALUES (?,?,?,?,?,?,?,?,?)",
                    (now, doc_key, tab_id, tab_name, "删除", rid,
                     row_summary(json.loads(before)), before, ""))
            _upsert_sheet(conn,
                (doc_key, tab_id, tab_name, sheet.get("kind") or "smartsheet",
                 json.dumps(sheet["columns"], ensure_ascii=False),
                 len(sheet["rows"]), 0, now))
            stats.append({"tab_id": tab_id, "tab_name": tab_name,
                          "rows": len(sheet["rows"]), "cols": len(sheet["columns"]),
                          "added": added, "updated": updated, "removed": removed,
                          "pending": pending, "complete": complete})

        # 记录被跳过的非表格页（dashboard / smartcanvas），界面上给原因
        for item in result.get("skipped", []):
            if tab_ids is not None and item["tab_id"] not in tab_ids:
                continue
            _upsert_sheet(conn,
                (doc_key, item["tab_id"], item.get("name") or item["tab_id"],
                 item.get("kind") or "", "[]", 0, 1, now))
        if "tab_order" in result:
            _save_tab_order(conn, doc_key, result["tab_order"])
        guard.commit(conn)
    try:
        from . import images
    except Exception:  # noqa: BLE001 - 图片登记失败不影响表格数据落库
        return {"doc_key": doc_key, "name": result.get("name"), "tabs": stats}
    for sheet, stat in zip(sheets, stats):
        try:
            images.register_sheet(
                doc_key, sheet, path,
                prune=bool(stat.get("complete", True) and sheet.get("columns")))
        except Exception as exc:  # noqa: BLE001 - 单表登记失败不影响其它表
            from .http_api import SessionStopped
            if isinstance(exc, SessionStopped):
                raise
    return {"doc_key": doc_key, "name": result.get("name"), "tabs": stats}


def sheets_of(doc_key: str, path=None) -> list[dict]:
    """该文档的全部工作表（含被跳过的），按界面顺序返回。"""
    path = init_db(path)
    with closing(guard.connect(path)) as conn, conn:
        conn.execute("BEGIN")
        rows = conn.execute(
            "SELECT tab_id, tab_name, kind, cols_json, n_rows, skipped, fetched_at "
            "FROM sheets WHERE doc_key=? ORDER BY rowid", (doc_key,)).fetchall()
        order = _ordered_tab_ids(conn, doc_key)
    out = []
    for tab_id, name, kind, cols, n_rows, skipped, fetched in rows:
        try:
            columns = json.loads(cols or "[]")
        except json.JSONDecodeError:
            columns = []
        out.append({"tab_id": tab_id, "tab_name": name, "kind": kind,
                    "columns": columns, "n_rows": n_rows, "skipped": bool(skipped),
                    "fetched_at": fetched})
    by_id = {sheet["tab_id"]: sheet for sheet in out}
    return [by_id[tab] for tab in order]




def recent_changes(doc_key: str, limit: int = 100, tab_id: str | None = None,
                   path=None) -> list[dict]:
    """最近的变更记录（新增 / 修改 / 删除）。"""
    path = init_db(path)
    sql = ("SELECT ts, tab_name, kind, record_id, summary FROM changes WHERE doc_key=?")
    args: list = [doc_key]
    if tab_id:
        sql += " AND tab_id=?"
        args.append(tab_id)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with closing(guard.connect(path)) as conn, conn:
        rows = conn.execute(sql, args).fetchall()
    return [{"ts": r[0], "tab_name": r[1], "kind": r[2], "record_id": r[3], "summary": r[4]}
            for r in rows]


def stats(doc_key: str, path=None) -> dict:
    """该文档的表格概览：表数 / 行数 / 最近同步时间。"""
    path = init_db(path)
    with closing(guard.connect(path)) as conn:
        conn.execute("BEGIN")
        total_sheets = conn.execute(
            "SELECT COUNT(*) FROM sheets WHERE doc_key=? AND skipped=0", (doc_key,)).fetchone()[0]
        total_rows = conn.execute(
            "SELECT COUNT(*) FROM rows WHERE doc_key=?", (doc_key,)).fetchone()[0]
        last = conn.execute(
            "SELECT MAX(fetched_at) FROM sheets WHERE doc_key=?", (doc_key,)).fetchone()[0]
    return {"sheets": total_sheets, "rows": total_rows, "last": last or ""}


def clear_doc(doc_key: str, path=None) -> int:
    """删除该文档的全部表格数据与变更记录，返回删除的行数。"""
    path = init_db(path)
    with closing(guard.connect(path)) as conn, conn:
        guard.configure(conn)
        conn.execute("BEGIN IMMEDIATE")
        n = conn.execute("SELECT COUNT(*) FROM rows WHERE doc_key=?", (doc_key,)).fetchone()[0]
        conn.execute("DELETE FROM rows WHERE doc_key=?", (doc_key,))
        conn.execute("DELETE FROM sheets WHERE doc_key=?", (doc_key,))
        conn.execute("DELETE FROM changes WHERE doc_key=?", (doc_key,))
        conn.execute("DELETE FROM doc_meta WHERE doc_key=?", (doc_key,))
        conn.execute("DELETE FROM _tcdoc_sheet_order WHERE doc_key=?", (doc_key,))
        guard.commit(conn)
    try:
        from . import images
        images.clear_doc(doc_key, path)   # 图片文件保留，只清登记避免再次误下载
    except Exception:  # noqa: BLE001 - 图片登记清理失败不影响表格数据清理
        pass
    return n


# ==================== 导出 ====================

@guard.serialized(db_path, 2)
def export_excel(doc_key: str, doc_name: str, path=None, target=None, *, on_status=None) -> Path:
    """把该文档全部工作表导出成一个 Excel（每表一个 sheet）。"""
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils.cell import column_index_from_string, get_column_letter

    def safe(v):
        if not isinstance(v, str):
            return v
        return ILLEGAL_CHARACTERS_RE.sub("", v)[:32000]

    # 一次短读事务物化所有表头/行；生成 ZIP 时已释放数据库连接。
    path = init_db(path)
    with closing(guard.connect(path)) as conn:
        conn.execute("BEGIN")
        sheet_rows = conn.execute(
            "SELECT tab_id,tab_name,kind,cols_json FROM sheets WHERE doc_key=? AND skipped=0 ORDER BY rowid",
            (doc_key,)).fetchall()
        raw_rows = conn.execute(
            "SELECT tab_id,row_no,data_json FROM rows WHERE doc_key=? ORDER BY tab_id,row_no",
            (doc_key,)).fetchall()
        order = _ordered_tab_ids(conn, doc_key)
    sheets = []
    for tab_id, tab_name, kind, cols_json in sheet_rows:
        try:
            columns = json.loads(cols_json or "[]")
        except json.JSONDecodeError:
            columns = []
        sheets.append({"tab_id": tab_id, "tab_name": tab_name,
                       "kind": kind, "columns": columns})
    by_id = {sheet["tab_id"]: sheet for sheet in sheets}
    sheets = [by_id[tab] for tab in order if tab in by_id]
    rows_by_tab = {}
    for tab_id, row_no, payload in raw_rows:
        try:
            values = json.loads(payload)
        except json.JSONDecodeError:
            values = {}
        rows_by_tab.setdefault(tab_id, []).append((row_no, values))
    from .revision import _history_dir
    target = guard.checked_path(target or (
        _history_dir("表格数据") / f"{cfg_mod.doc_stem({'key': doc_key, 'name': doc_name})}.xlsx"))
    wb = Workbook()
    wb.remove(wb.active)
    head_fill = PatternFill("solid", fgColor="1F2937")
    head_font = Font(color="FFFFFF", bold=True)
    used = set()
    count = sum(len(rows_by_tab.get(sheet["tab_id"], ())) for sheet in sheets)
    progress = Steps(on_status if count <= 1_000_000 else None, "导出表格", count)
    for sheet in sheets:
        base_title = re.sub(r"[\\/*?:\[\]]", "_",
                            sheet["tab_name"] or sheet["tab_id"])[:31] or "Sheet"
        # N existing names can exclude at most N of these N + 1 candidates.
        for number in range(len(used) + 1):
            suffix = f"_{number}" if number else ""
            title = base_title[:31 - len(suffix)] + suffix
            if title.casefold() not in used:
                used.add(title.casefold())
                break
        else:
            raise ValueError("无法生成唯一的工作表名称")
        ws = wb.create_sheet(title)
        names = [c["name"] for c in sheet["columns"]]
        grid = sheet["kind"] == "grid"
        positions, widths, last_row = {}, {}, 0
        if grid:
            for name in names:
                if type(name) is not str or re.fullmatch(r"[A-Z]{1,3}", name) is None:
                    raise ValueError("普通表格列坐标无效")
                position = column_index_from_string(name)
                if position > 16384 or name in positions:
                    raise ValueError("普通表格列坐标无效")
                positions[name] = position
                widths[position] = 8
        else:
            ws.append([safe(n) for n in names])
            for cell in ws[1]:
                cell.data_type = "s"
                cell.fill = head_fill
                cell.font = head_font
                cell.alignment = Alignment(vertical="center")
        link_columns = {c["name"] for c in sheet["columns"]
                        if int(c.get("type") or 0) == 8}
        # Grid coordinates already include the first content row. Only materialize
        # populated cells; explicit coordinates preserve blank interior ranges.
        for index, (row_no, values) in enumerate(rows_by_tab.get(sheet["tab_id"], ()), start=1):
            if grid:
                if (type(row_no) is not int or not 1 <= row_no <= 1048576
                        or type(values) is not dict or set(values) - positions.keys()):
                    raise ValueError("普通表格行列坐标无效")
                excel_row = row_no
                last_row = max(last_row, excel_row)
                cells = ((positions[name], name, raw) for name, raw in values.items()
                         if raw != "" and raw is not None)
            else:
                excel_row = index + 1
                cells = ((column, name, values.get(name, ""))
                         for column, name in enumerate(names, start=1))
            for column, name, raw in cells:
                cell = ws.cell(row=excel_row, column=column)
                if (grid or name in link_columns) and isinstance(raw, str) and LINK_FIELD_SEP in raw:
                    from urllib.parse import urlsplit
                    label, url = split_link(raw)
                    cell.value = safe(label)
                    parsed = urlsplit(url)
                    if (parsed.scheme in ("https", "http") and parsed.hostname
                            and not parsed.username and not parsed.password
                            and not any(ord(ch) <= 32 or ord(ch) == 127 or ch == "\\" for ch in url)):
                        cell.hyperlink = url
                else:
                    cell.value = safe(raw)
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                if grid:
                    widths[column] = max(widths[column], len(str(cell.value or "")))
            progress.advance()
        if grid:
            if last_row and positions:
                # One empty boundary cell preserves trailing blank rows/columns
                # without allocating their full rectangular cell matrix.
                boundary = ws.cell(row=last_row, column=max(positions.values()))
                if boundary.value is None:
                    boundary.value = ""
                    boundary.data_type = "s"
            for column, width in widths.items():
                ws.column_dimensions[get_column_letter(column)].width = min(max(width + 2, 10), 42)
        else:
            for col in ws.columns:
                width = max((len(str(c.value or "")) for c in col), default=8)
                ws.column_dimensions[col[0].column_letter].width = min(max(width + 2, 10), 42)
            ws.freeze_panes = "A2"
    if not wb.sheetnames:
        # 空 workbook 保存会抛 IndexError，这里补一个占位表说明原因
        ws = wb.create_sheet("(空)")
        ws.append(["该文档暂无本地表格数据，请先执行一次「同步表格数据」"])
    from .revision import _save_workbook
    _save_workbook(wb, target)
    return target
