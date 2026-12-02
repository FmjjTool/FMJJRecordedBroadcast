"""票务解析 WebUI 适配（L2）：缓存概览、解析任务与导出任务。"""

from __future__ import annotations

from toolbox import webui_tickets
from toolbox.webui.jobs import JobCancelled


class TicketsService:
    def __init__(self, jobs=None):
        self.jobs = jobs

    def overview(self) -> dict:
        return webui_tickets.overview()

    def start_parse(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        payload = webui_tickets.prepare_payload(payload)
        job = self.jobs.submit(
            "tickets_parse",
            lambda task: webui_tickets.parse(
                dict(payload), on_log=task.log,
                is_cancelled=lambda: bool(task.cancel_requested)))
        return {"job": job.id}

    def start_details(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        payload = webui_tickets.prepare_selection(payload)
        job = self.jobs.submit(
            "tickets_details", lambda task: self._selection_job(task, dict(payload), False))
        return {"job": job.id}

    def start_export(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        payload = webui_tickets.prepare_selection(payload)
        job = self.jobs.submit(
            "tickets_export",
            lambda task: self._selection_job(task, dict(payload), True))
        return {"job": job.id}

    def _selection_job(self, job, payload: dict, exporting: bool) -> dict:
        def cancelled() -> bool:
            return bool(job.cancel_requested)

        try:
            result = (webui_tickets.export if exporting else webui_tickets.details)(
                payload, on_log=job.log, is_cancelled=cancelled)
            job.result = result
            return result
        except webui_tickets.TicketOperationCancelled as exc:
            job.result = exc.result
            raise JobCancelled(str(exc)) from exc
        except webui_tickets.TicketOperationFailure as exc:
            job.result = exc.result
            raise
