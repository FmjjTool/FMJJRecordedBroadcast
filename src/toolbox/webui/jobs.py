"""WebUI 后台任务（Qt-free）：线程执行、进度、日志与结果文件下载。"""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import stat
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from toolbox.webui.errors import ApiError

_log = logging.getLogger(__name__)
_MAX_ACTIVE_JOBS = 4
_MAX_RETAINED_JOBS = 128
_MAX_JOB_FILES = 128
_MAX_LOG_LINE = 2000
_MAX_JOB_RESULT_BYTES = 1024 * 1024
_MAX_JOB_RESULT_NODES = 20000
_MAX_JOB_RESULT_DEPTH = 32
_ACTIVE = frozenset(("queued", "running"))


def _artifact_path(path: str | Path, workspace: Path) -> Path:
    """Reject escaped, linked or non-regular task artifacts at each access."""
    base = Path(os.path.abspath(workspace))
    target = Path(os.path.abspath(path))
    try:
        relative = target.relative_to(base)
    except ValueError as exc:
        raise ValueError("任务产物必须位于任务目录内") from exc
    if not relative.parts:
        raise ValueError("任务产物不是普通文件")
    current = base
    for index, part in enumerate((None, *relative.parts)):
        if part is not None:
            current = current / part
        info = current.lstat()
        if (stat.S_ISLNK(info.st_mode) or
                getattr(info, "st_file_attributes", 0) &
                getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise ValueError("任务产物不允许链接")
        if index == len(relative.parts):
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("任务产物不是独立普通文件")
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError("任务目录无效")
    return target


class JobCancelled(Exception):
    """任务主动取消：由任务函数在检查取消标记后抛出。"""


class JobResultError(ValueError):
    """任务结果不满足有界 JSON 契约；不携带原始结果。"""


def _copy_result(value: dict | None) -> dict | None:
    """Bound work before serialization and detach all mutable result data."""
    if value is None:
        return None
    if type(value) is not dict:
        raise JobResultError("任务结果格式或资源限制校验失败")
    nodes = 0
    raw_bytes = 0
    active: set[int] = set()

    def reject() -> None:
        raise JobResultError("任务结果格式或资源限制校验失败")

    def charge(size: int) -> None:
        nonlocal raw_bytes
        raw_bytes += size
        if raw_bytes > _MAX_JOB_RESULT_BYTES:
            reject()

    def visit(item, depth: int):
        nonlocal nodes
        nodes += 1
        if nodes > _MAX_JOB_RESULT_NODES or depth > _MAX_JOB_RESULT_DEPTH:
            reject()
        kind = type(item)
        if kind is str:
            # UTF-8 uses at least one byte per code point. Check before encoding.
            if len(item) > _MAX_JOB_RESULT_BYTES - raw_bytes:
                reject()
            charge(len(item.encode("utf-8")))
            return item
        if item is None or kind is bool:
            charge(4 if item is None or item is True else 5)
            return item
        if kind is int:
            if item.bit_length() > 4096:
                reject()
            charge(len(str(item)))
            return item
        if kind is float:
            if not math.isfinite(item):
                reject()
            charge(len(str(item)))
            return item
        if kind is not dict and kind is not list:
            reject()
        identity = id(item)
        if identity in active:
            reject()
        minimum_nodes = len(item) * (2 if kind is dict else 1)
        if minimum_nodes > _MAX_JOB_RESULT_NODES - nodes:
            reject()
        charge(2)
        active.add(identity)
        try:
            if kind is list:
                return [visit(child, depth + 1) for child in item]
            copied = {}
            for key, child in item.items():
                if type(key) is not str:
                    reject()
                copied[visit(key, depth + 1)] = visit(child, depth + 1)
            return copied
        finally:
            active.remove(identity)

    try:
        # Serialize the bounded private copy, never a producer's mutable object.
        copied = visit(value, 1)
        encoded = json.dumps(copied, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode("utf-8")) > _MAX_JOB_RESULT_BYTES:
            reject()
        return copied
    except (ValueError, TypeError, OverflowError, RuntimeError):
        raise JobResultError("任务结果格式或资源限制校验失败") from None


@dataclass
class Job:
    id: str
    kind: str
    workspace: Path
    status: str = "queued"
    message: str = "排队中"
    progress: float | None = None
    result: dict | None = None
    error: str = ""
    logs: list[str] = field(default_factory=list)
    files: list[Path] = field(default_factory=list)
    created: float = field(default_factory=time.time)
    cancel_requested: bool = False
    _result_rejected: bool = field(default=False, init=False, repr=False)

    def __setattr__(self, name, value) -> None:
        if name == "result":
            try:
                value = _copy_result(value)
            except JobResultError:
                # Business exception wrappers must not turn a rejection into success.
                object.__setattr__(self, "_result_rejected", True)
                raise
        object.__setattr__(self, name, value)

    def _check_result(self) -> None:
        if self._result_rejected:
            raise JobResultError("任务结果格式或资源限制校验失败")
        self.result = self.result

    def log(self, text: str) -> None:
        line = str(text).strip()[:_MAX_LOG_LINE]
        if not line:
            return
        self.logs.append(line)
        if len(self.logs) > 300:
            self.logs = self.logs[-300:]
        self.message = line

    def update(self, message: str | None = None, progress: float | None = None) -> None:
        if message:
            self.log(message)
        if progress is not None:
            self.progress = max(0.0, min(1.0, float(progress)))

    def add_file(self, path: str | Path) -> None:
        if len(self.files) >= _MAX_JOB_FILES:
            raise ValueError("任务产物数量超过上限")
        target = _artifact_path(path, self.workspace)
        self.files.append(target)

    def public(self) -> dict:
        payload = {
            "id": self.id, "kind": self.kind, "status": self.status,
            "message": self.message, "progress": self.progress,
            "result": _copy_result(self.result), "error": self.error,
            "logs": self.logs[-100:], "created": self.created,
        }
        if self.status == "done" and self.files:
            payload["download"] = f"/api/jobs/{self.id}/download"
            payload["files"] = [path.name for path in self.files]
        return payload


class JobManager:
    def __init__(self):
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._root = Path(tempfile.mkdtemp(prefix="fmjj_webui_"))
        self._closed = False

    def submit(self, kind: str, fn) -> Job:
        now = time.time()
        with self._lock:
            if self._closed:
                raise ApiError("任务服务已关闭", status=503)
            self._prune_locked(now)
            if sum(job.status in _ACTIVE for job in self._jobs.values()) >= _MAX_ACTIVE_JOBS:
                raise ApiError("运行中任务过多，请稍后重试", status=429)
            while len(self._jobs) >= _MAX_RETAINED_JOBS:
                completed = [item for item in self._jobs.values()
                             if item.status not in _ACTIVE]
                if not completed:
                    raise ApiError("任务容量已满，请稍后重试", status=429)
                oldest = min(completed, key=lambda item: item.created)
                self._jobs.pop(oldest.id, None)
                shutil.rmtree(oldest.workspace, ignore_errors=True)
            job_id = uuid.uuid4().hex[:12]
            workspace = self._root / job_id
            workspace.mkdir(parents=True, exist_ok=False)
            job = Job(id=job_id, kind=kind, workspace=workspace)
            self._jobs[job_id] = job
        try:
            thread = threading.Thread(
                target=self._run, args=(job, fn), name=f"webui-job-{job_id}",
                daemon=True)
            thread.start()
        except Exception as exc:
            with self._lock:
                self._jobs.pop(job_id, None)
                remove_root = self._closed and not self._jobs
            shutil.rmtree(workspace, ignore_errors=True)
            if remove_root:
                shutil.rmtree(self._root, ignore_errors=True)
            _log.error("WebUI task start failed; error_type=%s", type(exc).__name__)
            raise ApiError("任务启动失败，请稍后重试", status=503) from None
        return job

    def _run(self, job: Job, fn) -> None:
        job.status = "running"
        job.log("开始执行")
        try:
            try:
                if job.cancel_requested:
                    raise JobCancelled()
                result = fn(job)
                if isinstance(result, dict):
                    job.result = result
            except JobCancelled:
                job._check_result()
                job.message = "已取消"
                job.log("任务已取消")
                job.status = "cancelled"
            except JobResultError:
                raise
            except Exception as exc:
                job._check_result()
                job.error = "任务执行失败，请检查输入或稍后重试"
                job.message = "失败"
                job.log(job.error)
                _log.error("WebUI task failed; error_type=%s", type(exc).__name__)
                job.status = "error"
            else:
                # Also recheck receipts assigned and then mutated by the worker.
                job._check_result()
                job.progress = 1.0
                job.message = "已完成"
                job.status = "done"
        except JobResultError:
            job.result = None
            job.error = "任务结果校验失败；操作可能已执行，请先核对状态"
            job.message = "失败"
            job.log(job.error)
            _log.error("WebUI task result rejected; error_type=JobResultError")
            job.status = "error"
        finally:
            with self._lock:
                closed = self._closed
                if closed:
                    self._jobs.pop(job.id, None)
                remove_root = closed and not self._jobs
            if closed:
                shutil.rmtree(job.workspace, ignore_errors=True)
            if remove_root:
                shutil.rmtree(self._root, ignore_errors=True)

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(str(job_id))
        if job is not None:
            return job
        return None

    def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None or job.status not in ("queued", "running"):
            return False
        job.cancel_requested = True
        job.log("收到取消请求")
        return True

    def download(self, job_id: str) -> Path | None:
        job = self.get(job_id)
        if job is None or job.status != "done" or not job.files:
            return None
        try:
            return _artifact_path(job.files[0], job.workspace)
        except (OSError, ValueError):
            return None

    def _prune_locked(self, now: float) -> None:
        expired = [job_id for job_id, job in self._jobs.items()
                   if job.status not in _ACTIVE and now - job.created > 2 * 3600]
        for job_id in expired:
            job = self._jobs.pop(job_id, None)
            if job is not None:
                shutil.rmtree(job.workspace, ignore_errors=True)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            completed = []
            for job_id, job in list(self._jobs.items()):
                if job.status in _ACTIVE:
                    job.cancel_requested = True
                else:
                    completed.append(job)
                    self._jobs.pop(job_id, None)
            remove_root = not self._jobs
        for job in completed:
            shutil.rmtree(job.workspace, ignore_errors=True)
        if remove_root:
            shutil.rmtree(self._root, ignore_errors=True)
