"""Playback presentation adapter; all media access stays in the shared use case."""
from __future__ import annotations


class MusicPlaybackService:
    def __init__(self, jobs=None):
        self.jobs = jobs

    def start_prepare(self, payload):
        from toolbox.music_playback import MusicPlaybackError, prepare_playback, release_playback
        from toolbox.webui.jobs import JobCancelled

        if (type(payload) is not dict or set(payload) != {"song"}
                or type(payload["song"]) is not dict or len(payload["song"]) > 150):
            raise ValueError("播放歌曲参数无效，请重新选择歌曲")
        if self.jobs is None:
            raise ValueError("任务服务不可用，请稍后重试")

        def run(task):
            outcome = None

            def cancelled():
                task.checkpoint()
                return bool(task.cancel_requested)

            def progress(done, total):
                task.checkpoint()
                task.update("正在载入音频", min(1.0, done / total) if total else None)

            try:
                task.checkpoint()
                outcome = prepare_playback(payload["song"], cancel=cancelled, progress=progress)
                task.checkpoint()
                return outcome
            except MusicPlaybackError as error:
                if error.code == "cancelled":
                    raise JobCancelled() from None
                task.log(str(error))
                raise ValueError(str(error)) from None
            finally:
                # A cancellation after preparation must not retain unused audio.
                if outcome is not None and task.cancel_requested:
                    release_playback(outcome["playback_id"])

        return {"job": self.jobs.submit("music_playback_prepare", run).id}

    def content(self, playback_id):
        from toolbox.music_playback import read_playback
        return read_playback(playback_id)

    def release(self, payload):
        from toolbox.music_playback import release_playback
        if type(payload) is not dict or set(payload) != {"playback_id"}:
            raise ValueError("播放歌曲参数无效，请重新选择歌曲")
        release_playback(payload["playback_id"])
        return {"released": True}
