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
import hashlib
import math
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree

from .subprocess_guard import ProcessError, run as run_guarded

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
_OPERATION_LOCK = threading.RLock()
_MUTEX_NAME = r"Global\FengMingToolbox.TaskScheduler.v1"


@contextmanager
def operation_scope(*, deadline=None, is_cancelled=None):
    """Serialize this application's scheduler writers, including other processes.

    This is not a transaction against changes made by Windows or administrators;
    callers still recheck task definitions immediately before each mutation.
    """
    now = time.monotonic()
    deadline = now + _COMMAND_TIMEOUT if deadline is None else deadline
    if (type(deadline) not in (int, float) or not math.isfinite(deadline)
            or not 0 < deadline - now <= 300
            or is_cancelled is not None and not callable(is_cancelled)):
        raise ValueError("计划任务时限或取消参数无效")
    acquired = False
    handle = None
    owned = False
    kernel = None
    try:
        while not acquired:
            if (is_cancelled is not None and is_cancelled()) or time.monotonic() >= deadline:
                raise ValueError("计划任务操作已取消或超过时限")
            acquired = _OPERATION_LOCK.acquire(timeout=min(0.05, max(0, deadline - time.monotonic())))
        if os.name != "nt":
            raise ValueError("Windows 计划任务不可用")
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
        kernel.ReleaseMutex.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.CreateMutexW(None, False, _MUTEX_NAME)
        if not handle:
            raise ValueError("计划任务状态锁不可用")
        while True:
            if (is_cancelled is not None and is_cancelled()) or time.monotonic() >= deadline:
                raise ValueError("计划任务操作已取消或超过时限")
            status = kernel.WaitForSingleObject(handle, 50)
            if status == 0:
                owned = True
                break
            if status == 0x80:  # Previous writer died; require a new explicit attempt.
                owned = True
                raise ValueError("上次计划任务操作中断，请重新查询")
            if status != 0x102:
                raise ValueError("计划任务状态锁不可用")
        yield
    finally:
        closed = True
        if owned and not kernel.ReleaseMutex(handle):
            closed = False
        if handle and not kernel.CloseHandle(handle):
            closed = False
        if acquired:
            _OPERATION_LOCK.release()
        if not closed:
            raise ValueError("计划任务状态锁收尾失败")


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
    if action == "/Query" and ((len(args) == 7 and args[4:] == ["/V", "/FO", "LIST"])
                               or (len(args) == 5 and args[4:] == ["/XML"])):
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


def _run(args: list[str], *, deadline=None, is_cancelled=None) -> subprocess.CompletedProcess:
    """Run an owned system command with bounded pipes and required tree cleanup."""
    failure = lambda: subprocess.CompletedProcess(args, 1, "", _COMMAND_ERROR)
    try:
        command = _checked_command(args)
        folder = Path(command[0]).parent
        environment = {"SystemRoot": str(folder.parent), "WINDIR": str(folder.parent),
                       "PATH": str(folder)}
        with operation_scope(deadline=deadline, is_cancelled=is_cancelled):
            timeout = (_COMMAND_TIMEOUT if deadline is None else
                       min(_COMMAND_TIMEOUT, deadline - time.monotonic()))
            if timeout <= 0:
                return failure()
            result = run_guarded(command, cwd=folder, env=environment,
                                 timeout=timeout, cancel=is_cancelled,
                                 max_output_bytes=_MAX_COMMAND_OUTPUT)
        if result.returncode != 0:
            if (command[1] in ("/Query", "/Delete")
                    and _missing_task_error(result.stderr or result.stdout)):
                return subprocess.CompletedProcess(command, _TASK_MISSING, "", "定时任务不存在")
            return failure()
        def decode(value):
            if not isinstance(value, bytes) or len(value) > _MAX_COMMAND_OUTPUT:
                raise ValueError
            encoding = "utf-16" if value.startswith((b"\xff\xfe", b"\xfe\xff")) else "gbk"
            return value.decode(encoding, "replace")
        return subprocess.CompletedProcess(command, 0, decode(result.stdout), decode(result.stderr))
    except (OSError, ValueError, TypeError, IndexError, ProcessError):
        return failure()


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


def _capture_owned_tasks(names, *, deadline=None):
    """Read the exact owned definitions before/after a scheduler mutation.

    A missing, malformed, or unreadable result is represented as unknown.  The
    caller must never infer that a failed command left a task untouched.
    """
    captured = {}
    for name in names:
        try:
            value = native_snapshot(name, deadline=deadline)
            if (type(value) is not dict or value.get("name") != name
                    or value.get("state") not in ("present", "absent")
                    or value.get("state") == "present"
                    and (type(value.get("definition")) is not str
                         or not re.fullmatch(r"[0-9a-f]{64}", value["definition"]))):
                raise ValueError
            captured[name] = value
        except Exception:
            captured[name] = None
    return captured


def _same_snapshot(first, second) -> bool:
    return (first is not None and second is not None
            and (first.get("name"), first.get("state"), first.get("definition"))
            == (second.get("name"), second.get("state"), second.get("definition")))


def _task_receipt(names, before, after) -> tuple[str, bool, bool]:
    """Return a fixed, credential-free receipt plus (changed, unknown)."""
    values = []
    changed = False
    unknown = False
    for name in names:
        old, new = before.get(name), after.get(name)
        if new is None:
            state = "unknown"
            unknown = True
        elif old is None:
            state = new["state"]
            unknown = True
        elif _same_snapshot(old, new):
            state = "unchanged/" + new["state"]
        else:
            state = "changed/" + new["state"]
            changed = True
        values.append(name + "=" + state)
    return "原生状态收据[" + "; ".join(values) + "]", changed, unknown


def _apply_owned_schedule(create_specs, delete_names=()) -> tuple[bool, str]:
    """Apply a bounded task plan and return post-checked evidence on failure.

    Windows task definitions and the app config cannot share an atomic
    transaction.  Do not attempt blind rollback: report the observed partial or
    unknown state and let the caller keep configuration unchanged.
    """
    create_specs = tuple(create_specs)
    delete_names = tuple(delete_names)
    names = tuple(dict.fromkeys([name for name, _ in create_specs] + list(delete_names)))
    deadline = time.monotonic() + 90
    mutation_attempted = False
    before = {name: None for name in names}
    after = {name: None for name in names}
    operation_failed = False
    expected_present = {name for name, _ in create_specs}
    expected_absent = set(delete_names)

    try:
        with operation_scope(deadline=deadline):
            before = _capture_owned_tasks(names, deadline=deadline)
            if any(value is None for value in before.values()):
                receipt, _, _ = _task_receipt(names, before, before)
                return False, "系统计划任务状态无法核实，未执行修改。" + receipt

            # Stop at the first failed or unverifiable write.  Later tasks are
            # left alone; successful earlier writes are reported, never blindly
            # deleted or overwritten as an assumed rollback.
            for name, args in create_specs:
                current = _capture_owned_tasks((name,), deadline=deadline)[name]
                if not _same_snapshot(before.get(name), current):
                    operation_failed = True
                    break
                mutation_attempted = True
                try:
                    result = _run(args, deadline=deadline)
                    check = _capture_owned_tasks((name,), deadline=deadline)[name]
                    if result.returncode != 0 or check is None or check["state"] != "present":
                        operation_failed = True
                        break
                except Exception:
                    operation_failed = True
                    break

            if not operation_failed:
                for name in delete_names:
                    current = _capture_owned_tasks((name,), deadline=deadline)[name]
                    if not _same_snapshot(before.get(name), current):
                        operation_failed = True
                        break
                    mutation_attempted = True
                    try:
                        result = _run(["schtasks", "/Delete", "/TN", name, "/F"],
                                      deadline=deadline)
                        check = _capture_owned_tasks((name,), deadline=deadline)[name]
                        if (result.returncode not in (0, _TASK_MISSING)
                                or check is None or check["state"] != "absent"):
                            operation_failed = True
                            break
                    except Exception:
                        operation_failed = True
                        break

            after = _capture_owned_tasks(names, deadline=deadline)
    except Exception:
        operation_failed = True
        if mutation_attempted:
            # The command may have completed before an exception escaped.  A
            # fresh bounded query is evidence only; failure stays unknown.
            after = _capture_owned_tasks(names, deadline=time.monotonic() + 30)

    receipt, changed, unknown = _task_receipt(names, before, after)
    desired = all(after.get(name) is not None and after[name]["state"] == "present"
                  for name in expected_present)
    desired = desired and all(after.get(name) is not None and after[name]["state"] == "absent"
                              for name in expected_absent)
    if not operation_failed and not unknown and desired:
        return True, ""

    state = "unknown" if unknown else "partial" if changed else "failed"
    return False, f"计划任务操作未完整完成（{state}）；{receipt}。请重新查询后再操作。"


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
    creates = [(task_name, ["schtasks", "/Create", "/TN", task_name, "/TR", command,
                            "/SC", "DAILY", "/ST", value, "/F"])
               for task_name, value in zip(names, times)]
    unused = names[len(times):] if task_id == "webwiki" else ()
    ok, error = _apply_owned_schedule(creates, unused)
    if not ok:
        return False, error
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
    args = ["schtasks", "/Create", "/TN", name, "/TR", command,
            "/SC", "MINUTE", "/MO", str(minutes), "/ST", "00:00", "/F"]
    ok, error = _apply_owned_schedule([(name, args)])
    if not ok:
        return False, error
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


def _query_task(name: str, *, deadline=None, is_cancelled=None) -> dict:
    options = ({"deadline": deadline, "is_cancelled": is_cancelled}
               if deadline is not None or is_cancelled is not None else {})
    result = _run(["schtasks", "/Query", "/TN", name, "/V", "/FO", "LIST"], **options)
    if result.returncode == _TASK_MISSING:
        return {}
    if result.returncode != 0:
        raise ValueError(_COMMAND_ERROR)
    data = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition(":")
        if separator:
            data[key.strip()] = value.strip()
    identity = next((value for key, value in data.items()
                     if key.lower() == "taskname" or key == "任务名"), None)
    if identity not in (name, "\\" + name):
        raise ValueError("系统计划任务查询结果不可解析，请重新查询")
    return data


def native_targets(task_id: str) -> tuple[str, ...]:
    name = _task_name(task_id)
    return WEBWIKI_TASK_NAMES if task_id == "webwiki" else (name,)


def native_snapshot(name: str, *, deadline=None, is_cancelled=None) -> dict:
    """Return a bounded, definition-bound native snapshot; no XML leaves this layer."""
    if type(name) is not str or name not in {value for key in TASK_NAMES for value in native_targets(key)}:
        raise ValueError("未知的原生计划任务")
    result = _run(["schtasks", "/Query", "/TN", name, "/XML"],
                  deadline=deadline, is_cancelled=is_cancelled)
    if result.returncode == _TASK_MISSING:
        return {"name": name, "state": "absent", "definition": None, "next_run": "-"}
    if result.returncode != 0:
        raise ValueError(_COMMAND_ERROR)
    text = result.stdout
    if (type(text) is not str or not text or len(text.encode("utf-8")) > _MAX_COMMAND_OUTPUT
            or "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper()):
        raise ValueError("系统计划任务定义不可解析")
    try:
        root = ElementTree.fromstring(text)
        if root.tag != "{http://schemas.microsoft.com/windows/2004/02/mit/task}Task":
            raise ValueError
        pending, count = [(root, 0)], 0
        while pending:
            node, depth = pending.pop()
            count += 1
            if count > 4096 or depth > 32:
                raise ValueError
            pending.extend((child, depth + 1) for child in node)
    except (ElementTree.ParseError, ValueError, TypeError):
        raise ValueError("系统计划任务定义不可解析") from None
    data = _query_task(name, deadline=deadline, is_cancelled=is_cancelled)
    if not data:
        raise ValueError("计划任务状态已变化，请重新查询")
    next_run = str(data.get("Next Run Time") or data.get("下次运行时间") or "-")[:128]
    return {"name": name, "state": "present", "definition": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "next_run": next_run}


def delete_native(name: str, *, deadline=None, is_cancelled=None) -> bool:
    """Delete exactly one whitelisted native target; caller must verify absence."""
    if type(name) is not str or name not in {value for key in TASK_NAMES for value in native_targets(key)}:
        raise ValueError("未知的原生计划任务")
    result = _run(["schtasks", "/Delete", "/TN", name, "/F"],
                  deadline=deadline, is_cancelled=is_cancelled)
    return result.returncode in (0, _TASK_MISSING)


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
