# -*- coding: utf-8 -*-
"""夸克网盘备份 · 无界面定时执行（`main.py --quark-backup` 调用）。

与 GUI「立即备份」共用 `backup.run_all`，只是把日志写进
`logs/tasks/quark_backup_task.log`：计划任务由 pythonw / 无控制台 exe 调起时
stdout 不存在，只能靠文件留痕。

退出码：0 = 全部成功或无事可做；1 = 存在失败（含未登录）。
"""

from __future__ import annotations

import sys
from pathlib import Path

from toolbox import task_run_store
from toolbox.task_progress import cancelled_result
from toolbox.task_file_log import append_line

LOG_MAX_BYTES = 2 * 1024 * 1024


def _log_path() -> Path:
    from toolbox.config_manager import get_log_path
    return get_log_path("quark_backup_task.log", "tasks")


def log(message: str) -> None:
    """过滤后有界追加；写满后续卷，无法安全写入时保留现有日志。"""
    try:
        append_line(_log_path(), message, max_bytes=LOG_MAX_BYTES)
    except Exception:  # noqa: BLE001 - 日志失败不能打断备份
        pass


_BACKUP_STAGES = {
    "mapping": "核对中 · 已处理文件", "run": "核对中 · 已处理文件",
    "hash": "校验中 · 已处理文件", "file": "上传中 · 已处理文件",
    "file_done": "已处理文件", "done": "已处理文件",
}


def run_once(*, feedback=None) -> dict:
    """定时任务真实执行一次并记录结果（与 Windows 计划任务同一条备份链路）。"""
    def work():
        from toolbox.quark import backup, config as qcfg
        from toolbox.quark.backup import QuarkAuthError

        if feedback:
            feedback.report("读取备份设置")
            if feedback.is_set():
                return cancelled_result()
        try:
            with qcfg.scheduled_mappings_readonly_session() as stored:
                mappings = [m for m in stored if m.enabled and m.local_dir]
        except Exception:  # noqa: BLE001 - malformed or unavailable settings never enable a batch
            log("备份配置不可安全读取或映射格式异常，已停止")
            return {"status": "failed", "ok": False,
                    "summary": "备份配置不可安全读取或映射格式异常，已停止"}
        if not mappings:
            log("没有启用的备份目录，跳过本次")
            return {"status": "skipped", "ok": True,
                    "summary": "没有启用的备份目录，本次跳过",
                    "total": 0, "succeeded": 0, "failed": 0, "failures": []}

        def progress(event):
            # 只取整批文件计数。current/total 是单个目录的进度，不能当作整批。
            phase = event.get("phase") if type(event) is dict else None
            stage = _BACKUP_STAGES.get(phase) if type(phase) is str else None
            if not stage:
                return
            done, total = event.get("processed_files"), event.get("total_files")
            if phase == "file" and "sent" in event:
                sent, size = event["sent"], event.get("size")
                if (type(sent) is int and type(size) is int and 0 <= sent <= size
                        and 0 < size < 2**63):
                    feedback.report("已处理文件", done, total, file_percent=sent * 100 // size)
                return
            feedback.report(stage, done, total)

        log(f"开始备份：{len(mappings)} 组映射")
        try:
            if feedback:
                feedback.report("扫描备份目录")
                if feedback.is_set():
                    return cancelled_result(len(mappings))
            results = backup.run_all(mappings, log=log, stop_event=feedback,
                                     progress=progress if feedback else None)
        except QuarkAuthError as exc:
            log(f"未登录：{exc}")
            return {"status": "failed", "ok": False,
                    "summary": "未登录或登录状态不可用，请先在账户管理确认"}
        except Exception as exc:  # noqa: BLE001 - 计划任务里不能抛栈
            log(f"备份异常终止：{exc}")
            return {"status": "failed", "ok": False,
                    "summary": "备份异常终止，请查看任务日志"}

        if feedback and feedback.is_set() and any(not r.ok for r in results):
            errors = [{"name": "备份组", "reason": "部分文件备份失败"}
                      for r in results if r.failed]
            return cancelled_result(len(mappings), sum(r.ok for r in results), errors)
        failed = [r for r in results if not r.ok]
        failures = []
        for result in results:
            log(f"[{result.remote_dir or '-'}] {result.summary()}"
                f"{'' if result.ok else '  错误：' + result.message}")
            if not result.ok:
                failures.append({"name": result.remote_dir or result.local_dir or "备份组",
                                 "reason": result.message or "备份失败"})
        log(f"结束：成功 {len(results) - len(failed)} 组，失败 {len(failed)} 组")
        ok = len(results) - len(failed)
        status = "success" if not failed else ("partial" if ok else "failed")
        return {"status": status, "ok": status == "success",
                "summary": f"网盘备份：成功 {ok}/{len(results)} 组，失败 {len(failed)} 组",
                "total": len(results), "succeeded": ok, "failed": len(failed),
                "skipped": 0, "failures": failures}

    return task_run_store.run_guarded("quark", work)


def main() -> int:
    return 0 if run_once().get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
