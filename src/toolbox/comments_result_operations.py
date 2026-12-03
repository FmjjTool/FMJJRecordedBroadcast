"""Bounded reuse of saved comments.json (L3, no comment fetch/auth).

This owner deliberately cannot recover comments omitted by the original save.
Only server-held rows can be selected; exports are fresh JSON/TXT/PNG task files.
PNG reuses shared platform field adapters and bounded public image downloads;
it never re-fetches comments or calls authentication.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import html
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import sys
import threading
import time

from toolbox import webui_artifacts
from toolbox.output_privacy import clean_text, json_bytes, public_payload

MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_ITEMS = 2000
MAX_NODES = 50000
MAX_DEPTH = 20
MAX_DATASET_BYTES = 16 * 1024 * 1024
MAX_MEMORY_BYTES = 32 * 1024 * 1024
MAX_DATASETS = 4
DATASET_TTL = 600
INTENT_TTL = 60
MAX_PNG_ITEMS = 1000
MAX_PNG_PAGES = 16
MAX_PNG_BYTES = 32 * 1024 * 1024
MAX_PNG_TOTAL_BYTES = 128 * 1024 * 1024
PNG_SECONDS = 120.0
_PLATFORMS = {"抖音": "douyin", "B站": "bili", "微博": "weibo"}
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
_FAILURE = "已保存评论格式、来源或资源限制校验失败，请重新打开产物"
_STALE = "评论数据已过期、来源已变化或操作已提交，请重新打开；状态不明时先检查任务"


def _reject(message=_FAILURE):
    raise ValueError(message) from None


def _dto(value):
    # Every public result crosses both the field and serialized-document gate.
    # Reject mutations so opaque dataset/row/intent/job identities never turn
    # into redacted strings which the browser could accidentally reuse.
    safe = public_payload(value)
    if safe != value:
        _reject()
    result = json.loads(json_bytes(safe))
    if result != value:
        _reject()
    return result


def _payload(value, keys):
    if type(value) is not dict or set(value) != set(keys):
        _reject()
    return value


def _token(value):
    if type(value) is not str or _TOKEN.fullmatch(value) is None:
        _reject(_STALE)
    return value


def _text(value, maximum):
    if (type(value) is not str or len(value) > maximum
            or any(ord(c) < 32 and c not in "\n\r\t" for c in value)):
        _reject()
    return clean_text(value)


def _obj(value):
    if value is None:
        return {}
    if type(value) is not dict:
        _reject()
    return value


def _array(value):
    if value is None:
        return []
    if type(value) is not list:
        _reject()
    return value


def _number(value):
    if type(value) not in (int, float, str) or type(value) is bool:
        return 0
    try:
        result = int(value)
        return result if 0 <= result <= 10 ** 19 else 0
    except (ValueError, OverflowError):
        return 0


def _weibo_time(value, now):
    if type(value) in (int, float):
        return _number(value)
    if type(value) is not str:
        return 0
    value = value.strip()
    try:
        return int(datetime.strptime(value, "%a %b %d %H:%M:%S %z %Y").timestamp())
    except (ValueError, OverflowError, OSError):
        pass
    match = re.fullmatch(r"(\d{1,8})(秒|分钟|小时|天)前", value)
    if match:
        return max(0, int(now) - int(match[1]) * {"秒": 1, "分钟": 60, "小时": 3600, "天": 86400}[match[2]])
    if value.startswith("刚刚"):
        return int(now)
    current = datetime.fromtimestamp(now)
    try:
        match = re.fullmatch(r"昨天\s*(\d{1,2}):(\d{2})", value)
        if match:
            return int((current - timedelta(days=1)).replace(hour=int(match[1]), minute=int(match[2]), second=0, microsecond=0).timestamp())
        if re.fullmatch(r"\d{1,2}-\d{1,2}", value):
            month, day = map(int, value.split("-"))
            return int(current.replace(month=month, day=day, hour=12, minute=0, second=0, microsecond=0).timestamp())
        if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", value):
            return int(datetime(*map(int, value.split("-"))).timestamp())
    except (ValueError, OverflowError, OSError):
        pass
    return 0


def _fields(platform, comment, now):
    """Pure saved-field adapters; do not import network-capable backends."""
    images = 0
    if platform == "bili":
        content, user = _obj(comment.get("content")), _obj(comment.get("member"))
        text, name = content.get("message") or "", user.get("uname") or "?"
        likes, stamp = _number(comment.get("like")), _number(comment.get("ctime"))
        for picture in _array(content.get("pictures")):
            images += bool(_obj(picture).get("img_src"))
    elif platform == "douyin":
        text, name = comment.get("text") or "", _obj(comment.get("user")).get("nickname") or "?"
        likes, stamp = _number(comment.get("digg_count")), _number(comment.get("create_time"))
        urls = set()
        for picture in _array(comment.get("image_list")):
            picture = _obj(picture)
            for key in ("origin_url", "download_url", "medium_url", "crop_url", "thumb_url"):
                item = picture.get(key)
                if item is not None:
                    values = _array(_obj(item).get("url_list"))
                    if values:
                        if type(values[0]) is not str:
                            _reject()
                        urls.add(values[0])
                        break
        images = len(urls)
    else:
        value = _text(comment.get("text") or comment.get("text_raw") or "", 16384)
        value = re.sub(r"<br\s*/?\s*>", "\n", value, flags=re.I)
        value = re.sub(r'<img[^>]*alt="([^"]+)"[^>]*>', r"\1", value)
        value = re.sub(r"<a[^>]*>(.*?)</a>", r"\1", value, flags=re.S)
        text = html.unescape(re.sub(r"<[^>]+>", "", value)).strip()
        if comment.get("reply_id"):
            text = re.sub(r"^回复[^:：]{1,30}[:：]\s*", "", text)
        name = _obj(comment.get("user")).get("screen_name") or "?"
        likes = _number(comment.get("like_counts") or comment.get("like_count") or comment.get("attitudes_count"))
        stamp = _weibo_time(comment.get("created_at"), now)
        pictures = comment.get("pic_infos")
        values = pictures.values() if type(pictures) is dict else _array(pictures)
        for picture in values:
            picture = _obj(picture)
            images += bool(_obj(picture.get("large")).get("url") or picture.get("bmiddle"))
        if not images:
            picture = _obj(comment.get("pic"))
            images = int(bool(_obj(picture.get("large")).get("url") or picture.get("bmiddle")))
    return {"text": _text(text, 16384), "user": _text(name, 512),
            "likes": likes, "timestamp": stamp, "image_count": images}


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _source(rel):
    if type(rel) is not str or len(rel) > 300 or "\\" in rel:
        _reject()
    parts = PurePosixPath(rel).parts
    if (len(parts) != 3 or parts[0] not in _PLATFORMS or parts[2] != "comments.json"
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", parts[1]) is None
            or parts[1].endswith(".") or ".." in parts[1]
            or "/".join(parts) != rel):
        _reject()
    return _PLATFORMS[parts[0]]


def _read_source(rel):
    _source(rel)
    try:
        handle, identity = webui_artifacts.open_download("comments", rel)
        try:
            if not 0 < identity[2] <= MAX_SOURCE_BYTES:
                _reject()
            data = handle.read(MAX_SOURCE_BYTES + 1)
            if len(data) != identity[2] or len(data) > MAX_SOURCE_BYTES or _identity(os.fstat(handle.fileno())) != identity:
                _reject()
            # Also bind the current pathname at the end of the held read.
            current, current_identity = webui_artifacts.open_download("comments", rel)
            try:
                if current_identity != identity:
                    _reject()
            finally:
                current.close()
            return data, identity, hashlib.sha256(data).hexdigest()
        finally:
            handle.close()
    except (OSError, ValueError, TypeError, OverflowError):
        _reject()


def _parse(data):
    try:
        text = data.decode("utf-8-sig")
        depth = separators = 0
        quoted = escaped = False
        for char in text:
            if quoted:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
            elif char in "[{":
                depth += 1
                if depth > MAX_DEPTH:
                    _reject()
            elif char in "]}":
                depth -= 1
            elif char in ",:":
                separators += 1
                if separators > MAX_NODES:
                    _reject()

        def pairs(values):
            result = {}
            for key, value in values:
                if key in result:
                    _reject()
                result[key] = value
            return result

        def integer(value):
            if len(value) > 21:
                _reject()
            return int(value)

        def floating(value):
            number = float(value)
            if not math.isfinite(number):
                _reject()
            return number

        parsed = json.loads(text, object_pairs_hook=pairs, parse_int=integer,
                            parse_float=floating, parse_constant=lambda _value: _reject())
        if type(parsed) is not list or len(parsed) > MAX_ITEMS or any(type(item) is not dict for item in parsed):
            _reject()
        pending, nodes, cost = [(parsed, 0)], 0, 0
        while pending:
            value, level = pending.pop()
            nodes += 1
            cost += sys.getsizeof(value)
            if nodes > MAX_NODES or level > MAX_DEPTH or cost > MAX_DATASET_BYTES:
                _reject()
            if type(value) is dict:
                pending.extend((item, level + 1) for pair in value.items() for item in pair)
            elif type(value) is list:
                pending.extend((item, level + 1) for item in value)
        # Charge the actual retained sanitized tree too: filtering can expand
        # a short sensitive-looking field into a longer fixed replacement.
        safe = public_payload(parsed)
        pending, retained = [safe], 0
        while pending:
            value = pending.pop()
            retained += sys.getsizeof(value)
            if retained > MAX_DATASET_BYTES:
                _reject()
            if type(value) is dict:
                pending.extend(item for pair in value.items() for item in pair)
            elif type(value) is list:
                pending.extend(value)
        # The original file remains untouched; exports preserve only public fields.
        return safe, retained
    except (UnicodeError, ValueError, TypeError, RecursionError, OverflowError):
        _reject()


@dataclass
class _Dataset:
    key: str
    rel: str
    platform: str
    identity: tuple
    digest: str
    items: tuple
    rows: tuple
    cost: int
    expires: float
    released: bool = False
    leases: int = 0


@dataclass
class _Export:
    state: _Dataset
    indexes: tuple
    formats: tuple
    expires: float
    started: bool = False
    finished: bool = False
    submitting: bool = False
    job_id: str | None = None
    observed: str = "unknown"


class _SavedPngOutput:
    """Narrow shared-renderer capability; register only successful fixed pages."""

    def __init__(self, output):
        self._output = output
        self._root = Path(output.workspace)
        self._temporaries = set()
        self._pages = []
        self._bytes = 0
        self._deadline = time.monotonic() + PNG_SECONDS

    @property
    def failed(self):
        # Shared image loading must propagate cancellation/resource failure.
        return self._output.failed

    @property
    def pages(self):
        return tuple(self._pages)

    def checkpoint(self):
        self._output.checkpoint()
        if time.monotonic() >= self._deadline:
            self._output.reject()

    def mkdir(self, value):
        self.checkpoint()
        if Path(value) != self._root:
            self._output.reject()
        return self._output.mkdir(value)

    def open(self, value, *, max_bytes=None):
        self.checkpoint()
        path = Path(value)
        if (path.parent != self._root
                or re.fullmatch(r"\.image_render_[0-9a-f]{24}\.png", path.name) is None
                or path in self._temporaries or len(self._temporaries) >= MAX_PNG_PAGES
                or type(max_bytes) is not int or not 0 < max_bytes <= MAX_PNG_BYTES):
            self._output.reject()
        sink = self._output.open(path, max_bytes=max_bytes)
        self._temporaries.add(path)
        return sink

    def replace(self, source, target, *, overwrite=True):
        self.checkpoint()
        source, target = Path(source), Path(target)
        page = len(self._pages) + 1
        expected = self._root / ("comments_selected.png" if page == 1
                                 else "comments_selected_{}.png".format(page))
        if (source not in self._temporaries or target != expected
                or overwrite is not False or page > MAX_PNG_PAGES):
            self._output.reject()
        info = self._output.path(source).lstat()
        if not 0 < info.st_size <= MAX_PNG_BYTES or self._bytes + info.st_size > MAX_PNG_TOTAL_BYTES:
            self._output.reject()
        self._output.replace(source, target, overwrite=False)
        self._pages.append(target)
        self._bytes += info.st_size

    def remove_owned(self, value):
        # The renderer calls this in finally, including after cancellation.
        path = Path(value)
        if path not in self._temporaries:
            self._output.reject()
        self._output.remove_owned(path)


class CommentsResultOperations:
    def __init__(self, *, job_probe=None):
        self._lock = threading.RLock()
        self._states, self._intents = {}, {}
        self._exports = {}
        self._job_probe = job_probe
        self._used = 0
        self._closed = False

    def _finish_export(self, ticket):
        if not ticket.finished:
            ticket.finished = True
            ticket.state.leases -= 1
            self._exports.pop(id(ticket), None)

    def _reconcile_exports(self):
        for ticket in tuple(self._exports.values()):
            if ticket.job_id is None:
                continue
            ticket.observed = "unknown"
            try:
                observed = self._job_probe(ticket.job_id) if callable(self._job_probe) else None
            except Exception:
                continue
            if type(observed) is not dict or type(observed.get("active")) is not bool:
                continue
            if observed["active"] is True:
                ticket.observed = "active"
            elif observed.get("state") in ("done", "error", "cancelled"):
                self._finish_export(ticket)

    def _export_owner(self, state):
        ticket = next((item for item in self._exports.values() if item.state is state), None)
        return {"state": ticket.observed if ticket is not None else "idle",
                "job": ticket.job_id if ticket is not None else None}

    def _prune(self):
        # A worker return is not a terminal Job receipt. Reconcile even when
        # the worker never entered (pre-worker cancellation or resource limit).
        self._reconcile_exports()
        now = time.monotonic()
        for key, ticket in list(self._intents.items()):
            if ticket.expires <= now or ticket.state.expires <= now or ticket.state.released:
                self._intents.pop(key, None)
        for key, state in list(self._states.items()):
            if state.expires <= now:
                state.released = True
            if state.released and not state.leases:
                self._states.pop(key)
                self._used -= state.cost
                # A completed Job can briefly retain its worker closure. Drop
                # the released payload as well as its owner accounting entry.
                state.items, state.rows = (), ()

    def _get(self, key):
        self._prune()
        state = self._states.get(_token(key))
        if self._closed or state is None or state.released:
            _reject(_STALE)
        return state

    @staticmethod
    def _check_source(state):
        _data, identity, digest = _read_source(state.rel)
        if identity != state.identity or digest != state.digest:
            _reject(_STALE)

    def open_saved(self, payload):
        _payload(payload, ("rel",))
        platform = _source(payload["rel"])
        with self._lock:
            self._prune()
            # Serialize bounded parsing and reserve its worst-case retention.
            if self._closed or len(self._states) >= MAX_DATASETS or self._used + MAX_DATASET_BYTES > MAX_MEMORY_BYTES:
                _reject("评论复用容量已满，请关闭旧窗口后重试")
            data, identity, digest = _read_source(payload["rel"])
            items, cost = _parse(data)
            key, now = secrets.token_urlsafe(24), time.time()
            rows = []
            for index, item in enumerate(items):
                row = _fields(platform, item, now)
                row["row_id"] = secrets.token_urlsafe(24)
                row["position"] = index + 1
                rows.append(row)
                cost += sys.getsizeof(row) + sum(sys.getsizeof(k) + sys.getsizeof(v) for k, v in row.items())
            # Include bounded per-dataset selection/intent bookkeeping too.
            cost += len(data) + sys.getsizeof(rows) + sys.getsizeof(items) + MAX_ITEMS * 128 + 4096
            if cost > MAX_DATASET_BYTES or self._used + cost > MAX_MEMORY_BYTES:
                _reject()
            state = _Dataset(key, payload["rel"], platform, identity, digest,
                             tuple(items), tuple(rows), cost, time.monotonic() + DATASET_TTL)
            result = _dto({"dataset": key, "saved_total": len(items), "source": payload["rel"],
                           "scope": "saved_subset", "ttl_seconds": DATASET_TTL,
                           "note": "仅复用该文件已保存的评论；无法恢复首次保存时过滤掉的评论。"})
            self._states[key] = state
            self._used += cost
            return result

    def query(self, payload):
        _payload(payload, ("dataset", "keyword", "user", "min_likes", "image_mode", "sort_by", "page", "page_size"))
        keyword, user = _text(payload["keyword"], 128).strip().casefold(), _text(payload["user"], 128).strip().casefold()
        minimum, page, size = payload["min_likes"], payload["page"], payload["page_size"]
        if (type(minimum) is not int or not 0 <= minimum <= 10 ** 12
                or type(page) is not int or not 1 <= page <= MAX_ITEMS + 1
                or type(size) is not int or not 1 <= size <= 100
                or payload["image_mode"] not in ("all", "has", "text")
                or payload["sort_by"] not in ("default", "likes", "time")):
            _reject()
        with self._lock:
            state = self._get(payload["dataset"])
            self._check_source(state)
            rows = [row for row in state.rows if keyword in row["text"].casefold()
                    and user in row["user"].casefold() and row["likes"] >= minimum
                    and (payload["image_mode"] == "all" or bool(row["image_count"]) == (payload["image_mode"] == "has"))]
            if payload["sort_by"] != "default":
                rows.sort(key=lambda row: row["likes" if payload["sort_by"] == "likes" else "timestamp"], reverse=True)
            pages = max(1, (len(rows) + size - 1) // size)
            page = min(page, pages)
            return _dto({"dataset": state.key, "saved_total": len(state.rows), "total": len(rows),
                    "page": page, "page_size": size, "pages": pages,
                    "export_owner": self._export_owner(state),
                    "rows": [dict(row) for row in rows[(page - 1) * size:page * size]]})

    def prepare_export(self, payload):
        _payload(payload, ("dataset", "row_ids", "formats"))
        ids, formats = payload["row_ids"], payload["formats"]
        if (type(ids) is not list or not 1 <= len(ids) <= MAX_ITEMS
                or any(type(key) is not str or _TOKEN.fullmatch(key) is None for key in ids)
                or len(set(ids)) != len(ids) or type(formats) is not list
                or not 1 <= len(formats) <= 3 or any(type(value) is not str or value not in ("json", "txt", "png") for value in formats)
                or len(set(formats)) != len(formats)):
            _reject()
        if "png" in formats and len(ids) > MAX_PNG_ITEMS:
            _reject("长图最多导出 1000 条选中评论，请减少选择或取消长图")
        with self._lock:
            state = self._get(payload["dataset"])
            self._check_source(state)
            if state.leases:
                _reject("该评论数据已有导出任务，请先检查任务")
            wanted = set(ids)
            indexes = tuple(index for index, row in enumerate(state.rows) if row["row_id"] in wanted)
            if len(indexes) != len(ids):
                _reject(_STALE)
            for key, old in list(self._intents.items()):
                if old.state is state:
                    self._intents.pop(key)
            key = secrets.token_urlsafe(24)
            result = _dto({"intent": key, "count": len(indexes), "formats": sorted(formats),
                           "ttl_seconds": INTENT_TTL, "note": "按源文件顺序生成新文件；JSON过滤敏感信息，TXT不下载图片。PNG仅呈现已保存子集，最多1000条/16页，头像和配图经受控下载，失效图片使用占位。"})
            self._intents[key] = _Export(state, indexes, tuple(sorted(formats)), time.monotonic() + INTENT_TTL)
            return result

    def claim_export(self, payload):
        _payload(payload, ("intent",))
        with self._lock:
            self._prune()
            # Consume before validation/queueing: failed or unknown attempts never replay.
            ticket = self._intents.pop(_token(payload["intent"]), None)
            if self._closed or ticket is None:
                _reject(_STALE)
            state = self._get(ticket.state.key)
            self._check_source(state)
            if state.leases:
                _reject(_STALE)
            state.leases += 1
            self._exports[id(ticket)] = ticket
            return ticket

    def queue_export(self, payload, submit, *, known_rejected=None):
        # Keep claim/register/bind in one owner critical section. A fast
        # worker cannot finish or a second request prepare before binding.
        with self._lock:
            ticket = self.claim_export(payload)
            ticket.submitting = True
            try:
                job_id = submit(ticket)
            except BaseException as error:
                rejected = False
                try:
                    rejected = callable(known_rejected) and known_rejected(error) is True
                except Exception:
                    pass
                if rejected:
                    ticket.submitting = False
                    self._finish_export(ticket)
                    self._prune()
                # Ambiguous submission keeps the snapshot charged and the
                # consumed intent blocked. Never infer that no worker exists.
                raise
            if type(job_id) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id) is None:
                _reject("导出任务状态待核查，请先检查任务；不会自动重试")
            ticket.job_id = job_id
            return _dto({"job": job_id})

    def abandon_export(self, ticket):
        with self._lock:
            # Standalone, explicitly unqueued L3 calls only. Queued/unknown
            # claims remain owned until the trusted Job probe is terminal.
            if (type(ticket) is _Export and not ticket.finished
                    and not ticket.submitting and ticket.job_id is None):
                self._finish_export(ticket)
                self._prune()

    def export(self, ticket, *, output, add_file):
        try:
            with self._lock:
                if (type(ticket) is not _Export or ticket.started or ticket.finished
                        or self._closed or ticket.expires <= time.monotonic()
                        or ticket.state.expires <= time.monotonic()):
                    _reject(_STALE)
                ticket.started = True
                self._check_source(ticket.state)
                state = ticket.state
                chosen = [state.items[index] for index in ticket.indexes]
            products = {}
            if "json" in ticket.formats:
                encoded = bytearray()
                for part, fragment in enumerate(json.JSONEncoder(ensure_ascii=False, allow_nan=False, indent=2).iterencode(public_payload(chosen))):
                    if part % 512 == 0:
                        output.checkpoint()
                    chunk = fragment.encode("utf-8")
                    if len(chunk) > MAX_SOURCE_BYTES - len(encoded):
                        _reject()
                    encoded.extend(chunk)
                raw = encoded.decode("utf-8")
                if clean_text(raw) != raw:
                    _reject()
                products["json"] = encoded
            if "txt" in ticket.formats:
                text = bytearray()
                for part, index in enumerate(ticket.indexes):
                    if part % 32 == 0:
                        output.checkpoint()
                    row = state.rows[index]
                    line = "[{}] {}\n".format(row["user"], row["text"].replace("\r", " ").replace("\n", " "))
                    chunk = clean_text(line).encode("utf-8")
                    if len(chunk) > MAX_SOURCE_BYTES - len(text):
                        _reject()
                    text.extend(chunk)
                footer = "\n共 {} 条已选评论；仅文本导出，未下载图片。".format(len(chosen)).encode("utf-8")
                if len(footer) > MAX_SOURCE_BYTES - len(text):
                    _reject()
                text.extend(footer)
                products["txt"] = clean_text(text.decode("utf-8")).encode("utf-8")
            paths = []
            for kind in ticket.formats:
                if kind == "png":
                    continue
                output.checkpoint()
                path = output.workspace / ("comments_selected." + kind)
                with output.open(path, max_bytes=MAX_SOURCE_BYTES) as sink:
                    sink.write(products[kind])
                paths.append(path)
            if "png" in ticket.formats:
                from importlib import import_module
                from toolbox import comments_common
                # Only existing pure field adapters are used. Shared comments
                # export owns all image I/O; never invoke fetch or auth helpers.
                backend = import_module("toolbox." + {
                    "bili": "bili_comments", "douyin": "douyin_comments",
                    "weibo": "weibo_comments"}[state.platform])
                cap = _SavedPngOutput(output)
                first = output.workspace / "comments_selected.png"
                rendered = comments_common.export_comments_png(
                    backend, chosen,
                    {"platform": {"bili": "B站", "douyin": "抖音", "weibo": "微博"}[state.platform],
                     "video_desc": "已保存评论的选中子集",
                     "filter_desc": "已保存{}条中选择{}条，不代表完整评论区".format(len(state.items), len(chosen))},
                    first, output=cap)
                if Path(rendered) != first or not cap.pages:
                    _reject()
                paths.extend(cap.pages)
            with self._lock:
                if self._closed or state.expires <= time.monotonic():
                    _reject(_STALE)
                self._check_source(state)
            output.checkpoint()
            result = _dto({"count": len(chosen), "formats": list(ticket.formats), "scope": "saved_subset",
                           "summary": "已导出 {} 条已保存评论的选中结果（{}）".format(len(chosen), "/".join(ticket.formats).upper())})
            for path in paths:
                add_file(path)
            return result
        finally:
            self.abandon_export(ticket)

    def release(self, payload):
        _payload(payload, ("dataset",))
        with self._lock:
            state = self._get(payload["dataset"])
            state.released = True
            self._prune()
            return _dto({"released": True})

    def close(self):
        with self._lock:
            self._closed = True
            self._intents.clear()
            for state in self._states.values():
                state.released = True
            self._prune()
