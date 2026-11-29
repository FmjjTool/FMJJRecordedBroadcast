"""webwiki 计划任务兼容入口；系统命令统一在 task_scheduler.py。"""

from toolbox import task_scheduler as _scheduler

TASK_NAME = _scheduler.TASK_NAMES["webwiki"]
TASK_NAMES = _scheduler.WEBWIKI_TASK_NAMES
_normalize_times = _scheduler._normalize_times
_next_run_dt = _scheduler._next_run_dt
_query_task = _scheduler._query_task

_run = _scheduler._run


def _runner_command() -> str:
    return _scheduler._runner_command("webwiki")


def install_daily(time_str: str, extra_times=()) -> tuple[bool, str]:
    return _scheduler._install_daily("webwiki", time_str, extra_times)


def uninstall() -> tuple[bool, str]:
    return _scheduler._uninstall_task("webwiki")


def info() -> dict:
    return _scheduler._task_info("webwiki")


def next_run_text() -> str:
    data = info()
    if not data:
        return "定时任务未安装"
    nxt = (data.get("Next Run Time") or data.get("下次运行时间")
           or data.get("下次运行的时候") or "-")
    state = data.get("Status") or data.get("状态") or ""
    suffix = f"（{state}）" if state else ""
    return f"已安装，下次运行：{nxt}{suffix}"
