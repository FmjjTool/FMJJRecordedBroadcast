"""采集任务 WebUI 适配（L2）：账号清单、设置、批量解析与按勾选采集。"""

from __future__ import annotations

import re
import threading

from toolbox import webui_accounts
from toolbox import account_collection_runtime as collection
from toolbox.webui.jobs import JobCancelled


class InfoAccountsService:
    def __init__(self, jobs=None):
        self.jobs = jobs
        self._collections = {}
        self._collections_lock = threading.RLock()

    def overview(self) -> dict:
        return collection.collection_view(webui_accounts.overview())

    def save_settings(self, payload: dict) -> dict:
        return collection.save_settings(payload)

    def start_parse(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        if (type(payload) is not dict or set(payload) != {"text"}
                or type(payload["text"]) is not str or len(payload["text"]) > 512_000
                or not payload["text"].strip()):
            raise ValueError("请输入账号主页或作品链接（一行一个）")
        job = self.jobs.submit(
            "info_parse",
            lambda task: webui_accounts.parse_batch(
                dict(payload), log=task.log,
                on_progress=self._progress(task),
                is_cancelled=lambda: bool(task.cancel_requested)))
        return {"job": job.id}

    def start_collect(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        request = collection.prepare_collection(payload)
        control = collection.CollectionControl()
        with self._collections_lock:
            finished = [key for key, value in self._collections.items()
                        if value.snapshot()["finished"]]
            for key in finished:
                self._collections.pop(key, None)
            if len(self._collections) >= 64:
                raise ValueError("采集任务过多，请等待当前任务退出")
            job = self.jobs.submit(
                "info_collect",
                lambda task: self._collect(task, request, control))
            self._collections[job.id] = control
        return {"job": job.id}

    def _collect(self, task, request, control):
        try:
            control.bind_cancel(lambda: bool(task.cancel_requested))
            result = collection.run_collection(
                request, log=task.log, on_progress=self._progress(task), control=control)
            if result.get("status") != "done":
                task.result = result
                if result.get("cancelled"):
                    raise JobCancelled("采集已取消")
                raise ValueError("本次采集未完整完成，请核对任务结果")
            return result
        finally:
            control.finish()

    def _control(self, job_id):
        if type(job_id) is not str or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", job_id):
            raise ValueError("采集任务标识不正确")
        with self._collections_lock:
            control = self._collections.get(job_id)
        job = self.jobs.get(job_id) if self.jobs is not None else None
        if control is None or job is None or job.kind != "info_collect":
            raise ValueError("当前采集任务不存在或已过期")
        return control

    def collection_state(self, job_id):
        return {"job": job_id, **self._control(job_id).snapshot()}

    def control_collect(self, payload):
        if type(payload) is not dict or set(payload) != {"job", "action"}:
            raise ValueError("采集控制参数不正确")
        control = self._control(payload["job"])
        return {"job": payload["job"], **control.command(payload["action"])}

    @staticmethod
    def _progress(task):
        def progress(done, total, text) -> None:
            if (type(done) is not int or type(total) is not int
                    or not 0 <= done <= total or type(text) is not str):
                return
            fraction = (float(done) / total) if total else None
            task.update(text, fraction)
        return progress
