"""微博超话 WebUI 薄适配：历史 / 本次结果 + 解析 / 采集 / 导出任务。"""

from __future__ import annotations

from toolbox import webui_weibo_chaohua


class WeiboChaohuaService:
    def __init__(self, jobs=None):
        self.jobs = jobs

    def overview(self) -> dict:
        return webui_weibo_chaohua.overview()

    def analysis(self, topic_id: str) -> dict:
        return webui_weibo_chaohua.analysis(topic_id)

    def result(self, payload: dict) -> dict:
        return webui_weibo_chaohua.result(payload)

    def result_post(self, payload: dict) -> dict:
        return webui_weibo_chaohua.result_post(payload)

    def start_parse(self, payload: dict) -> dict:
        payload = webui_weibo_chaohua._parse_request(payload)
        return self._submit("chaohua_parse", payload,
                            webui_weibo_chaohua.parse)

    def start_collect(self, payload: dict) -> dict:
        payload = webui_weibo_chaohua._collect_request(payload)
        return self._submit("chaohua_collect", payload,
                            webui_weibo_chaohua.collect)

    def export(self, payload: dict) -> dict:
        return webui_weibo_chaohua.export(payload)

    def _submit(self, kind: str, payload: dict, handler) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        def run(task):
            from toolbox.webui.jobs import JobCancelled
            try:
                return handler(payload, on_log=task.log,
                               is_cancelled=lambda: bool(task.cancel_requested))
            except webui_weibo_chaohua.ChaohuaCancelled:
                raise JobCancelled() from None

        job = self.jobs.submit(kind, run)
        return {"job": job.id}
