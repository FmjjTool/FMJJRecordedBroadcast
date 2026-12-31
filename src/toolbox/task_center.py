"""本软件注册的 Windows 计划任务总览（供「定时任务」管理页使用）。

十类任务各自独立，互不影响：
- FengMingTCDocMonitor         腾讯文档监控（每天 / 按间隔 / 同时）
- FengMingTrackerMonitor       网媒账号追踪（每天 / 按间隔 / 同时）
- FengMingMusicTrackerMonitor  音乐账号追踪（每天 / 按间隔 / 同时）
- FengMingQuarkBackup          夸克网盘备份（每天 / 按间隔 / 同时）
- FengMingWebwikiAnalytics     本地资料站访问统计（每天 / 按间隔 / 同时）
- FengMingFanGroupsMonitor     粉丝群 / QQ群人数快照（每天 / 按间隔 / 同时）
- FengMingInfoCollect          信息获取作品增量（每天 / 按间隔 / 同时）
- FengMingChaohuaCollect       微博超话采集（每天 / 按间隔 / 同时）
- FengMingDouyinIndexCollect   抖音指数快照（每天 / 按间隔 / 同时）
- FengMingNeteaseFansCollect   网易云乐迷团统计（每天 / 按间隔 / 同时）
每个任务可配置多个每天时间点（可增删），也可同时启用按间隔循环；计划文本取自
各页保存的配置，安装状态 / 下次运行取自 schtasks；计划设置统一由「定时任务」页
读写，功能页不再单独提供定时配置。
"""

from __future__ import annotations

import re
import time
from functools import wraps

from toolbox import content_collect_task as _content
from toolbox import task_run_store
from toolbox.task_progress import TaskProgress
from toolbox import task_scheduler as _scheduler
from toolbox.config_manager import load_convert_config, load_convert_config_readonly, save_convert_config

# 任务 id → (模式键, 首个时间键, 间隔键)
_CFG_KEYS = {
    "tcdoc": ("tcdoc_schedule_mode", "tcdoc_collect_time", "tcdoc_interval_minutes"),
    "tracker": ("tracker_schedule_mode", "tracker_collect_time", "tracker_interval_minutes"),
    "music": ("music_schedule_mode", "music_collect_time", "music_interval_minutes"),
    "quark": ("quark_schedule_mode", "quark_backup_time", "quark_interval_minutes"),
    "webwiki": ("webwiki_schedule_mode", "webwiki_analytics_time",
                "webwiki_interval_minutes"),
    "fangroups": ("fangroups_schedule_mode", "fangroups_snapshot_time",
                  "fangroups_interval_minutes"),
    "info": ("info_schedule_mode", "info_collect_time", "info_interval_minutes"),
    "chaohua": ("chaohua_schedule_mode", "chaohua_collect_time", "chaohua_interval_minutes"),
    "douyin_index": ("douyin_index_schedule_mode", "douyin_index_collect_time",
                     "douyin_index_interval_minutes"),
    "netease_fans": ("netease_fans_schedule_mode", "netease_fans_collect_time",
                     "netease_fans_interval_minutes"),
}
TASK_IDS = frozenset(_CFG_KEYS)

# 任务 id → 其余每天时间点列表键（首个时间点仍保存在原 *_time 键）
_EXTRA_TIME_KEYS = {
    "tcdoc": "tcdoc_extra_times",
    "tracker": "tracker_extra_times",
    "music": "music_extra_times",
    "quark": "quark_extra_times",
    "webwiki": "webwiki_extra_times",
    "fangroups": "fangroups_extra_times",
    "info": "info_extra_times",
    "chaohua": "chaohua_extra_times",
    "douyin_index": "douyin_index_extra_times",
    "netease_fans": "netease_fans_extra_times",
}

# 任务 id → 页面 key（仅用于展示来源，不再作为设置入口）
_PAGE_KEYS = {
    "tcdoc": "tcdoc", "tracker": "tracker", "music": "music_tracker",
    "quark": "netdisk", "webwiki": "localwiki", "fangroups": "fan_groups",
    "info": "info_accounts",
    "chaohua": "weibo_chaohua", "douyin_index": "douyin_index",
    "netease_fans": "netease_fans",
}
# 旧版站点访问统计的补采时间配置键（只读迁移到多时间列表，保存时清空）
_WEBWIKI_EXTRA_TIME_KEYS = ("webwiki_analytics_time2", "webwiki_analytics_time3")
_TIME_RE = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_LABELS = {
    "tcdoc": ("腾讯文档监控", "指标 / 表格 / 修订记录 / 成员名单按选项采集"),
    "tracker": ("网媒账号追踪", "粉丝 / 关注 / 获赞等指标定时采集"),
    "music": ("音乐账号追踪", "网易云 / QQ音乐 / 酷狗等指标定时采集"),
    "quark": ("夸克网盘备份", "本地目录增量备份到网盘指定文件夹"),
    "webwiki": ("站点访问统计", "mandisa.cn 后台访问统计每日采集"),
    "fangroups": ("粉丝群快照", "已订阅粉丝群 / QQ群的人数定时快照"),
    "info": ("作品增量", "信息获取账号的最新作品定时入库（只入库不下媒体）"),
    "chaohua": ("微博超话采集", "已订阅超话的最新帖子与互动指标定时入库"),
    "douyin_index": ("抖音指数快照", "已订阅达人的趋势与粉丝画像定时保存快照"),
    "netease_fans": ("网易云乐迷团统计", "已订阅歌手的乐迷团今日听歌与成员统计定时保存快照"),
}

_FAN_GROUPS_PLATFORMS = (("douyin", "抖音"), ("weibo", "微博"),
                         ("bilibili", "B站"), ("qqgroup", "QQ群"))
_FAN_GROUPS_PLATFORM_KEYS = tuple(key for key, _label in _FAN_GROUPS_PLATFORMS)


def _fangroups_platforms(cfg: dict) -> list[str]:
    """读取并校验粉丝群快照勾选的平台；未配置时默认四个平台全部抓取。"""
    if "fangroups_platforms" not in cfg:
        return list(_FAN_GROUPS_PLATFORM_KEYS)
    raw = cfg.get("fangroups_platforms")
    if type(raw) is not list or not 1 <= len(raw) <= len(_FAN_GROUPS_PLATFORM_KEYS):
        raise ValueError("粉丝群快照抓取平台设置无效，请到任务页重新保存")
    selected = set()
    for value in raw:
        if type(value) is not str or value not in _FAN_GROUPS_PLATFORM_KEYS or value in selected:
            raise ValueError("粉丝群快照抓取平台设置无效，请到任务页重新保存")
        selected.add(value)
    return [key for key in _FAN_GROUPS_PLATFORM_KEYS if key in selected]


def _normalize_fangroups_collection(collection) -> list[str]:
    if type(collection) is not dict or set(collection) != {"platforms"}:
        raise ValueError("粉丝群快照抓取平台设置无效")
    raw = collection.get("platforms")
    if type(raw) is not list or not raw:
        raise ValueError("请至少选择一个粉丝群抓取平台")
    selected = set()
    for value in raw:
        if type(value) is not str or value not in _FAN_GROUPS_PLATFORM_KEYS or value in selected:
            raise ValueError("粉丝群快照抓取平台设置无效")
        selected.add(value)
    return [key for key in _FAN_GROUPS_PLATFORM_KEYS if key in selected]


def get_fangroups_platforms(cfg: dict | None = None) -> tuple[str, ...]:
    """供粉丝群快照任务读取勾选平台；配置损坏时抛出错误而不是擅自抓全平台。"""
    if cfg is None:
        cfg = load_convert_config_readonly()
    if type(cfg) is not dict:
        raise ValueError("粉丝群快照配置无法读取")
    return tuple(_fangroups_platforms(cfg))


def _fangroups_collection(cfg: dict) -> dict:
    return {
        "fields": [{
            "name": "platforms",
            "type": "multiselect",
            "label": "抓取平台",
            "required": True,
            "choices": [{"value": key, "label": label}
                        for key, label in _FAN_GROUPS_PLATFORMS],
        }],
        "values": {"platforms": _fangroups_platforms(cfg)},
        "hint": "只抓取勾选平台中已启用且已订阅的账号 / 群；停用的群会跳过，历史保留。",
    }


def _parse_times(values, fallback="09:00") -> list[str]:
    times = []
    for value in values:
        if type(value) is not str:
            continue
        value = value.strip()
        if not value or not _TIME_RE.fullmatch(value):
            continue
        if value not in times:
            times.append(value)
    if not times:
        fallback = str(fallback or "09:00").strip()
        times = [fallback if _TIME_RE.fullmatch(fallback) else "09:00"]
    return sorted(times)[:_scheduler.MAX_DAILY_TIMES]


def _task_times(cfg: dict, task_id: str) -> list[str]:
    _mode_key, time_key, _interval_key = _CFG_KEYS[task_id]
    raw = [cfg.get(time_key)]
    extra = cfg.get(_EXTRA_TIME_KEYS[task_id])
    if isinstance(extra, (list, tuple)):
        raw.extend(extra)
    if task_id == "webwiki":
        raw.extend(cfg.get(key) for key in _WEBWIKI_EXTRA_TIME_KEYS)
    return _parse_times(raw, cfg.get(time_key) or "09:00")


def _task_mode(cfg: dict, task_id: str) -> str:
    mode_key = _CFG_KEYS[task_id][0]
    mode = str(cfg.get(mode_key) or "daily") if mode_key else "daily"
    return mode if mode in ("daily", "interval", "both") else "daily"


def _task_interval(cfg: dict, task_id: str) -> int:
    interval_key = _CFG_KEYS[task_id][2]
    try:
        value = max(1, min(1439, int(cfg.get(interval_key) or 30)))
    except (TypeError, ValueError):
        value = 30
    return value


def _interval_text(value) -> str:
    try:
        minutes = max(1, int(value))
    except (TypeError, ValueError):
        return "按间隔"
    return f"每 {minutes // 60} 小时" if minutes % 60 == 0 else f"每 {minutes} 分钟"


def _schedule_text(cfg: dict, task_id: str) -> str:
    mode = _task_mode(cfg, task_id)
    parts = []
    if mode in ("daily", "both"):
        parts.append("每天 " + " / ".join(_task_times(cfg, task_id)))
    if mode in ("interval", "both"):
        parts.append(_interval_text(_task_interval(cfg, task_id)))
    return " · ".join(parts) if parts else "每天 " + " / ".join(_task_times(cfg, task_id))


def configured_targets(task_id: str, cfg: dict) -> tuple[str, ...]:
    """该任务当前计划对应的原生任务名（含旧版间隔安装在主任务名的兼容项）。"""
    if type(task_id) is not str or task_id not in TASK_IDS:
        raise ValueError("未知的定时任务")
    mode = _task_mode(cfg, task_id)
    times = _task_times(cfg, task_id)
    return _scheduler.configured_targets(
        task_id,
        len(times) if mode in ("daily", "both") else 0,
        mode in ("interval", "both"))


def _next_run(data: dict) -> str:
    return str(data.get("Next Run Time") or data.get("下次运行时间") or "-").strip()


def list_tasks() -> list[dict]:
    """Compatibility list; unknown queries retain rows with installed=None."""
    return task_state()["tasks"]


def _display_result(task_id, receipt, slots):
    """Combine Windows launches with business receipts for display only, never for storage."""
    latest = max((slot for slot in slots if slot.get("state") == "present" and slot.get("last_run")),
                 key=lambda slot: slot["last_run"], default=None)
    if latest is None:
        return receipt
    launch = latest["last_run"]
    previous = ""
    if isinstance(receipt, dict):
        # A later manual test, or a run spanning the trigger, has its own authoritative result.
        previous = receipt.get("finished_at") or receipt.get("started_at") or ""
        stamp = _scheduler._next_run_dt(previous)
        previous = stamp.strftime("%Y-%m-%d %H:%M:%S") if stamp else ""
        if previous >= launch or receipt.get("status") == "running":
            return receipt
    code = latest.get("last_code")
    if latest.get("running"):
        status, summary = "running", "Windows 已启动任务，正在等待本次采集回执。"
    elif code is not None and code != 0:
        status = "failed"
        summary = f"Windows 计划任务退出码为 {code}，未收到本次采集回执，请检查任务日志。"
    else:
        status = "stale"
        summary = "Windows 有新的运行记录，但没有对应的采集回执，无法确认是否完成。"
    if previous:
        summary += f" 上一次有回执的时间为 {previous}。"
    return {"task_id": task_id, "status": status, "ok": False, "summary": summary,
            "started_at": launch, "finished_at": "", "succeeded": None, "total": None,
            "failed": None, "skipped": None, "failures": []}


def task_state() -> dict:
    """Strict read-only overview; an empty scheduler is distinct from query failure."""
    from toolbox import task_scheduler as scheduler
    cfg, config_ok, native = {}, True, []
    try:
        cfg = load_convert_config_readonly()
    except Exception:
        config_ok = False
    target_map = {}
    for task_id in _CFG_KEYS:
        try:
            target_map[task_id] = (configured_targets(task_id, cfg) if config_ok
                                   else scheduler.native_targets(task_id))
        except Exception:
            target_map[task_id] = scheduler.native_targets(task_id)
    deadline = time.monotonic() + 60
    names = []
    for task_id in _CFG_KEYS:
        for name in target_map[task_id]:
            if name not in names:
                names.append(name)
    try:
        with scheduler.operation_scope(deadline=deadline):
            statuses = scheduler.native_statuses(names, deadline=deadline)
    except Exception:
        statuses = {}
    for task_id in _CFG_KEYS:
        for name in target_map[task_id]:
            item = statuses.get(name)
            if item is None:
                native.append({"id": task_id, "name": name, "state": "unknown",
                               "next_run": "-", "error": "系统计划任务状态无法核实"})
            else:
                native.append({"id": task_id, "name": name, "state": item["state"],
                               "next_run": item["next_run"],
                               "error": item.get("error") or ""})
    try:
        last_results = task_run_store.load_all()
    except Exception:
        last_results = {}
    out = []
    for tid, (label, usage) in _LABELS.items():
        if not config_ok:
            schedule = "设置不可读"
        else:
            try:
                schedule = _schedule_text(cfg, tid)
            except Exception:
                schedule = "设置不可读"
        items = [item for item in native if item["id"] == tid]
        unknown = any(item["state"] == "unknown" for item in items)
        present = [item for item in items if item["state"] == "present"]
        next_values = [(scheduler._next_run_dt(item["next_run"]), item["next_run"]) for item in present]
        next_values = [item for item in next_values if item[0] is not None]
        out.append({
            "id": tid,
            "label": label,
            "usage": usage,
            "page": _PAGE_KEYS[tid],
            "task_name": scheduler.TASK_NAMES[tid],
            "schedule": schedule,
            "installed": None if unknown else bool(present),
            "query_state": "unknown" if unknown else "present" if present else "empty",
            "next_run": min(next_values, key=lambda item: item[0])[1] if next_values else "-",
            "native_tasks": [item["name"] for item in items],
            "last_result": _display_result(tid, last_results.get(tid),
                                           (statuses.get(item["name"]) or {} for item in present)),
        })
    unknown = any(item["state"] == "unknown" for item in native)
    state = "unknown" if unknown else "present" if any(item["state"] == "present" for item in native) else "empty"
    return {"tasks": out, "native_tasks": native, "query_state": state,
            "complete": not unknown and config_ok, "config_readable": config_ok,
            "error": "系统计划任务状态无法完整核实" if unknown else "计划设置不可读" if not config_ok else ""}


def _deletion_plans():
    from toolbox.task_deletion import PLANS
    return PLANS


def plan_task_deletion(payload) -> dict:
    return _deletion_plans().plan(payload)


def execute_task_deletion(payload, *, on_progress=None, is_cancelled=None) -> dict:
    return _deletion_plans().execute(payload, on_progress=on_progress, is_cancelled=is_cancelled)


def _scheduler_operation(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        from toolbox.task_scheduler import operation_scope
        with operation_scope(deadline=time.monotonic() + 90):
            return function(*args, **kwargs)
    return wrapped


def get_schedule(task_id: str) -> dict:
    """读取某任务的计划设置：mode（daily/interval/both）、times 列表与间隔分钟。"""
    mode_key, time_key, interval_key = _CFG_KEYS[task_id]
    cfg = load_convert_config()
    times = _task_times(cfg, task_id)
    result = {
        "mode": _task_mode(cfg, task_id),
        "time": times[0],
        "times": times,
        "interval": _task_interval(cfg, task_id),
        "interval_supported": bool(interval_key),
        "max_times": _scheduler.MAX_DAILY_TIMES,
        # 兼容旧界面：首个时间之外的时间点
        "extra_times": times[1:],
    }
    if task_id in _content.TASK_NAMES:
        from toolbox.content_collect import get_settings
        result["collection"] = get_settings(task_id)
    elif task_id == "tcdoc":
        from toolbox.tcdoc.schedule_settings import get_settings
        result["collection"] = get_settings(cfg)
    elif task_id == "fangroups":
        result["collection"] = _fangroups_collection(cfg)
    return result


def _validate_schedule(task_id, mode, time_text, interval, extra_times):
    """Validate the whole plan before any configuration or task side effect."""
    if type(task_id) is not str or task_id not in TASK_IDS:
        raise ValueError("未知的定时任务")
    if type(mode) is not str or mode not in ("daily", "interval", "both"):
        raise ValueError("计划模式只支持每天、按间隔或两者同时")
    if type(extra_times) not in (list, tuple, type(None)):
        raise ValueError("每天时间点格式不正确")
    times, error = _scheduler._normalize_times(time_text, extra_times or ())
    if error:
        raise ValueError(error)
    interval_value, error = _scheduler._validate_interval(interval)
    if error:
        raise ValueError(error)
    return mode, times, interval_value


def save_schedule(task_id: str, mode: str, time_text: str, interval: int,
                  extra_times=None, collection=None) -> None:
    """保存计划设置到全局配置（是否安装由 install() 负责）。"""
    mode, times, interval = _validate_schedule(
        task_id, mode, time_text, interval, extra_times)
    mode_key, time_key, interval_key = _CFG_KEYS[task_id]
    validated_collection = None
    if task_id in _content.TASK_NAMES:
        from toolbox.content_collect import get_settings, validate_settings
        values = get_settings(task_id)["values"] if collection is None else collection
        # 先完整校验但暂不写入订阅。这样计划配置的写入/读回失败时，
        # 不会留下已经变更的内容采集设置。
        validated_collection = validate_settings(task_id, values)
    cfg = load_convert_config()
    if task_id == "tcdoc":
        from toolbox.tcdoc.schedule_settings import (
            CONFIG_KEY, get_settings, validate_settings)
        values = get_settings(cfg)["values"] if collection is None else collection
        cfg[CONFIG_KEY] = validate_settings(values)["actions"]
    if task_id == "fangroups":
        platforms = (_fangroups_platforms(cfg) if collection is None
                     else _normalize_fangroups_collection(collection))
        cfg["fangroups_platforms"] = platforms
    if mode_key:
        cfg[mode_key] = mode
    cfg[time_key] = times[0]
    cfg[_EXTRA_TIME_KEYS[task_id]] = list(times[1:])
    if task_id == "webwiki":
        for key in _WEBWIKI_EXTRA_TIME_KEYS:
            cfg[key] = ""
    if interval_key:
        cfg[interval_key] = interval
    save_convert_config(cfg)
    # config_manager._write_json historically swallows filesystem errors.
    # Read back only the effective scheduling keys so install cannot claim that
    # persistence succeeded when the native task has already changed.
    persisted = load_convert_config()
    keys = [time_key, _EXTRA_TIME_KEYS[task_id]]
    if mode_key:
        keys.append(mode_key)
    if interval_key:
        keys.append(interval_key)
    if task_id == "webwiki":
        keys.extend(_WEBWIKI_EXTRA_TIME_KEYS)
    if task_id == "fangroups":
        keys.append("fangroups_platforms")
    if any(persisted.get(key) != cfg.get(key) for key in keys):
        raise ValueError("计划设置保存后无法核实")
    if task_id == "tcdoc":
        from toolbox.tcdoc.schedule_settings import CONFIG_KEY
        if persisted.get(CONFIG_KEY) != cfg.get(CONFIG_KEY):
            raise ValueError("采集选项保存后无法核实")
    if validated_collection is not None:
        from toolbox.content_collect import get_settings, save_settings
        save_settings(task_id, validated_collection)
        if get_settings(task_id)["values"] != validated_collection:
            raise ValueError("采集设置保存后无法核实")


def _native_install_receipt(task_id: str) -> str:
    """Return a credential-free snapshot for partial install outcomes."""
    from toolbox import task_scheduler as scheduler

    states = []
    try:
        names = scheduler.native_targets(task_id)
    except Exception:
        return "原生状态收据[unknown]"
    deadline = time.monotonic() + 25
    for name in names:
        try:
            snapshot = scheduler.native_snapshot(name, deadline=deadline)
            state = snapshot.get("state") if type(snapshot) is dict else None
            if state not in ("present", "absent"):
                state = "unknown"
        except Exception:
            state = "unknown"
        states.append(name + "=" + state)
    return "原生状态收据[" + "; ".join(states) + "]"


@_scheduler_operation
def install(task_id: str, mode: str, time_text: str, interval: int,
            extra_times=None, collection=None) -> tuple[bool, str]:
    """Register first, then persist settings so native failure preserves config."""
    mode, times, interval = _validate_schedule(
        task_id, mode, time_text, interval, extra_times)
    if task_id == "fangroups" and collection is not None:
        _normalize_fangroups_collection(collection)
    if mode == "interval":
        registration = _scheduler._install_schedule(task_id, (), interval)
    elif mode == "both":
        registration = _scheduler._install_schedule(task_id, times, interval)
    else:
        registration = _scheduler._install_schedule(task_id, times, None)

    if (type(registration) not in (tuple, list) or len(registration) != 2
            or type(registration[0]) is not bool or type(registration[1]) is not str):
        return False, "计划任务注册结果不可核实，计划设置未保存"
    if not registration[0]:
        return False, registration[1] + "；计划设置未保存"

    try:
        save_schedule(task_id, mode, time_text, interval, extra_times, collection)
    except Exception:
        # Native tasks may now be new while configuration remains old or was
        # only partly saved.  Do not claim success or attempt an unproven
        # rollback; return a fresh, fixed-name state receipt for reconciliation.
        return False, ("原生计划任务已注册，但计划设置保存失败；状态为 partial/unknown，"
                       "请重新查询并核对设置。" + _native_install_receipt(task_id))
    return True, registration[1]


def run_task(task_id: str, *, on_progress=None, is_cancelled=None) -> dict:
    """真实执行一次定时任务的同一业务入口，并返回结构化结果。

    不调用 schtasks /Run，也不修改 Windows 计划任务；与计划任务进程执行同一
    main / run 函数，执行期间由 task_run_store 的任务锁防重入。
    """
    if type(task_id) is not str or task_id not in TASK_IDS:
        raise ValueError("未知的定时任务")
    try:
        if task_id == "tcdoc":
            from toolbox.tcdoc import job
            return job.run_once(on_progress=on_progress, is_cancelled=is_cancelled)
        feedback = TaskProgress(on_progress, is_cancelled) if (
            on_progress is not None or is_cancelled is not None) else None
        if task_id in _content.TASK_NAMES:
            from toolbox import content_collect
            return content_collect.run(task_id, feedback=feedback,
                                       is_cancelled=feedback.is_set if feedback else None)
        if task_id in ("tracker", "music"):
            from toolbox import account_tracker_job
            return account_tracker_job.run_once(task_id, feedback=feedback)
        if task_id == "quark":
            from toolbox.quark import job
            return job.run_once(feedback=feedback)
        if task_id == "webwiki":
            from toolbox.webwiki import analytics_job
            return analytics_job.run_once(feedback=feedback)
        if task_id == "fangroups":
            from toolbox import fan_groups_task
            return fan_groups_task.run_once(feedback=feedback)
        if task_id == "info":
            from toolbox import info_collect_task
            return info_collect_task.run_once(feedback=feedback)
    except Exception:
        return task_run_store.rejected(task_id, "任务执行异常，请查看任务日志")
    raise ValueError("未知的定时任务")


def last_result(task_id: str) -> dict | None:
    if type(task_id) is not str or task_id not in TASK_IDS:
        raise ValueError("未知的定时任务")
    try:
        return task_run_store.last(task_id)
    except Exception:
        return None


def uninstall(task_id: str) -> tuple[bool, str]:
    """Compatibility single-group removal, using the same verified batch owner."""
    if type(task_id) is not str or task_id not in TASK_IDS:
        return False, "未知的定时任务"
    try:
        plan = plan_task_deletion({"scope": "selected", "ids": [task_id]})
        result = execute_task_deletion({"plan_id": plan["plan_id"], "confirmed": True})
    except ValueError:
        return False, "计划任务状态无法核实，未继续删除"
    if not result["ok"]:
        return False, "计划任务未全部删除，请重新查询逐项状态"
    if not result["deleted"]:
        return False, "定时任务未安装"
    return True, "定时任务已删除，订阅、采集历史和计划设置保留"
