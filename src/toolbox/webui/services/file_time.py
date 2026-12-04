"""文件时间修改 WebUI 适配（L2）：预览与应用。"""

from __future__ import annotations

import re
import threading
import uuid

from toolbox import webui_file_time
from toolbox.webui.server import ApiError


class FileTimeService:
    def __init__(self, jobs=None, *, isolated=None):
        self._isolated = isolated
        self._jobs = jobs
        self._service_id = uuid.uuid4().hex
        self._requests = {}
        self._lock = threading.Lock()

    def overview(self) -> dict:
        result = webui_file_time.overview()
        result["service_id"] = self._service_id
        return result

    def preview(self, payload: dict) -> dict:
        if type(payload) is not dict:
            raise ValueError("文件时间请求格式无效")
        path = payload.get("path")
        if type(path) is not str or not path.strip():
            raise ValueError("请填写要扫描的文件夹")
        return webui_file_time.preview(path, payload, isolated=self._isolated)

    def apply(self, payload: dict) -> dict:
        if type(payload) is not dict:
            raise ValueError("文件时间请求格式无效")
        if payload.get("confirmed") is not True:
            raise ValueError("缺少执行确认")
        path = payload.get("path")
        if type(path) is not str or not path.strip():
            raise ValueError("请填写要扫描的文件夹")
        return webui_file_time.apply(path, payload)

    def _request(self, payload, *, applying=False):
        expected = {"service_id", "request_id"}
        if applying:
            expected.update({"path", "recursive", "filter", "mode", "value", "offset",
                             "confirmed"})
        if type(payload) is not dict or set(payload) != expected:
            raise ValueError("文件时间任务请求格式无效")
        for key in ("service_id", "request_id"):
            if type(payload[key]) is not str or not re.fullmatch(r"[0-9a-f]{32}", payload[key]):
                raise ValueError("文件时间任务编号无效")
        if payload["service_id"] != self._service_id:
            raise ValueError("文件时间服务已变化，旧任务不可再次提交；请先核对文件时间")
        if not applying:
            return None
        data = {key: value for key, value in payload.items() if key not in ("service_id", "request_id")}
        path = data["path"]
        if type(path) is not str or not path.strip():
            raise ValueError("请填写要扫描的文件夹")
        # Validate below the HTTP boundary before reserving any task or touching files.
        webui_file_time._options(data, applying=True, path=path)
        return data

    @staticmethod
    def _receipt(result):
        # The native plan reserves its complete named receipt before writing.
        # Do not duplicate names/errors in Job's bounded public result.
        return {"applied": result["applied"], "failed_count": len(result["failed"]),
                "total": result["total"], "ok": result["ok"],
                "stopped": result["stopped"], "uncertain": result["uncertain"],
                "rows": result["rows"],
                "summary": "已修改 %d 个，未完成 %d 个；请核对逐项结果"
                           % (result["applied"], len(result["failed"]))}

    def start_apply(self, payload):
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        data = self._request(payload, applying=True)
        request_id = payload["request_id"]
        with self._lock:
            existing = self._requests.get(request_id)
            if existing is not None:
                if existing["payload"] is not None and existing["payload"] != data:
                    raise ValueError("任务编号已用于其它选项，请先核对原任务")
                return self._request_status(existing)
            if any(entry["job"] is None and entry["state"] != "rejected"
                   or entry["job"] is not None and entry["job"].active
                   for entry in self._requests.values()):
                raise ApiError("文件时间任务仍在执行或等待核查，请先查询原任务", status=429)
            # Keep tombstones for this service lifetime: an old id must never
            # become a fresh offset operation after a result or job is pruned.
            if len(self._requests) >= 128:
                raise ApiError("本次服务的文件时间回执已满，请核对完成任务后重启服务", status=429)
            entry = {"payload": data, "job": None, "state": "unknown"}
            self._requests[request_id] = entry
            try:
                job = self._jobs.submit("file_time_apply", lambda task: self._apply_job(task, data))
            except ApiError as error:
                # These admissions fail before a worker is started. An
                # ambiguous start failure remains locked for reconciliation.
                if error.status in (429, 507):
                    entry["state"] = "rejected"
                raise
            entry["job"] = job
            entry["state"] = "accepted"
            return self._request_status(entry)

    def _apply_job(self, job, data):
        from toolbox.batch_rename_plans import BatchCancelled
        from toolbox.webui.jobs import JobCancelled

        try:
            result = webui_file_time.apply(data["path"], data,
                                           cancel=lambda: bool(job.cancel_requested))
        except BatchCancelled:
            job.result = {"applied": 0, "failed_count": 0, "total": 0,
                          "ok": False, "stopped": True, "uncertain": 0, "rows": [],
                          "summary": "已在首次写入前取消，没有修改文件时间"}
            raise JobCancelled() from None
        receipt = self._receipt(result)
        job.result = receipt
        return receipt

    @staticmethod
    def _request_status(entry):
        job = entry["job"]
        result = {"found": True, "state": entry["state"], "job": job.id if job else ""}
        if job is not None:
            result["snapshot"] = job.public()
        return result

    def request_status(self, payload):
        self._request(payload)
        with self._lock:
            entry = self._requests.get(payload["request_id"])
            if entry is None and len(self._requests) < 128:
                # A lookup that overtakes a delayed submission seals that id as
                # unstarted. A later arriving POST cannot apply the offset.
                entry = {"payload": None, "job": None, "state": "rejected"}
                self._requests[payload["request_id"]] = entry
            return self._request_status(entry) if entry is not None else {"found": False}
