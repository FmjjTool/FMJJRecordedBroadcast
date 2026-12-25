"""站点访问统计 · 定时任务入口（Windows 计划任务调起，无界面）。

pythonw / 打包 --noconsole 下 sys.stdout/stderr 为 None，print 会直接崩，
这里先补路径与空流，再调 analytics.collect() 采集一次并写日志。
"""

import os
import sys

_SRC = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

from toolbox.task_progress import cancelled_result  # noqa: E402
from toolbox import task_run_store  # noqa: E402  (依赖上面的 sys.path 注入)
from toolbox.webwiki import analytics  # noqa: E402  (依赖上面的 sys.path 注入)


def run_once(*, feedback=None) -> dict:
    """定时任务真实执行一次并记录结果（与 Windows 计划任务同一采集链路）。"""
    def work():
        def log(text):
            analytics.append_job_log(text)

        try:
            log("定时采集开始")
            if feedback:
                feedback.report("查询站点访问统计")
                if feedback.is_set():
                    return cancelled_result(1)
            row = analytics.collect(log=log, is_cancelled=feedback.is_set if feedback else None)
            log(f"采集完成：{row['date']} 访客 {row['visitors']}"
                f" · 打开 {row['sessions']} · 浏览量 {row['pageviews']}")
        except analytics.AnalyticsError as error:
            if error.code == "cancelled":
                return cancelled_result(1)
            log("采集失败，请检查站点连接与配置")
            return {"status": "failed", "ok": False,
                    "summary": "采集失败，请检查站点连接与配置"}
        except Exception:  # noqa: BLE001 - 定时任务不格式化底层异常
            log("采集异常，本次任务未完成")
            return {"status": "failed", "ok": False, "summary": "采集异常，本次任务未完成"}
        return {"status": "success", "ok": True,
                "summary": f"站点访问统计：{row['date']} 访客 {row['visitors']}",
                "total": 1, "succeeded": 1, "failed": 0, "failures": []}

    return task_run_store.run_guarded("webwiki", work)


def main() -> int:
    from toolbox.task_scheduler import prepare_headless
    prepare_headless()
    return 0 if run_once().get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
