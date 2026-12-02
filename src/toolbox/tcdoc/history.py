"""修订记录与成员名单的采集、本地读取和存储回执用例。

存储仍由 revision / members 唯一负责，不新建账户、数据库或导出副本。
采集用例固定同一任务身份；异步界面收到采集回执时还须调用 check_result。
本地读取不创建采集身份，也不使用采集回执。
"""

from __future__ import annotations

import re
from pathlib import Path

from . import history_generations as history_store, http_api, job_runtime, members, revision
from .browser_identity import browser_step, browser_task, current_scope

_DOCUMENT_PATH = re.compile(r"/[a-z]+/([A-Za-z0-9_-]{1,256})/?\Z")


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

    __slots__ = ("_scope",)

    def __init__(self, result, scope):
        super().__init__(result)
        self._scope = scope


def check_result(result) -> None:
    """后台函数返回后、使用成功回执前复验；不恢复或重新绑定身份。"""
    if type(result) is not _Receipt:
        raise http_api.SessionStopped("采集任务安全校验失败，已停止") from None
    result._scope.check()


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


@browser_step
def capture_current(source, doc, *, on_status=None, incremental=True,
                    before_save=None, validate_result=None):
    """Common in-current-worker use case for desktop, Web and scheduled runs."""
    scope = current_scope()
    snapshot = _document(doc)
    status = browser_step(on_status) if on_status is not None else None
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
    values = dict(result)
    for name in ("db", "json", "excel"):
        if values.get(name) is not None:
            values[name] = Path(values[name])
    receipt = _Receipt(values, scope)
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
