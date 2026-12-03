"""资料站 WebUI 适配（L2）：概览 + 部署 / 重建 / 启停 / 采集任务。"""

from __future__ import annotations

from toolbox import webui_localwiki
from toolbox.webui.jobs import JobCancelled


class LocalWikiService:
    def __init__(self, jobs=None):
        self.jobs = jobs

    def overview(self) -> dict:
        return webui_localwiki.overview()

    def settings(self) -> dict:
        return webui_localwiki.settings()

    def save_settings(self, payload: dict) -> dict:
        return webui_localwiki.save_settings(payload)

    def start_build(self, payload: dict) -> dict:
        return webui_localwiki.build_frontend(payload)

    def start_deploy(self, payload: dict) -> dict:
        payload = dict(payload)
        if not payload.get("confirmed"):
            raise ValueError("一键部署会拉取代码并重建站点，请先确认")
        return self._submit("wiki_deploy", payload, webui_localwiki.deploy)

    def start_repo_pull(self, payload: dict) -> dict:
        payload = dict(payload)
        if not payload.get("confirmed"):
            raise ValueError("请先确认要更新所选仓库")
        return self._submit("wiki_repo_pull", payload,
                            webui_localwiki.pull_repositories)

    def start_projects(self, payload: dict) -> dict:
        webui_localwiki.check_project_start(payload)
        return self._submit("wiki_projects_start", dict(payload),
                            webui_localwiki.start_projects)

    def start_rebuild(self, payload: dict) -> dict:
        payload = dict(payload)
        if not payload.get("confirmed"):
            raise ValueError("重建会覆盖站点数据，请先确认")
        return self._submit("wiki_rebuild", payload, webui_localwiki.rebuild)

    def analytics(self, query: dict) -> dict:
        from toolbox import webui_analytics
        return webui_analytics.overview(query)

    def start_collect(self, payload: dict) -> dict:
        from toolbox import webui_analytics
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        reservation=webui_analytics.reserve(payload)
        try:
            job=self.jobs.submit("wiki_collect",lambda task: reservation.run(
                task.log,lambda: bool(task.cancel_requested)))
        except Exception:
            reservation.abort()
            raise
        return {"job":job.id}

    def start_service(self) -> dict:
        return webui_localwiki.start_service()

    def stop_service(self) -> dict:
        return webui_localwiki.stop_service()

    def save_password(self, payload: dict) -> dict:
        return webui_localwiki.save_password(dict(payload))

    def _submit(self, kind: str, payload: dict, handler) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")

        def run(task):
            try:
                return handler(payload, on_log=task.log,
                               is_cancelled=lambda: bool(task.cancel_requested))
            except Exception as exc:
                if task.cancel_requested:
                    raise JobCancelled(str(exc)) from exc
                raise

        job = self.jobs.submit(kind, run)
        return {"job": job.id}
