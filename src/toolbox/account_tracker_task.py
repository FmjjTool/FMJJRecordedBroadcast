"""计划任务兼容入口；系统命令统一在 task_scheduler.py。"""

from toolbox import task_scheduler as _scheduler

TASK_NAMES = {key: _scheduler.TASK_NAMES[key] for key in ('tracker', 'music')}
KIND_NAMES = {"tracker": "网媒账号追踪", "music": "音乐账号追踪"}
_CLI_FLAGS = {key: _scheduler.CLI_FLAGS[key] for key in TASK_NAMES}

_run = _scheduler._run


def _task_name(kind: str) -> str:
    if kind not in TASK_NAMES:
        raise ValueError("未知的定时任务类型")
    return TASK_NAMES[kind]


def _runner_command(kind: str) -> str:
    _task_name(kind)
    return _scheduler._runner_command(kind)


def install_daily(kind: str, time_str: str) -> tuple[bool, str]:
    _task_name(kind)
    return _scheduler._install_daily(kind, time_str)


def install_interval(kind: str, minutes: int) -> tuple[bool, str]:
    _task_name(kind)
    return _scheduler._install_interval(kind, minutes)


def uninstall(kind: str) -> tuple[bool, str]:
    _task_name(kind)
    return _scheduler._uninstall_task(kind)


def info(kind: str) -> dict:
    _task_name(kind)
    return _scheduler._task_info(kind)


def status(kind: str) -> tuple[bool, str]:
    """(是否已安装, 给界面显示的说明文本)。"""
    data = info(kind)
    if not data:
        return False, "定时任务未安装（关闭软件不会采集）"
    nxt = data.get("Next Run Time") or data.get("下次运行时间") or "-"
    sched = data.get("Schedule Type") or data.get("计划类型") or ""
    prefix = f"定时任务已安装（{sched}）" if sched else "定时任务已安装"
    return True, f"{prefix}，下次运行：{nxt}"
