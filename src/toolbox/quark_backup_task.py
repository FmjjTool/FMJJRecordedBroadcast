"""quark 计划任务兼容入口；系统命令统一在 task_scheduler.py。"""

from toolbox import task_scheduler as _scheduler

TASK_NAME = _scheduler.TASK_NAMES["quark"]
CLI_FLAG = _scheduler.CLI_FLAGS["quark"]

_run = _scheduler._run


def _runner_command() -> str:
    return _scheduler._runner_command("quark")


def install_daily(time_str: str) -> tuple[bool, str]:
    return _scheduler._install_daily("quark", time_str)


def install_interval(minutes: int) -> tuple[bool, str]:
    return _scheduler._install_interval("quark", minutes)


def uninstall() -> tuple[bool, str]:
    return _scheduler._uninstall_task("quark")


def info() -> dict:
    return _scheduler._task_info("quark")


def status() -> tuple[bool, str]:
    """(是否已安装, 给界面显示的说明文本)。"""
    data = info()
    if not data:
        return False, "定时任务未安装（关闭软件不会自动备份）"
    nxt = data.get("Next Run Time") or data.get("下次运行时间") or "-"
    sched = data.get("Schedule Type") or data.get("计划类型") or ""
    prefix = f"定时任务已安装（{sched}）" if sched else "定时任务已安装"
    return True, f"{prefix}，下次运行：{nxt}"


def apply_schedule(mode: str, time_str: str, minutes: int) -> tuple[bool, str]:
    """按计划设置安装任务（daily / interval）。"""
    if str(mode) == "interval":
        return install_interval(minutes)
    return install_daily(time_str)
