"""tcdoc 计划任务兼容入口；系统命令统一在 task_scheduler.py。"""

from toolbox import task_scheduler as _scheduler

TASK_NAME = _scheduler.TASK_NAMES["tcdoc"]

_run = _scheduler._run


def _runner_command() -> str:
    return _scheduler._runner_command("tcdoc")


def install_daily(time_str: str) -> tuple[bool, str]:
    return _scheduler._install_daily("tcdoc", time_str)


def install_interval(minutes: int) -> tuple[bool, str]:
    return _scheduler._install_interval("tcdoc", minutes)


def uninstall() -> tuple[bool, str]:
    return _scheduler._uninstall_task("tcdoc")


def info() -> dict:
    return _scheduler._task_info("tcdoc")


def next_run_text() -> str:
    data = info()
    if not data:
        return "定时任务未安装"
    nxt = data.get("Next Run Time") or data.get("下次运行时间") or "-"
    return f"定时任务已安装，下次运行：{nxt}"
