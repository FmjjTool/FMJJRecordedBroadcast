"""桌面录制控制桥的 Qt 控制器：在主线程打开/操作录制窗口。

由 `main.py` 创建并注入 `toolbox.live_record_bridge.DesktopBridge`。
HTTP 线程收到请求后经 `common.post_to_main` 切主线程，等待结果返回。
只暴露房间号级操作，不读取或返回任何凭据。
"""

from __future__ import annotations

import threading
import time

from toolbox.live_record_bridge_contract import MAX_CALL_TIMEOUT, checked_room, public_action, public_status

_CALL_TIMEOUT = 20.0
_MAX_PENDING_CALLS = 4


class DesktopRecordController:
    def __init__(self, app):
        self._app = app
        self._calls_lock = threading.RLock()
        self._pending = {}
        self._call_context = threading.local()

    def status(self) -> dict:
        return self.dispatch("status")

    def _status_on_main(self) -> dict:
        from toolbox import live_record

        win = getattr(self._app, "live_record_win", None)
        if win is None:
            return {"open": False, "platforms": _config_platforms(),
                    "note": "录制窗口未打开；显示已保存的配置状态。"}
        platforms = []
        for key, pane in win.panes.items():
            info = live_record.PLATFORMS.get(key) or {}
            anchors = []
            for anchor in pane.manager.anchors:
                anchors.append({
                    "room": str(anchor.room or ""),
                    "name": anchor.name or "",
                    "remark": anchor.remark or "",
                    "monitoring": bool(anchor.monitoring),
                    "recording": bool(anchor.recording),
                    "want_record": bool(getattr(anchor, "_want_record", False)),
                })
            platforms.append({"key": key,
                              "name": info.get("name") or key,
                              "anchors": anchors})
        return {"open": True, "platforms": platforms, "note": ""}

    def action(self, platform: str, room: str, action: str,
               extra: dict | None = None) -> dict:
        return self.dispatch("action", platform, room, action, extra)

    def dispatch(self, method: str, *args, cancelled=None) -> dict:
        """One admission/deadline per callback, including status reads.

        The bridge supplies its session event: a queued callback cannot become
        valid again after stop/start. An already started desktop operation is
        never forcibly interrupted, rolled back, or reported safely retryable.
        """
        if method == "action":
            from toolbox.live_record_bridge import _ACTIONS, _action_input
            platform, room, action, extra = args
            if type(action) is not str or action not in _ACTIONS:
                raise ValueError("不支持的操作")
            extra = _action_input(platform, room, action, extra)
            callback = lambda: public_action(
                self._do_action(platform, room, action, extra), action)
        elif method == "status" and not args:
            callback = lambda: public_status(self._status_on_main())
        else:
            raise ValueError("不支持的操作")
        deadline = time.monotonic() + _CALL_TIMEOUT
        upstream_deadline = getattr(cancelled, "deadline", None)
        if upstream_deadline is not None:
            if (type(upstream_deadline) not in (int, float) or
                    not 0 < upstream_deadline <= time.monotonic() + MAX_CALL_TIMEOUT):
                raise ValueError("录制请求时限无效")
            deadline = min(deadline, upstream_deadline)
        call = {"done": threading.Event(), "started": False,
                "cancelled": False, "deadline": deadline}
        identity = id(call)

        def rejected():
            execution = "unknown" if call["started"] else "not_started"
            return public_action({"ok": False, "execution": execution}, "start_record")

        def shutting_down():
            # 只在 Qt 线程检查，已入队的请求也不能在确认退出后重新打开窗口。
            window = getattr(self._app, "live_record_win", None)
            return (getattr(self._app, "_quitting", False)
                    or getattr(self._app, "_confirming_exit", False)
                    or getattr(window, "shutdown_pending", False)
                    or getattr(window, "shutdown_complete", False)
                    or getattr(window, "shutdown_incomplete", False))

        def checkpoint():
            with self._calls_lock:
                if (shutting_down() or call["cancelled"] or time.monotonic() >= call["deadline"] or
                        (cancelled is not None and cancelled.is_set())):
                    call["cancelled"] = True
                    raise TimeoutError("录制请求已取消或过期")

        def run():
            with self._calls_lock:
                if call["started"]:
                    return
                if call["done"].is_set():
                    self._pending.pop(identity, None)
                    return
                if (shutting_down() or call["cancelled"] or time.monotonic() >= call["deadline"] or
                        (cancelled is not None and cancelled.is_set())):
                    call["cancelled"] = True
                    call["result"] = rejected()
                    self._pending.pop(identity, None)
                    call["done"].set()
                    return
                call["started"] = True
            previous = getattr(self._call_context, "checkpoint", None)
            self._call_context.checkpoint = checkpoint
            try:
                result = callback()
            except Exception:
                # No exception/business text crosses the controller boundary.
                result = public_action({"ok": False, "execution": "unknown"},
                                       "start_record")
            finally:
                # A nested Qt callback must restore the enclosing request's
                # lease, rather than lending it the nested request's deadline.
                self._call_context.checkpoint = previous
            with self._calls_lock:
                if (time.monotonic() >= call["deadline"] or
                        (cancelled is not None and cancelled.is_set())):
                    call["cancelled"] = True
                call["result"] = rejected() if call["cancelled"] else result
                self._pending.pop(identity, None)
                call["done"].set()

        with self._calls_lock:
            if ((cancelled is not None and cancelled.is_set()) or
                    len(self._pending) >= _MAX_PENDING_CALLS):
                return rejected()
            self._pending[identity] = call
        try:
            if threading.current_thread() is threading.main_thread():
                run()
            else:
                from gui_qt import common
                common.post_to_main(run)
            call["done"].wait(timeout=max(0, call["deadline"] - time.monotonic()))
        except Exception:
            with self._calls_lock:
                call["cancelled"] = True
                self._pending.pop(identity, None)
                return rejected()
        with self._calls_lock:
            if not call["done"].is_set():
                call["cancelled"] = True
                # Keep the lease until Qt drains this callback. Otherwise a
                # blocked UI could accumulate unbounded expired closures.
                return rejected()
            return call["result"]

    def cancel_pending(self) -> None:
        """Wake waiters on bridge stop; started actions remain uncertain."""
        with self._calls_lock:
            for call in self._pending.values():
                call["cancelled"] = True
                execution = "unknown" if call["started"] else "not_started"
                call["result"] = public_action(
                    {"ok": False, "execution": execution}, "start_record")
                call["done"].set()

    def _checkpoint(self) -> None:
        check = getattr(self._call_context, "checkpoint", None)
        if check is not None:
            check()

    def _do_action(self, platform: str, room: str, action: str,
                   extra: dict | None = None) -> dict:
        from gui_qt.live_record_window import open_live_record_window

        extra = extra or {}
        # Opening the UI must not import the target room: add/control below is
        # the only owner of anchor mutations, after checking the action.
        self._checkpoint()
        win = open_live_record_window(self._app, platform=platform)
        self._checkpoint()
        pane = win.panes.get(platform)
        if pane is None:
            return {"ok": False, "message": "平台不存在"}
        manager = pane.manager
        if action == "import_anchors":
            return _import_anchors(pane, manager, platform, extra, self._checkpoint)
        anchor = next((item for item in manager.anchors
                       if str(item.room) == str(room)), None)
        if action == "add_anchor":
            if anchor is not None:
                return {"ok": False, "message": "该房间已在列表中"}
            return _add_anchor(pane, manager, platform, room, extra, self._checkpoint)
        if anchor is None:
            return {"ok": False, "message": "主播不存在"}
        self._checkpoint()
        if action == "start_monitor":
            if manager.set_monitoring(anchor, True) is not True:
                return {"ok": False, "execution": "unknown"}
            _start_monitor(manager, self._checkpoint)
            message = "已开启监控"
        elif action == "stop_monitor":
            if manager.set_monitoring(anchor, False) is not True:
                return {"ok": False, "execution": "unknown"}
            if not any(item.monitoring for item in manager.anchors):
                manager.stop_monitor()
            message = "已关闭监控"
        elif action == "start_record":
            intent = manager.request_start(anchor)
            if intent is None:
                return {"ok": False, "execution": "unknown"}
            ok, text = manager.start_record(anchor, intent=intent, check=self._checkpoint)
            if ok is not True:
                return {"ok": False, "execution": "unknown"}
            message = "已开始录制"
        elif action == "stop_record":
            anchor._want_record = False
            stopped = manager.stop_record(anchor)
            if stopped is not True:
                # False also covers an idle room. Persist the revoked intent,
                # but do not infer successful cleanup from a cleared UI flag.
                _save_pane(pane, self._checkpoint)
                return {"ok": False, "execution": "unknown"}
            message = "已请求停止录制"
        else:
            return {"ok": False, "message": "不支持的操作"}
        _save_pane(pane, self._checkpoint)
        return {"ok": True, "message": message}


def _start_monitor(manager, checkpoint) -> None:
    checkpoint()
    if not manager.running:
        manager.start_monitor()
        if not manager.running:
            raise RuntimeError("监控未能启动")


def _save_pane(pane, checkpoint) -> None:
    checkpoint()
    pane.model.refresh_all()
    checkpoint()
    # PlatformPane.save() discards this boolean. Check the existing window
    # writer directly so a rejected disk write cannot become a success receipt.
    if pane.win.save_state() is not True:
        raise RuntimeError("录制配置未能保存")


def _add_anchor(pane, manager, platform: str, room: str,
                extra: dict, checkpoint) -> dict:
    """新增一个主播：与桌面「添加主播」同样的落库路径（追加 + 刷新 + 保存）。"""
    from toolbox import live_record

    anchor = live_record.Anchor(
        platform=platform, room=room,
        name=str(extra.get("name") or ""),
        monitoring=bool(extra.get("monitoring", True)),
        remark=str(extra.get("remark") or ""),
        quality=str(extra.get("quality") or ""),
        quality_label=str(extra.get("quality_label") or ""),
        stop_minutes=int(extra.get("stop_minutes") or 0))
    anchor._want_record = bool(extra.get("want_record"))
    checkpoint()
    manager.anchors.append(anchor)
    if anchor.monitoring:
        _start_monitor(manager, checkpoint)
    if anchor._want_record:
        checkpoint()
        intent = manager.request_start(anchor)
        if intent is None:
            return {"ok": False, "execution": "unknown"}
        ok, _text = manager.start_record(anchor, intent=intent, check=checkpoint)
        if ok is not True:
            return {"ok": False, "execution": "unknown"}
    _save_pane(pane, checkpoint)
    return {"ok": True, "room": room, "message": "已添加主播"}


def _import_anchors(pane, manager, platform: str, extra: dict, checkpoint) -> dict:
    """批量导入：每行一个房间号或直播间链接，重复的跳过。"""
    from toolbox import live_record
    from toolbox.live_room_resolver import parse_room_input

    lines = [line.strip() for line in str(extra.get("text") or "").splitlines()
             if line.strip()]
    if not lines:
        return {"ok": False, "message": "请填写要导入的房间号或链接"}
    existing = {str(item.room) for item in manager.anchors}
    added = skipped = 0
    for line in lines:
        checkpoint()
        room = parse_room_input(platform, line)
        checkpoint()
        try:
            room = checked_room(room)
        except ValueError:
            skipped += 1
            continue
        if not room or room in existing:
            skipped += 1
            continue
        anchor = live_record.Anchor(platform=platform, room=room,
                                    monitoring=True)
        anchor._want_record = False
        checkpoint()
        manager.anchors.append(anchor)
        existing.add(room)
        added += 1
    if not added:
        return {"ok": False, "added": 0, "skipped": skipped,
                "message": "没有新增（全部重复或无法识别）"}
    _start_monitor(manager, checkpoint)
    _save_pane(pane, checkpoint)
    return {"ok": True, "added": added, "skipped": skipped,
            "message": "新增 %d 个房间%s" % (
                added, ("，跳过 %d" % skipped) if skipped else "")}


def _config_platforms() -> list[dict]:
    """录制窗口未打开时，从已保存状态返回主播配置（只读）。"""
    try:
        from toolbox import live_record
        state = live_record.load_state() or {}
    except Exception:
        return []
    rows = []
    for key, data in (state.get("platforms") or {}).items():
        info = live_record.PLATFORMS.get(key) or {}
        anchors = []
        for item in (data or {}).get("anchors") or []:
            item = item or {}
            anchors.append({
                "room": str(item.get("room") or ""),
                "name": item.get("name") or "",
                "remark": item.get("remark") or "",
                "monitoring": bool(item.get("monitoring")),
                "recording": False,
                "want_record": bool(item.get("want_record")
                                    or item.get("recording")),
            })
        if anchors:
            rows.append({"key": key, "name": info.get("name") or key,
                         "anchors": anchors})
    return rows
