"""WebUI 后台任务（Qt-free）：线程执行、进度、日志与结果文件下载。"""

from __future__ import annotations

import logging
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
            "result": self.result, "error": self.error,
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
            if job.cancel_requested:
                raise JobCancelled()
            result = fn(job)
            if isinstance(result, dict):
                job.result = result
            job.status = "done"
            job.progress = 1.0
            job.message = "已完成"
        except JobCancelled:
            job.status = "cancelled"
            job.message = "已取消"
            job.log("任务已取消")
        except Exception as exc:
            job.status = "error"
            job.error = "任务执行失败，请检查输入或稍后重试"
            job.message = "失败"
            job.log(job.error)
            _log.error("WebUI task failed; error_type=%s", type(exc).__name__)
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
