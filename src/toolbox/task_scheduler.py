"""Windows 计划任务唯一命令适配：十类任务共用注册、查询和静默启动。

task_center 仍是计划设置的业务入口；旧 *_task 模块仅兼容转发。
本模块不读取配置、凭据或业务数据，不生成每任务 CMD / BAT 文件。
每个任务按固定白名单拆分为时间点槽位（主任务 + _2 ... _N）与循环槽位（_Interval），
由调用方按当前计划形状选择创建 / 清理哪些槽位；所有命令仍经白名单与写后校验。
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
import json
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
    "netease_fans": "FengMingNeteaseFansCollect",
}
CLI_FLAGS = {
    "tcdoc": "--tcdoc-collect", "tracker": "--tracker-collect",
    "music": "--music-collect", "quark": "--quark-backup",
    "webwiki": "--webwiki-analytics", "fangroups": "--fan-groups-snapshot",
    "info": "--info-collect", "chaohua": "--chaohua-collect",
    "douyin_index": "--douyin-index-collect", "netease_fans": "--netease-fans-collect",
}
WEBWIKI_TASK_NAMES = tuple(TASK_NAMES["webwiki"] + suffix for suffix in ("", "_2", "_3"))
# 每天时间点按槽位拆成独立原生任务：主任务 + _2 ... _N；按间隔循环使用独立槽位。
# 两类槽位可同时存在，互不覆盖；上限保持固定白名单，动态配置只控制实际使用数量。
MAX_DAILY_TIMES = 6
_REPEAT_SUFFIX = "_Interval"
_ACTIONS = {"quark": "备份", "fangroups": "保存粉丝群快照", "info": "增量采集作品",
            "webwiki": "采集站点统计"}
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

    argv=None 用于已经确定的独立任务入口；传 argv 时只匹配既有十个参数。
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


def time_slot_names(task_id: str) -> tuple[str, ...]:
    """All whitelisted daily time-point slots for a task (fixed upper bound)."""
    name = _task_name(task_id)
    return (name,) + tuple(f"{name}_{index}" for index in range(2, MAX_DAILY_TIMES + 1))


def repeat_slot_name(task_id: str) -> str:
    return _task_name(task_id) + _REPEAT_SUFFIX


def native_targets(task_id: str) -> tuple[str, ...]:
    """Every whitelisted native task name that may belong to the task."""
    return time_slot_names(task_id) + (repeat_slot_name(task_id),)


def schedule_targets(task_id: str, times_count: int, interval_enabled: bool) -> tuple[str, ...]:
    """Expected native targets for a validated schedule shape (no config access)."""
    _task_name(task_id)
    if type(times_count) is not int or not 0 <= times_count <= MAX_DAILY_TIMES:
        raise ValueError("每天时间点数量无效")
    if type(interval_enabled) is not bool:
        raise ValueError("循环间隔参数无效")
    names = []
    if times_count:
        names.extend(time_slot_names(task_id)[:times_count])
    if interval_enabled:
        names.append(repeat_slot_name(task_id))
    if not names:
        raise ValueError("至少需要一个每天时间点或循环间隔")
    return tuple(names)


def configured_targets(task_id: str, times_count: int, interval_enabled: bool) -> tuple[str, ...]:
    """Configured targets plus the legacy base name for older interval installs."""
    names = schedule_targets(task_id, times_count, interval_enabled)
    name = _task_name(task_id)
    if name not in names:
        return (name,) + names
    return names


def _split_windows_command_line(command_line: str) -> tuple[str, ...]:
    """Parse the quoting rules used by Windows command-line arguments.

    Task Scheduler stores an executable and its argument string separately in
    task XML.  Comparing the parsed argv avoids accepting a different runner
    merely because its raw quoting differs.
    """
    if (type(command_line) is not str or len(command_line) > 32767
            or any(ord(char) < 32 for char in command_line)):
        raise ValueError("invalid task command line")
    result = []
    length = len(command_line)
    index = 0
    while index < length:
        while index < length and command_line[index] in " \t":
            index += 1
        if index >= length:
            break
        chars = []
        quoted = False
        started = False
        while index < length:
            if command_line[index] in " \t" and not quoted:
                break
            slashes = 0
            while index < length and command_line[index] == "\\":
                slashes += 1
                index += 1
            if index < length and command_line[index] == '"':
                chars.extend("\\" for _ in range(slashes // 2))
                if slashes % 2:
                    chars.append('"')
                    index += 1
                else:
                    index += 1
                    if quoted and index < length and command_line[index] == '"':
                        chars.append('"')
                        index += 1
                    else:
                        quoted = not quoted
                started = True
                continue
            chars.extend("\\" for _ in range(slashes))
            if index >= length or (command_line[index] in " \t" and not quoted):
                break
            chars.append(command_line[index])
            index += 1
            started = True
        if quoted:
            raise ValueError("unbalanced task command quoting")
        if started:
            result.append("".join(chars))
        while index < length and command_line[index] in " \t":
            index += 1
    return tuple(result)


def _argv_fingerprint(argv) -> str:
    """Hash a bounded argv tuple without exposing it in failure receipts."""
    if (type(argv) not in (tuple, list) or not argv or len(argv) > 16
            or any(type(value) is not str or not value or len(value) > 32767
                   or any(ord(char) < 32 for char in value) for value in argv)):
        raise ValueError("invalid task executable definition")
    payload = json.dumps(list(argv), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _task_exec_fingerprint(root) -> str:
    """Extract and fingerprint the sole, explicitly allowed Exec action.

    Task Scheduler XML can contain several action types.  This application only
    creates a direct ``Exec`` action, so accepting any additional action would
    make a post-write query appear valid while allowing an unowned side effect.
    The same fail-closed shape check is used for every native snapshot.
    """
    namespace = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    actions_nodes = root.findall(namespace + "Actions")
    if len(actions_nodes) != 1:
        raise ValueError("task executable definition is ambiguous")
    actions = actions_nodes[0]
    _xml_container(actions, ("Exec",), attributes=("Context",))
    action_nodes = list(actions)
    if len(action_nodes) != 1 or action_nodes[0].tag != namespace + "Exec":
        raise ValueError("task action definition is not owned")
    exec_node = action_nodes[0]
    _xml_container(exec_node, ("Command", "Arguments", "WorkingDirectory"))
    if _xml_text(exec_node, "WorkingDirectory", default=""):
        raise ValueError("task working directory is not owned")
    command = _xml_text(exec_node, "Command")
    arguments = _xml_text(exec_node, "Arguments", default="")
    argument_argv = _split_windows_command_line(arguments)
    return _argv_fingerprint((command, *argument_argv))


def _current_user_sid() -> str:
    """Read the process identity without environment/PATH lookup."""
    if os.name != "nt":
        raise ValueError("task identity is unavailable")
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    security.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                         ctypes.POINTER(wintypes.HANDLE)]
    security.OpenProcessToken.restype = wintypes.BOOL
    security.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    security.GetTokenInformation.restype = wintypes.BOOL
    security.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    security.ConvertSidToStringSidW.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    sid_text = wintypes.LPWSTR()
    try:
        if not security.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
            raise ValueError("task identity is unavailable")
        size = wintypes.DWORD()
        security.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        if not 0 < size.value <= 65536:
            raise ValueError("task identity is unavailable")
        data = ctypes.create_string_buffer(size.value)
        if not security.GetTokenInformation(token, 1, data, len(data), ctypes.byref(size)):
            raise ValueError("task identity is unavailable")
        sid = ctypes.cast(data, ctypes.POINTER(ctypes.c_void_p))[0]
        if not security.ConvertSidToStringSidW(sid, ctypes.byref(sid_text)):
            raise ValueError("task identity is unavailable")
        value = sid_text.value
        if type(value) is not str or not re.fullmatch(r"S-1-[0-9]+(?:-[0-9]+){1,15}", value):
            raise ValueError("task identity is unavailable")
        return value
    finally:
        cleanup_ok = True
        if sid_text and kernel.LocalFree(ctypes.cast(sid_text, ctypes.c_void_p)):
            cleanup_ok = False
        if token and not kernel.CloseHandle(token):
            cleanup_ok = False
        if not cleanup_ok:
            raise ValueError("task identity cleanup failed")


def _xml_container(parent, names, *, attributes=()):
    """Reject extensions, duplicate fields and non-formatting mixed text."""
    namespace = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    allowed = {namespace + name for name in names}
    if (set(parent.attrib) - set(attributes)
            or any(char not in " \t\r\n" for char in (parent.text or ""))):
        raise ValueError("task definition container is invalid")
    seen = set()
    for child in parent:
        if (child.tag not in allowed or child.tag in seen
                or any(char not in " \t\r\n" for char in (child.tail or ""))):
            raise ValueError("task definition contains unowned or duplicate fields")
        seen.add(child.tag)


def _xml_single(parent, name, *, optional=False):
    namespace = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    children = parent.findall(namespace + name)
    if len(children) != 1:
        if optional and not children:
            return None
        raise ValueError("task definition field is ambiguous")
    return children[0]


def _xml_text(parent, name, *, default=None):
    child = _xml_single(parent, name, optional=default is not None)
    if child is None:
        return default
    value = child.text or ""
    if child.attrib or list(child) or len(value) > 32767 or any(ord(c) < 32 for c in value):
        raise ValueError("task definition field is invalid")
    return value


def _installation_fingerprint(executable, mode, start_date, start_time, interval, sid):
    payload = [executable, mode, start_date, start_time, interval, sid,
               "InteractiveToken", "LeastPrivilege"]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=True,
                                     separators=(",", ":")).encode("ascii")).hexdigest()


def _task_settings_profile(root):
    """Validate the supported fixed default settings profile.

    The ordinary values and IdleSettings are also emitted by an unregistered
    Windows NewTask definition. Optional newer fields are accepted only at their
    documented schema defaults. Restart, network, maintenance and expiration
    policies are not created here and are deliberately unsupported.
    """
    defaults = {
        "MultipleInstancesPolicy": "IgnoreNew",
        "DisallowStartIfOnBatteries": "true", "StopIfGoingOnBatteries": "true",
        "AllowHardTerminate": "true", "StartWhenAvailable": "false",
        "RunOnlyIfNetworkAvailable": "false", "AllowStartOnDemand": "true",
        "Enabled": "true", "Hidden": "false", "RunOnlyIfIdle": "false",
        "WakeToRun": "false", "ExecutionTimeLimit": "PT72H", "Priority": "7",
        "UseUnifiedSchedulingEngine": "false",
        "DisallowStartOnRemoteAppSession": "false",
    }
    settings = _xml_single(root, "Settings", optional=True)
    if settings is None:
        return
    _xml_container(settings, (*defaults, "IdleSettings"))
    for name, expected in defaults.items():
        if _xml_text(settings, name, default=expected) != expected:
            raise ValueError("task settings profile is not owned")
    idle = _xml_single(settings, "IdleSettings", optional=True)
    if idle is not None:
        idle_defaults = {"Duration": "PT10M", "WaitTimeout": "PT1H",
                         "StopOnIdleEnd": "true", "RestartOnIdle": "false"}
        _xml_container(idle, idle_defaults)
        for name, expected in idle_defaults.items():
            if _xml_text(idle, name, default=expected) != expected:
                raise ValueError("task idle settings profile is not owned")


def _task_installation_fingerprint(root) -> str:
    """Bind supported Exec/trigger/principal fields and fixed settings profile."""
    namespace = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    _xml_container(root, ("RegistrationInfo", "Triggers", "Principals",
                          "Settings", "Actions"), attributes=("version",))
    if root.attrib.get("version", "1.3") not in ("1.2", "1.3"):
        raise ValueError("task schema version is unsupported")
    registration = _xml_single(root, "RegistrationInfo", optional=True)
    if registration is not None:
        metadata = ("URI", "Author", "Source", "Date", "Description",
                    "Version", "Documentation")
        _xml_container(registration, metadata)
        for child in registration:
            _xml_text(registration, child.tag.removeprefix(namespace))
    executable = _task_exec_fingerprint(root)
    principals = _xml_single(root, "Principals")
    _xml_container(principals, ("Principal",))
    if (len(principals) != 1
            or principals[0].tag != namespace + "Principal"):
        raise ValueError("task principal is ambiguous")
    principal = principals[0]
    _xml_container(principal, ("UserId", "LogonType", "RunLevel"), attributes=("id",))
    principal_id = principal.attrib.get("id")
    if ((principal_id is not None
         and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}", principal_id))
            or not {namespace + "UserId", namespace + "LogonType"}.issubset(
                {child.tag for child in principal})):
        raise ValueError("task principal definition is not owned")
    sid = _xml_text(principal, "UserId")
    if (not re.fullmatch(r"S-1-[0-9]+(?:-[0-9]+){1,15}", sid)
            or _xml_text(principal, "LogonType") != "InteractiveToken"
            # schtasks omits the schema's default LeastPrivilege value. An
            # explicit empty/unknown/elevated value must still fail closed.
            or _xml_text(principal, "RunLevel", default="LeastPrivilege") != "LeastPrivilege"):
        raise ValueError("task principal definition is not owned")
    actions = _xml_single(root, "Actions")
    # The native NewTask serializer omits both optional attributes for a sole
    # principal. Accept that exact shape or a matching explicit binding.
    expected_context = {} if principal_id is None else {"Context": principal_id}
    if actions.attrib != expected_context:
        raise ValueError("task action principal is not bound")
    triggers = _xml_single(root, "Triggers")
    _xml_container(triggers, ("CalendarTrigger", "TimeTrigger"))
    if len(triggers) != 1 or triggers[0].tag not in (namespace + "CalendarTrigger",
                                                    namespace + "TimeTrigger"):
        raise ValueError("task trigger definition is not owned")
    trigger = triggers[0]
    trigger_fields = (("StartBoundary", "Enabled", "ScheduleByDay")
                      if trigger.tag == namespace + "CalendarTrigger"
                      else ("StartBoundary", "Enabled", "Repetition"))
    _xml_container(trigger, trigger_fields)
    if _xml_text(trigger, "Enabled", default="true") != "true":
        raise ValueError("task trigger definition is not owned")
    try:
        start = datetime.fromisoformat(_xml_text(trigger, "StartBoundary"))
    except (ValueError, TypeError):
        raise ValueError("task start boundary is invalid") from None
    if start.tzinfo is not None or start.second or start.microsecond:
        raise ValueError("task start boundary is invalid")
    interval = None
    if trigger.tag == namespace + "CalendarTrigger":
        mode = "DAILY"
        daily = _xml_single(trigger, "ScheduleByDay")
        _xml_container(daily, ("DaysInterval",))
        if (len(daily) != 1 or daily[0].tag != namespace + "DaysInterval"
                or _xml_text(daily, "DaysInterval") != "1"):
            raise ValueError("task daily trigger is not owned")
    else:
        mode = "MINUTE"
        repetition = _xml_single(trigger, "Repetition")
        _xml_container(repetition, ("Interval", "StopAtDurationEnd"))
        if _xml_text(repetition, "StopAtDurationEnd", default="false") != "false":
            raise ValueError("task repetition is not owned")
        duration = _xml_text(repetition, "Interval")
        match = re.fullmatch(r"PT(?:(0|[1-9][0-9]*)H)?(?:(0|[1-9][0-9]*)M)?(?:(0)S)?", duration)
        if match is None or not any(value is not None for value in match.groups()):
            raise ValueError("task repetition interval is invalid")
        interval = int(match[1] or 0) * 60 + int(match[2] or 0)
        if not 1 <= interval <= 1439 or start.hour or start.minute:
            raise ValueError("task repetition interval is invalid")
    _task_settings_profile(root)
    return _installation_fingerprint(executable, mode, start.date().isoformat(),
                                     start.strftime("%H:%M"), interval, sid)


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
    """Only the ten owned tasks and the existing command shapes are accepted."""
    if (type(args) is not list or not args or len(args) > 13
            or any(type(value) is not str or not value or len(value) > 32767
                   or any(ord(char) < 32 for char in value) for value in args)
            or args[0] != "schtasks"):
        raise ValueError("invalid task command")
    owned = {name: key for key in TASK_NAMES for name in native_targets(key)}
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
            if (len(args) != 13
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
            or len(extra_times or ()) > MAX_DAILY_TIMES - 1):
        return [], f"每天执行时间最多 {MAX_DAILY_TIMES} 个，格式应为 HH:MM"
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
    return (sorted(times), "") if times else ([], "至少需要一个每天执行时间")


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
                         or not re.fullmatch(r"[0-9a-f]{64}", value["definition"])
                         or type(value.get("executable")) is not str
                         or not re.fullmatch(r"[0-9a-f]{64}", value["executable"])
                         or type(value.get("installation")) is not str
                         or not re.fullmatch(r"[0-9a-f]{64}", value["installation"]))):
                raise ValueError
            captured[name] = value
        except Exception:
            captured[name] = None
    return captured


def _same_snapshot(first, second) -> bool:
    return (first is not None and second is not None
            and (first.get("name"), first.get("state"), first.get("definition"),
                 first.get("executable"), first.get("installation"))
            == (second.get("name"), second.get("state"), second.get("definition"),
                second.get("executable"), second.get("installation")))


def _expected_executable(args):
    if type(args) is not list or len(args) < 6 or args[0:2] != ["schtasks", "/Create"]:
        raise ValueError("invalid task creation command")
    return _argv_fingerprint(_split_windows_command_line(args[5]))


def _expected_installation(args, sid, start_date):
    executable = _expected_executable(args)
    if type(sid) is not str or not re.fullmatch(r"S-1-[0-9]+(?:-[0-9]+){1,15}", sid):
        raise ValueError("invalid task principal")
    if len(args) == 11 and args[6:9] == ["/SC", "DAILY", "/ST"]:
        mode, start_time, interval = "DAILY", args[9], None
    elif (len(args) == 13 and args[6:9] == ["/SC", "MINUTE", "/MO"]
            and args[10:] == ["/ST", "00:00", "/F"]
            and re.fullmatch(r"[0-9]{1,4}", args[9]) and 1 <= int(args[9]) <= 1439):
        mode, start_time, interval = "MINUTE", "00:00", int(args[9])
    else:
        raise ValueError("invalid task trigger")
    if not _TIME.fullmatch(start_time):
        raise ValueError("invalid task trigger")
    return _installation_fingerprint(executable, mode, start_date, start_time, interval, sid)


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


def _apply_owned_schedule(create_specs, delete_names=(), *, require_existing=False) -> tuple[bool, str]:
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
    postcheck_definitions = {}
    expected_installations = {}
    expected_present = {name for name, _ in create_specs}
    expected_absent = set(delete_names)
    try:
        expected_executables = {name: _expected_executable(args)
                                for name, args in create_specs}
        sid = _current_user_sid() if create_specs else None
    except Exception:
        return False, "计划任务命令定义无法核实，未执行修改。"

    try:
        with operation_scope(deadline=deadline):
            before = _capture_owned_tasks(names, deadline=deadline)
            if any(value is None for value in before.values()):
                receipt, _, _ = _task_receipt(names, before, before)
                return False, "系统计划任务状态无法核实，未执行修改。" + receipt
            if require_existing and not any(value["state"] == "present" for value in before.values()):
                return False, "定时任务未安装"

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
                    # schtasks supplies today's date when /SD is omitted.  A
                    # command crossing local midnight may use either bounded
                    # day; no arbitrary past/future start boundary is accepted.
                    start_date = datetime.now().date().isoformat()
                    result = _run(args, deadline=deadline)
                    check = _capture_owned_tasks((name,), deadline=deadline)[name]
                    end_date = datetime.now().date().isoformat()
                    installations = {_expected_installation(args, sid, day)
                                     for day in (start_date, end_date)}
                    if (result.returncode != 0 or check is None
                            or check["state"] != "present"
                            or type(check.get("executable")) is not str
                            or check.get("executable") != expected_executables[name]
                            or check.get("installation") not in installations):
                        operation_failed = True
                        break
                    postcheck_definitions[name] = check.get("definition")
                    expected_installations[name] = check.get("installation")
                except Exception:
                    operation_failed = True
                    break

            if not operation_failed:
                for name in delete_names:
                    current = _capture_owned_tasks((name,), deadline=deadline)[name]
                    if not _same_snapshot(before.get(name), current):
                        operation_failed = True
                        break
                    if current["state"] == "absent":
                        continue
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
    desired = desired and all(
        after.get(name) is not None
        and after[name].get("definition") == postcheck_definitions.get(name)
        and after[name].get("executable") == expected_executables.get(name)
        and after[name].get("installation") == expected_installations.get(name)
        for name in expected_present)
    desired = desired and all(after.get(name) is not None and after[name]["state"] == "absent"
                              for name in expected_absent)
    if not operation_failed and not unknown and desired:
        return True, ""

    state = "unknown" if unknown else "partial" if changed else "failed"
    return False, f"计划任务操作未完整完成（{state}）；{receipt}。请重新查询后再操作。"


def _interval_desc(minutes: int) -> str:
    return f"每 {minutes // 60} 小时" if minutes % 60 == 0 else f"每 {minutes} 分钟"


def _validate_interval(minutes):
    if isinstance(minutes, bool) or not isinstance(minutes, (int, str)):
        return None, "间隔分钟数无效"
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return None, "间隔分钟数无效"
    if not 1 <= minutes <= 1439:
        return None, "间隔需在 1–1439 分钟之间（24 小时请用每天模式）"
    return minutes, ""


def _install_schedule(task_id: str, times=(), interval_minutes=None) -> tuple[bool, str]:
    """Install daily time-point slots and/or the interval slot; remove unused slots."""
    _task_name(task_id)
    if type(times) not in (list, tuple):
        return False, "每天时间格式无效"
    clean = []
    for value in times:
        if type(value) is not str or not _TIME.fullmatch(value):
            return False, "时间格式应为 HH:MM"
        if value not in clean:
            clean.append(value)
    if len(clean) > MAX_DAILY_TIMES:
        return False, f"每天执行时间最多 {MAX_DAILY_TIMES} 个"
    clean = sorted(clean)
    interval = None
    if interval_minutes is not None:
        interval, error = _validate_interval(interval_minutes)
        if error:
            return False, error
    if not clean and interval is None:
        return False, "至少需要一个每天时间点或循环间隔"
    try:
        command = _runner_command(task_id)
    except ValueError as exc:
        return False, str(exc)
    creates = []
    for slot, value in zip(time_slot_names(task_id), clean):
        creates.append((slot, ["schtasks", "/Create", "/TN", slot, "/TR", command,
                               "/SC", "DAILY", "/ST", value, "/F"]))
    if interval is not None:
        slot = repeat_slot_name(task_id)
        creates.append((slot, ["schtasks", "/Create", "/TN", slot, "/TR", command,
                               "/SC", "MINUTE", "/MO", str(interval), "/ST", "00:00", "/F"]))
    keep = {slot for slot, _ in creates}
    unused = tuple(slot for slot in native_targets(task_id) if slot not in keep)
    ok, error = _apply_owned_schedule(creates, unused)
    if not ok:
        return False, error
    action = _ACTIONS.get(task_id, "采集")
    if clean and interval is not None:
        return True, f"每天 {' / '.join(clean)} 与 {_interval_desc(interval)} 自动{action}"
    if clean:
        return True, f"每天 {' / '.join(clean)} 自动{action}"
    return True, f"{_interval_desc(interval)}自动{action}"


def _install_daily(task_id: str, time_str: str, extra_times=()) -> tuple[bool, str]:
    _task_name(task_id)
    times, error = _normalize_times(time_str, extra_times)
    if error:
        return False, error
    return _install_schedule(task_id, times)


def _install_interval(task_id: str, minutes: int) -> tuple[bool, str]:
    _task_name(task_id)
    interval, error = _validate_interval(minutes)
    if error:
        return False, error
    return _install_schedule(task_id, (), interval)


def _uninstall_task(task_id: str) -> tuple[bool, str]:
    # Legacy adapters remain callable directly.  Keep them on the same bounded
    # batch owner as installation instead of trusting schtasks' exit code.
    names = native_targets(task_id)
    ok, error = _apply_owned_schedule((), names, require_existing=True)
    if not ok:
        return False, error
    if task_id in ("chaohua", "douyin_index", "netease_fans"):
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
    return {"name": name, "state": "present",
            "definition": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "executable": _task_exec_fingerprint(root),
            "installation": _task_installation_fingerprint(root), "next_run": next_run}


_TASK_SERVICE_CLSID = "{0f87369f-a4e5-4cfc-bd3e-73e6154572dd}"
_COM_TASK_NOT_FOUND = -2147024894  # HRESULT 0x80070002 from ITaskFolder.GetTask


def _com_task_error_code(exc):
    """Extract the COM EXCEPINFO scode without exposing exception text."""
    args = getattr(exc, "args", None)
    if not isinstance(args, tuple) or len(args) < 3:
        return None
    info = args[2]
    if not isinstance(info, tuple) or len(info) < 6:
        return None
    code = info[5]
    return code if type(code) is int else None


def _run_status(when, code, running=False) -> dict:
    """Only pass a normalized local timestamp and an integer exit code to the task center."""
    if isinstance(when, datetime):
        when = when.strftime("%Y-%m-%d %H:%M:%S")
    stamp = _next_run_dt(when) if type(when) is str and len(when) <= 32 else None
    if type(code) is str and re.fullmatch(r"(?:-?[0-9]{1,10}|0[xX][0-9a-fA-F]{1,8})", code):
        code = int(code, 16 if code.lower().startswith("0x") else 10)
    if type(code) is not int or not -(2**31) <= code < 2**32:
        code = None
    # Never-run slots may return a sentinel date as well as SCHED_S_TASK_HAS_NOT_RUN.
    if stamp is None or stamp.year < 2000 or code == 0x41303:
        return {}
    return {"last_run": stamp.strftime("%Y-%m-%d %H:%M:%S"), "last_code": code,
            "running": running is True or code == 0x41301}


def _com_task_status(root, name: str) -> dict:
    """Read-only status and run times for one whitelisted task from Task Scheduler COM."""
    unknown = {"name": name, "state": "unknown", "next_run": "-",
               "error": "系统计划任务状态无法核实"}
    task = None
    try:
        try:
            task = root.GetTask(name)
        except Exception as exc:
            if _com_task_error_code(exc) == _COM_TASK_NOT_FOUND:
                return {"name": name, "state": "absent", "next_run": "-", "error": ""}
            return unknown
        next_run = "-"
        try:
            if bool(getattr(task, "Enabled", True)):
                value = task.NextRunTime
                if value is not None:
                    text = value.strftime("%Y/%m/%d %H:%M:%S")
                    if type(text) is str and len(text) <= 128:
                        next_run = text
        except Exception:
            next_run = "-"
        status = {"name": name, "state": "present", "next_run": next_run, "error": ""}
        try:
            last_run = task.LastRunTime
            try:
                code = task.LastTaskResult
            except Exception:
                code = None
            try:
                running = task.State == 4
            except Exception:
                running = False
            status.update(_run_status(last_run, code, running))
        except Exception:
            pass  # Optional run metadata must never change the installation state.
        return status
    finally:
        task = None


def _native_statuses_com(names, *, deadline=None, is_cancelled=None):
    """Fast in-process COM lookup for whitelisted targets; None asks caller to fall back."""
    try:
        import pythoncom
        import pywintypes
        import win32com.client
    except Exception:
        return None
    try:
        pythoncom.CoInitialize()
    except Exception:
        return None
    raw = service = root = None
    try:
        clsid = pywintypes.IID(_TASK_SERVICE_CLSID)
        raw = pythoncom.CoCreateInstance(
            clsid, None, getattr(pythoncom, "CLSCTX_SERVER", 21), pythoncom.IID_IDispatch)
        service = win32com.client.Dispatch(raw)
        service.Connect()
        root = service.GetFolder("\\")
        result = {}
        for name in names:
            if ((is_cancelled is not None and is_cancelled()) or
                    (deadline is not None and time.monotonic() >= deadline)):
                result[name] = {"name": name, "state": "unknown", "next_run": "-",
                                "error": "系统计划任务状态无法核实"}
                continue
            result[name] = _com_task_status(root, name)
        return result
    except Exception:
        return None
    finally:
        root = service = raw = None
        try:
            pythoncom.CoUninitialize()
        except Exception:
            pass


def _native_statuses_cli(checked, *, deadline=None, is_cancelled=None) -> dict[str, dict]:
    result = {}
    for name in checked:
        if is_cancelled is not None and is_cancelled():
            result[name] = {"name": name, "state": "unknown", "next_run": "-",
                            "error": "系统计划任务状态无法核实"}
            continue
        try:
            data = _query_task(name, deadline=deadline, is_cancelled=is_cancelled)
        except Exception:
            result[name] = {"name": name, "state": "unknown", "next_run": "-",
                            "error": "系统计划任务状态无法核实"}
            continue
        if not data:
            result[name] = {"name": name, "state": "absent", "next_run": "-", "error": ""}
            continue
        next_run = str(data.get("Next Run Time") or data.get("下次运行时间") or "-")[:128]
        previous = _run_status(
            data.get("Last Run Time") or data.get("上次运行时间"),
            data.get("Last Result") or data.get("上次结果") or data.get("上次运行结果"),
            (data.get("Status") or data.get("状态")) in ("Running", "正在运行", "运行中"))
        result[name] = {"name": name, "state": "present", "next_run": next_run, "error": "",
                        **previous}
    return result


def native_statuses(names, *, deadline=None, is_cancelled=None) -> dict[str, dict]:
    """Bounded read-only status / next-run lookup for whitelisted native targets.

    Prefers the in-process Task Scheduler COM API for exact whitelisted names and
    falls back to the guarded schtasks list query when COM is unavailable or a
    target cannot be classified. Does not return definition fingerprints; install
    and delete verification must keep using definition-bound native_snapshot.
    """
    if not isinstance(names, (list, tuple)) or len(names) > 128:
        raise ValueError("原生计划任务列表无效")
    owned = {value for key in TASK_NAMES for value in native_targets(key)}
    checked = []
    for name in names:
        if type(name) is not str or name not in owned:
            raise ValueError("未知的原生计划任务")
        if name not in checked:
            checked.append(name)
    result = _native_statuses_com(checked, deadline=deadline, is_cancelled=is_cancelled)
    if result is None:
        return _native_statuses_cli(checked, deadline=deadline, is_cancelled=is_cancelled)
    pending = [name for name in checked if result.get(name, {}).get("state") == "unknown"]
    if pending:
        result.update(_native_statuses_cli(pending, deadline=deadline, is_cancelled=is_cancelled))
    return result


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
    installed = [(value, _query_task(value)) for value in native_targets(task_id)]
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
