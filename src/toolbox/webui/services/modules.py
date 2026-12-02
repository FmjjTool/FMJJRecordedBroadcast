"""桌面服务框架的 WebUI 适配（L2）：模块概览、任务管理与系统信息。"""

from __future__ import annotations

from toolbox import webui_deps, webui_modules, webui_settings
from toolbox.webui.jobs import JobCancelled


class ModuleService:
    def __init__(self, jobs=None):
        self._jobs = jobs

    def list(self) -> dict:
        return webui_modules.list_modules()

    def detail(self, key: str) -> dict:
        return webui_modules.overview(key)

    def tasks(self) -> dict:
        return webui_modules.task_rows()

    def task_schedule(self, task_id: str) -> dict:
        return webui_modules.task_schedule(task_id)

    def install_task(self, payload: dict) -> dict:
        return webui_modules.install_task(
            payload.get("id"), payload.get("mode"), payload.get("time"),
            payload.get("interval"), payload.get("confirmed"),
            payload.get("extra_times"), payload.get("collection"))

    def uninstall_task(self, payload: dict) -> dict:
        return webui_modules.uninstall_task(
            payload.get("id"), payload.get("confirmed"))

    def plan_task_deletion(self, payload) -> dict:
        return webui_modules.plan_task_deletion(payload)

    def start_task_deletion(self, payload) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        from toolbox.task_deletion import DeletionPlans
        DeletionPlans.validate_execute(payload)
        job = self._jobs.submit("task_deletion", lambda task: self._delete_job(task, dict(payload)))
        return {"job": job.id}

    def _delete_job(self, job, payload) -> dict:
        result = webui_modules.execute_task_deletion(payload,
            on_progress=lambda done, total, name: job.update(
                f"正在核对计划任务 {done}/{total}: {name}", done / total if total else None),
            is_cancelled=lambda: bool(job.cancel_requested))
        job.result = result
        if result.get("uncertain") or result.get("failed") or result.get("error"):
            raise ValueError("计划任务未全部确认删除，请核对逐项回执")
        if result.get("cancelled"):
            raise JobCancelled("计划任务删除已取消，逐项回执保留")
        return result

    def system(self) -> dict:
        return webui_modules.system_info()

    def system_settings(self) -> dict:
        return webui_settings.system_settings()

    def save_system_dirs(self, payload: dict) -> dict:
        return webui_settings.save_system_dirs(
            payload.get("work_dir"), payload.get("export_dir"),
            payload.get("migrate_target_dir"),
            bool(payload.get("confirmed")))

    def save_system_theme(self, payload: dict) -> dict:
        return webui_settings.save_system_theme(payload.get("theme"))

    def dependencies(self) -> dict:
        return webui_deps.dependency_status()
