"""Bounded Tencent job process protocol and owned Windows Job deadline.

The supervisor starts its worker suspended, assigns it to a kill-on-close Job,
then resumes it. Deadline, identity or protocol failure terminates that entire
owned process tree. Job limits bound process count and committed memory; they
are not a filesystem/network sandbox or a replacement for storage guards.
The worker reopens the configured physical data root and validates the parent's
fixed root and identity version. Existing owner commits remain visible: failure
does not roll back earlier commits or provide a multi-file publication boundary.
Credentials are never serialized, logged or put in argv.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import inspect
import math
import os
import queue
import re
from pathlib import Path
import stat
import struct
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from functools import wraps

MAX_SECONDS = 900.0
MAX_IPC_BYTES = 32 * 1024 * 1024
MAX_STATUS_BYTES = 4096
MAX_STATUS_COUNT = 2048
MAX_NODES = 500_000
MAX_DEPTH = 48
MAX_PROCESSES = 16
PROCESS_MEMORY_BYTES = 768 * 1024 * 1024
JOB_MEMORY_BYTES = 2 * 1024 * 1024 * 1024
CLEANUP_SECONDS = 2.0
_FLAG = "--tcdoc-job-worker"
_JOB_OPERATIONS = frozenset(("collect_all", "sync_tables", "run_scheduled"))
_HISTORY_OPERATIONS = frozenset(("history_revisions", "history_members"))
_WEB_ARCHIVE_OPERATIONS = frozenset(("web_revisions", "web_members"))
_PROBE_OPERATIONS = frozenset(("browser_probe",))
_IMAGE_OPERATIONS = frozenset(("images_download",))
_IMAGE_ERROR_RE = re.compile(
    r"图片 (?:[1-9][0-9]{0,3}|10000)："
    r"(?:图片下载失败：图床返回 HTTP [1-5][0-9]{2}"
    r"|图片下载失败：图床响应不是支持的图片格式"
    r"|图片下载失败：图床响应长度异常"
    r"|图片下载失败：图床响应内容不完整"
    r"|图片下载失败：图床响应超过大小限制"
    r"|图片下载失败，请稍后重试"
    r"|本地图片校验失败，已保留原文件"
    r"|图片保存位置已有其他文件，未覆盖"
    r"|图片保存失败，请稍后重试)"
    r"（[^\x00-\x1f\x7f]{1,120}）\Z")
_BODY_OPERATIONS = frozenset(("body_preview",))
_READ_OPERATIONS = frozenset(("read_revisions", "read_members"))
_METRICS_READ_OPERATIONS = frozenset(("read_metrics_overview", "read_metrics_rows", "read_metrics_catalog"))
_METRICS_WRITE_OPERATIONS = frozenset(("metrics_rebuild",))
_OPERATIONS = (_JOB_OPERATIONS | _HISTORY_OPERATIONS | _WEB_ARCHIVE_OPERATIONS
               | _PROBE_OPERATIONS | _IMAGE_OPERATIONS | _READ_OPERATIONS
               | _METRICS_READ_OPERATIONS | _METRICS_WRITE_OPERATIONS | _BODY_OPERATIONS)
_MESSAGES = {
    "input": "采集任务输入无效，未执行",
    "schedule_actions": "请在任务设置中至少勾选一项有效的采集内容",
    "no_documents": "尚未配置任何腾讯文档",
    "resources": "采集任务进程安全限制失败；已提交的本地结果可能保留",
    "start": "采集任务工作进程无法启动，未执行",
    "timeout": "采集任务已达到整轮时间上限；已提交的本地结果可能保留",
    "protocol": "采集任务工作进程返回无效；已提交的本地结果可能保留",
    "identity": "腾讯文档登录状态已变化或不可用，采集已停止",
    "login_required": "采集需要登录腾讯文档",
    "login_incomplete": "腾讯文档登录信息不完整，采集已停止",
    "login_rejected": "腾讯文档返回未登录，采集已停止",
    "guest": "腾讯文档返回游客身份，采集已停止",
    "access_denied": "腾讯文档拒绝访问，请检查文档权限",
    "preflight": "腾讯文档登录验证请求失败，请检查网络或稍后重试",
    "principal": "采集任务服务器账号身份不可核实；已提交的本地结果可能保留",
    "session": "采集任务安全校验失败，已停止；已提交的本地结果可能保留",
    "traffic": "采集流量达到限额，已停止；已提交的本地结果可能保留",
    "quota": "采集任务数据限额已达到；已提交的本地结果可能保留",
    "operation": "采集任务执行失败；已提交的本地结果可能保留",
    "cleanup": "采集任务进程回收尚未确认；已提交的本地结果可能保留",
    "busy": "已有腾讯文档任务进行中，请等待该任务结束后重试",
}
_REASONS = frozenset(_MESSAGES)
_SLOTS = threading.BoundedSemaphore(2)
_STATUS_SLOTS = threading.BoundedSemaphore(2)
_STATUS_QUEUE_SIZE = 64
_QUARANTINED = []
_IS_WORKER = False
_WORKER_MODE = None
_CALLER_CHECKPOINT = ContextVar("tcdoc_runtime_caller_checkpoint", default=None)
_BODY_CANCEL = ContextVar("tcdoc_runtime_body_cancel", default=None)
_BODY_ROOT = ContextVar("tcdoc_runtime_body_root", default=None)
_TASK_LOG_ID = ContextVar("tcdoc_task_log_id", default="")
_TASK_LOG_ENV = "FMJJ_TCDOC_RUN_ID"


@contextmanager
def bind_task_log(run_id):
    """仅关联当前任务的日志。编号不参与身份校验、请求选项或路径选择。"""
    valid = type(run_id) is str and re.fullmatch(r"[0-9a-f]{12}", run_id)
    token = _TASK_LOG_ID.set(run_id if valid else "")
    try:
        yield
    finally:
        _TASK_LOG_ID.reset(token)


def task_log_id() -> str:
    return _TASK_LOG_ID.get()


def _task_collection(request):
    """只有定时采集接收阶段进度和协作停止。"""
    return (request["operation"] == "run_scheduled"
            and request["kwargs"].get("task_feedback") is True)


class _BodyCancelDeadline(Exception):
    """Private supervisor control flow, never a worker protocol reason."""


class JobCancelled(RuntimeError):
    """调用方主动取消：不是失败，不锁存任务范围、不写失败回执。"""


def failure_message(reason: str) -> str:
    """只显示本地定义的原因，不把子进程文本或未知原因传给任务页。"""
    if type(reason) is not str or reason not in _REASONS:
        return _MESSAGES["operation"]
    return _MESSAGES[reason]


class JobRuntimeError(RuntimeError):
    """Fixed safe error; child exception text is never forwarded."""

    def __init__(self, reason):
        self.reason = reason if type(reason) is str and reason in _REASONS else "operation"
        self.task_status = None
        super().__init__(failure_message(self.reason))


DIAG_MAX_BYTES = 256 * 1024
DIAG_NAME = "采集任务诊断.log"


def _diagnose(request, detail):
    """Record only fixed codes and counters for a supervisor-side failure.

    The UI and the collect log only carry one fixed sentence per reason, so a
    protocol failure is otherwise indistinguishable between a worker that died
    before its result frame and one whose frame was rejected. This sink keeps
    that layer explicit without serializing business text, paths or credentials.
    """
    try:
        operation = request.get("operation") if type(request) is dict else None
        if type(operation) is not str:
            operation = "unknown"
        from toolbox.config_manager import get_log_path
        from toolbox.task_file_log import append_line
        # Fixed supervisor codes stay separate from worker business/protocol output.
        if type(detail) is not str:
            return
        run_id = task_log_id()
        prefix = f"[运行记录 {run_id}] " if run_id else ""
        append_line(get_log_path(DIAG_NAME, "tcdoc"),
                    prefix + operation + " " + detail, max_bytes=DIAG_MAX_BYTES)
    except Exception:  # noqa: BLE001 - diagnostics must never change the outcome
        pass


def _body_failure_detail(error):
    """Describe a body-worker failure using only fixed source and type codes.

    Never inspect exception text, frame locals, arguments or document data.
    Filenames come from an allowlist; no filesystem path crosses this sink.
    """
    types = {'ValueError', 'TypeError', 'KeyError', 'IndexError', 'RuntimeError',
             'ImportError', 'ModuleNotFoundError', 'OSError', 'PermissionError',
             'MemoryError', 'RecursionError', 'AioBlocksError', 'LayoutError',
             'CanvasError', 'JobRuntimeError', 'ResourceLimitError',
             'StorageSchemaError', 'StaleCaptureError', 'StorageBusyError'}
    modules = {'aio_http', 'aio_blocks', 'aio_embeds', 'aio_tables', 'aio_canvas',
               'aio_layout', 'collector', 'body_images', 'body_preview', 'archive',
               'versions', 'version_service', 'storage_guard', 'image_probe', 'job_runtime'}
    kinds, frames, seen = [], [], set()
    visited = 0
    # Error wrappers deliberately hide user data. Their suppressed context
    # still supplies fixed source locations without exposing exception text.
    while isinstance(error, BaseException) and id(error) not in seen and len(seen) < 8:
        seen.add(id(error))
        kind = type(error).__name__
        kinds.append(kind if kind in types else 'error')
        cursor = error.__traceback__
        while cursor is not None and visited < 64:
            visited += 1
            name = Path(cursor.tb_frame.f_code.co_filename).stem
            if name in modules:
                frames.append(name + ':' + str(cursor.tb_lineno))
            cursor = cursor.tb_next
        error = error.__cause__ if error.__cause__ is not None else error.__context__
    return 'body.failure type=' + '>'.join(kinds) + ' frames=' + (','.join(frames[-12:]) or 'unavailable')


def _sync_failure_detail(error):
    """Keep sync diagnosis to fixed types and source positions, never values."""
    types = {'ValueError', 'TypeError', 'KeyError', 'IndexError', 'AttributeError',
             'RuntimeError', 'ImportError', 'ModuleNotFoundError', 'OSError',
             'PermissionError', 'TimeoutError', 'MemoryError', 'RecursionError',
             'StorageBusyError', 'StaleCaptureError', 'StorageSchemaError',
             'JobRuntimeError', 'ResourceLimitError', 'TrafficLimitExceeded'}
    modules = {'job', 'job_runtime', 'tables', 'storage_guard', 'durable_io',
               'http_api', 'grid_reader', 'images', 'table_image_batch',
               'versions', 'version_service', 'resource_guard', 'image_probe'}
    kinds, frames, seen = [], [], set()
    visited = 0
    while isinstance(error, BaseException) and id(error) not in seen and len(seen) < 8:
        seen.add(id(error))
        kind = type(error).__name__
        kinds.append(kind if kind in types else 'error')
        cursor = error.__traceback__
        while cursor is not None and visited < 64:
            visited += 1
            name = Path(cursor.tb_frame.f_code.co_filename).stem
            if name in modules:
                frames.append(name + ':' + str(cursor.tb_lineno))
            cursor = cursor.tb_next
        error = error.__cause__ if error.__cause__ is not None else error.__context__
    return 'sync.failure type=' + '>'.join(kinds) + ' frames=' + (','.join(frames[-12:]) or 'unavailable')


def _fail(request, reason, detail):
    """Latch a diagnostic line, then return the fixed reason error to raise."""
    _diagnose(request, detail)
    return JobRuntimeError(reason)


def is_worker() -> bool:
    return _IS_WORKER and _WORKER_MODE != "local"


@contextmanager
def bind_caller_checkpoint(check):
    """Bind caller-owned cancellation without serializing callback authority.

    The parent supervisor polls this alongside its identity scope, including
    when the worker emits no statuses. Nested callers retain outer checks.
    """
    if not callable(check):
        raise JobRuntimeError("input")
    previous = _CALLER_CHECKPOINT.get()
    def checkpoint():
        if previous is not None:
            previous()
        check()
    token = _CALLER_CHECKPOINT.set(checkpoint)
    try:
        yield
    finally:
        _CALLER_CHECKPOINT.reset(token)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise JobRuntimeError("protocol")
        result[key] = value
    return result


def _constant(_value):
    raise JobRuntimeError("protocol")


def _validate(value):
    pending, count = [(value, 0)], 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if count > MAX_NODES or depth > MAX_DEPTH:
            raise JobRuntimeError("protocol")
        kind = type(item)
        if item is None or kind is bool:
            continue
        if kind is str:
            if len(item) > 4 * 1024 * 1024:
                raise JobRuntimeError("protocol")
        elif kind is int:
            if not -(2**63) <= item <= 2**63 - 1:
                raise JobRuntimeError("protocol")
        elif kind is float:
            if not math.isfinite(item):
                raise JobRuntimeError("protocol")
        elif kind is list:
            pending.extend((part, depth + 1) for part in item)
        elif kind is dict:
            if any(type(key) is not str or len(key) > 4096 for key in item):
                raise JobRuntimeError("protocol")
            pending.extend((part, depth + 1) for part in item.values())
        else:
            raise JobRuntimeError("protocol")
    return value


def _decode(data):
    if type(data) is not bytes or not 0 < len(data) <= MAX_IPC_BYTES:
        raise JobRuntimeError("protocol")
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs,
                           parse_constant=_constant)
        return _validate(value)
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        raise JobRuntimeError("protocol") from None


def _encode(value):
    _validate(value)
    try:
        data = json.dumps(value, ensure_ascii=True, allow_nan=False,
                          separators=(",", ":")).encode("ascii")
    except (ValueError, RecursionError, OverflowError):
        raise JobRuntimeError("protocol") from None
    if not 0 < len(data) <= MAX_IPC_BYTES:
        raise JobRuntimeError("protocol")
    return struct.pack(">I", len(data)) + data


def _data_root(value):
    if type(value) is not str or not value or len(value) > 32760:
        raise JobRuntimeError("input")
    path = Path(value)
    if (not path.is_absolute() or ".." in path.parts
            or str(path).startswith(("\\\\", "//"))):
        raise JobRuntimeError("input")
    try:
        for part in (path, *path.parents):
            info = part.lstat()
            if not stat.S_ISDIR(info.st_mode) or (
                    stat.S_ISLNK(info.st_mode) or
                    getattr(info, "st_file_attributes", 0) & 1024):
                raise JobRuntimeError("input")
        return path
    except (OSError, ValueError):
        raise JobRuntimeError("input") from None


def _request(value):
    if (type(value) is not dict or set(value) != {"schema", "operation", "args",
            "kwargs", "data_root", "expected_token", "timeout"}
            or type(value["schema"]) is not int or value["schema"] != 1
            or type(value["operation"]) is not str
            or value["operation"] not in _OPERATIONS
            or type(value["args"]) is not list or value["args"]
            or type(value["kwargs"]) is not dict
            or type(value["expected_token"]) is not dict
            or type(value["timeout"]) not in (int, float)
            or not math.isfinite(value["timeout"])
            or not 0 < value["timeout"] <= MAX_SECONDS):
        raise JobRuntimeError("input")
    operation, options = value["operation"], value["kwargs"]
    if "task_feedback" in options:
        # 旧版父进程关闭 stdin 且只接受原计数。新协议须由任务入口显式选择。
        if not _task_collection(value):
            raise JobRuntimeError("input")
        allowed = {"task_feedback"}
    elif operation == "sync_tables":
        allowed = {"docs", "tab_ids", "light"}
    elif operation in {"collect_all", "metrics_rebuild"}:
        allowed = {"docs"}
    else:
        allowed = set()
    required = {"docs"} if operation in {"collect_all", "metrics_rebuild"} else set()
    if operation in _BODY_OPERATIONS:
        from toolbox.tcdoc import body_preview
        if set(options) != {"doc"}:
            raise JobRuntimeError("input")
        body_preview.validate_doc(options["doc"])
        allowed = required = {"doc"}
    elif operation in _HISTORY_OPERATIONS | _PROBE_OPERATIONS:
        allowed = {"doc", "incremental"} if operation == "history_revisions" else {"doc"}
        required = {"doc"}
    elif operation in _WEB_ARCHIVE_OPERATIONS:
        allowed = {"doc_key", "confirmed", "full"} if operation == "web_revisions" else {"doc_key", "confirmed"}
        required = {"doc_key", "confirmed"}
    elif operation in _IMAGE_OPERATIONS:
        allowed = required = {"doc_key", "doc_name", "limit", "tab_ids"}
    elif operation in _READ_OPERATIONS:
        allowed = required = {"doc", "limit", "offset", "expected_generation"}
    elif operation in _METRICS_READ_OPERATIONS:
        from toolbox.tcdoc import metrics_reader
        try:
            metrics_reader.validate_options(operation, options)
        except (ValueError, TypeError, RuntimeError, RecursionError, OverflowError):
            raise JobRuntimeError("input") from None
        allowed = required = set(options)
    if not required.issubset(options) or not set(options).issubset(allowed):
        raise JobRuntimeError("input")
    if operation == "sync_tables":
        tabs = options.get("tab_ids")
        if tabs is not None and (type(tabs) is not list or not tabs or len(tabs) > 1000
                or any(type(tab) is not str
                       or re.fullmatch(r"[A-Za-z0-9_-]{1,256}", tab) is None
                       for tab in tabs)
                or tabs != sorted(set(tabs))):
            raise JobRuntimeError("input")
        if "light" in options and type(options["light"]) is not bool:
            raise JobRuntimeError("input")
    if operation in _HISTORY_OPERATIONS | _PROBE_OPERATIONS | _READ_OPERATIONS:
        doc = options["doc"]
        if (type(doc) is not dict or set(doc) != {"key", "name", "url", "kind"}
                or any(not _text(doc[name], limit) for name, limit in
                       (("key", 256), ("name", 512), ("kind", 32), ("url", 4096)))
                or re.fullmatch(r"[A-Za-z0-9_-]{1,256}", doc["key"]) is None
                or re.fullmatch(r"https://docs\.qq\.com/[a-z]+/" + re.escape(doc["key"]) + r"/?", doc["url"]) is None
                or ("incremental" in options and type(options["incremental"]) is not bool)):
            raise JobRuntimeError("input")
        if (operation in _PROBE_OPERATIONS and re.fullmatch(
                r"https://docs\.qq\.com/(?:aio|doc|sheet|smartsheet|slide|form|pdf|mind)/"
                + re.escape(doc["key"]) + r"/?", doc["url"]) is None):
            raise JobRuntimeError("input")
        if operation in _READ_OPERATIONS:
            maximum = 2000 if operation == "read_revisions" else 5000
            generation = options["expected_generation"]
            if (type(options["limit"]) is not int or not 1 <= options["limit"] <= maximum
                    or type(options["offset"]) is not int or not 0 <= options["offset"] <= 1_000_000
                    or operation == "read_members" and options["offset"] != 0
                    or type(generation) is not str
                    or generation != "" and re.fullmatch(r"[0-9a-f]{32}", generation) is None
                    or options["offset"] > 0 and not generation
                    or re.fullmatch(r"(?:aio|doc|sheet|smartsheet|slide|form|pdf|mind)", doc["kind"]) is None
                    or doc["url"] not in ("https://docs.qq.com/" + doc["kind"] + "/" + doc["key"],
                                           "https://docs.qq.com/" + doc["kind"] + "/" + doc["key"] + "/")):
                raise JobRuntimeError("input")
    elif operation in _WEB_ARCHIVE_OPERATIONS:
        if (type(options["doc_key"]) is not str
                or re.fullmatch(r"[A-Za-z0-9_-]{1,200}", options["doc_key"]) is None
                or options["confirmed"] is not True
                or ("full" in options and type(options["full"]) is not bool)):
            raise JobRuntimeError("input")
    elif operation in _IMAGE_OPERATIONS:
        tabs = options["tab_ids"]
        if (not _text(options["doc_key"], 256)
                or re.fullmatch(r"[A-Za-z0-9_-]{1,256}", options["doc_key"]) is None
                or not _text(options["doc_name"], 512)
                or any(0xD800 <= ord(char) <= 0xDFFF for char in options["doc_name"])
                or type(options["limit"]) is not int or not 0 <= options["limit"] <= 10_000
                or (tabs is not None and (type(tabs) is not list or len(tabs) > 1000
                    or any(type(tab) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,256}", tab) is None for tab in tabs)
                    or tabs != sorted(set(tabs))))):
            raise JobRuntimeError("input")
    docs = value["kwargs"].get("docs")
    if operation in {"collect_all", "metrics_rebuild"}:
        from toolbox.tcdoc import metrics_reader
        try:
            if metrics_reader._documents(docs) != docs or operation == "metrics_rebuild" and not docs:
                raise ValueError
        except (ValueError, TypeError, RuntimeError, RecursionError, OverflowError):
            raise JobRuntimeError("input") from None
    if docs is not None:
        if type(docs) is not list or len(docs) > 1000:
            raise JobRuntimeError("input")
        for doc in docs:
            if (type(doc) is not dict or set(doc) != {"key", "name", "url", "kind"}
                    or any(type(text) is not str or len(text) > 4096
                           or any(ord(char) < 32 or ord(char) == 127 for char in text)
                           for text in doc.values())
                    or re.fullmatch(r"[A-Za-z0-9_-]{1,256}", doc["key"]) is None
                    or re.fullmatch(r"[a-z]{1,32}", doc["kind"]) is None
                    or doc["url"] != "https://docs.qq.com/" + doc["kind"] + "/" + doc["key"]):
                raise JobRuntimeError("input")
    _validate(value)
    _data_root(value["data_root"])
    return value


def _text(value, limit):
    return (type(value) is str and len(value) <= limit
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def _counter(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def _history_location(request, value, source, leaf, *, desktop):
    """Validate an owner receipt's spelling, never select an account or path."""
    if not _text(value, 32760):
        raise JobRuntimeError("protocol")
    root = Path(request["data_root"])
    path = Path(value)
    try:
        relative = path.relative_to(root) if desktop else path
    except ValueError:
        raise JobRuntimeError("protocol") from None
    parts = relative.parts
    doc_key = (request["kwargs"]["doc"]["key"] if desktop
               else request["kwargs"]["doc_key"])
    digest = hashlib.sha256(doc_key.encode("ascii")).hexdigest()
    if (len(parts) != 8 or parts[0] != "accounts"
            or re.fullmatch(r"account-[0-9a-f]{64}", parts[1]) is None
            or parts[2] != "generations" or parts[3] != digest
            or parts[4] != source or parts[5] != "generations"
            or re.fullmatch(r"[0-9a-f]{32}", parts[6]) is None
            or parts[7] != leaf
            or (desktop and (not path.is_absolute() or value != str(root.joinpath(*parts))))
            or (not desktop and (path.is_absolute() or path.drive or value != "/".join(parts)))):
        raise JobRuntimeError("protocol")
    return parts[1], parts[6]


def _metrics_result(request, result):
    from toolbox.tcdoc import metrics_reader
    try:
        return metrics_reader.validate_capture(request["kwargs"]["docs"], result, request["data_root"])
    except (ValueError, TypeError, RuntimeError, RecursionError, OverflowError):
        raise JobRuntimeError("protocol") from None


_SYNC_RESULT_FIELDS = frozenset({
    "doc_key", "name", "ok", "rev", "unchanged", "error",
    "skipped", "tables_error", "tables_unchanged", "tables_delta",
    "tables_partial", "tables_rows", "tables_excel",
    "tables_excel_error", "version", "version_error", "tabs_skipped",
    "tables_skipped_by_scope", "images", "images_error",
})


def _sync_tables_summary(result):
    """Keep committed table rows inside the worker; return only sync metadata."""
    if type(result) is not list or len(result) > 1000:
        raise JobRuntimeError("protocol")
    summaries = []
    for item in result:
        if type(item) is not dict:
            raise JobRuntimeError("protocol")
        summary = dict(item)
        # Rows and source directory order stay with the worker's local store.
        # The parent refreshes both through its existing local readers.
        summary.pop("sheets", None)
        summary.pop("tab_order", None)
        summaries.append(summary)
    return _validate_sync_tables_result(summaries)


def _validate_sync_tables_result(result):
    """Validate the bounded, row-free sync response on both sides of IPC."""
    if type(result) is not list or len(result) > 1000:
        raise JobRuntimeError("protocol")
    _validate(result)
    for item in result:
        if (type(item) is not dict or not {"doc_key", "name", "ok"}.issubset(item)
                or not set(item).issubset(_SYNC_RESULT_FIELDS)
                or any(type(item[name]) is not str or len(item[name]) > limit
                       for name, limit in (("doc_key", 256), ("name", 512)))
                or type(item["ok"]) is not bool
                or "sheets" in item):
            raise JobRuntimeError("protocol")
        for name in ("rev", "error", "tables_error", "tables_partial",
                     "tables_excel", "tables_excel_error", "version_error",
                     "images_error"):
            if name in item and (type(item[name]) is not str or len(item[name]) > 32760):
                raise JobRuntimeError("protocol")
        for name in ("unchanged", "tables_unchanged", "tables_skipped_by_scope"):
            if name in item and type(item[name]) is not bool:
                raise JobRuntimeError("protocol")
        for name in ("tables_rows", "tabs_skipped"):
            if name in item and not _counter(item[name]):
                raise JobRuntimeError("protocol")
        for name in ("skipped", "tables_delta"):
            if name in item and type(item[name]) is not list:
                raise JobRuntimeError("protocol")
        for name in ("version", "images"):
            if name in item and type(item[name]) is not dict:
                raise JobRuntimeError("protocol")
    return result


def _validate_scheduled_result(result, *, with_images=True):
    """定时采集只回传四类计数、补图统计和已脱敏的有限失败明细。"""
    from toolbox import task_run_store
    _validate(result)
    fields = {"counts", "failures", "images"} if with_images else {"counts", "failures"}
    if (type(result) is not dict or set(result) != fields
            or type(result["counts"]) is not dict
            or set(result["counts"]) != {"history", "tables", "revisions", "members"}):
        raise JobRuntimeError("protocol")
    failed = 0
    for pair in result["counts"].values():
        if (type(pair) is not list or len(pair) != 2
                or any(type(n) is not int for n in pair) or not 0 <= pair[0] <= pair[1] <= 1_000_000):
            raise JobRuntimeError("protocol")
        failed += pair[1] - pair[0]
    if with_images:
        images = result["images"]
        if (type(images) is not dict or set(images) != {"existing", "downloaded", "failed"}
                or any(type(n) is not int or n < 0 for n in images.values())
                or sum(images.values()) > min(10_000_000, result["counts"]["tables"][1] * 10_000)):
            raise JobRuntimeError("protocol")
    details = result["failures"]
    if (type(details) is not list or len(details) > min(failed, task_run_store.MAX_FAILURES)
            or any(type(item) is not dict or set(item) != {"name", "reason"}
                   or not _text(item["name"], 200)
                   or not _text(item["reason"], task_run_store.MAX_TEXT_CHARS) for item in details)):
        raise JobRuntimeError("protocol")
    return result


def _archive_result(request, result):
    """Validate the fixed owner DTOs on both sides of IPC.

    Desktop paths are owner-produced local receipt values, never input paths;
    Web artifacts remain relative. No scope, ticket or callable crosses IPC.
    """
    operation = request["operation"]
    if operation == "run_scheduled":
        return _validate_scheduled_result(result, with_images=_task_collection(request))
    if operation == "sync_tables":
        return _validate_sync_tables_result(result)
    if operation in _BODY_OPERATIONS:
        from toolbox.tcdoc import body_preview
        return body_preview.validate_result(request["kwargs"]["doc"], result)
    if operation == "collect_all":
        return _metrics_result(request, result)
    if operation == "metrics_rebuild":
        from toolbox.tcdoc import metrics_reader
        try:
            return metrics_reader.validate_rebuild(request["kwargs"]["docs"], result, request["data_root"])
        except (ValueError, TypeError, RuntimeError, RecursionError, OverflowError):
            raise JobRuntimeError("protocol") from None
    if operation in _METRICS_READ_OPERATIONS:
        from toolbox.tcdoc import metrics_reader
        try:
            return metrics_reader.validate_result(operation, request["kwargs"], result)
        except (ValueError, TypeError, RuntimeError, RecursionError, OverflowError):
            raise JobRuntimeError("protocol") from None
    if operation in _READ_OPERATIONS:
        _validate(result)
        from toolbox.tcdoc import history_reader
        options = request["kwargs"]
        source = "revisions" if operation == "read_revisions" else "members"
        try:
            return history_reader.validate_result(source, options["doc"]["key"],
                options["limit"], options["offset"], options["expected_generation"], result)
        except history_reader.HistoryReadError:
            raise JobRuntimeError("protocol") from None
    if operation in _IMAGE_OPERATIONS:
        _validate(result)
        counts = {"total", "existing", "downloaded", "failed", "pending"}
        if (type(result) is not dict or set(result) != {"doc_key", "errors"} | counts
                or result["doc_key"] != request["kwargs"]["doc_key"]
                or any(type(result[name]) is not int or not 0 <= result[name] <= 10_000 for name in counts)
                or result["pending"] != 0
                or result["existing"] + result["downloaded"] + result["failed"] > result["total"]
                or result["downloaded"] + result["failed"] != min(
                    result["total"] - result["existing"], request["kwargs"].get("limit", 0) or 10_000)
                or type(result["errors"]) is not list or len(result["errors"]) != min(result["failed"], 20)
                or any(type(error) is not str or _IMAGE_ERROR_RE.fullmatch(error) is None for error in result["errors"])
                or len(set(result["errors"])) != len(result["errors"])
                or any(int(error.split(" ", 1)[1].split("：", 1)[0]) > result["downloaded"] + result["failed"] for error in result["errors"])):
            raise JobRuntimeError("protocol")
        return result
    if operation in _PROBE_OPERATIONS:
        _validate(result)
        if (type(result) is not dict or set(result) != {"doc_key", "artifact"}
                or result["doc_key"] != request["kwargs"]["doc"]["key"]
                or not _text(result["artifact"], 256)
                or re.fullmatch(r"调试/probe_[a-z0-9_]{1,128}\.txt",
                                result["artifact"]) is None):
            raise JobRuntimeError("protocol")
        return result
    if operation not in _HISTORY_OPERATIONS | _WEB_ARCHIVE_OPERATIONS:
        return result
    _validate(result)
    if type(result) is not dict:
        raise JobRuntimeError("protocol")
    desktop = operation in _HISTORY_OPERATIONS
    revisions = operation.endswith("revisions")
    expected = request["kwargs"]["doc"]["key"] if desktop else request["kwargs"]["doc_key"]
    counts = ({"added", "updated", "versions", "total", "stopped_at_page"} if revisions
              else {"added", "records", "unique"})
    common = {"doc_key"} | counts
    if desktop:
        required = common | {"db", "json", "excel", "excel_error", "generation",
                             "sequence", "storage_mode", "complete", "pages"}
        required |= {"incremental"} if revisions else {"roles"}
        allowed = required | {"json_error"} | ({"skipped_export"} if revisions else set())
        counts |= {"pages"}
    else:
        required = common | {"name", "complete", "pages", "status", "artifacts"}
        required |= {"full", "skipped_export"} if revisions else {"roles"}
        allowed = required
        counts |= {"pages"}
    if (not required.issubset(result) or not set(result).issubset(allowed)
            or result.get("doc_key") != expected
            or any(not _counter(result[name]) for name in counts)):
        raise JobRuntimeError("protocol")
    if not revisions:
        roles = result["roles"]
        if (type(roles) is not dict or len(roles) > 256
                or any(not _text(role, 512) or not _counter(count)
                       for role, count in roles.items())):
            raise JobRuntimeError("protocol")
    source = "revisions" if revisions else "members"
    if desktop and result.get("storage_mode") == "legacy-unbound":
        # 本机旧库回执：写的是数据根目录的 revisions.db / members.db，
        # 没有账户代次目录，也不生成代次导出物；仍校验完整性、类型与路径。
        name = "revisions.db" if revisions else "members.db"
        root = Path(request["data_root"])
        db = result.get("db")
        if (result.get("excel_error") != ""
                or type(result.get("complete")) is not bool
                or not _counter(result.get("sequence")) or result["sequence"] < 1
                or type(result.get("generation")) is not str
                or re.fullmatch(r"[0-9a-f]{32}", result["generation"]) is None
                or type(db) is not str or Path(db) != root / name
                or result.get("json") is not None or result.get("excel") is not None
                or (revisions and type(result.get("incremental")) is not bool)):
            raise JobRuntimeError("protocol")
        return result
    if desktop:
        for name in ("excel_error", "json_error"):
            if name in result and result[name] != "":
                raise JobRuntimeError("protocol")
        if (type(result["complete"]) is not bool
                or not _counter(result["sequence"]) or result["sequence"] < 1
                or result["storage_mode"] != "account-generation"
                or type(result["generation"]) is not str
                or re.fullmatch(r"[0-9a-f]{32}", result["generation"]) is None
                or (revisions and (type(result["incremental"]) is not bool
                    or result["incremental"] != request["kwargs"].get("incremental", True)
                    or ("skipped_export" in result and result["skipped_export"] is not False)))):
            raise JobRuntimeError("protocol")
        locations = [_history_location(request, result[name], source, leaf, desktop=True)
                     for name, leaf in (("db", "data.sqlite"), ("json", "snapshot.json"),
                                        ("excel", "export.xlsx"))]
        if (len(set(locations)) != 1 or locations[0][1] != result["generation"]):
            raise JobRuntimeError("protocol")
    else:
        if (not _text(result["name"], 512) or type(result["complete"]) is not bool
                or result["status"] not in ("success", "partial")
                or (revisions and (type(result["full"]) is not bool
                    or result["full"] != request["kwargs"].get("full", False)
                    or result["skipped_export"] is not False))):
            raise JobRuntimeError("protocol")
        artifacts = result["artifacts"]
        if (type(artifacts) is not dict or set(artifacts) != {"database", "json", "excel"}
                or type(artifacts["database"]) is not dict
                or set(artifacts["database"]) != {"saved"}
                or artifacts["database"]["saved"] is not True):
            raise JobRuntimeError("protocol")
        locations = []
        for name, leaf in (("json", "snapshot.json"), ("excel", "export.xlsx")):
            artifact = artifacts[name]
            if (type(artifact) is not dict or set(artifact) != {"saved", "path", "error", "skipped"}
                    or artifact["saved"] is not True or artifact["skipped"] is not False
                    or artifact["error"] != ""):
                raise JobRuntimeError("protocol")
            locations.append(_history_location(request, artifact["path"], source, leaf, desktop=False))
        if len(set(locations)) != 1:
            raise JobRuntimeError("protocol")
        partial = not result["complete"] or any(item.get("error") for item in artifacts.values())
        if result["status"] != ("partial" if partial else "success"):
            raise JobRuntimeError("protocol")
    return result


class _StatusDelivery:
    """At most two callback threads; a blocked callback retains its slot.

    UI callbacks already enqueue to their owning thread. Arbitrary callbacks
    cannot be forcibly stopped by Python; abandoned callbacks are bounded, and
    no queued callback starts after this delivery is closed.
    """

    def __init__(self, callback):
        self.queue = queue.Queue(maxsize=_STATUS_QUEUE_SIZE)
        self.stopped = threading.Event()
        self.failed = threading.Event()
        self.done = threading.Event()
        self.thread = None
        self.callback = callback
        if callback is None:
            self.done.set()
            return
        if not _STATUS_SLOTS.acquire(blocking=False):
            raise JobRuntimeError("busy")
        context = copy_context()
        def deliver():
            try:
                while not self.stopped.is_set():
                    try:
                        value = self.queue.get(timeout=.05)
                    except queue.Empty:
                        continue
                    try:
                        if value is None:
                            return
                        if not self.stopped.is_set():
                            context.run(callback, value)
                    finally:
                        self.queue.task_done()
            except BaseException:
                self.failed.set()
            finally:
                self.done.set()
                _STATUS_SLOTS.release()
        try:
            self.thread = threading.Thread(target=deliver, daemon=True,
                                           name="tcdoc-status")
            self.thread.start()
        except BaseException:
            _STATUS_SLOTS.release()
            raise JobRuntimeError("resources") from None

    def send(self, text):
        if self.callback is None:
            return
        if self.failed.is_set() or self.done.is_set() or self.stopped.is_set():
            raise JobRuntimeError("operation")
        try:
            self.queue.put_nowait(text)
        except queue.Full:
            raise JobRuntimeError("resources") from None

    def finish(self, check):
        if self.callback is None:
            return
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            raise JobRuntimeError("resources") from None
        while not self.done.wait(.01):
            check()
        if self.failed.is_set():
            raise JobRuntimeError("operation")
        check()

    def close(self):
        self.stopped.set()
        # No blocking join here: an uncooperative callback must not hold up
        # process-tree cleanup or cause unbounded new callback threads.


def supervised(operation):
    """Wrap a fixed approved operation, preserving its caller's scope.

    Nested calls inside the already-owned worker execute locally; other
    collectors not listed in _OPERATIONS remain outside this boundary.
    """
    if operation not in _OPERATIONS:
        raise ValueError("采集任务入口无效")
    def decorate(function):
        signature = inspect.signature(function)
        @wraps(function)
        def guarded(*args, **kwargs):
            if _WORKER_MODE == "local":
                raise JobRuntimeError("input")
            if is_worker():
                return function(*args, **kwargs)
            bound = signature.bind(*args, **kwargs)
            values = dict(bound.arguments)
            on_status = values.pop("on_status", None)
            # 取消回调只在父端使用，不进 IPC，也不参与请求校验。
            cancel = values.pop("cancel", None)
            if cancel is not None and not callable(cancel):
                raise JobRuntimeError("input")
            from . import config, http_api
            if operation == "collect_all":
                from toolbox.tcdoc import metrics_reader
                values["docs"] = metrics_reader._documents(
                    config.load_docs() if values.get("docs") is None else values["docs"])
            with http_api.job_identity_scope() as scope:
                from toolbox import config_manager
                base = _data_root(str(config_manager.get_export_dir_readonly()))
                category = config_manager.EXPORT_CATEGORIES.get("tcdoc")
                if type(category) is not str:
                    raise JobRuntimeError("input")
                root = _data_root(str(base / category))
                caller_check = _CALLER_CHECKPOINT.get()
                worker_claimed = False
                def stop_scope(error=http_api.SessionStopped):
                    try:
                        scope.stop(error)
                    except http_api.SessionStopped:
                        pass
                def checkpoint():
                    scope.check()
                    if caller_check is not None:
                        try:
                            caller_check()
                        except BaseException:
                            # Preserve JobCancelled (or another caller failure)
                            # while making this identity scope non-reusable.
                            stop_scope()
                            raise
                    scope.check()
                def claim_worker():
                    nonlocal worker_claimed
                    scope.claim_worker_budget()
                    worker_claimed = True
                try:
                    result = run(operation, kwargs=values, data_root=root,
                        expected_token=scope.export_token(), check=checkpoint,
                        timeout=min(MAX_SECONDS, scope.remaining()),
                        on_status=on_status, before_resume=claim_worker,
                        is_cancelled=cancel)
                    if operation in _PROBE_OPERATIONS:
                        from .collector import _probe_receipt
                        return _probe_receipt(result, scope, root)
                    if operation in _IMAGE_OPERATIONS:
                        from .images import _download_receipt
                        return _download_receipt(result, scope, values["limit"])
                    return result
                except JobCancelled:
                    raise
                except JobRuntimeError as exc:
                    # A child-only identity or budget failure must also poison
                    # an enclosing parent scope. Preserving the fixed runtime
                    # reason does not permit catching it and reusing that scope.
                    if worker_claimed or exc.reason not in {"input", "busy", "start"}:
                        stop_scope(http_api.session_error(exc.reason))
                    raise
        return guarded
    return decorate


@contextmanager
def _configured_root(expected):
    """Freeze child-only path providers from its own trusted configuration.

    The IPC path is an equality assertion, never a directory override. Some
    legacy owners resolve the export base directly; pin both providers in this
    single-purpose worker so config changes cannot route later writes elsewhere.
    """
    from toolbox import config_manager
    from toolbox.tcdoc import config
    # config.resource_root() creates its directory. Resolve the saved base
    # read-only and compare first, so drift cannot even create an unmatched
    # empty directory before it is rejected.
    base = _data_root(str(config_manager.get_export_dir_readonly()))
    category = config_manager.EXPORT_CATEGORIES.get("tcdoc")
    if type(category) is not str:
        raise JobRuntimeError("input")
    root = _data_root(str(base / category))
    if os.path.normcase(str(root)) != os.path.normcase(str(expected)):
        raise JobRuntimeError("input")
    previous = (config.resource_root, config_manager.get_export_dir,
                config_manager.get_export_dir_readonly)
    try:
        config.resource_root = lambda: root
        config_manager.get_export_dir = lambda: base
        config_manager.get_export_dir_readonly = lambda: base
        yield root
    finally:
        (config.resource_root, config_manager.get_export_dir,
         config_manager.get_export_dir_readonly) = previous


class _WindowsJob:
    """Owned process-tree memory/count limits; no ambient process is touched."""

    def __init__(self):
        self.handle = None
        self._stop_lock = threading.RLock()
        self._members = {}
        self._cleanup_failed = False
        if os.name != "nt":
            raise JobRuntimeError("resources")
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
            "SetInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
            "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            "QueryInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p], wintypes.BOOL),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
            "GetCurrentProcess": ([], wintypes.HANDLE),
            "DuplicateHandle": ([wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.BOOL),
            "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            "IsProcessInJob": ([wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)], wintypes.BOOL),
            "WaitForSingleObject": ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = args, result
        class Basic(ctypes.Structure):
            _fields_ = [("user", ctypes.c_int64), ("job_user", ctypes.c_int64),
                        ("flags", wintypes.DWORD), ("minimum", ctypes.c_size_t),
                        ("maximum", ctypes.c_size_t), ("processes", wintypes.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                        ("scheduling", wintypes.DWORD)]
        class Counters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in
                        ("read", "write", "other", "read_bytes", "write_bytes", "other_bytes")]
        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", Counters), ("process_memory", ctypes.c_size_t),
                        ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t),
                        ("peak_job", ctypes.c_size_t)]
        handle = self.kernel.CreateJobObjectW(None, None)
        if not handle:
            raise JobRuntimeError("resources")
        self.handle = handle
        limits = Extended()
        limits.basic.flags = 0x2000 | 0x100 | 0x200 | 0x8
        limits.basic.processes = MAX_PROCESSES
        limits.process_memory = PROCESS_MEMORY_BYTES
        limits.job_memory = JOB_MEMORY_BYTES
        if not self.kernel.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.kernel.CloseHandle(handle)
            self.handle = None
            raise JobRuntimeError("resources")

    def assign(self, process):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise JobRuntimeError("resources")
        # Keep an owned synchronization handle even if the worker exits before
        # the final Job accounting query reports zero active processes.
        current, held = self.kernel.GetCurrentProcess(), wintypes.HANDLE()
        if not self.kernel.DuplicateHandle(current, int(process._handle), current,
                ctypes.byref(held), 0, False, 2):
            self._cleanup_failed = True
            raise JobRuntimeError("resources")
        self._members[process.pid] = held.value

    def resume(self, process):
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        if ntdll.NtResumeProcess(int(process._handle)) != 0:
            raise JobRuntimeError("start")

    def _capture_members(self):
        """Hold only verified members before stopping this owned Job.

        This also runs in the watchdog, before termination makes the Job's
        active-process list empty. No PID is ever individually terminated.
        """
        class Members(ctypes.Structure):
            _fields_ = [("assigned", wintypes.DWORD), ("listed", wintypes.DWORD),
                        ("pids", ctypes.c_size_t * MAX_PROCESSES)]
        members = Members()
        if (not self.kernel.QueryInformationJobObject(self.handle, 3, ctypes.byref(members),
                ctypes.sizeof(members), None) or members.assigned != members.listed
                or members.listed > MAX_PROCESSES):
            self._cleanup_failed = True
            return
        for pid in members.pids[:members.listed]:
            if pid in self._members:
                continue
            held = self.kernel.OpenProcess(0x100000 | 0x1000, False, pid)
            if not held:
                self._cleanup_failed = True
                continue
            belongs = wintypes.BOOL()
            if (not self.kernel.IsProcessInJob(held, self.handle, ctypes.byref(belongs))
                    or not belongs.value):
                self._cleanup_failed = True
                self.kernel.CloseHandle(held)
                continue
            self._members[int(pid)] = held

    def terminate(self):
        with self._stop_lock:
            if self.handle is not None:
                try:
                    self._capture_members()
                except Exception:
                    self._cleanup_failed = True
                if not self.kernel.TerminateJobObject(self.handle, 1):
                    self._cleanup_failed = True

    def stop(self, deadline):
        if self.handle is None:
            return True
        class Account(ctypes.Structure):
            _fields_ = [(name, ctypes.c_int64) for name in
                        ("user", "kernel", "period_user", "period_kernel")] + [
                (name, wintypes.DWORD) for name in ("faults", "total", "active", "terminated")]
        self.terminate()
        # Job accounting can reach active==0 before process handles signal.
        # Keep the original cleanup deadline and quarantine on uncertainty.
        for held in tuple(self._members.values()):
            remaining = max(0, int((deadline - time.monotonic()) * 1000))
            if self.kernel.WaitForSingleObject(held, remaining) != 0:
                return False
        if self._cleanup_failed:
            return False
        while True:
            account = Account()
            if not self.kernel.QueryInformationJobObject(self.handle, 1, ctypes.byref(account), ctypes.sizeof(account), None):
                return False
            if account.active == 0:
                for pid, held in tuple(self._members.items()):
                    if not self.kernel.CloseHandle(held):
                        return False
                    del self._members[pid]
                if not self.kernel.CloseHandle(self.handle):
                    return False
                self.handle = None
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(.01)


def _environment():
    allowed = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "APPDATA",
               "LOCALAPPDATA", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "PROGRAMDATA",
               "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES",
               "COMMONPROGRAMFILES(X86)", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"}
    result = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    if os.environ.get("FMJJ_DOLT_CONFIG"):
        result["FMJJ_DOLT_CONFIG"] = os.environ["FMJJ_DOLT_CONFIG"]
    if os.environ.get("FMJJ_DOLT_CHILD") == "1":
        result["FMJJ_DOLT_CHILD"] = "1"
    result["PYTHONDONTWRITEBYTECODE"] = "1"
    return result


def _command():
    executable = str(Path(sys.executable).resolve())
    return ([executable, _FLAG] if getattr(sys, "frozen", False) else
            [executable, "-I", "-B", str(Path(__file__).resolve()), "--worker"])


def _worker_cwd():
    # Frozen modules live in the PYZ; __file__.parent is a virtual path that
    # need not exist on disk. The executable directory is the fixed app root.
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def run(operation, args=(), kwargs=None, *, data_root, expected_token,
        check, timeout=MAX_SECONDS, on_status=None, before_resume=None, is_cancelled=None):
    """Return bounded JSON only after the worker tree has fully stopped.

    Earlier owner commits may remain visible after any failure. The worker
    tree is stopped independently of status callbacks. Manager checks or OS
    launch calls that block can delay the supervisor's own return; this is not
    an arbitrary Python-thread kill or a filesystem sandbox.
    """
    if (not callable(check) or (on_status is not None and not callable(on_status))
            or (before_resume is not None and not callable(before_resume))
            or (is_cancelled is not None and (
                operation not in (_BODY_OPERATIONS | _JOB_OPERATIONS | _HISTORY_OPERATIONS)
                or not callable(is_cancelled)))):
        raise JobRuntimeError("input")
    if type(args) not in (list, tuple):
        raise JobRuntimeError("input")
    request = _request({"schema":1, "operation":operation, "args":list(args),
        "kwargs":{} if kwargs is None else kwargs, "data_root":str(data_root),
        "expected_token":expected_token, "timeout":timeout})
    return _run_request(request, check=check, on_status=on_status, before_resume=before_resume,
                        is_cancelled=is_cancelled)


def run_local(request, *, check, on_status=None):
    """Run a fixed read-only operation without importing online identity.

    Both permission tags share the same native slots, Job, IPC, watchdog and
    cleanup. Local requests never select an account or accept a root override.
    An active online scope cannot open a fresh local budget.
    """
    from toolbox.tcdoc import local_access
    if (_IS_WORKER or not callable(check)
            or on_status is not None and not callable(on_status)):
        raise local_access.LocalAccessError("input")
    module = sys.modules.get("toolbox.tcdoc.http_api")
    identity = getattr(module, "_JOB_IDENTITY", None)
    if identity is not None and identity.get() is not None:
        raise local_access.LocalAccessError("input")
    request = local_access.validate_request(request)
    caller = _CALLER_CHECKPOINT.get()
    def checkpoint():
        if caller is not None:
            caller()
        check()
    try:
        return _run_request(request, check=checkpoint, on_status=on_status)
    except JobRuntimeError as exc:
        reason = {"start": "unavailable", "cleanup": "resources"}.get(exc.reason, exc.reason)
        raise local_access.LocalAccessError(reason) from None


def _native_result(request, result):
    if request["schema"] == 2:
        from toolbox.tcdoc import local_access
        return local_access.validate_result(request, result)
    return _archive_result(request, result)


def _run_request(request, *, check, on_status=None, before_resume=None, is_cancelled=None):
    """One native lifecycle for already validated permission envelopes."""
    timeout = request["timeout"]
    encoded = _encode(request)
    body = request["operation"] in _BODY_OPERATIONS
    collection = request["schema"] == 1 and _task_collection(request)
    last_task_status = None
    stopped = False
    if body and len(encoded) > 16384:
        raise JobRuntimeError("input")
    deadline = time.monotonic() + timeout
    cancel_requested, finish_input = threading.Event(), threading.Event()
    watchdog_wakeup, cancel_timed_out = threading.Event(), threading.Event()
    cancel_deadline = [None]
    resumed = False
    def poll_cancel():
        if is_cancelled is None or cancel_requested.is_set():
            return
        value = is_cancelled()
        if type(value) is not bool:
            raise JobRuntimeError("input")
        if value:
            # 任务测试等待当前写入、读回和清理结束，不用正文预览的短时强制停止。
            if not collection:
                from toolbox.tcdoc.body_preview import CANCEL_SECONDS
                cancel_deadline[0] = min(deadline, time.monotonic() + CANCEL_SECONDS)
            cancel_requested.set()
            watchdog_wakeup.set()
    def checkpoint():
        if time.monotonic() >= deadline:
            raise JobRuntimeError("timeout")
        check()
        poll_cancel()
        if time.monotonic() >= deadline:
            raise JobRuntimeError("timeout")
        if cancel_timed_out.is_set() or (cancel_deadline[0] is not None
                and time.monotonic() >= cancel_deadline[0]):
            if request["operation"] in _BODY_OPERATIONS:
                raise _BodyCancelDeadline()
            raise JobCancelled() from None
    checkpoint()
    if cancel_requested.is_set():
        if not body:
            raise JobCancelled()
        from toolbox.tcdoc.body_preview import cancelled_result
        check()
        return cancelled_result(request["kwargs"]["doc"], known=True)
    if not _SLOTS.acquire(blocking=False):
        raise JobRuntimeError("busy")
    process = job = delivery = None
    threads, output = [], bytearray()
    done, fault, overflow = threading.Event(), threading.Event(), threading.Event()
    stop_watchdog, timed_out = threading.Event(), threading.Event()
    watchdog = None
    def enforce_deadline():
        # A slow status callback or manager read must not postpone stopping the
        # owned worker tree. The supervisor still verifies full cleanup below.
        while not stop_watchdog.is_set():
            until = min(deadline, cancel_deadline[0]) if cancel_deadline[0] is not None else deadline
            watchdog_wakeup.wait(max(0, until - time.monotonic()))
            watchdog_wakeup.clear()
            if stop_watchdog.is_set():
                return
            if time.monotonic() >= until:
                if until < deadline:
                    cancel_timed_out.set()
                else:
                    timed_out.set()
                job.terminate()
                return
    def read_output():
        try:
            while True:
                chunk = process.stdout.read(65536)
                if not chunk:
                    break
                if len(chunk) > MAX_IPC_BYTES - len(output):
                    overflow.set()
                    break
                output.extend(chunk)
        except (OSError, ValueError):
            fault.set()
        finally:
            done.set()
    def write_input():
        try:
            view = memoryview(encoded)
            while view:
                count = process.stdin.write(view[:65536])
                if not count:
                    raise OSError()
                view = view[count:]
            if body or collection:
                while not finish_input.is_set():
                    if cancel_requested.wait(.01):
                        if not finish_input.is_set():
                            if process.stdin.write(b"C") != 1:
                                raise OSError()
                            process.stdin.flush()
                        break
            process.stdin.close()
        except (OSError, ValueError):
            fault.set()
    result = None
    try:
        delivery = _StatusDelivery(on_status)
        job = _WindowsJob()
        checkpoint()
        try:
            env = _environment()
            if collection and task_log_id():
                # 只传本轮生成的短编号，不继承宿主同名变量，不改变全局环境。
                env[_TASK_LOG_ENV] = task_log_id()
            process = subprocess.Popen(_command(), shell=False, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                cwd=str(_worker_cwd()), env=env,
                creationflags=subprocess.CREATE_NO_WINDOW | 0x00000004)
        except (OSError, ValueError):
            raise JobRuntimeError("start") from None
        # Attach the still-suspended process before a manager check can block.
        # If launch itself consumed the deadline, business code never resumes.
        job.assign(process)
        watchdog = threading.Thread(target=enforce_deadline, daemon=True)
        watchdog.start()
        checkpoint()
        if cancel_requested.is_set():
            raise _BodyCancelDeadline()
        # Budget ownership moves exactly once, after validation/assignment and
        # before any business code runs. It is not released after resume fails.
        if before_resume is not None:
            before_resume()
            checkpoint()
            if cancel_requested.is_set():
                raise _BodyCancelDeadline()
        try:
            job.resume(process)
            resumed = True
        except JobRuntimeError:
            if timed_out.is_set() or time.monotonic() >= deadline:
                raise JobRuntimeError("timeout") from None
            raise
        for target in (read_output, write_input):
            thread = threading.Thread(target=target, daemon=True)
            threads.append(thread)
            thread.start()
        consumed = statuses = status_bytes = 0
        seen_result = False
        while True:
            checkpoint()
            # 先确认管道是否读完，再解析本轮数据。若末帧在解析期间才到达，
            # 下一轮必须先处理它，不能因子进程已退出就判定结果缺失。
            output_complete = done.is_set()
            if timed_out.is_set():
                raise JobRuntimeError("timeout")
            if fault.is_set() or overflow.is_set():
                raise _fail(request, "protocol",
                            "transport fault=%d overflow=%d bytes=%d"
                            % (fault.is_set(), overflow.is_set(), len(output)))
            if delivery.failed.is_set():
                raise JobRuntimeError("operation")
            while len(output) - consumed >= 4:
                length = struct.unpack(">I", output[consumed:consumed + 4])[0]
                if not 0 < length <= MAX_IPC_BYTES - 4:
                    raise _fail(request, "protocol", "frame length=%d" % length)
                if len(output) - consumed - 4 < length:
                    break
                raw_frame = bytes(output[consumed + 4:consumed + 4 + length])
                if body:
                    from toolbox.tcdoc import body_preview
                    if length + 4 > body_preview.MAX_RESULT_BYTES:
                        raise JobRuntimeError('protocol')
                    try:
                        body_preview.json_preflight(raw_frame.decode('utf-8'),
                            maximum=body_preview.MAX_RESULT_BYTES)
                    except (ValueError, UnicodeError, RecursionError, OverflowError):
                        raise JobRuntimeError('protocol') from None
                frame = _decode(raw_frame)
                consumed += length + 4
                if type(frame) is not dict or seen_result:
                    raise _fail(request, "protocol",
                                "frame shape duplicate=%d" % seen_result)
                if frame.get("type") == "status":
                    statuses += 1
                    if (set(frame) != {"type", "text"} or type(frame["text"]) is not str
                            or len(frame["text"].encode("utf-8")) > MAX_STATUS_BYTES
                            or statuses > MAX_STATUS_COUNT):
                        raise _fail(request, "protocol",
                                    "status frame count=%d" % statuses)
                    if body:
                        status_bytes += length + 4
                        from toolbox.tcdoc import body_preview
                        if (len(frame["text"]) > 1024 or len(frame["text"].encode("utf-8")) > 1024
                                or statuses > 512 or status_bytes > body_preview.MAX_STATUS_ENCODED):
                            raise JobRuntimeError("protocol")
                    if collection:
                        from toolbox.tcdoc.task_progress import decode
                        try:
                            decode(frame["text"])
                        except ValueError:
                            raise _fail(request, "protocol", "invalid task progress count=%d" % statuses) from None
                        last_task_status = frame["text"]
                    delivery.send(frame["text"])
                    checkpoint()
                elif (collection and cancel_requested.is_set()
                      and frame == {"type": "cancelled"}):
                    seen_result = stopped = True
                    finish_input.set()
                elif frame.get("type") == "result":
                    seen_result = True
                    if type(frame.get("ok")) is not bool:
                        raise _fail(request, "protocol", "result ok flag")
                    if frame["ok"]:
                        if set(frame) != {"type", "ok", "result"}:
                            raise _fail(request, "protocol", "result payload shape")
                        try:
                            result = _native_result(request, frame["result"])
                        except JobRuntimeError as exc:
                            _diagnose(request, "result rejected reason=%s" % exc.reason)
                            raise
                        if body or collection:
                            finish_input.set()
                    else:
                        if request["schema"] == 2:
                            from toolbox.tcdoc import local_access
                            if (set(frame) != {"type", "ok", "reason"}
                                    or type(frame["reason"]) is not str
                                    or frame["reason"] not in local_access._ERRORS):
                                raise JobRuntimeError("protocol")
                            raise local_access.LocalAccessError(frame["reason"])
                        if (set(frame) != {"type", "ok", "reason"}
                                or type(frame["reason"]) is not str
                                or frame["reason"] not in _REASONS):
                            raise JobRuntimeError("protocol")
                        raise JobRuntimeError(frame["reason"])
                else:
                    raise _fail(request, "protocol", "unknown frame type")
            checkpoint()
            if output_complete and process.poll() is not None:
                if not seen_result or consumed != len(output) or process.returncode != 0:
                    raise _fail(request, "protocol",
                                "worker ended result=%d consumed=%d output=%d code=%s"
                                % (seen_result, consumed, len(output), process.returncode))
                checkpoint()
                break
            time.sleep(.01)
        delivery.finish(checkpoint)
    except JobRuntimeError as exc:
        # 即使没有界面回调，超时也能保留本轮最后一条已校验的任务进度。
        if collection and exc.reason == "timeout":
            exc.task_status = last_task_status
        raise
    except _BodyCancelDeadline:
        if not body:
            raise JobCancelled() from None
        from toolbox.tcdoc.body_preview import cancelled_result
        result = cancelled_result(request["kwargs"]["doc"], known=not resumed)
    finally:
        until, cleaned = time.monotonic() + CLEANUP_SECONDS, True
        try:
            if delivery is not None:
                delivery.close()
            finish_input.set()
            stop_watchdog.set()
            watchdog_wakeup.set()
            if watchdog is not None:
                watchdog.join(max(0, until - time.monotonic()))
                cleaned = not watchdog.is_alive()
            if job is not None:
                cleaned = job.stop(until) and cleaned
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=max(.01, until - time.monotonic()))
                for thread in threads:
                    thread.join(max(0, until - time.monotonic()))
                cleaned = cleaned and not any(thread.is_alive() for thread in threads)
                if cleaned:
                    for stream in (process.stdin, process.stdout):
                        if stream is not None:
                            stream.close()
        except Exception:
            cleaned = False
        if cleaned:
            _SLOTS.release()
        else:
            _QUARANTINED.append((process, job, threads, watchdog))
            raise JobRuntimeError("cleanup") from None
    check()
    if stopped:
        raise JobCancelled()
    if body and cancel_requested.is_set():
        from toolbox.tcdoc.body_preview import as_cancelled
        result = as_cancelled(request["kwargs"]["doc"], result)
    return result


def _read_exact(stream, count):
    data = bytearray()
    while len(data) < count:
        chunk = stream.read(min(65536, count - len(data)))
        if not chunk:
            raise JobRuntimeError("protocol")
        data.extend(chunk)
    return bytes(data)


def _private_pipes():
    """Reconstruct inherited pipes for windowed frozen executables."""
    if os.name != "nt":
        raise JobRuntimeError("resources")
    import msvcrt
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes, kernel.GetStdHandle.restype = [wintypes.DWORD], wintypes.HANDLE
    kernel.GetFileType.argtypes, kernel.GetFileType.restype = [wintypes.HANDLE], wintypes.DWORD
    kernel.GetCurrentProcess.argtypes, kernel.GetCurrentProcess.restype = [], wintypes.HANDLE
    kernel.DuplicateHandle.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
        ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.DuplicateHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
    handles, reserved, streams = [], [], []
    try:
        # Preserve both OS handles before allocating CRT descriptors: opening
        # fd 0 in a windowed executable can otherwise alter the other handle.
        for number in (-10, -11):
            handle = kernel.GetStdHandle(number & 0xffffffff)
            if not handle or handle == ctypes.c_void_p(-1).value or kernel.GetFileType(handle) != 3:
                raise JobRuntimeError("protocol")
            current, duplicate = kernel.GetCurrentProcess(), wintypes.HANDLE()
            if not kernel.DuplicateHandle(current, handle, current, ctypes.byref(duplicate), 0, False, 2):
                raise JobRuntimeError("protocol")
            handles.append(duplicate.value)
        for _ in range(3):
            reserved.append(os.open(os.devnull, os.O_RDWR | os.O_BINARY | os.O_NOINHERIT))
        for index, mode in enumerate(("rb", "wb")):
            flags = (os.O_RDONLY if mode == "rb" else os.O_WRONLY) | os.O_BINARY | os.O_NOINHERIT
            descriptor = msvcrt.open_osfhandle(handles[index], flags)
            handles[index] = None
            try:
                streams.append(os.fdopen(descriptor, mode, buffering=0))
            except BaseException:
                os.close(descriptor)
                raise
        return streams[0], streams[1]
    except BaseException:
        for stream in streams:
            stream.close()
        raise
    finally:
        for handle in handles:
            if handle is not None:
                kernel.CloseHandle(handle)
        for descriptor in reserved:
            if descriptor > 2:
                os.close(descriptor)


def _isolate_standard_streams():
    """只让私有副本读写协议。原生库初始化不能再碰正在等取消指令的输入管道。"""
    import msvcrt
    with open(os.devnull, "rb") as empty:
        os.dup2(empty.fileno(), 0)
    with open(os.devnull, "w", encoding="utf-8") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.SetStdHandle.argtypes = [wintypes.DWORD, wintypes.HANDLE]
    kernel.SetStdHandle.restype = wintypes.BOOL
    for number, descriptor in ((-10, 0), (-11, 1), (-12, 2)):
        if not kernel.SetStdHandle(number & 0xffffffff, msvcrt.get_osfhandle(descriptor)):
            raise JobRuntimeError("protocol")
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
    sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _dispatch(request, on_status, *, cancel=None):
    operation = request["operation"]
    principal_operations = (_HISTORY_OPERATIONS | _WEB_ARCHIVE_OPERATIONS | _READ_OPERATIONS
                            | _METRICS_READ_OPERATIONS | _METRICS_WRITE_OPERATIONS | {"collect_all"})
    if operation in principal_operations:
        from toolbox.tcdoc import http_api
        original_scope = http_api._JOB_IDENTITY.get()
        if type(original_scope) is not http_api.JobIdentityScope:
            raise JobRuntimeError("session")
    if operation in _JOB_OPERATIONS:
        from toolbox.tcdoc import job
        function = {"collect_all":job.collect_all, "sync_tables":job.sync_tables,
            "run_scheduled":job._run_scheduled}[operation]
    elif operation in _HISTORY_OPERATIONS:
        from toolbox.tcdoc import history
        function = {"history_revisions":history.fetch_revisions,
                    "history_members":history.fetch_members}[operation]
    elif operation == "web_revisions":
        from toolbox.webui_tcdoc_revisions import fetch
        function = fetch
    elif operation == "web_members":
        from toolbox.webui_tcdoc_maintenance import collect_members
        function = collect_members
    elif operation == "browser_probe":
        from toolbox.tcdoc.collector import probe
        function = probe
    elif operation == "images_download":
        from toolbox.tcdoc.images import download_doc
        function = download_doc
    elif operation in _BODY_OPERATIONS:
        from toolbox.tcdoc.body_preview import _owned
        function = _owned
    elif operation in _READ_OPERATIONS:
        from toolbox.tcdoc.history_reader import _read_owned
        function = _read_owned
    elif operation in _METRICS_READ_OPERATIONS:
        from toolbox.tcdoc.metrics_reader import _owned
        function = _owned
    elif operation == "metrics_rebuild":
        from toolbox.tcdoc.metrics_reader import _rebuild_owned
        function = _rebuild_owned
    else:
        raise JobRuntimeError("input")
    kwargs = dict(request["kwargs"])
    if operation in _BODY_OPERATIONS:
        kwargs["is_cancelled"] = _BODY_CANCEL.get()
    if operation in _METRICS_READ_OPERATIONS:
        kwargs = {"operation": operation, "options": kwargs}
    if operation in _READ_OPERATIONS:
        kwargs["source"] = "revisions" if operation == "read_revisions" else "members"
    if operation in _IMAGE_OPERATIONS and kwargs["tab_ids"] is not None:
        kwargs["tab_ids"] = set(kwargs["tab_ids"])
    if _task_collection(request):
        kwargs["cancel"] = cancel
    if operation != "run_scheduled" or _task_collection(request):
        kwargs["on_status"] = on_status
    result = function(*request["args"], **kwargs)
    if operation == "collect_all":
        from toolbox.tcdoc import metrics_generations as metrics_owner
        if type(result) is not list or len(result) != len(request["kwargs"]["docs"]):
            raise JobRuntimeError("protocol")
        plain = []
        for item in result:
            if type(item) is not metrics_owner._Receipt:
                raise JobRuntimeError("protocol")
            metrics_owner.check_result(item)
            value = dict(item)
            for name in ("db", "json", "report"):
                value[name] = str(value[name])
            plain.append(value)
        result = plain
    elif operation in _JOB_OPERATIONS and operation != "run_scheduled":
        # sync_tables carries its local capture ticket in a private dict
        # subclass. Tickets stay in the worker; the public return is plain DTO.
        if type(result) is not list or any(type(item) not in (dict, job._TableCapture)
                                           for item in result):
            raise JobRuntimeError("protocol")
        result = [dict(item) for item in result]
        if operation == "sync_tables":
            result = _sync_tables_summary(result)
    elif operation in _HISTORY_OPERATIONS:
        if type(result) is not history._Receipt:
            raise JobRuntimeError("protocol")
        history.check_result(result)
        result = dict(result)
        for name in ("db", "json", "excel"):
            if isinstance(result.get(name), Path):
                result[name] = str(result[name])
    result = _archive_result(request, result)
    # 本机库读取（legacy-unbound）不绑定账号：结果自带本机读取代次，既没有
    # 账户分区路径，也不需要可信主体证明。账户代次结果仍逐项要求 principal。
    local_unbound = (operation in (_READ_OPERATIONS | _METRICS_READ_OPERATIONS
                                   | _HISTORY_OPERATIONS)
                     and type(result) is dict
                     and result.get("storage_mode") == "legacy-unbound")
    if operation in principal_operations and not local_unbound:
        if http_api._JOB_IDENTITY.get() is not original_scope:
            raise JobRuntimeError("identity")
        account = original_scope.require_principal()
        if operation in _HISTORY_OPERATIONS:
            partition = Path(result["db"]).relative_to(Path(request["data_root"])).parts[1]
        elif operation in _WEB_ARCHIVE_OPERATIONS:
            partition = result["artifacts"]["json"]["path"].split("/")[1]
        elif operation == "collect_all":
            partitions = {Path(item["db"]).relative_to(Path(request["data_root"])).parts[1] for item in result}
            if partitions and partitions != {account}:
                raise JobRuntimeError("principal")
            partition = account
        elif operation == "metrics_rebuild":
            partitions = {item["report"]["path"].split("/")[1] for item in result["results"] if item["status"] == "success"}
            if partitions and partitions != {account}:
                raise JobRuntimeError("principal")
            partition = account
        else:
            partition = account
        if (type(account) is not str or re.fullmatch(r"account-[0-9a-f]{64}", account) is None
                or account != partition):
            raise JobRuntimeError("principal")
        original_scope.check()
    return result


def worker_main() -> int:
    """Private fixed-operation worker; accepts a single bounded anonymous pipe."""
    global _IS_WORKER, _WORKER_MODE
    _IS_WORKER = True
    _WORKER_MODE = "starting"
    try:
        source, destination = _private_pipes()
        _isolate_standard_streams()
    except BaseException:
        return 1
    # File execution under -I never imports from cwd or user site. The only
    # inserted package root is computed from this trusted program source.
    package_root = str(Path(__file__).resolve().parents[2])
    if package_root not in sys.path:
        sys.path.insert(0, package_root)
    # Imported business entry points see the same worker flag as __main__.
    sys.modules["toolbox.tcdoc.job_runtime"] = sys.modules[__name__]
    from contextlib import redirect_stdout
    sent = 0
    lock = threading.Lock()
    def send(value):
        nonlocal sent
        encoded = _encode(value)
        with lock:
            if sent + len(encoded) > MAX_IPC_BYTES:
                raise JobRuntimeError("protocol")
            pending = memoryview(encoded)
            while pending:
                written = destination.write(pending)
                if type(written) is not int or not 0 < written <= len(pending):
                    raise JobRuntimeError("protocol")
                pending = pending[written:]
            destination.flush()
            sent += len(encoded)
    status_count = 0
    status_failed = False
    status_lock = threading.Lock()
    body_control_failed, body_control_done = threading.Event(), threading.Event()
    body_control_finished = threading.Event()
    body_mode = False
    body_status_bytes = 0
    def status(value):
        nonlocal status_count, status_failed, body_status_bytes
        try:
            with status_lock:
                if body_mode:
                    if body_control_failed.is_set() or type(value) is not str or len(value) > 1024:
                        raise JobRuntimeError("protocol")
                    encoded_status = _encode({"type": "status", "text": value})
                    body_status_bytes += len(encoded_status)
                    from toolbox.tcdoc.body_preview import MAX_STATUS_ENCODED
                    if (len(value.encode("utf-8")) > 1024 or status_count >= 512
                            or body_status_bytes > MAX_STATUS_ENCODED):
                        raise JobRuntimeError("protocol")
                if (type(value) is not str or len(value.encode("utf-8")) > MAX_STATUS_BYTES
                        or status_count >= MAX_STATUS_COUNT):
                    raise JobRuntimeError("protocol")
                status_count += 1
            send({"type":"status", "text":value})
        except BaseException:
            # Some legacy progress emitters swallow callback errors. A failed
            # channel remains failed even if business code later returns.
            status_failed = True
            raise
    reason, local_mode, request = "operation", False, None
    try:
        length = struct.unpack(">I", _read_exact(source, 4))[0]
        if not 0 < length <= MAX_IPC_BYTES - 4:
            raise JobRuntimeError("protocol")
        value = _decode(_read_exact(source, length))
        local_mode = type(value) is dict and value.get("schema") == 2
        if local_mode:
            from toolbox.tcdoc import local_access
            request = local_access.validate_request(value)
        else:
            request = _request(value)
        body_mode = not local_mode and request["operation"] in _BODY_OPERATIONS
        collection = not local_mode and _task_collection(request)
        cancelled = None
        if body_mode or collection:
            if body_mode and length + 4 > 16384:
                raise JobRuntimeError("input")
            body_cancelled = threading.Event()
            def control():
                try:
                    marker = source.read(1)
                    if marker == b"C":
                        body_cancelled.set()
                        if source.read(1):
                            body_control_failed.set()
                    elif marker or not body_control_done.is_set():
                        body_control_failed.set()
                except BaseException:
                    body_control_failed.set()
                finally:
                    body_control_finished.set()
            def cancelled():
                if body_control_failed.is_set():
                    raise JobRuntimeError("protocol")
                return body_cancelled.is_set()
            if body_mode:
                _BODY_CANCEL.set(cancelled)
                _BODY_ROOT.set(request["data_root"])
            threading.Thread(target=control, daemon=True, name="tcdoc-control").start()
        elif source.read(1):
            raise JobRuntimeError("protocol")
        with open(os.devnull, "w", encoding="utf-8") as quiet, redirect_stdout(quiet):
            if local_mode:
                _WORKER_MODE = "local"
                result = local_access.execute(request)
                if status_failed:
                    raise JobRuntimeError("protocol")
                result = local_access.validate_result(request, result)
                send({"type":"result", "ok":True, "result":result})
                return 0
            _WORKER_MODE = "online"
            from toolbox.tcdoc import config, http_api
            with http_api.job_identity_scope() as scope:
                scope.verify_token(request["expected_token"])
                with _configured_root(_data_root(request["data_root"])):
                    try:
                        run_id = os.environ.get(_TASK_LOG_ENV, "") if collection else ""
                        with bind_task_log(run_id):
                            result = _dispatch(request, status, cancel=cancelled if collection else None)
                        frame = {"type": "result", "ok": True, "result": result}
                    except JobCancelled:
                        if not collection or not cancelled():
                            raise JobRuntimeError("protocol") from None
                        frame = {"type": "cancelled"}
                    if status_failed or body_control_failed.is_set():
                        raise JobRuntimeError("protocol")
                    scope.check()
                scope.verify_token(request["expected_token"])
                body_control_done.set()
                send(frame)
                if body_mode or collection:
                    # Parent closes stdin after seeing this result. Confirm
                    # EOF and every trailing control byte before exit code 0;
                    # a delayed reader cannot publish an unchecked success.
                    while not body_control_finished.wait(.01):
                        scope.check()
                    if body_control_failed.is_set():
                        return 1
                    scope.check()
        return 0
    except BaseException as exc:
        body_control_done.set()
        if body_mode:
            _diagnose(request, _body_failure_detail(exc))
        elif (not local_mode and type(request) is dict
              and request.get('operation') in {'sync_tables', 'run_scheduled'}):
            _diagnose(request, _sync_failure_detail(exc))
        if local_mode:
            # Do not import auth, self or resource owners just to classify a
            # local read error. Arbitrary exception text never crosses IPC.
            local_module = sys.modules.get("toolbox.tcdoc.local_access")
            local_error = getattr(local_module, "LocalAccessError", ())
            local_reasons = getattr(local_module, "_ERRORS", {})
            if isinstance(exc, local_error):
                reason = exc.reason
            elif isinstance(exc, JobRuntimeError):
                reason = {"start": "unavailable", "cleanup": "resources"}.get(exc.reason, exc.reason)
                if reason not in local_reasons:
                    reason = "operation"
        elif isinstance(exc, JobRuntimeError):
            reason = exc.reason
        else:
            # Deliberately avoid importing application modules just to classify
            # malformed input, and never serialize arbitrary exception text.
            from toolbox.tcdoc import http_api, resource_guard, storage_guard
            if isinstance(exc, http_api.SessionStopped):
                reason = http_api.session_reason(exc)
            elif isinstance(exc, resource_guard.ResourceLimitError):
                reason = "quota"
            elif isinstance(exc, storage_guard.StorageBusyError):
                reason = "busy"
        try:
            send({"type":"result", "ok":False, "reason":reason})
        except BaseException:
            return 1
        return 0


if __name__ == "__main__":
    sys.exit(worker_main() if sys.argv[1:] == ["--worker"] else 1)
