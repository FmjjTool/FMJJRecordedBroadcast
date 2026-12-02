"""Shared L3 complete-song catalogue, pages and immutable read-only batches.

The sole source is music_complete_store: no cloud/API calls, authentication,
configuration writes, downloads or exports occur here. Handles are process-local
and unguessable; record IDs are stable within one catalogue lifetime and reveal
neither Tencent record IDs nor filesystem locations. Every page and selection
is bound to the same immutable source snapshot, even if its source later changes.

Album grouping is deliberately limited to what the local table proves: exact
trimmed album name plus exact trimmed singer, normalized to NFC. This is not a
claim to have resolved a platform album ID or a compilation's other performers.
Budgets reject an incomplete source/batch; only the labelled 20-row preview is
truncated. In-memory snapshots/batches expire together and are never persisted.
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date
import hashlib
import hmac
import json
import math
import re
import secrets
import threading
import time
import unicodedata

from .music_complete_store import (CompleteSongStore, SourceSnapshot, SourceRow,
                                   MAX_SOURCE_ROWS, MAX_ROW_BYTES, DOC_KEY, TAB_ID)

TTL_SECONDS = 15 * 60
MAX_SNAPSHOTS = 3
MAX_BATCHES = 8
MAX_BATCH_ROWS = 5000
MAX_MEMORY_BYTES = 32 * 1024**2
MAX_SNAPSHOT_BYTES = 16 * 1024**2
MAX_OPERATION_SECONDS = 10
MAX_PAGE_SIZE = 200
_FIELDS = {
    "title": "歌曲名称", "singer": "演唱者", "duration": "歌曲时长",
    "date": "首发日期", "album": "所属专辑", "intro": "歌曲简介",
    "language": "语言", "lyricist": "作词人", "composer": "作曲人",
    "company": "出品方", "original_artist": "原唱艺人",
    "accompaniment": "可用伴奏形式", "track_no": "音轨号",
}
_LINK_FIELDS = (("kugou", "酷狗音乐"), ("qq", "QQ音乐"),
                ("netease", "网易云音乐"), ("kuwo", "酷我音乐"), ("5sing", "5sing"))
_SORTS = {"row_no", "title", "singer", "album", "date", "duration", "track_no"}


class CatalogError(ValueError):
    def __init__(self, code="invalid_input", message="完整歌曲查询或选择无效，请刷新后重试"):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class SongRecord:
    id: str
    row_no: int
    title: str
    singer: str
    duration: str
    date: str
    album: str
    intro: str
    language: str
    lyricist: str
    composer: str
    company: str
    original_artist: str
    accompaniment: str
    track_no: str
    links: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class _Snapshot:
    id: str
    created: float
    rows: tuple[SongRecord, ...]
    source_total: int
    excluded: int
    size: int
    fetched_at: str
    albums: tuple[tuple[str, tuple[int, ...]], ...]
    row_albums: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Batch:
    id: str
    snapshot_id: str
    indexes: tuple[int, ...]
    scope: str
    size: int


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise CatalogError("invalid_source", "完整歌曲快照包含重复字段")
        out[key] = value
    return out


def _json(source):
    if type(source) is not str or len(source.encode("utf-8")) > MAX_ROW_BYTES:
        raise CatalogError("limited", "完整歌曲记录超过读取预算")
    depth = nodes = 0
    quoted = escaped = False
    for char in source:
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
            if depth > 16:
                raise CatalogError("limited", "完整歌曲记录超过结构预算")
        elif char in "]}":
            depth -= 1
        elif char in ",:":
            nodes += 1
            if nodes > 10000:
                raise CatalogError("limited", "完整歌曲记录超过结构预算")
    try:
        value = json.loads(source, object_pairs_hook=_pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, RecursionError):
        raise CatalogError("invalid_source", "完整歌曲快照包含无效记录") from None
    if type(value) is not dict:
        raise CatalogError("invalid_source", "完整歌曲快照记录应为字段对象")
    return value


def _text(value, *, maximum=2048, depth=0):
    if depth > 16:
        raise CatalogError("limited", "完整歌曲记录超过结构预算")
    if value is None:
        text = ""
    elif type(value) is str:
        text = value.strip()
    elif type(value) in {int, float, bool}:
        if type(value) is float and not math.isfinite(value):
            raise CatalogError("invalid_source", "完整歌曲字段无效")
        text = str(value)
    elif type(value) is dict:
        text = _text(value.get("text") or value.get("name"), maximum=maximum, depth=depth + 1)
    elif type(value) is list:
        text = "、".join(_text(item, maximum=maximum, depth=depth + 1) for item in value)
    else:
        raise CatalogError("invalid_source", "完整歌曲字段无效")
    if any((ord(char) < 32 and char not in "\n\t")
           or 0xD800 <= ord(char) <= 0xDFFF for char in text):
        raise CatalogError("invalid_source", "完整歌曲字段格式无效")
    if len(text) > maximum:
        raise CatalogError("limited", "完整歌曲字段超过显示预算")
    return unicodedata.normalize("NFC", text)


def _link(value):
    if type(value) is str and "\x02" in value:
        value = value.partition("\x02")[2]
    elif type(value) is dict and "url" in value:
        value = value["url"]
    return _text(value, maximum=4096)


def _fold(value):
    return " ".join(unicodedata.normalize("NFC", value).casefold().split())


def _date_value(value):
    match = re.match(r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})(?:日|\b)", value)
    if not match:
        return None
    try:
        return date(*(int(part) for part in match.groups())).isoformat()
    except ValueError:
        return None


def _duration(value):
    if re.fullmatch(r"\d{1,3}:\d{2}(?::\d{2})?", value):
        parts = [int(item) for item in value.split(":")]
        if any(item > 59 for item in parts[1:]):
            return None
        result = 0
        for item in parts:
            result = result * 60 + item
        return result
    return int(value) if re.fullmatch(r"\d{1,7}", value) else None


def _request_text(value, maximum):
    if (type(value) is not str or len(value) > maximum
            or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise CatalogError()
    return unicodedata.normalize("NFC", value.strip())


def _page_size(value):
    if type(value) is not int or not 1 <= value <= MAX_PAGE_SIZE:
        raise CatalogError()
    return value


def _token(value, prefix):
    if type(value) is not str or re.fullmatch(prefix + r"_[A-Za-z0-9_-]{32}", value) is None:
        raise CatalogError()
    return value


class CompleteSongCatalog:
    def __init__(self, *, store=None, clock=time.monotonic):
        self._store = store if store is not None else CompleteSongStore()
        self._clock = clock
        self._key = secrets.token_bytes(32)
        self._lock = threading.RLock()
        self._loading = threading.Lock()
        self._snapshots = OrderedDict()
        self._batches = OrderedDict()
        self._closed = False

    def close(self):
        with self._lock:
            self._closed = True
            self._snapshots.clear()
            self._batches.clear()

    def _check(self, cancelled=None, deadline=None):
        if self._closed:
            raise CatalogError("closed", "完整歌曲服务已关闭")
        if cancelled is not None and cancelled():
            raise InterruptedError("已取消完整歌曲操作")
        if deadline is not None and time.monotonic() >= deadline:
            raise CatalogError("limited", "完整歌曲操作超过时间预算")

    def _expire(self):
        now = self._clock()
        for ident, snapshot in list(self._snapshots.items()):
            if now - snapshot.created >= TTL_SECONDS:
                del self._snapshots[ident]
        for ident, batch in list(self._batches.items()):
            if batch.snapshot_id not in self._snapshots:
                del self._batches[ident]

    def _get(self, ident):
        _token(ident, "s")
        self._check()
        self._expire()
        value = self._snapshots.get(ident)
        if value is None:
            raise CatalogError("expired", "完整歌曲快照已失效，请重新读取")
        return value

    def _remaining(self, snapshot):
        return max(0, math.ceil(TTL_SECONDS - (self._clock() - snapshot.created)))

    def _opaque(self, kind, value):
        message = _canonical([kind, DOC_KEY, TAB_ID, value])
        return kind + "_" + hmac.new(self._key, message, hashlib.sha256).hexdigest()[:32]

    @staticmethod
    def _failure(status, message, total=None):
        return {"status": status, "message": message, "snapshot_id": "",
                "complete": False, "source_total": total, "catalog_total": None,
                "excluded_count": None, "total": None, "items": [],
                "next_cursor": "", "has_more": False, "expires_in": 0}

    def _capture(self, cancelled):
        if not self._loading.acquire(blocking=False):
            return self._failure("busy", "正在读取完整歌曲快照，请稍后重试")
        source = None
        try:
            deadline = time.monotonic() + MAX_OPERATION_SECONDS
            self._check(cancelled, deadline)
            source = self._store.read(is_cancelled=cancelled)
            if type(source) is not SourceSnapshot:
                return self._failure("invalid", "完整歌曲读取结果无效")
            if not source.complete:
                status = source.status if source.status in {
                    "missing", "busy", "unreadable", "invalid", "limited"} else "invalid"
                return self._failure(status, source.message, source.raw_total)
            if (type(source.raw_total) is not int or source.raw_total != len(source.rows)
                    or not 0 <= source.raw_total <= MAX_SOURCE_ROWS):
                return self._failure("invalid", "完整歌曲读取总数无效")
            rows, groups, row_albums, seen, size, excluded = [], {}, [], set(), 0, 0
            for raw in source.rows:
                self._check(cancelled, deadline)
                if type(raw) is not SourceRow or raw.record_id in seen:
                    raise CatalogError("invalid_source", "完整歌曲记录身份无效或重复")
                seen.add(raw.record_id)
                values = _json(raw.data_json)
                fields = {key: _text(values.get(name), maximum=8192 if key == "intro" else 2048)
                          for key, name in _FIELDS.items()}
                if not fields["title"]:
                    excluded += 1
                    continue
                links = tuple((key, _link(values.get(name))) for key, name in _LINK_FIELDS)
                ident = self._opaque("r", raw.record_id)
                row = SongRecord(ident, raw.row_no, **fields, links=links)
                # Conservative accounting includes Python strings/objects/indexes,
                # not just JSON wire bytes. The source image has its own hard cap.
                size += 4 * len(_canonical([raw.row_no, fields, links])) + 1024
                if size > MAX_SNAPSHOT_BYTES:
                    raise CatalogError("limited", "完整歌曲快照超过内存预算，未返回部分曲库")
                album_id = (self._opaque("a", [row.album, row.singer]) if row.album else "")
                row_albums.append(album_id)
                if album_id:
                    groups.setdefault(album_id, []).append(len(rows))
                rows.append(row)
            snapshot = _Snapshot("s_" + secrets.token_urlsafe(24), self._clock(), tuple(rows),
                                 source.raw_total, excluded, size, source.fetched_at,
                                 tuple((key, tuple(items)) for key, items in groups.items()),
                                 tuple(row_albums))
            with self._lock:
                self._check(cancelled, deadline)
                self._expire()
                pinned = {item.snapshot_id for item in self._batches.values()}
                def used():
                    return (sum(item.size for item in self._snapshots.values())
                            + sum(item.size for item in self._batches.values()))
                while len(self._snapshots) >= MAX_SNAPSHOTS or used() + size > MAX_MEMORY_BYTES:
                    evict = next((key for key in self._snapshots if key not in pinned), None)
                    if evict is None:
                        return self._failure("limited", "完整歌曲快照内存已满，请稍后重试")
                    del self._snapshots[evict]
                self._snapshots[snapshot.id] = snapshot
            return snapshot
        except InterruptedError:
            raise
        except CatalogError as error:
            if error.code == "closed":
                raise
            status = "limited" if error.code == "limited" else "invalid"
            return self._failure(status, str(error),
                                 source.raw_total if type(source) is SourceSnapshot else None)
        except Exception:
            return self._failure("unreadable", "本地完整歌曲快照暂时无法安全读取")
        finally:
            self._loading.release()

    def _cursor(self, snapshot, query, offset):
        body = offset.to_bytes(8, "big")
        mac = hmac.new(self._key, _canonical([snapshot.id, query]) + body, hashlib.sha256).digest()[:16]
        return "c_" + base64.urlsafe_b64encode(body + mac).decode("ascii").rstrip("=")

    def _offset(self, value, snapshot, query, total, size):
        if value == "":
            return 0
        _token(value, "c")
        try:
            data = base64.urlsafe_b64decode(value[2:])
            offset = int.from_bytes(data[:8], "big")
        except (ValueError, TypeError):
            raise CatalogError() from None
        if (len(data) != 24 or offset == 0 or offset % size or offset >= total
                or not hmac.compare_digest(value, self._cursor(snapshot, query, offset))):
            raise CatalogError("invalid_cursor", "分页位置已失效，请从第一页重新查询")
        return offset

    @staticmethod
    def _row(snapshot, index):
        value = snapshot.rows[index]
        album = snapshot.row_albums[index]
        count = next((len(items) for key, items in snapshot.albums if key == album), 0)
        return {key: getattr(value, key) for key in
                ("id", "row_no", "title", "singer", "duration", "date", "album", "track_no")} | {
                    "album_id": album, "album_count": count,
                    "links_available": [key for key, link in value.links if link]}

    def query(self, payload=None, *, is_cancelled=None):
        if payload is None:
            payload = {}
        if type(payload) is not dict or set(payload) - {
                "snapshot_id", "query", "singer", "album", "date_from", "date_to",
                "sort", "direction", "page_size", "cursor"}:
            raise CatalogError()
        self._check(is_cancelled)
        spec = {key: _request_text(payload.get(key, ""), maximum) for key, maximum in
                (("query", 200), ("singer", 200), ("album", 500), ("date_from", 10), ("date_to", 10))}
        for key in ("date_from", "date_to"):
            if spec[key]:
                try:
                    if date.fromisoformat(spec[key]).isoformat() != spec[key]:
                        raise ValueError
                except ValueError:
                    raise CatalogError() from None
        if spec["date_from"] and spec["date_to"] and spec["date_from"] > spec["date_to"]:
            raise CatalogError()
        sort, direction = payload.get("sort", "row_no"), payload.get("direction", "asc")
        if (type(sort) is not str or sort not in _SORTS or type(direction) is not str
                or direction not in {"asc", "desc", "none"}):
            raise CatalogError()
        size = _page_size(payload.get("page_size", 50))
        cursor = payload.get("cursor", "")
        if type(cursor) is not str or (cursor and not payload.get("snapshot_id")):
            raise CatalogError()
        spec.update(sort=sort, direction=direction, page_size=size)
        if payload.get("snapshot_id"):
            with self._lock:
                snapshot = self._get(payload["snapshot_id"])
        else:
            if "snapshot_id" in payload and payload["snapshot_id"] != "":
                raise CatalogError()
            snapshot = self._capture(is_cancelled)
            if type(snapshot) is dict:
                return snapshot
        deadline = time.monotonic() + MAX_OPERATION_SECONDS
        selected = []
        query = _fold(spec["query"])
        singer, album = _fold(spec["singer"]), _fold(spec["album"])
        for index, row in enumerate(snapshot.rows):
            if index % 64 == 0:
                self._check(is_cancelled, deadline)
            if query and query not in _fold(" ".join((row.title, row.singer, row.album, row.date))):
                continue
            if singer and singer not in _fold(row.singer) or album and album not in _fold(row.album):
                continue
            current = _date_value(row.date)
            if ((spec["date_from"] or spec["date_to"]) and (current is None
                    or spec["date_from"] and current < spec["date_from"]
                    or spec["date_to"] and current > spec["date_to"])):
                continue
            selected.append(index)
        if direction != "none" and sort != "row_no":
            def key(index):
                value = getattr(snapshot.rows[index], sort)
                if sort == "date":
                    return _date_value(value)
                if sort == "duration":
                    return _duration(value)
                if sort == "track_no":
                    return int(value) if re.fullmatch(r"\d{1,9}", value) else None
                return _fold(value) if value else None
            populated, empty = [], []
            for index in selected:
                value = key(index)
                (empty if value is None else populated).append((value, index))
            populated.sort(key=lambda item: item[0], reverse=direction == "desc")
            selected = [index for _, index in populated] + [index for _, index in empty]
        elif direction == "desc":
            selected.reverse()
        offset = self._offset(cursor, snapshot, spec, len(selected), size)
        end = min(len(selected), offset + size)
        items = [self._row(snapshot, index) for index in selected[offset:end]]
        with self._lock:
            self._get(snapshot.id)
            self._check(is_cancelled, deadline)
        return {"status": "ready" if selected else "empty",
                "message": "" if selected else "没有符合条件的歌曲",
                "snapshot_id": snapshot.id, "complete": True,
                "source_total": snapshot.source_total, "catalog_total": len(snapshot.rows),
                "excluded_count": snapshot.excluded, "total": len(selected), "items": items,
                "next_cursor": self._cursor(snapshot, spec, end) if end < len(selected) else "",
                "has_more": end < len(selected), "expires_in": self._remaining(snapshot),
                "fetched_at": snapshot.fetched_at}

    def create_batch(self, payload, *, is_cancelled=None):
        if type(payload) is not dict or set(payload) not in (
                {"snapshot_id", "ids"}, {"snapshot_id", "album_id"}):
            raise CatalogError()
        self._check(is_cancelled)
        with self._lock:
            snapshot = self._get(payload["snapshot_id"])
            if "ids" in payload:
                ids = payload["ids"]
                if (type(ids) is not list or not 1 <= len(ids) <= MAX_BATCH_ROWS
                        or any(type(item) is not str for item in ids) or len(ids) != len(set(ids))):
                    raise CatalogError()
                wanted = set(ids)
                indexes = tuple(index for index, row in enumerate(snapshot.rows) if row.id in wanted)
                if len(indexes) != len(ids):
                    raise CatalogError("invalid_selection", "所选歌曲不属于当前快照")
                scope = "selection"
            else:
                album_id = payload["album_id"]
                if type(album_id) is not str:
                    raise CatalogError()
                indexes = next((indexes for key, indexes in snapshot.albums if key == album_id), ())
                if not indexes:
                    raise CatalogError("invalid_selection", "所选专辑不属于当前快照")
                scope = "album"
            if len(indexes) > MAX_BATCH_ROWS:
                raise CatalogError("limited", "整批歌曲超过数量预算，未截断执行")
            size = 512 + 16 * len(indexes)
            memory = (sum(item.size for item in self._snapshots.values())
                      + sum(item.size for item in self._batches.values()))
            if len(self._batches) >= MAX_BATCHES or memory + size > MAX_MEMORY_BYTES:
                raise CatalogError("limited", "完整歌曲批次内存已满，请稍后重试")
            self._check(is_cancelled)
            batch = _Batch("b_" + secrets.token_urlsafe(24), snapshot.id, indexes, scope, size)
            self._batches[batch.id] = batch
            return {"batch_id": batch.id, "snapshot_id": snapshot.id, "scope": scope,
                    "total": len(indexes), "expires_in": self._remaining(snapshot),
                    "items": [self._row(snapshot, index) for index in indexes[:20]],
                    "preview_truncated": len(indexes) > 20,
                    "album_grouping": "exact_album_and_singer" if scope == "album" else ""}

    def _get_batch(self, ident):
        _token(ident, "b")
        self._check()
        self._expire()
        batch = self._batches.get(ident)
        if batch is None:
            raise CatalogError("expired", "完整歌曲批次已失效，请重新选择")
        return batch, self._get(batch.snapshot_id)

    def batch_records(self, batch_id, *, is_cancelled=None):
        """Server-side metadata for a later L3 matcher, never browser input rows."""
        with self._lock:
            self._check(is_cancelled)
            batch, snapshot = self._get_batch(batch_id)
            return tuple(snapshot.rows[index] for index in batch.indexes)

    def batch_page(self, payload, *, is_cancelled=None):
        if type(payload) is not dict or set(payload) - {"batch_id", "page_size", "cursor"} or "batch_id" not in payload:
            raise CatalogError()
        size = _page_size(payload.get("page_size", 50))
        with self._lock:
            self._check(is_cancelled)
            batch, snapshot = self._get_batch(payload["batch_id"])
            query = {"batch_id": batch.id, "page_size": size}
            offset = self._offset(payload.get("cursor", ""), snapshot, query, len(batch.indexes), size)
            end = min(len(batch.indexes), offset + size)
            return {"batch_id": batch.id, "snapshot_id": snapshot.id, "scope": batch.scope,
                    "total": len(batch.indexes),
                    "items": [self._row(snapshot, index) for index in batch.indexes[offset:end]],
                    "next_cursor": self._cursor(snapshot, query, end) if end < len(batch.indexes) else "",
                    "has_more": end < len(batch.indexes), "expires_in": self._remaining(snapshot)}
