"""乐迷团统计 WebUI 适配（L2）：概览与确认后的抓取任务。"""

from __future__ import annotations

from toolbox import webui_netease_fans


class NeteaseFansService:
    def __init__(self, jobs=None):
        self.jobs = jobs

    def overview(self) -> dict:
        return webui_netease_fans.overview()

    def start_fetch(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        if not isinstance(payload, dict):
            raise ValueError("请求格式不正确")
        if payload.get("confirmed") is not True:
            raise ValueError("请先确认抓取并保存快照")
        artist = payload.get("artist")
        if (type(artist) is not str or not artist.strip()
                or len(artist.strip()) > 512):
            raise ValueError("请填写歌手 ID 或主页链接")
        job = self.jobs.submit(
            "netease_fans_fetch",
            lambda task: webui_netease_fans.fetch(
                dict(payload), on_progress=self._progress(task),
                on_log=task.log,
                is_cancelled=lambda: bool(task.cancel_requested)))
        return {"job": job.id}

    @staticmethod
    def _progress(task):
        def progress(fraction, text) -> None:
            task.update(str(text), fraction)
        return progress
