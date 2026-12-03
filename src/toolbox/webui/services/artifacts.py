"""采集工具 WebUI 适配（L2）：本地产物列表、图片预览与文件下载。"""

from __future__ import annotations

from pathlib import Path

from toolbox import webui_artifacts


class ArtifactService:
    def __init__(self, jobs=None, *, emoji_workflow=None, bili_room_workflow=None):
        from toolbox.douyin_emoji_workflow import DouyinEmojiWorkflow
        from toolbox.bili_room_workflow import BiliRoomWorkflow
        from toolbox.comments_result_operations import CommentsResultOperations
        self.jobs = jobs
        self.emoji_workflow = emoji_workflow or DouyinEmojiWorkflow(job_probe=self._emoji_job_state)
        self.bili_room_workflow = bili_room_workflow or BiliRoomWorkflow(job_probe=self._emoji_job_state)
        self._comments_results = CommentsResultOperations(job_probe=self._comments_job_state)

    def _emoji_job_state(self, job_id):
        job = self.jobs.get(job_id) if self.jobs is not None else None
        if job is None:
            return None
        value = job.public()
        return {'state': value.get('status'), 'active': bool(job.active)}

    def close(self):
        try:
            self.emoji_workflow.close()
        finally:
            try:
                self.bili_room_workflow.close()
            finally:
                self._comments_results.close()

    def _comments_job_state(self, job_id):
        job = self.jobs.get(job_id) if self.jobs is not None else None
        if job is None:
            return None
        # Job stages its final receipt and completion event under this lock.
        # Capture both observations together, including final gate failures.
        with job._state_lock:
            value = job.public()
            return {"state": value.get("status"), "active": job.active}


    def open_saved_comments(self, payload):
        return self._comments_results.open_saved(payload)


    def query_saved_comments(self, payload):
        return self._comments_results.query(payload)


    def prepare_saved_comments(self, payload):
        return self._comments_results.prepare_export(payload)


    def release_saved_comments(self, payload):
        return self._comments_results.release(payload)


    def export_saved_comments(self, payload):
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        from toolbox.export_output import ExportOutputs
        from toolbox.webui.errors import ApiError
        from toolbox.webui.jobs import JobManager
        submit_method = self.jobs.submit
        trusted_submit = (type(self.jobs) is JobManager
                          and getattr(submit_method, "__func__", None) is JobManager.submit)

        def worker(task, ticket):
            output = None
            try:
                task.checkpoint()
                has_png = "png" in ticket.formats
                output = ExportOutputs(
                    [task.workspace], workspace=task.workspace,
                    open_output=task.open_output, checkpoint=task.checkpoint,
                    is_cancelled=lambda: bool(task.cancel_requested),
                    max_total_bytes=(132 if has_png else 4) * 1024 * 1024,
                    max_entries=18 if has_png else 2,
                    max_file_bytes=(32 if has_png else 2) * 1024 * 1024)
                result = self._comments_results.export(
                    ticket, output=output, add_file=task.add_file)
                output.finish()
                return result
            except BaseException:
                if output is not None:
                    output.cleanup_owned()
                raise

        def enqueue(ticket):
            return submit_method("comments_reexport", lambda task: worker(task, ticket)).id

        return self._comments_results.queue_export(
            payload, enqueue,
            known_rejected=lambda error: trusted_submit and type(error) is ApiError)


    def kinds(self) -> list[dict]:
        return webui_artifacts.kind_names()

    def start_comments(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        from toolbox import webui_collect_tools
        from toolbox.config_manager import get_export_dir_readonly
        from toolbox.export_output import ExportOutputs
        webui_collect_tools.ensure_comments(dict(payload))

        def worker(task):
            task.checkpoint()
            export_root = Path(get_export_dir_readonly()).absolute()
            output = ExportOutputs(
                [task.workspace, export_root], workspace=task.workspace,
                open_output=task.open_output, checkpoint=task.checkpoint,
                is_cancelled=lambda: bool(task.cancel_requested))
            try:
                result = webui_collect_tools.comments_run(
                    dict(payload), on_progress=self._progress(task),
                    on_log=task.log,
                    is_cancelled=lambda: bool(task.cancel_requested),
                    output=output)
                try:
                    output.finish()
                except BaseException:
                    output.cleanup_owned()
                    raise
                return result
            except BaseException:
                output.cleanup_owned()
                raise

        job = self.jobs.submit("comments_fetch", worker)
        return {"job": job.id}

    def start_wechat(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        from toolbox import webui_collect_tools, webui_wechat, wechat_library
        from toolbox.webui.jobs import JobCancelled
        webui_collect_tools.ensure_wechat(dict(payload))

        def worker(task):
            def progress(done, total, text):
                task.update(webui_wechat.safe_message(text, "处理中"),
                            float(done) / total if total else None)

            try:
                if task.cancel_requested:
                    raise JobCancelled()
                result = webui_collect_tools.wechat_run(
                    dict(payload), on_progress=progress,
                    on_log=lambda text: task.log(webui_wechat.safe_message(text, "处理中")),
                    is_cancelled=lambda: bool(task.cancel_requested))
                if task.cancel_requested:
                    raise JobCancelled()
                return {"ok": int(result.get("ok") or 0),
                        "failed": int(result.get("failed") or 0),
                        "summary": webui_wechat.safe_message(result.get("summary"), "导出完成")}
            except (JobCancelled, webui_collect_tools.CollectToolCancelled):
                raise JobCancelled() from None
            except Exception as exc:
                if task.cancel_requested:
                    raise JobCancelled() from None
                raise ValueError(webui_wechat.safe_message(
                    wechat_library.user_error(exc))) from None

        job = self.jobs.submit("wechat_parse", worker)
        return {"job": job.id}

    def bili_emote_search(self, payload: dict) -> dict:
        from toolbox import webui_bili_tools
        return webui_bili_tools.emote_search(dict(payload))

    def start_bili_emote_download(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        if not (payload.get("ids") or []):
            raise ValueError("请先勾选要下载的表情包")
        from toolbox import webui_bili_tools
        job = self.jobs.submit(
            "bili_emote_download",
            lambda task: webui_bili_tools.emote_download(
                dict(payload), on_progress=self._progress(task),
                on_log=task.log,
                is_cancelled=lambda: bool(task.cancel_requested)))
        return {"job": job.id}

    def start_bili_garb_download(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        if not str(payload.get("item_id") or "").strip():
            raise ValueError("请填写装扮 ID 或链接")
        from toolbox import webui_bili_tools
        job = self.jobs.submit(
            "bili_garb_download",
            lambda task: webui_bili_tools.garb_download(
                dict(payload), on_progress=self._progress(task),
                on_log=task.log,
                is_cancelled=lambda: bool(task.cancel_requested)))
        return {"job": job.id}

    def start_bili_up_download(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        if not str(payload.get("uid") or "").strip():
            raise ValueError("请填写 UP 主 UID 或空间链接")
        from toolbox import webui_bili_tools
        job = self.jobs.submit(
            "bili_up_download",
            lambda task: webui_bili_tools.up_download(
                dict(payload), on_progress=self._progress(task),
                on_log=task.log,
                is_cancelled=lambda: bool(task.cancel_requested)))
        return {"job": job.id}

    def bili_room_fetch(self, payload: dict) -> dict:
        return self.bili_room_workflow.fetch(payload)


    def bili_room_query(self, payload: dict) -> dict:
        return self.bili_room_workflow.query(payload)


    def bili_room_select(self, payload: dict) -> dict:
        return self.bili_room_workflow.select(payload)


    def bili_room_clear(self, payload: dict) -> dict:
        return self.bili_room_workflow.clear(payload)


    def bili_room_request_state(self, payload: dict) -> dict:
        return self.bili_room_workflow.request_state(payload)


    def start_bili_room_download(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        return self.bili_room_workflow.start_download(payload,
            submit=lambda worker: self.jobs.submit("bili_room_download", worker).id)


    def douyin_emoji_fetch(self, payload: dict) -> dict:
        from toolbox import webui_collect_tools
        return webui_collect_tools.douyin_emoji_fetch(
            payload, workflow=self.emoji_workflow)

    def douyin_emoji_query(self, payload: dict) -> dict:
        return self.emoji_workflow.query(payload)

    def douyin_emoji_select(self, payload: dict) -> dict:
        return self.emoji_workflow.select(payload)

    def douyin_emoji_clear(self, payload: dict) -> dict:
        return self.emoji_workflow.clear(payload)

    def douyin_emoji_request_state(self, payload: dict) -> dict:
        return self.emoji_workflow.request_state(payload)

    def start_douyin_emoji_download(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        from toolbox import webui_collect_tools
        return webui_collect_tools.douyin_emoji_download(
            payload, workflow=self.emoji_workflow,
            submit=lambda worker: self.jobs.submit(
                "douyin_emoji_download", worker).id)

    @staticmethod
    def _progress(task):
        def progress(done, total, text) -> None:
            fraction = (float(done) / total) if total else None
            task.update(str(text), fraction)
        return progress

    def list(self, kind: str, group_limit: int = 200,
             file_limit: int = 200) -> dict:
        return webui_artifacts.list_artifacts(kind, group_limit, file_limit)

    def file(self, kind: str, rel: str, preview: bool = False):
        return webui_artifacts.resolve_file(kind, rel, preview=preview)

    def read_preview(self, kind: str, rel: str) -> bytes:
        return webui_artifacts.read_preview(kind, rel)

    def open_download(self, kind: str, rel: str):
        return webui_artifacts.open_download(kind, rel)
