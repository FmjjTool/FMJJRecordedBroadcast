"""本软件注册的 Windows 计划任务总览（供「定时任务」管理页使用）。

十类任务各自独立，互不影响：
- FengMingTCDocMonitor         腾讯文档监控（每天 / 按间隔）
- FengMingTrackerMonitor       网媒账号追踪（每天 / 按间隔）
- FengMingMusicTrackerMonitor  音乐账号追踪（每天 / 按间隔）
- FengMingQuarkBackup          夸克网盘备份（每天 / 按间隔）
- FengMingWebwikiAnalytics     本地资料站访问统计（每天）
- FengMingFanGroupsMonitor     粉丝群 / QQ群人数快照（每天 / 按间隔）
- FengMingInfoCollect          信息获取作品增量（每天 / 按间隔）
- FengMingChaohuaCollect       微博超话采集（每天 / 按间隔）
- FengMingDouyinIndexCollect   抖音指数快照（每天 / 按间隔）
- FengMingNeteaseFansCollect   网易云乐迷团统计（每天 / 按间隔）
计划文本取自各页保存的配置，安装状态 / 下次运行取自 schtasks；计划设置统一由
「定时任务」页读写，功能页不再单独提供定时配置。
"""

from __future__ import annotations

import re
import time
from functools import wraps

from toolbox import account_tracker_task as _acc
from toolbox import content_collect_task as _content
from toolbox import fan_groups_task as _fan
from toolbox import info_collect_task as _info
from toolbox import quark_backup_task as _quark
from toolbox.config_manager import (load_convert_config, load_convert_config_readonly,
                                    save_convert_config)
from toolbox.tcdoc import task as _tcdoc
from toolbox.webwiki import analytics_task as _webwiki

# 任务 id → (模式键, 时间键, 间隔键)；模式键为 None 表示只支持每天
_CFG_KEYS = {
    "tcdoc": ("tcdoc_schedule_mode", "tcdoc_collect_time", "tcdoc_interval_minutes"),
    "tracker": ("tracker_schedule_mode", "tracker_collect_time", "tracker_interval_minutes"),
    "music": ("music_schedule_mode", "music_collect_time", "music_interval_minutes"),
    "quark": ("quark_schedule_mode", "quark_backup_time", "quark_interval_minutes"),
    "webwiki": (None, "webwiki_analytics_time", None),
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

# 任务 id → 页面 key（仅用于展示来源，不再作为设置入口）
_PAGE_KEYS = {
    "tcdoc": "tcdoc", "tracker": "tracker", "music": "music_tracker",
    "quark": "netdisk", "webwiki": "localwiki", "fangroups": "fan_groups",
    "info": "info_accounts",
    "chaohua": "weibo_chaohua", "douyin_index": "douyin_index",
    "netease_fans": "netease_fans",
}
# 站点访问统计的两个补采时间点（空 = 不启用）
_WEBWIKI_EXTRA_TIME_KEYS = ("webwiki_analytics_time2", "webwiki_analytics_time3")
_LABELS = {
    "tcdoc": ("腾讯文档监控", "指标 / 表格 / 修订记录 / 成员名单按选项采集"),
    "tracker": ("网媒账号追踪", "粉丝 / 关注 / 获赞等指标定时采集"),
    "music": ("音乐账号追踪", "网易云 / QQ音乐 / 酷狗等指标定时采集"),
    "quark": ("夸克网盘备份", "本地目录增量备份到网盘指定文件夹"),
    "webwiki": ("站点访问统计", "mandisa.wiki 后台访问统计每日采集"),
    "fangroups": ("粉丝群快照", "已订阅粉丝群 / QQ群的人数定时快照"),
    "info": ("作品增量", "信息获取账号的最新作品定时入库（只入库不下媒体）"),
    "chaohua": ("微博超话采集", "已订阅超话的最新帖子与互动指标定时入库"),
    "douyin_index": ("抖音指数快照", "已订阅达人的趋势与粉丝画像定时保存快照"),
    "netease_fans": ("网易云乐迷团统计", "已订阅歌手的乐迷团今日听歌与成员统计定时保存快照"),
}


def _webwiki_times(cfg: dict) -> list[str]:
    times = [str(cfg.get("webwiki_analytics_time") or "").strip()]
    times.extend(str(cfg.get(key) or "").strip() for key in _WEBWIKI_EXTRA_TIME_KEYS)
    return [value for value in dict.fromkeys(times) if value]


def _interval_text(value) -> str:
    try:
        minutes = max(1, int(value))
    except (TypeError, ValueError):
        return "按间隔"
    return f"每 {minutes // 60} 小时" if minutes % 60 == 0 else f"每 {minutes} 分钟"


def _schedule_text(cfg: dict, mode_key: str, time_key: str, interval_key: str) -> str:
    if mode_key and str(cfg.get(mode_key) or "daily") == "interval":
        return _interval_text(cfg.get(interval_key))
    return f"每天 {cfg.get(time_key) or '09:00'}"


def _next_run(data: dict) -> str:
    return str(data.get("Next Run Time") or data.get("下次运行时间") or "-").strip()


def list_tasks() -> list[dict]:
    """Compatibility list; unknown queries retain rows with installed=None."""
    return task_state()["tasks"]


def task_state() -> dict:
    """Strict read-only overview; an empty scheduler is distinct from query failure."""
    from toolbox import task_scheduler as scheduler
    cfg, config_ok, native = {}, True, []
    try:
        cfg = load_convert_config_readonly()
    except Exception:
        config_ok = False
    deadline = time.monotonic() + 60
    try:
        with scheduler.operation_scope(deadline=deadline):
            for task_id in _CFG_KEYS:
                for name in scheduler.native_targets(task_id):
                    try:
                        item = scheduler.native_snapshot(name, deadline=deadline)
                        native.append({"id": task_id, "name": name, "state": item["state"],
                                       "next_run": item["next_run"], "error": ""})
                    except Exception:
                        native.append({"id": task_id, "name": name, "state": "unknown", "next_run": "-",
                                       "error": "系统计划任务状态无法核实"})
    except Exception:
        known = {item["name"] for item in native}
        native.extend({"id": task_id, "name": name, "state": "unknown", "next_run": "-",
                       "error": "系统计划任务状态无法核实"}
                      for task_id in _CFG_KEYS for name in scheduler.native_targets(task_id) if name not in known)
    out = []
    for tid, (label, usage) in _LABELS.items():
        mode_key, time_key, interval_key = _CFG_KEYS[tid]
        if not config_ok:
            schedule = "设置不可读"
        elif tid == "webwiki":
            schedule = "每天 " + " / ".join(sorted(_webwiki_times(cfg)))
        else:
            schedule = _schedule_text(cfg, mode_key, time_key, interval_key)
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
    """读取某任务的计划设置：{mode: daily/interval, time: HH:MM, interval: 分钟}。"""
    mode_key, time_key, interval_key = _CFG_KEYS[task_id]
    cfg = load_convert_config()
    mode = str(cfg.get(mode_key) or "daily") if mode_key else "daily"
    if mode not in ("daily", "interval"):
        mode = "daily"
    try:
        interval = max(1, min(1439, int(cfg.get(interval_key) or 30)))
    except (TypeError, ValueError):
        interval = 30
    result = {
        "mode": mode if interval_key else "daily",
        "time": str(cfg.get(time_key) or "09:00"),
        "interval": interval,
        "interval_supported": bool(interval_key),
        "extra_times": ([str(cfg.get(key) or "") for key in _WEBWIKI_EXTRA_TIME_KEYS]
                        if task_id == "webwiki" else []),
    }
    if task_id in _content.TASK_NAMES:
        from toolbox.content_collect import get_settings
        result["collection"] = get_settings(task_id)
    elif task_id == "tcdoc":
        from toolbox.tcdoc.schedule_settings import get_settings
        result["collection"] = get_settings(cfg)
    return result


def _content_schedule(mode, time_text, interval) -> tuple[str, str, int]:
    """新内容任务统一校验，非法输入不保存订阅或计划。"""
    if mode not in ("daily", "interval"):
        raise ValueError("计划模式只支持每天或按间隔")
    if not isinstance(time_text, str) or not re.fullmatch(
            r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", time_text.strip()):
        raise ValueError("时间格式应为 HH:MM")
    if isinstance(interval, bool) or not isinstance(interval, (int, str)):
        raise ValueError("间隔分钟数无效")
    try:
        interval = int(interval)
    except ValueError as exc:
        raise ValueError("间隔分钟数无效") from exc
    if not 1 <= interval <= 1439:
        raise ValueError("间隔需在 1–1439 分钟之间")
    return mode, time_text.strip(), interval


def _validate_schedule(task_id, mode, time_text, interval, extra_times):
    """Validate the whole plan before any configuration or task side effect."""
    if type(task_id) is not str or task_id not in TASK_IDS:
        raise ValueError("未知的定时任务")
    if (type(time_text) is not str
            or any(ord(char) < 32 for char in time_text)):
        raise ValueError("时间格式应为 HH:MM")
    if type(mode) is not str:
        raise ValueError("计划模式只支持每天或按间隔")
    if (type(interval) not in (int, str)
            or isinstance(interval, str) and not re.fullmatch(r"[0-9]{1,4}", interval)):
        raise ValueError("间隔分钟数无效")
    mode, time_text, interval = _content_schedule(mode, time_text, interval)
    if mode == "interval" and _CFG_KEYS[task_id][2] is None:
        raise ValueError("该任务只支持每天执行")
    if task_id == "webwiki":
        _, error = _webwiki._normalize_times(time_text, extra_times)
        if error:
            raise ValueError(error)
        extra_times = [value.strip() for value in (extra_times or ())]
    elif extra_times not in (None, [], ()):
        raise ValueError("该任务不支持补采时间")
    return mode, time_text, interval, extra_times


def save_schedule(task_id: str, mode: str, time_text: str, interval: int,
                  extra_times=None, collection=None) -> None:
    """保存计划设置到全局配置（是否安装由 install() 负责）。"""
    mode, time_text, interval, extra_times = _validate_schedule(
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
    if mode_key:
        cfg[mode_key] = "interval" if mode == "interval" and interval_key else "daily"
    cfg[time_key] = str(time_text or "09:00").strip()
    if interval_key:
        cfg[interval_key] = interval
    if task_id == "webwiki":
        values = list(extra_times or [])
        for index, key in enumerate(_WEBWIKI_EXTRA_TIME_KEYS):
            cfg[key] = str(values[index] or "").strip() if index < len(values) else ""
    save_convert_config(cfg)
    # config_manager._write_json historically swallows filesystem errors.
    # Read back only the effective scheduling keys so install cannot claim that
    # persistence succeeded when the native task has already changed.
    persisted = load_convert_config()
    keys = ([time_key] + ([mode_key] if mode_key else [])
            + ([interval_key] if interval_key else []))
    if task_id == "webwiki":
        keys.extend(_WEBWIKI_EXTRA_TIME_KEYS)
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
    mode, time_text, interval, extra_times = _validate_schedule(
        task_id, mode, time_text, interval, extra_times)
    if task_id == "webwiki":
        registration = _webwiki.install_daily(time_text, extra_times or [])
    else:
        use_interval = mode == "interval" and _CFG_KEYS[task_id][2] is not None
        if task_id in _content.TASK_NAMES:
            registration = (_content.install_interval(task_id, interval) if use_interval
                            else _content.install_daily(task_id, time_text))
        elif task_id == "tcdoc":
            registration = (_tcdoc.install_interval(interval) if use_interval
                            else _tcdoc.install_daily(time_text))
        elif task_id == "quark":
            registration = (_quark.install_interval(interval) if use_interval
                            else _quark.install_daily(time_text))
        elif task_id == "fangroups":
            registration = (_fan.install_interval(interval) if use_interval
                            else _fan.install_daily(time_text))
        elif task_id == "info":
            registration = (_info.install_interval(interval) if use_interval
                            else _info.install_daily(time_text))
        elif task_id in _acc.TASK_NAMES:
            registration = (_acc.install_interval(task_id, interval) if use_interval
                            else _acc.install_daily(task_id, time_text))
        else:
            return False, "未知的定时任务"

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
