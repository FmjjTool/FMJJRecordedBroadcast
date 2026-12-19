"""歌曲榜单 WebUI 薄适配：复用桌面共享查询用例与任务管理器。"""

from __future__ import annotations

import re


class MusicRankingService:
    def __init__(self, jobs=None):
        self.jobs = jobs

    def _submit(self, kind: str, handler, **values) -> dict:
        from toolbox.music_ranking import MusicRankingError
        from toolbox.webui.jobs import JobCancelled

        if self.jobs is None:
            raise ValueError("任务服务不可用，请稍后重试")

        def run(task):
            def cancelled():
                task.checkpoint()
                return bool(task.cancel_requested)

            try:
                task.checkpoint()
                task.update("搜索歌曲" if kind == "music_ranking_search" else "抓取榜单成就")
                result = handler(**values, cancel=cancelled)
                task.checkpoint()
                return result
            except MusicRankingError as error:
                if error.code == "cancelled":
                    raise JobCancelled() from None
                # The shared use case exposes fixed public messages only.
                task.log(str(error))
                raise ValueError(str(error)) from None
            except InterruptedError:
                raise JobCancelled() from None

        return {"job": self.jobs.submit(kind, run).id}

    def default_keyword(self) -> dict:
        from toolbox.music_ranking import default_search_keyword

        return {"keyword": default_search_keyword()}

    def start_search(self, payload: dict) -> dict:
        from toolbox.music_ranking import search_songs

        if not isinstance(payload, dict) or set(payload) - {"keyword", "page"}:
            raise ValueError("搜索参数无效，请检查输入后重试")
        keyword = payload.get("keyword")
        page = payload.get("page", 1)
        if (not isinstance(keyword, str) or not keyword.strip()
                or len(keyword) > 120 or re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", keyword)
                or type(page) is not int or not 1 <= page <= 100):
            raise ValueError("请输入 1～120 字的歌曲关键词和有效页码")
        return self._submit("music_ranking_search", search_songs,
                            keyword=keyword, page=page)

    def start_query(self, payload: dict) -> dict:
        from toolbox.music_ranking import query_rankings

        if not isinstance(payload, dict) or set(payload) != {"album_audio_id"}:
            raise ValueError("歌曲参数无效，请重新选择歌曲")
        song_id = payload.get("album_audio_id")
        if not isinstance(song_id, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", song_id):
            raise ValueError("歌曲编号无效，请重新选择歌曲")
        return self._submit("music_ranking_query", query_rankings,
                            album_audio_id=song_id)
