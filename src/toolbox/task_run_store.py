"""定时任务单次执行结果与运行锁（L5）。

primary: config/tasks/task_results.json，schema_version=1，只保留每类任务最近一次
执行结果（状态、摘要、成功 / 失败计数、失败对象与原因、开始 / 结束时间）。
owner: 本模块；readers: task_center、桌面「任务」页、WebUI 任务页。
任务执行锁为同目录 task_run_<task_id>.lock，进程退出自动释放。

结果写入前统一经过 output_privacy 过滤；无法安全表示时退化为固定摘要，不写
可疑文本。文件损坏、版本不符或无法校验时保留原文件并停止覆盖；读取方按“无
记录”展示，不把损坏内容当作有效结果。本模块不读取或写入任何登录凭据。
"""

from __future__ import annotations

import json
import os
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path

from toolbox.config_layout import (ConfigLayoutConflict, check_json_size, config_group_dir,
                                   file_version, read_config_object)
from toolbox.durable_io import atomic_write_json, exclusive_file_lock
from toolbox.output_privacy import json_bytes
from toolbox.task_file_log import append_line
from toolbox.task_scheduler import TASK_NAMES

SCHEMA_VERSION = 1
MAX_FILE_BYTES = 256 * 1024
MAX_TEXT_CHARS = 500
MAX_FAILURES = 50
RUNNING_GRACE_SECONDS = 120
STATUSES = frozenset(("running", "success", "partial", "failed", "skipped",
                      "cancelled", "busy", "stale"))


class ResultStoreError(ValueError):
    """结果无法安全读取或写入；不包含路径或文件内容。"""


class RunBusy(ResultStoreError):
    """同类任务已有一次执行持有运行锁。"""


class RunFailure(Exception):
    """任务主动报告的安全失败摘要。"""


def _config_dir() -> Path:
    from toolbox.config_manager import get_config_dir_readonly
    return get_config_dir_readonly()


def results_path() -> Path:
    return config_group_dir(_config_dir(), "tasks") / "task_results.json"


def _lock_path(name: str) -> Path:
    folder = config_group_dir(_config_dir(), "tasks")
    return folder / name


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _pid_alive(pid) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        kernel.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _running_is_stale(record: dict) -> bool:
    """进程已退出或旧版没有 PID 的运行中记录不再冒充执行中。"""
    if record.get("status") != "running":
        return False
    started_at = record.get("started_at")
    try:
        started = datetime.strptime(str(started_at), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return True
    if (datetime.now() - started).total_seconds() < RUNNING_GRACE_SECONDS:
        return False
    return not _pid_alive(record.get("pid"))


def _checked_task_id(task_id) -> str:
    if type(task_id) is not str or task_id not in TASK_NAMES:
        raise ValueError("未知的定时任务")
    return task_id


def _load_path(path: Path) -> dict:
    try:
        data = read_config_object(path, MAX_FILE_BYTES)
        if data is None:
            return {"schema_version": SCHEMA_VERSION, "results": {}}
        if (not isinstance(data, dict)
                or type(data.get("schema_version")) is not int
                or data["schema_version"] != SCHEMA_VERSION
                or not isinstance(data.get("results"), dict)):
            raise ResultStoreError("任务结果文件版本或格式不支持，未作修改")
        return data
    except ResultStoreError:
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        raise ResultStoreError("任务结果文件无法读取，未作修改") from exc


def _read_all() -> dict:
    try:
        return _load_path(results_path())
    except ResultStoreError:
        return {"schema_version": SCHEMA_VERSION, "results": {}}


def _clean_text(value, fallback="") -> str:
    if type(value) is not str:
        return fallback
    text = " ".join(value.split())
    return text[:MAX_TEXT_CHARS]


def _record(task_id: str, payload: dict, *, started_at=None) -> dict:
    """只接受固定字段并完成隐私过滤，返回可展示的规范记录。"""
    task_id = _checked_task_id(task_id)
    if not isinstance(payload, dict):
        payload = {}
    status = payload.get("status")
    if status not in STATUSES or status == "running":
        status = "failed"
    ok = payload.get("ok")
    if type(ok) is not bool:
        ok = status in ("success", "skipped")
    summary = _clean_text(payload.get("summary"))
    if not summary:
        summary = {"success": "任务已完成", "partial": "任务部分完成",
                   "failed": "任务失败", "skipped": "本次已跳过",
                   "cancelled": "本次已取消", "busy": "同类任务正在运行"}.get(
                       status, "任务执行结果未知")
    failures = []
    raw_failures = payload.get("failures")
    if isinstance(raw_failures, (list, tuple)):
        for item in list(raw_failures)[:MAX_FAILURES]:
            if isinstance(item, dict):
                name = _clean_text(item.get("name") or item.get("id"))
                reason = _clean_text(item.get("reason") or item.get("error"))
            else:
                name, reason = "", _clean_text(item)
            if name or reason:
                failures.append({"name": name[:200], "reason": reason or "执行失败"})
    record = {
        "task_id": task_id,
        "status": status,
        "ok": ok,
        "summary": summary,
        "started_at": _clean_text(payload.get("started_at") or started_at or "", ""),
        "finished_at": _clean_text(payload.get("finished_at") or _now(), ""),
        "total": _count(payload.get("total")),
        "succeeded": _count(payload.get("succeeded")),
        "failed": _count(payload.get("failed")),
        "skipped": _count(payload.get("skipped")),
        "failures": failures,
    }
    try:
        cleaned = json.loads(json_bytes(record))
        if not isinstance(cleaned, dict):
            raise ValueError
        return cleaned
    except Exception:
        return {
            "task_id": task_id, "status": "failed", "ok": False,
            "summary": "执行结果无法安全展示，请查看任务日志",
            "started_at": _clean_text(started_at or "", ""), "finished_at": _now(),
            "total": None, "succeeded": None, "failed": None, "skipped": None,
            "failures": [],
        }


def _count(value):
    if value is None:
        return None
    if type(value) is int and 0 <= value <= 10_000_000:
        return value
    return None


def _write_record(record: dict) -> None:
    """损坏文件绝不覆盖；写入失败由调用方保留内存结果。"""
    task_id = record["task_id"]
    try:
        with exclusive_file_lock(_lock_path("task_results.lock"), timeout=5):
            path = results_path()
            version = file_version(path)
            data = _load_path(path)
            data["results"][task_id] = record
            check_json_size(data, MAX_FILE_BYTES)
            if file_version(path) != version:
                raise ResultStoreError("任务结果文件在保存期间发生变化，已停止写入")
            atomic_write_json(path, data)
    except ResultStoreError:
        raise
    except (OSError, ValueError) as exc:
        raise ResultStoreError("任务结果无法保存，原文件已保留") from exc


def _best_effort_write(record: dict) -> None:
    try:
        _write_record(record)
    except Exception:  # noqa: BLE001 - 结果写入失败不能改变任务本身的结果
        try:
            from toolbox.config_manager import get_log_path
            append_line(get_log_path("task_results.log", "tasks"),
                        "任务结果未能保存，请检查配置目录写入权限", max_bytes=1024 * 1024)
        except Exception:
            pass


def load_all() -> dict:
    """只读全部任务最近结果；损坏或不可读时返回空字典，不影响任务页刷新。"""
    data = _read_all()
    out = {}
    for task_id, item in list((data.get("results") or {}).items()):
        if task_id not in TASK_NAMES or not isinstance(item, dict):
            continue
        if item.get("status") not in STATUSES:
            continue
        if _running_is_stale(item):
            item = dict(item)
            item["status"] = "stale"
            item["summary"] = "上次执行未正常结束（可能已中断），请查看任务日志"
        out[task_id] = item
    return out


def last(task_id: str) -> dict | None:
    _checked_task_id(task_id)
    return load_all().get(task_id)


def begin(task_id: str) -> str:
    """标记任务开始；返回本次开始时间，供完成记录沿用。"""
    task_id = _checked_task_id(task_id)
    started_at = _now()
    record = {
        "task_id": task_id, "status": "running", "ok": False,
        "summary": "正在执行…", "started_at": started_at, "finished_at": "",
        "pid": os.getpid(), "total": None, "succeeded": None, "failed": None,
        "skipped": None, "failures": [],
    }
    _best_effort_write(record)
    return started_at


def finish(task_id: str, payload: dict, *, started_at=None) -> dict:
    task_id = _checked_task_id(task_id)
    current = last(task_id)
    if not started_at and current and current.get("status") == "running":
        started_at = current.get("started_at")
    record = _record(task_id, payload, started_at=started_at)
    _best_effort_write(record)
    return record


def fail(task_id: str, summary: str, *, started_at=None) -> dict:
    return finish(task_id, {"status": "failed", "ok": False, "summary": summary},
                  started_at=started_at)


@contextmanager
def exclusive_run(task_id: str, *, wait: float = 0):
    """同一任务同一时间只允许一次执行，锁随进程退出释放。"""
    task_id = _checked_task_id(task_id)
    with ExitStack() as stack:
        try:
            folder = config_group_dir(_config_dir(), "tasks")
            folder.mkdir(parents=True, exist_ok=True)
            if config_group_dir(_config_dir(), "tasks") != folder:
                raise ResultStoreError("任务配置位置发生变化，已停止执行")
            stack.enter_context(exclusive_file_lock(
                folder / ("task_run_" + task_id + ".lock"), timeout=wait))
            if config_group_dir(_config_dir(), "tasks") != folder:
                raise ResultStoreError("任务配置位置发生变化，已停止执行")
        except ConfigLayoutConflict as exc:
            raise ResultStoreError("新旧目录均有任务配置，请先核对内容") from exc
        except TimeoutError as exc:
            raise RunBusy("同类任务正在运行，请稍后再试") from exc
        except OSError as exc:
            raise ResultStoreError("任务运行锁无法建立，请检查写入权限") from exc
        yield


def rejected(task_id: str, summary: str, *, busy=False) -> dict:
    """调用方未持有运行锁时，只返回本次拒绝原因，不改写其他执行的记录。"""
    return _record(task_id, {"status": "busy" if busy else "failed", "ok": False,
                             "summary": summary, "skipped": int(busy)})


def startup_failure(task_id: str, launched: float) -> None:
    """Before the worker starts, use its own lock and never replace a concurrent result."""
    task_id = _checked_task_id(task_id)
    started_at = datetime.fromtimestamp(launched).strftime("%Y-%m-%d %H:%M:%S")
    from . import content_collect_store
    guard = (content_collect_store.exclusive_lock("run-" + task_id)
             if task_id in content_collect_store.KINDS else exclusive_run(task_id))
    try:
        with guard:
            current = last(task_id) or {}
            if str(current.get("finished_at") or current.get("started_at") or "") >= started_at:
                return
            fail(task_id, "Dolt 数据库服务启动或连接失败，本轮采集未开始。", started_at=started_at)
    except (ResultStoreError, content_collect_store.SettingsError):
        # A live worker owns the result, or this store cannot safely be written.
        return


def run_guarded(task_id: str, worker) -> dict:
    """运行锁覆盖开始到结果保存。兼容自行保存完成记录的 worker。"""
    task_id = _checked_task_id(task_id)
    try:
        with exclusive_run(task_id):
            # 只有持锁的本轮可以更新“上次采集”。重复点击不能抢走正在运行的记录。
            started_at = begin(task_id)
            # 开始记录若未能落盘，不能误认同一秒的上轮结果为 worker 的回执。
            initial = last(task_id)
            try:
                payload = worker()
            except RunFailure as exc:
                return fail(task_id, _clean_text(str(exc)) or "任务未完成", started_at=started_at)
            except Exception:
                return fail(task_id, "任务执行异常，请查看任务日志", started_at=started_at)
            if not isinstance(payload, dict):
                payload = {"status": "failed", "ok": False, "summary": "任务返回结果格式不正确"}
            current = last(task_id)
            if (current and current != initial and current.get("status") != "running"
                    and current.get("started_at") == started_at):
                return current
            return finish(task_id, payload, started_at=started_at)
    except RunBusy:
        return rejected(task_id, "同类任务正在运行，本次未重复执行", busy=True)
    except ResultStoreError:
        return rejected(task_id, "任务运行锁不可用，请检查配置目录")
