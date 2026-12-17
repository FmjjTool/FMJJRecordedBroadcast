"""粉丝群 WebUI 适配（L2）：QQ 群订阅 / 刷新 / 历史，平台查询任务。"""

from __future__ import annotations

from toolbox import fan_groups_history, webui_fangroups
from toolbox.webui.jobs import JobCancelled


class FanGroupService:
    def __init__(self, jobs=None):
        self.jobs = jobs

    def overview(self) -> dict:
        return webui_fangroups.overview()

    def history(self, group_no: str, limit: int = 200) -> dict:
        return webui_fangroups.history(group_no, limit)

    def public_history(self, platform: str, text: str, limit: int = 200) -> dict:
        owner_id = fan_groups_history.resolve_owner(platform, text)
        result = fan_groups_history.load_history(platform, owner_id, limit=limit)
        return webui_fangroups._output_success(result, {
            "groups": [{"group_id": (str,)}],
            "records": [{"group_id": (str,), "fetched_at": (str,),
                         "member_count": (int, type(None)),
                         "member_limit": (int, type(None)), "change": (int, type(None))}],
            "snapshot_count": (int,), "truncated": (bool,),
        })

    def avatar(self, group_no: str):
        return webui_fangroups.avatar_file(group_no)

    def start_query(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        if type(payload) is not dict or set(payload) != {"platform", "text"}:
            raise ValueError("粉丝群查询格式无效或含未知参数")
        platform = payload.get("platform")
        if platform not in ("douyin", "weibo", "bilibili"):
            raise ValueError("平台只支持抖音 / 微博 / B站")
        if type(payload.get("text")) is not str or not payload["text"].strip():
            raise ValueError("请粘贴主页链接或输入 UID")
        return self._submit("fangroups_query", payload, webui_fangroups.query)

    def qq_batch_preview(self, payload: dict) -> dict:
        return webui_fangroups.qq_batch_preview(payload)

    def start_qq_batch(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        if (type(payload) is not dict or set(payload) != {"plan_id", "confirmed"}
                or payload.get("confirmed") is not True):
            raise ValueError("批量订阅需要有效计划与明确确认")

        def run(task):
            try:
                result = webui_fangroups.qq_batch(payload,on_log=task.log,
                    is_cancelled=lambda: bool(task.cancel_requested),
                    on_progress=lambda fraction,message: task.update(message,fraction))
            except Exception as exc:
                if type(getattr(exc,"result",None)) is dict:
                    task.result=exc.result
                raise
            task.result=result
            if result.get("cancelled"):
                raise JobCancelled("批次已取消，已完成记录与回执保留")
            return result
        job=self.jobs.submit("fangroups_qq_batch",run)
        return {"job":job.id}

    def export_result(self, payload: dict) -> dict:
        return webui_fangroups.export_result(payload)

    def qq_export(self) -> dict:
        return webui_fangroups.qq_export()

    def start_qq_query(self, payload: dict) -> dict:
        return self._submit("fangroups_qq_query", payload,
                            webui_fangroups.qq_query)

    def start_qq_avatars(self, payload: dict) -> dict:
        return self._submit("fangroups_qq_avatars", payload,
                            webui_fangroups.qq_avatars)

    def start_qq_refresh(self, payload: dict | None = None) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        if not self.overview()["subscribed_count"]:
            raise ValueError("还没有已订阅的QQ群，请先查询并订阅")

        def run(task):
            try:
                result = webui_fangroups.qq_refresh(
                    payload, on_log=task.log,
                    on_progress=lambda fraction, message: task.update(message, fraction),
                    is_cancelled=lambda: bool(task.cancel_requested))
            except Exception as exc:
                if type(getattr(exc,'result',None)) is dict:task.result=exc.result
                raise
            task.result=result
            if result.get("cancelled"):
                task.result = result
                raise JobCancelled("刷新已取消，已完成记录已保留")
            return result

        job = self.jobs.submit("fangroups_qq_refresh", run)
        return {"job": job.id}

    def qq_remove(self, payload: dict) -> dict:
        return webui_fangroups.qq_remove(payload)

    def _submit(self, kind: str, payload: dict, handler) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        if type(payload) is not dict:
            raise ValueError("粉丝群任务参数格式无效")
        if not str(payload.get("text") or "").strip() and kind == "fangroups_qq_query":
            raise ValueError("请粘贴群号或群资料分享链接")
        def run(task):
            try:
                result=handler(payload,on_log=task.log,is_cancelled=lambda:bool(task.cancel_requested))
            except Exception as exc:
                if type(getattr(exc,'result',None)) is dict:task.result=exc.result
                raise
            task.result=result
            if result.get('cancelled'):
                raise JobCancelled('任务已取消，已完成记录与回执保留')
            return result
        job = self.jobs.submit(kind,run)
        return {"job": job.id}
