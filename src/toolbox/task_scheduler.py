"""Windows 计划任务唯一命令适配：九类任务共用注册、查询和静默启动。

task_center 仍是计划设置的业务入口；旧 *_task 模块仅兼容转发。
本模块不读取配置、凭据或业务数据，不生成每任务 CMD / BAT 文件。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

TASK_NAMES = {
    "tcdoc": "FengMingTCDocMonitor",
    "tracker": "FengMingTrackerMonitor",
    "music": "FengMingMusicTrackerMonitor",
    "quark": "FengMingQuarkBackup",
    "webwiki": "FengMingWebwikiAnalytics",
    "fangroups": "FengMingFanGroupsMonitor",
    "info": "FengMingInfoCollect",
    "chaohua": "FengMingChaohuaCollect",
    "douyin_index": "FengMingDouyinIndexCollect",
}
CLI_FLAGS = {
    "tcdoc": "--tcdoc-collect", "tracker": "--tracker-collect",
    "music": "--music-collect", "quark": "--quark-backup",
    "webwiki": "--webwiki-analytics", "fangroups": "--fan-groups-snapshot",
    "info": "--info-collect", "chaohua": "--chaohua-collect",
    "douyin_index": "--douyin-index-collect",
}
WEBWIKI_TASK_NAMES = tuple(TASK_NAMES["webwiki"] + suffix for suffix in ("", "_2", "_3"))
_ACTIONS = {"quark": "备份", "fangroups": "保存粉丝群快照", "info": "增量采集作品"}
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_PREPARE_LOCK = threading.Lock()
_MAX_COMMAND_OUTPUT = 1024 * 1024
_COMMAND_TIMEOUT = 30.0
_COMMAND_ERROR = "系统计划任务操作未完成，请检查权限、任务状态或运行环境后重试"
_TASK_MISSING = 2


def prepare_headless(argv=None) -> bool:
    """仅任务进程补空流、静默启动默认控制台子进程；重复调用不叠套。

    argv=None 用于已经确定的独立任务入口；传 argv 时只匹配既有九个参数。
    显式请求独立控制台或分离进程的调用保留其创建标志。
    """
    if argv is not None and not any(flag in argv for flag in CLI_FLAGS.values()):
        return False
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    if os.name != "nt":
        return True
    with _PREPARE_LOCK:
        original = subprocess.Popen.__init__
        if getattr(original, "_fengming_headless", False):
            return True

        def quiet_init(self, *args, **kwargs):
            # creationflags 也允许按 Popen 原签名作为第 14 个位置参数传递。
            positional = len(args) > 13
            flags = args[13] if positional else kwargs.get("creationflags", 0)
            if not flags & (subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS):
                flags |= subprocess.CREATE_NO_WINDOW
            if positional:
                args = (*args[:13], flags, *args[14:])
            else:
                kwargs["creationflags"] = flags
            return original(self, *args, **kwargs)

        quiet_init._fengming_headless = True
        subprocess.Popen.__init__ = quiet_init
    return True


def _task_name(task_id: str) -> str:
    if task_id not in TASK_NAMES:
        raise ValueError("未知的定时任务")
    return TASK_NAMES[task_id]


def _schtasks_exe() -> str:
    """Ask Windows for its system directory; never search PATH or the cwd."""
    if os.name != "nt":
        raise OSError("Windows task scheduler is unavailable")
    import ctypes
    from ctypes import wintypes
    function = ctypes.WinDLL("kernel32", use_last_error=True).GetSystemDirectoryW
    function.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    function.restype = wintypes.UINT
    buffer = ctypes.create_unicode_buffer(32768)
    length = function(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise OSError("Windows system directory is unavailable")
    executable = Path(buffer.value) / "schtasks.exe"
    if not executable.is_absolute() or not executable.is_file():
        raise OSError("Windows task scheduler is unavailable")
    return str(executable)


def _checked_command(args: list[str]) -> list[str]:
    """Only the nine owned tasks and the existing command shapes are accepted."""
    if (type(args) is not list or not args or len(args) > 13
            or any(type(value) is not str or not value or len(value) > 32767
                   or any(ord(char) < 32 for char in value) for value in args)
            or args[0] != "schtasks"):
        raise ValueError("invalid task command")
    owned = {name: key for key, name in TASK_NAMES.items()}
    owned.update({name: "webwiki" for name in WEBWIKI_TASK_NAMES})
    if len(args) < 4 or args[2] != "/TN" or args[3] not in owned:
        raise ValueError("invalid task target")
    action = args[1]
    if action == "/Query" and len(args) == 7 and args[4:] == ["/V", "/FO", "LIST"]:
        pass
    elif action == "/Delete" and len(args) == 5 and args[4:] == ["/F"]:
        pass
    elif action == "/Create" and args[4:5] == ["/TR"]:
        task_id = owned[args[3]]
        if args[5:8] == [_runner_command(task_id), "/SC", "DAILY"]:
            if len(args) != 11 or args[8] != "/ST" or not _TIME.fullmatch(args[9]) or args[10] != "/F":
                raise ValueError("invalid daily task command")
        elif args[5:9] == [_runner_command(task_id), "/SC", "MINUTE", "/MO"]:
            if (task_id == "webwiki" or len(args) != 13
                    or not re.fullmatch(r"[0-9]{1,4}", args[9])
                    or not 1 <= int(args[9]) <= 1439
                    or args[10:] != ["/ST", "00:00", "/F"]):
                raise ValueError("invalid interval task command")
        else:
            raise ValueError("invalid task runner")
    else:
        raise ValueError("invalid task operation")
    return [_schtasks_exe(), *args[1:]]


def _missing_task_error(output: bytes) -> bool:
    # schtasks uses a generic exit code for both missing tasks and denied access.
    # Compare with Windows' own localized missing-file message, never treat every
    # failed query/delete as absence. Unknown locales/messages remain failures.
    if os.name != "nt":
        return False
    import ctypes
    text = output.decode("gbk", "replace").strip()
    try:
        message = ctypes.FormatError(2).strip()
        return bool(message) and text.endswith(message)
    except (OSError, ValueError):
        return False


def _run(args: list[str]) -> subprocess.CompletedProcess:
    """Run an owned system command with bounded pipes, time and fixed errors."""
    failure = lambda: subprocess.CompletedProcess(args, 1, "", _COMMAND_ERROR)
    try:
        command = _checked_command(args)
    except (OSError, ValueError, TypeError, IndexError):
        return failure()
    buffers = [bytearray(), bytearray()]
    failed = threading.Event()
    lock = threading.Lock()
    total = 0
    def read(stream, buffer):
        nonlocal total
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    return
                with lock:
                    if total + len(chunk) > _MAX_COMMAND_OUTPUT:
                        failed.set()
                        return
                    total += len(chunk)
                    buffer.extend(chunk)
        except (OSError, ValueError):
            failed.set()
    process = None
    readers = []
    outcome = failure()
    try:
        folder = Path(command[0]).parent
        environment = {"SystemRoot": str(folder.parent), "WINDIR": str(folder.parent),
                       "PATH": str(folder)}
        deadline = time.monotonic() + _COMMAND_TIMEOUT
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   shell=False, cwd=str(folder), env=environment,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
        for stream, buffer in zip((process.stdout, process.stderr), buffers):
            reader = threading.Thread(target=read, args=(stream, buffer), daemon=True)
            readers.append(reader)
            reader.start()
        while True:
            remaining = deadline - time.monotonic()
            if failed.is_set() or remaining <= 0:
                raise subprocess.TimeoutExpired(command, _COMMAND_TIMEOUT)
            try:
                process.wait(timeout=min(0.1, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        for reader in readers:
            reader.join(timeout=max(0, deadline - time.monotonic()))
        if failed.is_set() or any(reader.is_alive() for reader in readers):
            outcome = failure()
        elif process.returncode != 0:
            if (command[1] in ("/Query", "/Delete")
                    and _missing_task_error(bytes(buffers[1] or buffers[0]))):
                outcome = subprocess.CompletedProcess(command, _TASK_MISSING, "", "定时任务不存在")
        else:
            outcome = subprocess.CompletedProcess(command, 0, buffers[0].decode("gbk", "replace"),
                                                  buffers[1].decode("gbk", "replace"))
    except (OSError, ValueError, subprocess.SubprocessError):
        outcome = failure()
    finally:
        if process is not None:
            if process.poll() is None:
                try:
                    process.kill()
                    process.wait(timeout=2)
                except (OSError, subprocess.SubprocessError):
                    outcome = failure()
            for reader in readers:
                reader.join(timeout=0.5)
            if not any(reader.is_alive() for reader in readers):
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except (OSError, ValueError):
                            outcome = failure()
    return outcome


def _runner_command(task_id: str) -> str:
    _task_name(task_id)
    flag = CLI_FLAGS[task_id]
    if getattr(sys, "frozen", False):
        return subprocess.list2cmdline([sys.executable, flag])
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        raise ValueError("未找到 pythonw.exe，无法安装静默任务；请修复 Python 安装后重试")
    main = Path(__file__).resolve().parents[2] / "main.py"
    return subprocess.list2cmdline([str(pythonw), str(main), flag])


def _normalize_times(time_str: str, extra_times=()) -> tuple[list[str], str]:
    if (type(time_str) is not str or type(extra_times) not in (list, tuple, type(None))
            or len(extra_times or ()) > 2):
        return [], "每天执行时间最多三个，格式应为 HH:MM"
    times = []
    for value in [time_str, *list(extra_times or [])]:
        if type(value) is not str or any(ord(char) < 32 for char in value):
            return [], "时间格式应为 24 小时制 HH:MM"
        value = value.strip()
        if not value:
            continue
        if not _TIME.fullmatch(value):
            return [], "时间格式应为 24 小时制 HH:MM"
        if value not in times:
            times.append(value)
    return (times, "") if times else ([], "至少需要一个每天执行时间")


def _error(result: subprocess.CompletedProcess) -> str:
    return _COMMAND_ERROR


def _install_daily(task_id: str, time_str: str, extra_times=()) -> tuple[bool, str]:
    name = _task_name(task_id)
    if task_id == "webwiki":
        times, error = _normalize_times(time_str, extra_times)
    elif not isinstance(time_str, str) or not _TIME.fullmatch(time_str):
        return False, "时间格式应为 HH:MM"
    else:
        times, error = [time_str], ""
    if error:
        return False, error
    try:
        command = _runner_command(task_id)
    except ValueError as exc:
        return False, str(exc)
    names = WEBWIKI_TASK_NAMES if task_id == "webwiki" else (name,)
    errors = []
    for task_name, value in zip(names, times):
        result = _run(["schtasks", "/Create", "/TN", task_name, "/TR", command,
                       "/SC", "DAILY", "/ST", value, "/F"])
        if result.returncode != 0:
            errors.append(_error(result))
    # 注册成功后再删掉取消的补采时间，避免安装失败时破坏原计划。
    if not errors and task_id == "webwiki":
        for unused in names[len(times):]:
            result = _run(["schtasks", "/Delete", "/TN", unused, "/F"])
            if result.returncode not in (0, _TASK_MISSING):
                errors.append(_error(result))
    if errors:
        return False, errors[0]
    action = "采集站点统计" if task_id == "webwiki" else _ACTIONS.get(task_id, "采集")
    return True, "每天 " + " / ".join(sorted(times)) + " 自动" + action


def _install_interval(task_id: str, minutes: int) -> tuple[bool, str]:
    name = _task_name(task_id)
    if task_id == "webwiki":
        return False, "站点访问统计只支持每天执行"
    if isinstance(minutes, bool) or not isinstance(minutes, (int, str)):
        return False, "间隔分钟数无效"
    try:
        minutes = int(minutes)
    except ValueError:
        return False, "间隔分钟数无效"
    if not 1 <= minutes <= 1439:
        return False, "间隔需在 1–1439 分钟之间（24 小时请用每天模式）"
    try:
        command = _runner_command(task_id)
    except ValueError as exc:
        return False, str(exc)
    result = _run(["schtasks", "/Create", "/TN", name, "/TR", command,
                   "/SC", "MINUTE", "/MO", str(minutes), "/ST", "00:00", "/F"])
    if result.returncode != 0:
        return False, _error(result)
    desc = f"每 {minutes // 60} 小时" if minutes % 60 == 0 else f"每 {minutes} 分钟"
    return True, desc + "自动" + _ACTIONS.get(task_id, "采集")


def _uninstall_task(task_id: str) -> tuple[bool, str]:
    name = _task_name(task_id)
    names = WEBWIKI_TASK_NAMES if task_id == "webwiki" else (name,)
    results = [_run(["schtasks", "/Delete", "/TN", value, "/F"]) for value in names]
    if any(result.returncode not in (0, _TASK_MISSING) for result in results):
        return False, _COMMAND_ERROR
    if all(result.returncode == _TASK_MISSING for result in results):
        return False, "定时任务未安装"
    if task_id in ("chaohua", "douyin_index"):
        return True, "定时任务已删除，订阅和采集历史保留"
    return True, "定时任务已删除"


def _query_task(name: str) -> dict:
    result = _run(["schtasks", "/Query", "/TN", name, "/V", "/FO", "LIST"])
    if result.returncode == _TASK_MISSING:
        return {}
    if result.returncode != 0:
        raise ValueError(_COMMAND_ERROR)
    data = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition(":")
        if separator:
            data[key.strip()] = value.strip()
    return data


def _next_run_dt(text: str):
    for fmt in ("%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S",
                "%Y/%m/%d %H:%M", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(str(text or "").strip(), fmt)
        except ValueError:
            continue
    return None


def _task_info(task_id: str) -> dict:
    name = _task_name(task_id)
    if task_id != "webwiki":
        return _query_task(name)
    installed = [(value, _query_task(value)) for value in WEBWIKI_TASK_NAMES]
    installed = [(value, data) for value, data in installed if data]
    if not installed:
        return {}
    primary = dict(next((data for value, data in installed if value == name), installed[0][1]))
    next_values = []
    for _, data in installed:
        text = data.get("Next Run Time") or data.get("下次运行时间") or ""
        parsed = _next_run_dt(text)
        if parsed is not None:
            next_values.append((parsed, text))
    if next_values:
        earliest = min(next_values, key=lambda item: item[0])[1]
        primary.update({"Next Run Time": earliest, "下次运行时间": earliest})
    return primary
