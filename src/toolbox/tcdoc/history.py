"""修订记录与成员名单的采集、本地读取和存储回执用例。

存储仍由 revision / members 唯一负责，不新建账户、数据库或导出副本。
采集用例固定同一任务身份；异步界面收到采集回执时还须调用 check_result。
本地读取不创建采集身份，也不使用采集回执。
"""

from __future__ import annotations

import re
from pathlib import Path

import hashlib

from . import history_generations as history_store, http_api, job_runtime, members, revision
from .browser_identity import browser_step, browser_task, current_scope

_DOCUMENT_PATH = re.compile(r"/[a-z]+/([A-Za-z0-9_-]{1,256})/?\Z")
_RECEIPT_MAX_NODES = 4096
_RECEIPT_MAX_DEPTH = 8
_RECEIPT_MAX_KEY = 512
_RECEIPT_MAX_STRING = 32760
_RECEIPT_MAX_TEXT = 1024 * 1024


def load_revisions(doc_key: str, limit: int = 2000, offset: int = 0,
                   path=None, *, view=None, legacy_unbound=False) -> tuple[list[dict], int, dict]:
    """本地修订列表与说明共用一次快照；离线读取不创建任务身份。"""
    return revision.load_rows_with_meta(doc_key, limit=limit, offset=offset, path=path,
                                        view=view, legacy_unbound=legacy_unbound)


def load_members(doc_key: str, limit: int = 5000,
                 path=None, *, view=None, legacy_unbound=False) -> tuple[list[dict], int, dict]:
    """本地成员列表与说明共用一次快照；离线读取不创建任务身份。"""
    return members.load_users_with_meta(doc_key, limit=limit, path=path,
                                        view=view, legacy_unbound=legacy_unbound)


def open_view(doc_key, source):
    """Open one account generation; the original valid scope must remain active.

    Callers retain this exact view for all pages of one read session. There is
    no account-id/path selector and no fallback to an unbound legacy database.
    """
    return history_store.open_view(doc_key, source)


class _Receipt(dict):
    """只在内存属性中保留身份边界，JSON / 字典字段仍是原存储 DTO。"""

    __slots__ = ("_scope", "_snapshot")

    def __init__(self, result, scope):
        object.__setattr__(self, "_scope", scope)
        try:
            scope.check()
            values = _receipt_copy(result)
            snapshot = _receipt_snapshot(values)
            super().__init__(values)
            object.__setattr__(self, "_snapshot", snapshot)
            scope.check()
        except Exception:
            scope.stop()

    def __setattr__(self, name, value):
        raise AttributeError("采集回执身份与快照不可修改")


def _receipt_copy(result):
    """Bound the top-level copy before allocating a receipt dictionary."""
    if type(result) is not dict:
        raise ValueError
    size = len(result)
    if size > _RECEIPT_MAX_NODES - 1:
        raise ValueError
    values = {}
    text = 0
    for key, value in result.items():
        if (len(values) >= size or type(key) is not str
                or len(key) > _RECEIPT_MAX_KEY):
            raise ValueError
        text += len(key)
        if text > _RECEIPT_MAX_TEXT:
            raise ValueError
        values[key] = value
    if len(values) != size or len(result) != size:
        raise ValueError
    return values


def _receipt_snapshot(result):
    """Freeze the bounded pure DTO, normalizing only the three Path fields."""
    if type(result) not in (dict, _Receipt):
        raise ValueError
    nodes = 0
    text = 0

    def add_text(value, limit):
        nonlocal text
        if len(value) > limit:
            raise ValueError
        text += len(value)
        if text > _RECEIPT_MAX_TEXT:
            raise ValueError

    def freeze(value, depth=0):
        nonlocal nodes
        nodes += 1
        if nodes > _RECEIPT_MAX_NODES or depth > _RECEIPT_MAX_DEPTH:
            raise ValueError
        kind = type(value)
        if value is None or kind in (bool, int, str):
            if kind is int and not -(2 ** 63) <= value <= 2 ** 63 - 1:
                raise ValueError
            if kind is str:
                add_text(value, _RECEIPT_MAX_STRING)
            return (kind.__name__, value)
        if kind is dict or (depth == 0 and kind is _Receipt):
            size = len(value)
            if size > _RECEIPT_MAX_NODES - nodes:
                raise ValueError
            keys = []
            for key in value:
                if len(keys) >= size or type(key) is not str:
                    raise ValueError
                add_text(key, _RECEIPT_MAX_KEY)
                keys.append(key)
            if len(keys) != size or len(value) != size:
                raise ValueError
            keys.sort()
            items = []
            for key in keys:
                item = value[key]
                if depth == 0 and key in ("db", "json", "excel") and item is not None:
                    if type(item) not in (str, type(Path())):
                        raise ValueError
                    item = str(item)
                items.append((key, freeze(item, depth + 1)))
            if len(value) != size:
                raise ValueError
            return ("dict", tuple(items))
        if kind is list:
            size = len(value)
            if size > _RECEIPT_MAX_NODES - nodes:
                raise ValueError
            items = []
            for item in value:
                if len(items) >= size:
                    raise ValueError
                items.append(freeze(item, depth + 1))
            if len(items) != size or len(value) != size:
                raise ValueError
            return ("list", tuple(items))
        raise ValueError
    return freeze(result)


def check_result(result) -> None:
    """后台函数返回后、使用成功回执前复验；不恢复或重新绑定身份。"""
    if type(result) is not _Receipt:
        raise http_api.SessionStopped("采集任务安全校验失败，已停止") from None
    scope = result._scope
    try:
        scope.check()
        unchanged = _receipt_snapshot(result) == result._snapshot
        scope.check()
    except Exception:
        scope.stop()
    if not unchanged:
        scope.stop()


@browser_step
def _document(doc):
    """Freeze only the known input DTO before delegating an unused budget."""
    scope = current_scope()
    if type(doc) is not dict:
        scope.stop()
    # 只固定本轮输入，不持有页面可变的文档对象。
    snapshot = dict(doc)
    try:
        url = snapshot.get("url")
        if (type(url) is not str or not url or len(url) > http_api.MAX_URL_LENGTH
                or "\\" in url or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url)):
            raise ValueError
        for name, limit in (("key", 256), ("name", 512), ("kind", 32)):
            value = snapshot.get(name, "")
            if type(value) is not str or len(value) > limit or any(
                    ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise ValueError
        # 沿用 HTTP 的可信来源和 Referer 规范化；页面 query / anchor 不参与文档键。
        parsed = http_api._trusted_url(http_api._referer(snapshot))
        match = _DOCUMENT_PATH.fullmatch(parsed.path)
        if match is None:
            raise ValueError
        key = match.group(1)
    except Exception:
        scope.stop()
    if snapshot.get("key") not in (None, "", key):
        scope.stop()
    return {"key": key, "name": snapshot.get("name", ""),
            "kind": snapshot.get("kind", ""), "url": parsed.geturl()}


@browser_step
def _fetch(owner, doc, on_status, **options):
    source = "revisions" if owner is revision else "members" if owner is members else None
    return capture_current(source, doc, on_status=on_status, **options)


def local_history_write_enabled() -> bool:
    """桌面端默认把修订/成员抓到本机旧库（显式数据源选择）。"""
    from . import config
    try:
        value = config.load_cfg().get("tcdoc_local_history", True)
    except Exception:  # noqa: BLE001 - 配置不可读时按本机库处理
        return True
    return value is not False


def _capture_local_owner(source, doc, on_status, incremental, before_save, validate_result):
    """本机旧库抓取：网络采集 → 写 revisions.db / members.db，不要求账户主体。"""
    owner = revision if source == "revisions" else members
    scope = current_scope()
    with history_store.local_write(source, doc["key"]):
        owner.init_db()
        options = {"incremental": incremental} if source == "revisions" else {}
        result = owner.collect(dict(doc), on_status=on_status, **options)
        if type(result) is not dict or result.get("doc_key") != doc["key"]:
            scope.stop()
        if validate_result is not None:
            validate_result(result)
        if before_save is not None:
            before_save()
        saved = owner.save(result)
    if type(saved) is not dict:
        scope.stop()
    # 本机旧库回执补齐与账户路径同名的固定字段：读取代次由库文件戳派生，
    # 仅用于本次回执校验与续页标识，不是账号代次。
    db_path = Path(saved.get("db") or "")
    try:
        info = db_path.stat()
        stamp = "%d/%d/%d/%d" % (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    except OSError:
        stamp = "missing"
    saved["storage_mode"] = "legacy-unbound"
    saved["generation"] = hashlib.sha256(
        ("tcdoc-legacy\0%s\0%s\0%s" % (source, doc["key"], stamp)).encode("utf-8")
    ).hexdigest()[:32]
    saved["sequence"] = 1
    saved["complete"] = bool(result.get("complete"))
    saved["pages"] = int(result.get("pages") or 0)
    saved["excel_error"] = ""
    return saved


@browser_step
def capture_current(source, doc, *, on_status=None, incremental=True,
                    before_save=None, validate_result=None):
    """Common in-current-worker use case for desktop, Web and scheduled runs."""
    scope = current_scope()
    snapshot = _document(doc)
    status = browser_step(on_status) if on_status is not None else None
    if local_history_write_enabled():
        saved = _capture_local_owner(source, snapshot, status, incremental,
                                     browser_step(before_save) if before_save is not None else None,
                                     browser_step(validate_result) if validate_result is not None else None)
        receipt = _Receipt(saved, scope)
        check_result(receipt)
        return receipt
    saved = history_store.capture(source, snapshot, on_status=status,
        incremental=incremental,
        before_save=browser_step(before_save) if before_save is not None else None,
        validate_result=browser_step(validate_result) if validate_result is not None else None)
    if type(saved) is not dict:
        scope.stop()
    receipt = _Receipt(saved, scope)
    check_result(receipt)
    return receipt


def _parent_receipt(result):
    """Only a successful fixed worker DTO may be bound to this original scope."""
    scope = current_scope()
    if job_runtime.is_worker():
        check_result(result)
        return result
    if type(result) is not dict:
        scope.stop()
    # Preserve the desktop owner's Path-valued receipt without serializing the
    # scope or rerunning any owner work after its budget has been delegated.
    receipt = _Receipt(result, scope)
    try:
        for name in ("db", "json", "excel"):
            if receipt.get(name) is not None:
                receipt[name] = Path(receipt[name])
    except Exception:
        scope.stop()
    check_result(receipt)
    return receipt


@job_runtime.supervised("history_revisions")
def _fetch_revisions(doc, on_status=None, incremental=True):
    return _fetch(revision, doc, on_status, incremental=incremental)


@job_runtime.supervised("history_members")
def _fetch_members(doc, on_status=None):
    return _fetch(members, doc, on_status)


@browser_task(safe_errors=(job_runtime.JobRuntimeError,))
def fetch_revisions(doc: dict, on_status=None, incremental: bool = True) -> dict:
    """同一任务身份下采集并保存修订；默认保留原有增量策略。"""
    if type(incremental) is not bool:
        current_scope().stop()
    return _parent_receipt(_fetch_revisions(
        _document(doc), on_status=on_status, incremental=incremental))


@browser_task(safe_errors=(job_runtime.JobRuntimeError,))
def fetch_members(doc: dict, on_status=None) -> dict:
    """同一任务身份下采集并保存全量成员名单。"""
    return _parent_receipt(_fetch_members(_document(doc), on_status=on_status))
