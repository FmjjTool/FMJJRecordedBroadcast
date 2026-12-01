"""歌单 WebUI 适配（L2）：本地报告列表 + 预览 / 写入平台任务。"""

from __future__ import annotations

from toolbox import webui_music_playlist


class MusicPlaylistService:
    def __init__(self, jobs=None):
        self.jobs = jobs

    def overview(self) -> dict:
        return webui_music_playlist.overview()

    def report_text(self, name: str) -> dict:
        return webui_music_playlist.report_text(name)

    def capabilities(self) -> dict:
        return {"platforms": webui_music_playlist.capabilities(),
                "events": webui_music_playlist.events(),
                "playlist_name_prefix":
                    webui_music_playlist.service.PLAYLIST_NAME_PREFIX,
                "playlist_name_max_length":
                    webui_music_playlist.service.MAX_PLAYLIST_NAME_LENGTH}

    def _submit(self, kind: str, payload: dict, handler) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        job = self.jobs.submit(
            kind,
            lambda task: handler(payload, on_log=task.log,
                                 is_cancelled=lambda: bool(task.cancel_requested)))
        return {"job": job.id}

    def start_preview(self, payload: dict) -> dict:
        payload = webui_music_playlist.prepare_preview_payload(payload)
        if not payload.get("platforms"):
            raise ValueError("请至少选择一个目标平台")
        return self._submit("playlist_preview", payload,
                            webui_music_playlist.preview)

    def start_apply(self, payload: dict) -> dict:
        payload = dict(payload)
        if not str(payload.get("preview_id") or ""):
            raise ValueError("请先预览匹配")
        if not webui_music_playlist.has_preview(str(payload["preview_id"])):
            raise ValueError("预览结果已过期，请重新预览")
        return self._submit("playlist_apply", payload,
                            webui_music_playlist.apply)

    def resume_options(self) -> dict:
        from toolbox import webui_music_playlist_resume
        return webui_music_playlist_resume.options()

    def _start_resume(self, payload: dict, *, apply: bool) -> dict:
        from toolbox import webui_music_playlist_resume
        from toolbox.webui.jobs import JobCancelled
        if not isinstance(payload, dict):
            raise ValueError("操作参数格式错误，请刷新页面后重试")
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        body = dict(payload)
        handler = (webui_music_playlist_resume.apply_resume if apply
                   else webui_music_playlist_resume.preview_resume)

        def run(task):
            try:
                result = handler(body, on_log=task.log,
                                 is_cancelled=lambda: bool(task.cancel_requested))
                if result.get("status") == "cancelled":
                    task.result = result
                    raise JobCancelled()
                return result
            except InterruptedError:
                raise JobCancelled() from None

        kind = "playlist_resume_apply" if apply else "playlist_resume_preview"
        return {"job": self.jobs.submit(kind, run).id}

    def start_resume_preview(self, payload: dict) -> dict:
        return self._start_resume(payload, apply=False)

    def start_resume_apply(self, payload: dict) -> dict:
        return self._start_resume(payload, apply=True)
