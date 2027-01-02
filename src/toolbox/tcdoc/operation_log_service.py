"""腾讯文档 · 操作记录 L3 用例：只读抓取（含本地原子落盘）与本地读取。

- fetch_operation_log(doc, on_status=None, cancel=None)：在 browser_task
  固定身份域内执行 L4 operation_log.collect + save，返回不可变回执摘要；
  cancel 为可选无参回调，翻页前返回 True 时在落盘前取消（旧存档不动）。
- read_local(doc, limit=...)：只读取本地存档，不发起网络请求、不修改文件。

本模块不依赖 Qt；桌面页与 WebUI 共用。
"""

from __future__ import annotations

from toolbox.tcdoc import http_api, job_runtime, operation_log, storage_guard
from toolbox.tcdoc.browser_identity import (
    browser_step, browser_task, current_scope, validate_document,
)

OperationLogError = operation_log.OperationLogError
OperationLogCancelled = operation_log.OperationLogCancelled


class _Receipt(dict):
    """只读抓取回执：只含标量摘要，绑定当前任务身份并冻结内容。"""

    __slots__ = ("_scope", "_snapshot")

    def __init__(self, result, scope):
        if type(result) is not dict:
            raise http_api.SessionStopped("操作记录抓取结果不可用")
        clean = {}
        for key, value in result.items():
            if type(key) is not str or not key or len(key) > 64:
                raise http_api.SessionStopped("操作记录抓取结果不可用")
            if type(value) is str:
                if len(value) > 1024:
                    raise http_api.SessionStopped("操作记录抓取结果不可用")
            elif type(value) not in (int, bool):
                raise http_api.SessionStopped("操作记录抓取结果不可用")
            clean[key] = value
        scope.check()
        dict.__init__(self, clean)
        object.__setattr__(self, "_scope", scope)
        object.__setattr__(self, "_snapshot", tuple(sorted(
            (key, type(value).__name__, value) for key, value in clean.items())))
        scope.check()

    def _readonly(self, *args, **kwargs):
        raise TypeError("操作记录抓取回执不可修改")

    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = _readonly

    def __setattr__(self, name, value):
        raise AttributeError("操作记录抓取回执不可修改")


def check_result(result) -> None:
    """UI 展示前复验回执类型、任务身份与摘要未被改动。"""
    if type(result) is not _Receipt:
        raise OperationLogError("操作记录抓取结果未确认，请重新抓取")
    scope = object.__getattribute__(result, "_scope")
    expected = object.__getattribute__(result, "_snapshot")
    try:
        scope.check()
        actual = tuple(sorted(
            (key, type(value).__name__, value) for key, value in dict.items(result)))
    except Exception:  # noqa: BLE001 - 身份/回执异常统一转为固定安全文案
        raise OperationLogError("操作记录抓取结果未确认，请重新抓取") from None
    if actual != expected:
        raise OperationLogError("操作记录抓取结果已变化，请重新抓取")


def snapshot(result) -> dict:
    check_result(result)
    return dict(result)


@browser_step
def _document(doc) -> dict:
    if type(doc) is not dict:
        raise OperationLogError("文档参数不可用，请重新选择文档")
    out = {name: doc.get(name, "") for name in ("key", "name", "kind", "url")}
    if any(type(value) is not str for value in out.values()):
        raise OperationLogError("文档参数不可用，请重新选择文档")
    validate_document(out)
    try:
        storage_guard.validate_capture_key(out["key"])
    except ValueError:
        raise OperationLogError("文档标识无效，请重新选择文档") from None
    if not out["name"].strip():
        out["name"] = out["key"]
    return out


def _cancel_checker(cancel):
    if cancel is None:
        return None
    if not callable(cancel):
        raise OperationLogError("操作记录取消回调无效")
    def cancelled():
        http_api.check_job_identity()
        return bool(cancel())
    return cancelled


@browser_task(safe_errors=(job_runtime.JobRuntimeError, OperationLogError,
                           OperationLogCancelled))
def fetch_operation_log(doc, on_status=None, cancel=None):
    """只读抓取当前文档的操作记录并原子保存 JSON + 文本列表。"""
    http_api.check_job_identity()
    document = _document(doc)
    cancelled = _cancel_checker(cancel)
    if cancelled is not None and cancelled():
        raise OperationLogCancelled("操作记录抓取已取消")
    result = operation_log.collect(
        document, on_status=on_status,
        cancelled=cancelled if cancelled is not None else None)
    if cancelled is not None and cancelled():
        raise OperationLogCancelled("操作记录抓取已取消")
    # 保存前再确认一次任务身份（例如登录态在抓取期间发生变化）。
    http_api.check_job_identity()
    summary = operation_log.save(result, document)
    if type(summary) is not dict or summary.get("doc_key") != document["key"]:
        raise OperationLogError("操作记录存档回执与目标文档不一致，请重新抓取")
    receipt = _Receipt(summary, current_scope())
    check_result(receipt)
    return receipt


def read_local(doc, limit: int = operation_log.MAX_RECORDS) -> dict | None:
    """只读当前文档的本地操作记录；无存档返回 None。"""
    if type(doc) is not dict:
        raise OperationLogError("文档参数不可用，请重新选择文档")
    key = doc.get("key")
    try:
        storage_guard.validate_capture_key(key)
    except ValueError:
        raise OperationLogError("文档标识无效，请重新选择文档") from None
    name = doc.get("name")
    if type(name) is not str or not name.strip() or len(name) > 512:
        name = key
    return operation_log.load({"key": key, "name": name}, limit=limit)
