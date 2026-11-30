"""直播总结 WebUI 适配（L2）：只读概览 + 设置 / 测试连接 / 总结任务。"""

from __future__ import annotations

import threading

from toolbox import webui_livestream_summary
from toolbox.livestream_summary.client import CancelledError
from toolbox.webui.jobs import JobCancelled


class LivestreamSummaryService:
    def __init__(self, jobs=None):
        self.jobs = jobs
        self._operation_lock = threading.RLock()
        self._active_job_id = ""
        self._active_kind = ""
        self._active_conversation_id = ""

    def overview(self, rel: str = "", rels=None) -> dict:
        result = webui_livestream_summary.overview(rel, rels=rels)
        with self._operation_lock:
            result["active_job"] = self._active_operation()
        return result

    def _active_operation(self) -> dict | None:
        job = self.jobs.get(self._active_job_id) if self.jobs and self._active_job_id else None
        if job is None or job.status not in ("queued", "running", "stopping"):
            return None
        return {"job": job.id, "kind": self._active_kind,
                "conversation_id": self._active_conversation_id,
                "created": job.created}

    def _submit_operation(self, kind, work, conversation_id="") -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        with self._operation_lock:
            if self._active_operation():
                raise ValueError("已有直播总结或续聊任务运行中，请先等待完成或取消")
            job = self.jobs.submit(kind, work)
            self._active_job_id = job.id
            self._active_kind = kind
            self._active_conversation_id = conversation_id
            return {"job": job.id}

    def conversations(self, query="", offset=0, limit=30) -> dict:
        return webui_livestream_summary.conversation_list(query, offset, limit)

    def conversation(self, conversation_id: str) -> dict:
        return webui_livestream_summary.conversation_detail(conversation_id)

    def saved_text(self, name: str) -> dict:
        return webui_livestream_summary.saved_text(name)

    def save_settings(self, payload: dict) -> dict:
        with self._operation_lock:
            if self._active_operation():
                raise ValueError("任务运行中，请完成或取消后再保存模型设置")
            return webui_livestream_summary.save_settings(dict(payload))

    def start_transcription(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        from toolbox import asr_engine
        from toolbox.livestream_summary import transcription
        paths = dict(payload or {}).get("paths")
        transcription.check_sources(paths)

        def work(task):
            try:
                return transcription.run(
                    paths, on_log=task.log,
                    is_cancelled=lambda: bool(task.cancel_requested),
                    on_progress=lambda percent, message: task.update(
                        message=message, progress=percent))
            except asr_engine.AsrCancelled as exc:
                raise JobCancelled(str(exc)) from exc

        return {"job": self.jobs.submit("livestream_transcription", work).id}

    def prepare_tcdoc(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        payload = dict(payload or {})

        def work(task):
            if task.cancel_requested:
                raise JobCancelled("已取消预览")
            task.log("核对刷新门禁并读取直播记录")
            result = webui_livestream_summary.prepare_tcdoc(payload)
            if task.cancel_requested:
                raise JobCancelled("已取消预览")
            return result

        return {"job": self.jobs.submit("livestream_tcdoc_preview", work).id}

    def apply_tcdoc(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        payload = dict(payload or {})
        if payload.get("confirmed") is not True:
            raise ValueError("请确认本次 AI 摘要替换")

        def work(task):
            task.log("提交选中直播记录的 AI 摘要并读回核对")
            return webui_livestream_summary.apply_tcdoc(payload)

        return {"job": self.jobs.submit("livestream_tcdoc_apply", work).id}

    def test_connection(self) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        def work(task):
            try:
                return webui_livestream_summary.test_connection(
                    on_log=task.log,
                    is_cancelled=lambda: bool(task.cancel_requested),
                    on_progress=lambda percent, message: task.update(
                        progress=percent / 100.0))
            except CancelledError as exc:
                raise JobCancelled(str(exc)) from exc
        return self._submit_operation("local_model_test", work)

    def fetch_models(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        payload = dict(payload or {})
        limits = {"base_url": 2048, "api_format": 80, "api_key": 8192}
        for name, limit in limits.items():
            value = payload.get(name, "")
            if not isinstance(value, str) or len(value) > limit:
                raise ValueError("模型接口参数无效")

        def work(task):
            try:
                return webui_livestream_summary.fetch_models(
                    payload,
                    is_cancelled=lambda: bool(task.cancel_requested))
            except CancelledError as exc:
                raise JobCancelled(str(exc)) from exc

        return {"job": self.jobs.submit("livestream_model_list", work).id}

    def start_summary(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        payload = dict(payload)
        rels = payload.get("rels") if "rels" in payload else [payload.get("rel")]
        if (not isinstance(rels, list) or not rels or len(rels) > 2000
                or any(not isinstance(rel, str) or not rel.strip() or len(rel) > 4096
                       for rel in rels)):
            raise ValueError("请选择转录来源组")
        payload["rels"] = list(rels)
        mode = str(payload.get("mode") or "ai")
        if mode not in ("ai", "local", "rule"):
            raise ValueError("未知的总结模式")
        def work(task):
            def progress(percent, _message):
                if percent is None:
                    task.progress = None
                else:
                    task.update(progress=percent / 100.0)
            try:
                return webui_livestream_summary.run_summary(
                    payload, on_log=task.log,
                    is_cancelled=lambda: bool(task.cancel_requested),
                    on_progress=progress)
            except CancelledError as exc:
                raise JobCancelled(str(exc)) from exc
        return self._submit_operation("livestream_summary", work)

    def start_chat(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        payload = dict(payload or {})
        conversation_id = str(payload.get("conversation_id") or "").strip()
        text = payload.get("text")
        revision = payload.get("revision")
        mode = str(payload.get("mode") or "ai")
        if not conversation_id or len(conversation_id) > 80:
            raise ValueError("请选择历史会话")
        if not isinstance(text, str) or not text.strip() or len(text) > 100000:
            raise ValueError("请输入续聊内容（最多 100000 字）")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise ValueError("会话版本无效，请刷新后重试")
        if mode not in ("ai", "local"):
            raise ValueError("续聊需要选择模型接口或本地模型")
        payload.update(conversation_id=conversation_id, text=text.strip(),
                       revision=revision, mode=mode)

        def work(task):
            def progress(percent, _message):
                if percent is None:
                    task.progress = None
                else:
                    task.update(progress=percent / 100.0)
            try:
                return webui_livestream_summary.run_chat(
                    payload, on_log=task.log,
                    is_cancelled=lambda: bool(task.cancel_requested),
                    on_progress=progress)
            except CancelledError as exc:
                raise JobCancelled(str(exc)) from exc

        return self._submit_operation(
            "livestream_summary_chat", work, conversation_id)
