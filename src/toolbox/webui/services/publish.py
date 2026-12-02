"""命名投稿 · B站投稿 WebUI 适配（L2）：概况、预检与确认上传任务。"""

from __future__ import annotations

from toolbox import webui_bili_publish
from toolbox.webui.jobs import JobCancelled


class PublishService:
    def __init__(self, jobs=None):
        self.jobs = jobs

    def overview(self) -> dict:
        return webui_bili_publish.overview()

    def precheck(self, payload: dict) -> dict:
        return webui_bili_publish.precheck(payload)

    def categories(self) -> dict:
        return webui_bili_publish.categories()

    def templates(self) -> dict:
        return webui_bili_publish.templates()

    def save_template(self, payload: dict) -> dict:
        return webui_bili_publish.save_template(payload)

    def history(self) -> dict:
        return webui_bili_publish.history()

    def allow_retry(self, payload: dict) -> dict:
        return webui_bili_publish.allow_retry(payload)

    def start_upload(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        if (type(payload) is not dict or set(payload) != {"plan_id", "confirmed"}
                or payload["confirmed"] is not True
                or type(payload["plan_id"]) is not str or len(payload["plan_id"]) != 64
                or any(char not in "0123456789abcdef" for char in payload["plan_id"])):
            raise ValueError("请先预检并明确确认有效投稿计划")
        job = self.jobs.submit(
            "bili_publish",
            lambda task: self._upload_job(task, dict(payload)))
        return {"job": job.id}

    def _upload_job(self, job, payload: dict) -> dict:
        def progress(fraction, text) -> None:
            job.update(str(text), fraction)

        def cancelled() -> bool:
            return bool(job.cancel_requested)

        try:
            result = webui_bili_publish.upload(
                payload, on_progress=progress, on_log=job.log,
                is_cancelled=cancelled)
            job.result = result
            return result
        except webui_bili_publish.PublishCancelled as exc:
            job.result = exc.result
            raise JobCancelled(str(exc)) from exc
        except webui_bili_publish.PublishFailure as exc:
            job.result = exc.result
            raise ValueError(str(exc)) from exc
