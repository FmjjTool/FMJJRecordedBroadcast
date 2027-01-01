"""Bounded account-generation reads for desktop and Web callers.

Every read verifies self in an owned worker, then opens exactly the account's
current immutable generation. A generation argument is only an equality
assertion; it never selects an account, historical directory or principal.
Desktop continuations retain the preceding parent receipt's identity check.
No legacy database is adopted or used as an authentication fallback.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re

from . import history, http_api, job_runtime, pull_layers
from .browser_identity import browser_step, browser_task, current_scope

REVISION_LIMIT = 2000
MAX_OFFSET = 1_000_000
MEMBER_LIMIT = 5000
MAX_TEXT = 64 * 1024
_GENERATION = re.compile(r"[0-9a-f]{32}\Z")
_SOURCES = frozenset(("revisions", "members"))
_MODES = frozenset(("account-generation", "legacy-unbound"))
_META_FIELDS = frozenset((
    "title", "login_user", "complete", "fetched_at", "pages", "versions", "total",
    "authors", "last_ts_ms", "last_ts", "records", "unique", "roles"))


class HistoryReadError(ValueError):
    """Fixed safe read failure, without stored content or filesystem paths."""


def _invalid():
    return HistoryReadError("历史列表读取校验失败，请刷新后重试")


def _options(source, limit, offset, expected_generation):
    maximum = REVISION_LIMIT if source == "revisions" else MEMBER_LIMIT
    if (source not in _SOURCES or type(limit) is not int or not 1 <= limit <= maximum
            or type(offset) is not int or not 0 <= offset <= MAX_OFFSET
            or source == "members" and offset != 0
            or type(expected_generation) is not str
            or expected_generation != "" and _GENERATION.fullmatch(expected_generation) is None
            or offset > 0 and not expected_generation):
        raise _invalid()


def _text(value):
    return (type(value) is str and len(value) <= MAX_TEXT
            and not any(0xD800 <= ord(char) <= 0xDFFF for char in value))


def _counter(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def validate_result(source, doc_key, limit, offset, expected_generation, result):
    """Validate the same bounded plain DTO at both IPC boundaries."""
    _options(source, limit, offset, expected_generation)
    keys = {"doc_key", "source", "rows", "total", "meta", "generation",
            "sequence", "storage_mode"}
    if (type(result) is not dict or set(result) != keys
            or result["doc_key"] != doc_key or result["source"] != source
            or result["storage_mode"] not in _MODES
            or type(result["rows"]) is not list or not _counter(result["total"])
            or type(result["meta"]) is not dict or not _counter(result["sequence"])
            or len(result["rows"]) != min(limit, max(0, result["total"] - offset))):
        raise _invalid()
    mode = result["storage_mode"]
    generation = result["generation"]
    if generation == "":
        if mode != "account-generation":
            raise _invalid()
        if (result["sequence"] != 0 or result["total"] or result["rows"]
                or result["meta"] or expected_generation):
            raise _invalid()
        return result
    if (type(generation) is not str or _GENERATION.fullmatch(generation) is None
            or result["sequence"] < 1
            or expected_generation and generation != expected_generation):
        raise _invalid()
    meta = result["meta"]
    common = {"title", "login_user", "complete", "fetched_at", "generation", "storage_mode"}
    extra = ({"pages", "versions", "total", "authors", "last_ts_ms", "last_ts"}
             if source == "revisions" else {"records", "unique", "roles"})
    if (not set(meta).issubset(common | extra)
            or meta.get("generation") != generation
            or meta.get("storage_mode") != mode):
        raise _invalid()
    for name, value in meta.items():
        if name in {"pages", "versions", "total", "last_ts_ms", "records", "unique"}:
            valid = _counter(value)
        elif name == "complete":
            valid = type(value) is bool
        elif name == "authors":
            valid = type(value) is list and len(value) <= 100_000 and all(_text(v) for v in value)
        elif name == "roles":
            valid = (type(value) is dict and len(value) <= 256
                     and all(_text(k) and _counter(v) for k, v in value.items()))
        else:
            valid = _text(value)
        if not valid:
            raise _invalid()
    expected_rows = ({"version", "rev", "ts", "author", "type"} if source == "revisions"
                     else {"uid", "name", "role", "role_id", "source", "corp_name", "avatar",
                           "first_seen", "last_seen"})
    numeric = {"version", "rev"} if source == "revisions" else {"role_id"}
    for row in result["rows"]:
        if type(row) is not dict or set(row) != expected_rows:
            raise _invalid()
        for name, value in row.items():
            if not (_counter(value) if name in numeric else _text(value)):
                raise _invalid()
    return result


def local_history_enabled() -> bool:
    """桌面端默认读本机旧库：生产主体契约为空时，账户代次必须 fail closed。

    这是显式数据源选择（默认开启），不是从身份异常自动回退：关闭该键后
    仍只走账户代次，且缺少可信主体时照旧拒绝。
    """
    from . import config
    try:
        value = config.load_cfg().get("tcdoc_local_history", True)
    except Exception:  # noqa: BLE001 - 配置不可读时按本机库处理
        return True
    return value is not False


def _file_stamp(path) -> str:
    try:
        info = path.stat()
    except OSError:
        return "missing"
    return "%d/%d/%d/%d" % (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _local_generation(path, doc_key, source) -> str:
    """本机库读取代次：由文件戳派生 32 位十六进制，仅用于同一次会话续页。"""
    raw = "tcdoc-legacy\0%s\0%s\0%s" % (source, doc_key, _file_stamp(path))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _local_meta(meta, generation) -> dict:
    out = {}
    for name, value in (meta or {}).items():
        if name not in _META_FIELDS or value is None:
            continue
        if (type(value) in (str, bool) or type(value) is int and 0 <= value <= 2**63 - 1
                or name == "authors" and type(value) is list
                and all(type(item) is str for item in value)
                or name == "roles" and type(value) is dict
                and all(type(key) is str and _counter(item) for key, item in value.items())):
            out[name] = value
    out["generation"] = generation
    out["storage_mode"] = "legacy-unbound"
    return out


def _local_read(source, doc_key, limit, offset, expected_generation):
    from . import members, revision
    if source == "revisions":
        rows, total, meta = history.load_revisions(
            doc_key, limit=limit, offset=offset, legacy_unbound=True)
        path = revision.db_path()
    else:
        rows, total, meta = history.load_members(doc_key, limit=limit, legacy_unbound=True)
        path = members.db_path()
    generation = _local_generation(path, doc_key, source)
    if expected_generation and generation != expected_generation:
        raise HistoryReadError("历史存档已变化，请刷新列表后重试")
    return {"doc_key": doc_key, "source": source, "rows": list(rows), "total": total,
            "meta": _local_meta(meta, generation), "generation": generation,
            "sequence": 1, "storage_mode": "legacy-unbound"}


def _read_owned(source, doc, limit, offset=0, expected_generation="", on_status=None):
    """Only the fixed worker dispatcher calls this plain-DTO implementation."""
    _options(source, limit, offset, expected_generation)
    scope = current_scope()
    doc = history._document(doc)
    if local_history_enabled():
        result = _local_read(source, doc["key"], limit, offset, expected_generation)
        scope.check()
        return browser_step(validate_result)(source, doc["key"], limit, offset,
                                             expected_generation, result)
    # preflight may establish a principal only through the verified production
    # contract. A fixture, IPC field or local Cookie identifier is not a proof.
    pull_layers.require("history.collect", pull_layers.HTTP)
    client = http_api._client()
    try:
        if client._scope is not scope:
            raise _invalid()
        client.preflight(doc)
        scope.check()
    finally:
        client.close()
    if http_api._JOB_IDENTITY.get() is not scope:
        raise _invalid()
    scope.check()
    view = history.open_view(doc["key"], source)
    if view is None:
        if expected_generation:
            raise HistoryReadError("历史存档已变化，请刷新列表后重试")
        result = {"doc_key": doc["key"], "source": source, "rows": [], "total": 0,
                  "meta": {}, "generation": "", "sequence": 0,
                  "storage_mode": "account-generation"}
    else:
        view.check()
        if expected_generation and view.generation != expected_generation:
            raise HistoryReadError("历史存档已变化，请刷新列表后重试")
        if source == "revisions":
            rows, total, meta = history.load_revisions(
                doc["key"], limit=limit, offset=offset, view=view)
        else:
            rows, total, meta = history.load_members(doc["key"], limit=limit, view=view)
        view.check()
        result = {"doc_key": doc["key"], "source": source, "rows": rows, "total": total,
                  "meta": meta, "generation": view.generation, "sequence": view.sequence,
                  "storage_mode": "account-generation"}
    scope.check()
    return browser_step(validate_result)(source, doc["key"], limit, offset,
                                         expected_generation, result)


def _snapshot_bytes(value):
    """Serialize a pure DTO with bounded traversal and bounded allocation.

    Receipts remain mutable for compatibility, so even local callers may have
    replaced their contents since validation. Do not feed those contents to a
    serializer that allocates an entire unbounded JSON string before its cap.
    """
    nodes = 0
    text_bytes = 0

    def visit(item, depth=0):
        nonlocal nodes, text_bytes
        nodes += 1
        if nodes > job_runtime.MAX_NODES or depth > job_runtime.MAX_DEPTH:
            raise _invalid()
        kind = type(item)
        if item is None or kind is bool:
            return item
        if kind is str:
            text_bytes += len(item) + 2
            if (text_bytes > job_runtime.MAX_IPC_BYTES
                    or len(item) > 4 * 1024 * 1024
                    or any(0xD800 <= ord(char) <= 0xDFFF for char in item)):
                raise _invalid()
        elif kind is int:
            if not -(2**63) <= item <= 2**63 - 1:
                raise _invalid()
        elif kind is list:
            if len(item) > job_runtime.MAX_NODES - nodes:
                raise _invalid()
            frozen = []
            for part in item:
                frozen.append(visit(part, depth + 1))
            return frozen
        elif kind is dict or depth == 0 and kind is _Receipt:
            if len(item) > (job_runtime.MAX_NODES - nodes) // 2:
                raise _invalid()
            frozen = {}
            for key, part in item.items():
                if type(key) is not str or len(key) > 4096:
                    raise _invalid()
                visit(key, depth + 1)
                frozen[key] = visit(part, depth + 1)
            return frozen
        else:
            raise _invalid()
        return item

    frozen = visit(value)
    data = bytearray()
    encoder = json.JSONEncoder(ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    for chunk in encoder.iterencode(frozen):
        if len(chunk) > job_runtime.MAX_IPC_BYTES - len(data):
            raise _invalid()
        data.extend(chunk.encode("ascii"))
    return bytes(data)


class _Receipt(dict):
    __slots__ = ("_scope", "_doc_key", "_source", "_generation", "_snapshot")

    def __init__(self, result, scope):
        super().__init__(result)
        object.__setattr__(self, "_scope", scope)
        object.__setattr__(self, "_doc_key", result["doc_key"])
        object.__setattr__(self, "_source", result["source"])
        object.__setattr__(self, "_generation", result["generation"])
        object.__setattr__(self, "_snapshot", hashlib.sha256(
            _snapshot_bytes(self)).digest())

    def __setattr__(self, name, value):
        raise AttributeError("历史读取回执不可重新绑定")


def check_identity(result):
    """Check identity while rendering a private, already validated DTO copy."""
    if type(result) is not _Receipt:
        raise _invalid()
    result._scope.check()


def check_result(result):
    check_identity(result)
    try:
        digest = hashlib.sha256(_snapshot_bytes(result)).digest()
        unchanged = hmac.compare_digest(digest, result._snapshot)
    except (TypeError, ValueError, RuntimeError, RecursionError, OverflowError,
            job_runtime.JobRuntimeError):
        unchanged = False
    if not unchanged:
        result._scope.stop()
    check_identity(result)


def snapshot(result):
    """Detach mutable rows/meta before deferred UI or HTTP serialization."""
    check_result(result)
    try:
        encoded = _snapshot_bytes(result)
        if not hmac.compare_digest(hashlib.sha256(encoded).digest(), result._snapshot):
            raise _invalid()
        value = job_runtime._decode(encoded)
    except (TypeError, ValueError, RuntimeError, RecursionError, OverflowError,
            job_runtime.JobRuntimeError):
        result._scope.stop()
    check_result(result)
    return value


@job_runtime.supervised("read_revisions")
def _revisions(doc, limit=2000, offset=0, expected_generation="", on_status=None):
    return _read_owned("revisions", doc, limit, offset, expected_generation, on_status)


@job_runtime.supervised("read_members")
def _members(doc, limit=5000, offset=0, expected_generation="", on_status=None):
    return _read_owned("members", doc, limit, offset, expected_generation, on_status)


@browser_task(safe_errors=(job_runtime.JobRuntimeError, HistoryReadError))
def read_revisions(doc, limit=2000, offset=0, *, previous=None):
    """Return one page; continuations require the original parent receipt."""
    doc = history._document(doc)
    expected = ""
    if previous is not None:
        check_result(previous)
        if previous._doc_key != doc["key"] or previous._source != "revisions":
            raise _invalid()
        expected = previous._generation
    _options("revisions", limit, offset, expected)
    def checkpoint():
        if previous is not None:
            check_result(previous)
    with job_runtime.bind_caller_checkpoint(checkpoint):
        result = _revisions(doc=doc, limit=limit, offset=offset, expected_generation=expected)
    validate_result("revisions", doc["key"], limit, offset, expected, result)
    receipt = _Receipt(result, current_scope())
    checkpoint()
    check_result(receipt)
    return receipt


@browser_task(safe_errors=(job_runtime.JobRuntimeError, HistoryReadError))
def read_members(doc, limit=5000):
    doc = history._document(doc)
    _options("members", limit, 0, "")
    result = _members(doc=doc, limit=limit, offset=0, expected_generation="")
    validate_result("members", doc["key"], limit, 0, "", result)
    receipt = _Receipt(result, current_scope())
    check_result(receipt)
    return receipt
