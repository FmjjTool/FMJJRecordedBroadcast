"""标签 WebUI 适配（L2）：标签读取 + 编辑写入 / 扫描 / 歌词任务。"""

from __future__ import annotations

from toolbox import webui_music_tag


class MusicTagService:
    def __init__(self, jobs=None, *, isolated=None):
        self.jobs = jobs
        from toolbox.music_tag_workflow import MusicTagWorkflow, MusicTagPreferences
        self.workflow = MusicTagWorkflow(isolated=isolated) if isolated is not None else None
        self.preferences = MusicTagPreferences()
        from toolbox.webui_music_match import MusicMatchPlans
        self.match_plans = MusicMatchPlans()
        from toolbox.webui_music_rename import MusicRenamePlans
        self.rename_plans = MusicRenamePlans()

    def close(self):
        if self.workflow is not None:
            self.workflow.close()

    def settings(self):
        return self.preferences.read()

    def save_settings(self, payload):
        return self.preferences.save(payload)

    def _start_workflow(self, kind, payload, handler):
        from toolbox.webui.jobs import JobCancelled
        if self.jobs is None or self.workflow is None:
            raise ValueError("音乐草稿处理服务不可用")
        if type(payload) is not dict:
            raise ValueError("音乐草稿参数格式无效")
        body = dict(payload)
        def run(task):
            try:
                return handler(body, is_cancelled=lambda: bool(task.cancel_requested))
            except InterruptedError:
                raise JobCancelled() from None
        return {"job": self.jobs.submit(kind, run).id}

    def start_text_preview(self, payload):
        return self._start_workflow("tag_text_preview", payload, self.workflow.text_preview if self.workflow else None)

    def start_xlsx_upload(self, payload):
        return self._start_workflow("tag_xlsx_upload", payload, self.workflow.xlsx_upload if self.workflow else None)

    def start_xlsx_preview(self, payload):
        return self._start_workflow("tag_xlsx_preview", payload, self.workflow.xlsx_preview if self.workflow else None)

    def start_manual_search(self, payload):
        return self._start_workflow("tag_manual_search", payload, self.workflow.manual_search if self.workflow else None)

    def start_manual_preview(self, payload):
        return self._start_workflow("tag_manual_preview", payload, self.workflow.manual_preview if self.workflow else None)

    def rename_options(self) -> dict:
        return self.rename_plans.options()

    def start_rename_preview(self, payload: dict) -> dict:
        return self._start_match("tag_rename_preview", payload, self.rename_plans.preview)

    def start_rename_apply(self, payload: dict) -> dict:
        return self._start_match("tag_rename_apply", payload, self.rename_plans.apply)

    def match_options(self) -> dict:
        return self.match_plans.options()

    def _start_match(self, kind: str, payload: dict, handler) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        body = dict(payload)
        job = self.jobs.submit(kind, lambda task: handler(
            body, is_cancelled=lambda: task.cancel_requested,
            on_progress=lambda message, progress: task.update(message, progress)))
        return {"job": job.id}

    def start_match_preview(self, payload: dict) -> dict:
        return self._start_match("tag_match_preview", payload, self.match_plans.preview)

    def start_match_apply(self, payload: dict) -> dict:
        return self._start_match("tag_match_apply", payload, self.match_plans.apply)

    def overview(self, limit: int = 120) -> dict:
        return webui_music_tag.overview(limit)

    def scan(self, payload: dict) -> dict:
        return webui_music_tag.scan(dict(payload))

    def detail(self, rel: str) -> dict:
        return webui_music_tag.detail({"rel": rel})

    def history(self, rel: str) -> dict:
        return webui_music_tag.history({"rel": rel})

    def encoding_preview(self, payload: dict) -> dict:
        return webui_music_tag.encoding_preview(dict(payload))

    def encoding_profiles(self) -> dict:
        return webui_music_tag.encoding_profiles()

    def pictures(self, rel: str) -> dict:
        return webui_music_tag.pictures({"rel": rel})

    def picture(self, rel: str, index: int, revision: str, *, thumbnail: bool = False) -> dict:
        return webui_music_tag.picture({"rel": rel, "index": index, "revision": revision},
                                      thumbnail=thumbnail)

    def _submit(self, kind: str, payload: dict, handler) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        job = self.jobs.submit(kind, lambda task: handler(payload))
        return {"job": job.id}

    def start_write(self, payload: dict) -> dict:
        return self._submit("tag_write", dict(payload), webui_music_tag.write)

    def _start_unlock(self, payload: dict, *, scan: bool) -> dict:
        from toolbox import webui_music_unlock
        from toolbox.webui.jobs import JobCancelled
        if not isinstance(payload, dict):
            raise ValueError("操作参数格式错误，请刷新页面后重试")
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        body = dict(payload)

        def run(task):
            try:
                if task.cancel_requested:
                    raise JobCancelled()
                if scan:
                    result = webui_music_unlock.candidates(
                        body, on_log=task.log,
                        is_cancelled=lambda: bool(task.cancel_requested))
                    if task.cancel_requested:
                        raise JobCancelled()
                else:
                    result = webui_music_unlock.decrypt(
                        body, on_log=task.log,
                        is_cancelled=lambda: bool(task.cancel_requested))
                if any(item.get("status") == "cancelled"
                       for item in result.get("receipts", [])):
                    task.result = result
                    raise JobCancelled()
                return result
            except InterruptedError:
                raise JobCancelled() from None

        kind = "tag_unlock_candidates" if scan else "tag_unlock_decrypt"
        return {"job": self.jobs.submit(kind, run).id}

    def start_unlock_candidates(self, payload: dict) -> dict:
        return self._start_unlock(payload, scan=True)

    def start_unlock_decrypt(self, payload: dict) -> dict:
        return self._start_unlock(payload, scan=False)

    def start_extract_cover(self, payload: dict) -> dict:
        from toolbox.webui.jobs import JobCancelled

        if self.jobs is None:
            raise ValueError("任务服务不可用")
        body = dict(payload)

        def run(task):
            try:
                return webui_music_tag.extract_cover(
                    body, is_cancelled=lambda: task.cancel_requested,
                    on_progress=lambda message, progress: task.update(message, progress))
            except InterruptedError:
                raise JobCancelled() from None

        job = self.jobs.submit("tag_extract_cover", run)
        return {"job": job.id}

    def start_lyric_search(self, payload: dict) -> dict:
        return self._submit("tag_lyric_search", dict(payload),
                            webui_music_tag.lyric_candidates)

    def start_lyric_apply(self, payload: dict) -> dict:
        return self._submit("tag_lyric_apply", dict(payload),
                            webui_music_tag.lyric_apply)
