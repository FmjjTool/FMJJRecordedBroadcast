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

    def start_task_run(self, payload: dict) -> dict:
        """真实执行一次定时任务（L2 薄适配，业务入口为 task_center.run_task）。"""
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        if set(payload) - {"id", "confirmed", "mode"}:
            raise ValueError("任务测试请求包含未知字段")
        if payload.get("confirmed") is not True:
            raise ValueError("缺少操作确认")
        from toolbox import task_center
        task_id = payload.get("id")
        if type(task_id) is not str or task_id not in task_center.TASK_IDS:
            raise ValueError("未知的定时任务")
        mode = payload.get("mode") or "full"
        if mode not in ("full", "quick"):
            raise ValueError("未知的测试模式")
        if mode == "quick" and task_id != "tcdoc":
            raise ValueError("该任务不支持快速测试")
        job = self._jobs.submit("task_run", lambda task: self._run_task(task, task_id, mode))
        return {"job": job.id}

    def _run_task(self, job, task_id, mode="full"):
        from toolbox import task_center
        job.update("正在执行快速测试" if mode == "quick" else "正在执行定时任务", None)

        def progress(label, done, total):
            if job.cancel_requested:
                return
            if total:
                job.update(f"{label} {done}/{total}", done / total)
            else:
                job.progress = None
                job.update(label)

        run = task_center.run_task_quick if mode == "quick" else task_center.run_task
        result = run(task_id, on_progress=progress, is_cancelled=lambda: bool(job.cancel_requested))
        job.result = result
        if result.get("status") == "cancelled":
            raise JobCancelled("任务已取消，已保存的结果保留")
        return result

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
