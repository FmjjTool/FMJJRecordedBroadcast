"""One-use scheduler deletion batches owned by task_center (no configuration writes).

Plans are ephemeral capabilities, not a second scheduler/configuration store. The
configuration owner supplies pinned read-only sessions; task_scheduler owns every
native command and the cross-process mutation lock.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time

from . import task_scheduler as scheduler
from .config_manager import convert_config_readonly_session

_TTL = 120.0
_CAPACITY = 16
_ERROR = "计划任务状态无法完整核实，请重新查询；未继续删除"


def _config_digest(config):
    data = json.dumps(config, sort_keys=True, ensure_ascii=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")
    if len(data) > 1024 * 1024:
        raise ValueError(_ERROR)
    return hashlib.sha256(data).hexdigest()


def _same(first, second):
    return (first["name"], first["state"], first["definition"]) == (
        second["name"], second["state"], second["definition"])


class DeletionPlans:
    def __init__(self):
        self._lock = threading.Lock()
        self._plans = {}

    @staticmethod
    def _selection(payload):
        if type(payload) is not dict:
            raise ValueError("删除范围格式不正确")
        if payload == {"scope": "all"}:
            return "all", tuple(scheduler.TASK_NAMES)
        if set(payload) != {"scope", "ids"} or payload["scope"] != "selected":
            raise ValueError("删除范围格式不正确")
        ids = payload["ids"]
        if (type(ids) is not list or not 1 <= len(ids) <= len(scheduler.TASK_NAMES)
                or any(type(item) is not str or item not in scheduler.TASK_NAMES for item in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("请选择有效且不重复的任务")
        return "selected", tuple(key for key in scheduler.TASK_NAMES if key in ids)

    def plan(self, payload):
        scope, ids = self._selection(payload)
        deadline = time.monotonic() + 60
        snapshots = []
        try:
            with scheduler.operation_scope(deadline=deadline):
                with convert_config_readonly_session() as config:
                    digest = _config_digest(config)
                    from . import task_center
                    for task_id in ids:
                        for name in task_center.configured_targets(task_id, config):
                            snapshot = scheduler.native_snapshot(name, deadline=deadline)
                            snapshots.append({"id": task_id, **snapshot})
        except Exception:
            raise ValueError(_ERROR) from None
        created = time.monotonic()
        token = secrets.token_hex(32)
        with self._lock:
            self._plans = {key: item for key, item in self._plans.items()
                           if created - item["created"] < _TTL}
            if len(self._plans) >= _CAPACITY:
                raise ValueError("删除预览数量已满，请稍后重试")
            self._plans[token] = {"created": created, "config": digest,
                                  "snapshots": snapshots, "scope": scope, "ids": ids}
        items = [{"id": item["id"], "name": item["name"], "state": item["state"]}
                 for item in snapshots]
        return {"plan_id": token, "scope": scope, "ids": list(ids), "expires_in": int(_TTL),
                "native_count": len(items), "installed_count": sum(x["state"] == "present" for x in items),
                "items": items, "note": "仅删除所列 Windows 计划；订阅、采集历史和计划设置保留。"}

    @staticmethod
    def validate_execute(payload):
        if (type(payload) is not dict or set(payload) != {"plan_id", "confirmed"}
                or payload["confirmed"] is not True
                or type(payload["plan_id"]) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", payload["plan_id"])):
            raise ValueError("请先预览并确认计划任务删除")
        return payload["plan_id"]

    def execute(self, payload, *, on_progress=None, is_cancelled=None):
        token = self.validate_execute(payload)
        with self._lock:
            plan = self._plans.pop(token, None)
        if plan is None or time.monotonic() - plan["created"] >= _TTL:
            raise ValueError("删除计划已过期或已使用，请重新预览")
        snapshots = plan["snapshots"]
        receipts = []
        deadline = time.monotonic() + 90
        cancelled = False
        error = ""

        def stop_requested():
            return bool(is_cancelled is not None and is_cancelled())

        try:
            if stop_requested():
                cancelled = True
            else:
                with scheduler.operation_scope(deadline=deadline, is_cancelled=stop_requested):
                    with convert_config_readonly_session() as config:
                        if _config_digest(config) != plan["config"]:
                            raise ValueError("计划设置已变化，请重新预览")
                        # Verify the entire bound set, including absent targets, before any mutation.
                        for expected in snapshots:
                            if stop_requested():
                                cancelled = True
                                break
                            actual = scheduler.native_snapshot(expected["name"], deadline=deadline,
                                                               is_cancelled=stop_requested)
                            if not _same(expected, actual):
                                raise ValueError("计划任务定义已变化，请重新预览")
                        if not cancelled:
                            for index, expected in enumerate(snapshots):
                                if stop_requested():
                                    cancelled = True
                                    break
                                if time.monotonic() >= deadline:
                                    raise ValueError("删除批次超过时限")
                                name = expected["name"]
                                actual = scheduler.native_snapshot(name, deadline=deadline,
                                                                   is_cancelled=stop_requested)
                                if not _same(expected, actual):
                                    raise ValueError("计划任务定义已变化，剩余项未继续删除")
                                receipt = {"id": expected["id"], "name": name,
                                           "before": expected["state"], "command_ok": None,
                                           "after": "absent", "state": "already_absent"}
                                if expected["state"] == "present":
                                    # A cancel request before this boundary must prevent the write.
                                    if stop_requested():
                                        cancelled = True
                                        break
                                    receipt.update(after="unknown", state="uncertain")
                                    receipts.append(receipt)
                                    try:
                                        receipt["command_ok"] = scheduler.delete_native(
                                            name, deadline=deadline, is_cancelled=stop_requested)
                                        # Always inspect after an attempted command, even on cancellation.
                                        # Reserve a separate bounded postcheck; never retry the delete.
                                        after = scheduler.native_snapshot(name, deadline=time.monotonic() + 10)
                                        receipt["after"] = after["state"]
                                        if after["state"] == "absent":
                                            receipt["state"] = "deleted"
                                        elif _same(expected, after):
                                            receipt["state"] = "failed"
                                        else:
                                            receipt["state"] = "uncertain"
                                    except Exception:
                                        receipt["state"] = "uncertain"
                                    if receipt["state"] != "deleted":
                                        error = "部分原生任务未确认删除，请核对逐项回执；不会自动重试"
                                else:
                                    receipts.append(receipt)
                                if on_progress is not None:
                                    on_progress(index + 1, len(snapshots), name)
                                if error:
                                    break
        except Exception:
            cancelled = cancelled or stop_requested()
            error = "" if cancelled else _ERROR
        completed = {item["name"] for item in receipts}
        receipts.extend({"id": item["id"], "name": item["name"], "before": item["state"],
                         "after": "unknown", "state": "unprocessed", "command_ok": None}
                        for item in snapshots if item["name"] not in completed)
        deleted = sum(x["state"] == "deleted" for x in receipts)
        absent = sum(x["state"] == "already_absent" for x in receipts)
        failed = sum(x["state"] == "failed" for x in receipts)
        uncertain = sum(x["state"] == "uncertain" for x in receipts)
        unprocessed = sum(x["state"] == "unprocessed" for x in receipts)
        if stop_requested():
            cancelled = True
        complete = not (error or cancelled or failed or uncertain or unprocessed)
        state = ("done" if complete else "uncertain" if uncertain else "cancelled" if cancelled
                 else "partial" if deleted or absent else "failed")
        return {"ok": complete, "state": state, "scope": plan["scope"], "ids": list(plan["ids"]),
                "total": len(snapshots), "deleted": deleted, "already_absent": absent,
                "failed": failed, "uncertain": uncertain, "unprocessed": unprocessed,
                "cancelled": cancelled, "partial": bool(deleted or absent) and not complete,
                "error": error, "receipts": receipts,
                "note": "回执反映逐项写后核对；不自动重试未知结果，不恢复已删除项。"}


PLANS = DeletionPlans()
