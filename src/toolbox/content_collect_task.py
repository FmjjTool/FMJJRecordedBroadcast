"""计划任务兼容入口；系统命令统一在 task_scheduler.py。"""

from toolbox import task_scheduler as _scheduler

TASK_NAMES = {key: _scheduler.TASK_NAMES[key]
              for key in ('chaohua', 'douyin_index', 'netease_fans')}
FLAGS = {key: _scheduler.CLI_FLAGS[key] for key in TASK_NAMES}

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
