"""账户追踪（音乐 / 网媒）WebUI 适配（L2）：概览、历史、批量采集与导出图片。"""

from __future__ import annotations

import threading

from toolbox import webui_trackers
from toolbox.webui.jobs import JobCancelled


_COLLECT_LOCK = threading.Lock()


class TrackerService:
    def __init__(self, jobs=None):
        self.jobs = jobs

    def music(self) -> dict:
        return webui_trackers.music_overview()

    def media(self) -> dict:
        return webui_trackers.media_overview()

    def music_history(self, name: str, limit: int = 50) -> dict:
        return webui_trackers.music_history(name, limit)

    def media_history(self, name: str, limit: int = 50) -> dict:
        return webui_trackers.media_history(name, limit)

    def media_live_history(self, name: str, limit: int = 50, offset: int = 0,
                           sort: str = "", direction: str = "") -> dict:
        return webui_trackers.media_live_history(name, limit, offset, sort, direction)

    def _submit_collect(self, kind: str, work, *, serialize: bool = True) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        if serialize and not _COLLECT_LOCK.acquire(blocking=False):
            raise ValueError("正在采集账号数据或直播历史，请等待任务结束后重试")

        def run(task):
            try:
                result = work(task)
                if result.get("cancelled") or task.cancel_requested:
                    if not result.get("cancelled"):
                        result = dict(result, cancelled=True,
                                      summary="采集已取消；已完成部分已保留")
                    result = webui_trackers.public_result(result)
                    task.result = result
                    if result.get("summary"):
                        task.log(result["summary"])
                    raise JobCancelled()
                return result
            except JobCancelled:
                raise
            except webui_trackers.TrackerOutputError:
                raise
            except Exception:
                raise ValueError("账号采集失败，请稍后重试") from None
            finally:
                if serialize:
                    _COLLECT_LOCK.release()

        try:
            job = self.jobs.submit(kind, run)
        except Exception:
            if serialize:
                _COLLECT_LOCK.release()
            raise ValueError("无法创建采集任务，请稍后重试") from None
        return {"job": job.id}

    def start_collect(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        kind = str(payload.get("kind") or "")
        if kind not in ("music", "media"):
            raise ValueError("未知账号类型")
        return self._submit_collect(
            "tracker_collect",
            lambda task: webui_trackers.collect_all(
                dict(payload), on_progress=self._progress(task),
                on_log=task.log,
                is_cancelled=lambda: bool(task.cancel_requested)),
            serialize=kind == "media")

    def start_live_collect(self, payload: dict) -> dict:
        targets = webui_trackers.prepare_media_live_collect(payload)
        return self._submit_collect(
            "tracker_live_collect",
            lambda task: webui_trackers.collect_media_live_history(
                targets, on_progress=self._progress(task), on_log=task.log,
                is_cancelled=lambda: bool(task.cancel_requested)))

    def export_png(self, payload: dict) -> dict:
        return webui_trackers.export_png(dict(payload))

    def groups(self, kind: str) -> dict:
        return webui_trackers.groups(kind)

    def export_group_png(self, payload: dict) -> dict:
        return webui_trackers.group_png(dict(payload))

    @staticmethod
    def _progress(task):
        def progress(done, total, text) -> None:
            fraction = (float(done) / total) if total else None
            task.update(str(text), fraction)
        return progress
