"""超话、抖音指数与网易云乐迷团的订阅式定时采集用例（L3，Qt-free）。

表单、默认值与校验共用 FIELDS。只采明确勾选的目标；已有主题/达人/歌手只是候选。
超话复用访客引擎和原有长效库；指数仅保存原有格式快照；乐迷团复用 L3
netease_fans_service 保存快照，不回写资产或平台。
配置唯一 writer 为 content_collect_store，不触发全局初始化、登录或凭据迁移。
"""

from __future__ import annotations

import copy
import json
import re
import time

from toolbox import content_collect_store as store
from toolbox import task_run_store
from toolbox.output_privacy import json_bytes, public_payload

FIELDS = {
    "chaohua": [
        {"name": "targets", "label": "采集超话", "type": "multiselect", "default": [], "required": True,
         "empty_hint": "尚无可选超话，请先在微博超话完成一次采集后重新打开设置"},
        {"name": "max_pages", "label": "每频道页数", "type": "int", "default": 3,
         "min": 1, "max": 20},
    ],
    "douyin_index": [
        {"name": "targets", "label": "采集达人", "type": "multiselect", "default": [], "required": True,
         "empty_hint": "尚无可选达人，请先在抖音指数完成一次抓取后重新打开设置"},
        {"name": "days", "label": "统计范围", "type": "select", "default": 30,
         "choices": [{"value": days, "label": f"近 {days} 天"}
                     for days in (30, 90, 180, 365)]},
    ],
    "netease_fans": [
        {"name": "targets", "label": "采集歌手", "type": "multiselect", "default": [], "required": True,
         "empty_hint": "尚无可选歌手，请先在「采集工具 → 乐迷团统计」完成一次抓取后重新打开设置"},
    ],
}
LABELS = {"chaohua": "微博超话采集", "douyin_index": "抖音指数快照",
          "netease_fans": "乐迷团统计快照"}
MAX_TARGETS = 50
TARGET_INTERVAL = 1.0


def _kind(kind: str) -> str:
    if kind not in FIELDS:
        raise ValueError("未知的内容采集任务")
    return kind


def _target_id(kind: str, value) -> str:
    if not isinstance(value, str):
        raise ValueError("采集对象 ID 格式不正确")
    value = value.strip()
    if kind == "chaohua":
        match = re.fullmatch(r"(?:1022:)?(10080[0-9a-fA-F]{10,80})", value)
        if match:
            return match.group(1).lower()
    elif kind == "netease_fans":
        if re.fullmatch(r"[1-9][0-9]{0,18}", value) and int(value) <= 2**63 - 1:
            return value
    elif re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        return value
    raise ValueError("采集对象 ID 格式不正确")


def validate_settings(kind: str, values, require_targets: bool = True) -> dict:
    """只接受字段表声明的参数；拒绝布尔整数、超限参数和任意 URL。"""
    _kind(kind)
    if not isinstance(values, dict):
        raise ValueError("采集设置格式不正确")
    clean = {}
    for field in FIELDS[kind]:
        name = field["name"]
        value = values.get(name, copy.deepcopy(field["default"]))
        if field["type"] == "multiselect":
            if not isinstance(value, list) or len(value) > MAX_TARGETS:
                raise ValueError(f"采集对象最多 {MAX_TARGETS} 个")
            value = list(dict.fromkeys(_target_id(kind, item) for item in value))
            if require_targets and not value:
                raise ValueError("请至少勾选一个采集对象")
        else:
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise ValueError(field["label"] + "格式不正确")
            try:
                value = int(value)
            except (ValueError, TypeError) as exc:
                raise ValueError(field["label"] + "格式不正确") from exc
            if field["type"] == "int" and not field["min"] <= value <= field["max"]:
                raise ValueError(f"{field['label']}需在 {field['min']}–{field['max']} 之间")
            if field["type"] == "select" and value not in [item["value"] for item in field["choices"]]:
                raise ValueError(field["label"] + "不在支持范围内")
        clean[name] = value
    return clean


def get_settings(kind: str) -> dict:
    _kind(kind)
    values = validate_settings(kind, store.load()["collectors"].get(kind, {}), False)
    fields = copy.deepcopy(FIELDS[kind])
    if kind == "chaohua":
        raw_choices = store.topic_choices()
    elif kind == "douyin_index":
        raw_choices = store.index_choices()
    else:
        raw_choices = store.fans_choices()
    choices = {}
    for item in raw_choices:
        try:
            identity = _target_id(kind, item.get("value"))
        except (ValueError, AttributeError):
            continue
        label = " ".join(str(item.get("label") or identity).split())[:100]
        choices.setdefault(identity, {"value": identity, "label": label})
    for identity in values["targets"]:
        choices.setdefault(identity, {"value": identity, "label": identity + "（已订阅）"})
    fields[0]["choices"] = list(choices.values())
    result = {"fields": fields, "values": values}
    if kind == "netease_fans":
        result["hint"] = "乐迷团公开成员统计匿名可读；今日听歌 / 笔记人数需已登录网易云，未登录时可能为 0。"
    return result


def save_settings(kind: str, values) -> dict:
    clean = validate_settings(kind, values)
    store.save(kind, clean)
    return clean


class CollectCancelled(Exception):
    """停止后保留已经完成的目标，不把未完成目标记作成功。"""


class _OutputRejected(ValueError):
    """An output refusal with no message, distinct from a collector failure."""


def _check_cancel(is_cancelled) -> None:
    if is_cancelled and is_cancelled():
        raise CollectCancelled("已取消后续采集，已保存结果保留")


def _target_cooldown(is_cancelled) -> None:
    """目标之间保留一秒冷却；短等待使取消无需等完整冷却结束。"""
    deadline = time.monotonic() + TARGET_INTERVAL
    while True:
        _check_cancel(is_cancelled)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.1, remaining))


def _collect_topic(identity: str, settings: dict, is_cancelled) -> dict:
    from platforms import weibo_chaohua as wch
    from platforms import weibo_chaohua_store as chs

    class Flag:
        def is_set(self):
            return bool(is_cancelled and is_cancelled())

    flag = Flag()
    started = time.time()
    client = wch.ChaohuaClient(identity, stop_event=flag)
    try:
        info = client.fetch_overview()
        _check_cancel(is_cancelled)
        channels = [{"name": item.get("name") or "频道",
                     "flow_id": item["flow_id"], "max_pages": settings["max_pages"]}
                    for item in info.get("channels") or []
                    if isinstance(item, dict) and item.get("flow_id")]
        if not channels:
            raise ValueError("未获取到可采集频道")
        data = client.crawl(channels)
        stopped = flag.is_set()
        info.setdefault("topic_id", identity)
        saved = chs.save_crawl(info, data, started, time.time(),
                               status="stopped" if stopped else "done")
        if stopped:
            raise CollectCancelled("已取消，已采集部分已保存")
        return {"posts": len(wch.merge_posts(data)),
                "new_posts": int(saved.get("new_posts") or 0)}
    except wch.ChaohuaStopped as exc:
        raise CollectCancelled("已取消，本次采集未完成") from exc
    finally:
        session = getattr(client, "session", None)
        if session is not None:
            session.close()


def _collect_index(identity: str, settings: dict, is_cancelled) -> dict:
    from platforms import douyin_index as dxi

    def progress(_message):
        _check_cancel(is_cancelled)

    data = dxi.fetch_daren_all(identity, days=settings["days"], progress=progress)
    _check_cancel(is_cancelled)
    dxi.save_snapshot(data)
    return {"videos": len(data.get("videos") or [])}


def _collect_fans(identity: str, settings: dict, is_cancelled) -> dict:
    from toolbox import netease_fans_service as svc

    _check_cancel(is_cancelled)
    result = svc.fetch_and_save(identity, is_cancelled=is_cancelled)
    data = result["data"]
    stats = data["stats"]
    return {"artist": data["artist"]["name"],
            "total_members": stats["total_members"],
            "played_song_uv": stats["played_song_uv"],
            "fans_note_uv": stats["fans_note_uv"]}


def _result(kind: str) -> dict:
    return {"kind": kind, "ok": False, "status": "pending", "total": 0,
            "succeeded": 0, "failed": 0, "skipped": 0, "cancelled": False,
            "results": []}


def _task_payload(outcome: dict) -> dict:
    """把采集结果映射为任务页的统一状态：成功 / 部分成功 / 失败。"""
    status = outcome.get("status")
    if status == "done":
        status = "success"
    elif status == "failed":
        status = "partial" if int(outcome.get("succeeded") or 0) > 0 else "failed"
    elif status not in ("skipped", "cancelled", "busy"):
        status = "failed"
    failures = []
    for item in outcome.get("results") or []:
        if not isinstance(item, dict) or item.get("ok") or item.get("cancelled"):
            continue
        reason = item.get("error") or "采集或保存失败"
        failures.append({"name": str(item.get("id") or ""), "reason": reason})
    return {"status": status, "ok": bool(outcome.get("ok")), "summary": outcome.get("summary"),
            "total": outcome.get("total"), "succeeded": outcome.get("succeeded"),
            "failed": outcome.get("failed"), "skipped": outcome.get("skipped"),
            "failures": failures}


def run(kind: str, on_log=None, is_cancelled=None, *, feedback=None) -> dict:
    """单类任务防重入；目标顺序执行，单目标异常不阻断其余目标。"""
    _kind(kind)
    outcome = _result(kind)
    started_at = None

    def say(message):
        try:
            message = store.clean_log_message(message)
        except Exception:  # noqa: BLE001 - unsafe output must reach neither sink
            return
        store.log(kind, message)
        if on_log:
            on_log(message)

    def _finish_run():
        try:
            final = json.loads(json_bytes(public_payload(outcome)))
        except Exception:  # noqa: BLE001 - even fixed failure text may be a secret
            raise _OutputRejected() from None
        if started_at is None:
            # 未拿到运行锁，只把拒绝结果交给本次调用者，保留正在执行的那一轮。
            if feedback:
                return task_run_store.rejected(kind, final["summary"], busy=final["status"] == "busy")
            return final
        record = task_run_store.finish(kind, _task_payload(final), started_at=started_at)
        # 任务页和「上次采集」共用成功 / 部分成功口径，命令行维持原有返回结构。
        return record if feedback else final

    def _collect_locked():
        try:
            if feedback:
                feedback.report("读取订阅列表")
                _check_cancel(is_cancelled)
            settings = validate_settings(kind, store.load()["collectors"].get(kind, {}), False)
            targets = settings["targets"]
            outcome["total"] = len(targets)
            if not targets:
                outcome.update(ok=True, status="skipped", summary="没有已订阅对象，本次跳过")
                say(outcome["summary"])
                return _finish_run()
            if kind == "chaohua":
                collect = _collect_topic
            elif kind == "douyin_index":
                collect = _collect_index
            else:
                collect = _collect_fans
            stage = {"chaohua": "已处理超话", "douyin_index": "已处理达人",
                     "netease_fans": "已处理歌手"}[kind]
            if feedback:
                feedback.report(stage, 0, len(targets))
            say(f"{LABELS[kind]}开始：{len(targets)} 个订阅对象")
            for index, identity in enumerate(targets, 1):
                _check_cancel(is_cancelled)
                if index > 1:
                    _target_cooldown(is_cancelled)
                say(f"采集对象 {index}/{len(targets)}")
                try:
                    details = collect(identity, settings, is_cancelled)
                    outcome["results"].append({"id": identity, "ok": True, **details})
                    outcome["succeeded"] += 1
                    say(f"对象 {index}/{len(targets)}已保存")
                except CollectCancelled:
                    outcome["results"].append({"id": identity, "ok": False, "cancelled": True})
                    raise
                except Exception:
                    if is_cancelled and is_cancelled():
                        outcome["results"].append({"id": identity, "ok": False, "cancelled": True})
                        raise CollectCancelled("已取消后续采集，已保存结果保留") from None
                    outcome["failed"] += 1
                    outcome["results"].append({"id": identity, "ok": False,
                                               "error": "采集或保存失败，请检查网络、登录状态与写入权限"})
                    say(f"对象 {index}/{len(targets)}采集或保存失败，继续其余对象")
                if feedback:
                    feedback.report(stage, index, len(targets))
            outcome.update(ok=outcome["failed"] == 0,
                           status="done" if outcome["failed"] == 0 else "failed")
        except CollectCancelled:
            outcome.update(status="cancelled", cancelled=True)
        except _OutputRejected:
            raise
        except Exception:
            outcome.update(status="failed", failed=max(1, outcome["failed"]),
                           summary="采集任务无法开始，请检查订阅设置与写入权限")
        outcome["skipped"] = max(outcome["skipped"], outcome["total"] -
                                 outcome["succeeded"] - outcome["failed"])
        outcome.setdefault("summary", f"{LABELS[kind]}：成功 {outcome['succeeded']} / "
                           f"失败 {outcome['failed']} / 未完成 {outcome['skipped']}"
                           + (" · 已取消" if outcome["cancelled"] else ""))
        say(outcome["summary"])
        return _finish_run()

    try:
        with store.exclusive_lock("run-" + kind):
            started_at = task_run_store.begin(kind)
            try:
                return _collect_locked()
            except _OutputRejected:
                task_run_store.fail(kind, "执行结果无法安全展示，请查看任务日志",
                                    started_at=started_at)
                raise
    except store.LockBusy:
        outcome.update(status="busy", skipped=1, summary="同类采集任务正在运行，本次未重复执行")
    except store.SettingsError:
        outcome.update(status="failed", failed=1, summary="采集任务无法开始，请检查订阅设置与写入权限")
    say(outcome["summary"])
    return _finish_run()


def main(kind: str) -> int:
    """无窗口入口；不运行全局配置迁移或初始化登录模块。"""
    try:
        return 0 if run(kind)["ok"] else 1
    except Exception:
        if kind in FIELDS:
            store.log(kind, "采集任务未能完成，请检查订阅设置")
        return 1
