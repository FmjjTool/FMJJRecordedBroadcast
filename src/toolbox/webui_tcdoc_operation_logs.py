"""操作记录只读抓取 Web 用例：调用共享 L3 operation_log_service 并返回路径安全回执。

只读取腾讯文档操作记录并原子保存本地 操作记录/<主干>.json / .txt；
不调用云端写入、删除或还原接口。取消仅在落盘前生效（旧存档保持不变）。
"""

from __future__ import annotations

from toolbox.webui_tcdoc_docs import (
    AdminCancelled, _artifact, _check_cancelled, _confirmed, _key, _operation,
    validate_document,
)


def fetch(doc_key: str, *, confirmed: bool = False, on_status=None,
          is_cancelled=None) -> dict:
    _confirmed(confirmed)
    doc_key = _key(doc_key)
    from toolbox.tcdoc import config, http_api, operation_log_service
    from toolbox.tcdoc.browser_identity import browser_step
    with _operation(), http_api.job_identity_scope():
        http_api.check_job_identity()
        browser_step(_check_cancelled)(is_cancelled)
        doc = browser_step(validate_document)(doc_key)
        try:
            receipt = browser_step(operation_log_service.fetch_operation_log)(
                doc, on_status=on_status, cancel=is_cancelled)
        except operation_log_service.OperationLogCancelled:
            raise AdminCancelled() from None
        saved = browser_step(operation_log_service.snapshot)(receipt)
        stem = config.doc_stem(doc)
        logs_dir = config.operation_logs_dir()
        artifacts = {
            "json": browser_step(_artifact)(
                logs_dir / f"{stem}.json", label="操作记录 JSON"),
            "txt": browser_step(_artifact)(
                logs_dir / f"{stem}.txt", label="操作记录 文本列表"),
        }
    complete = saved.get("complete") is True
    partial = not complete or any(a.get("error") for a in artifacts.values())
    return {
        "doc_key": doc["key"], "name": doc["name"], "complete": complete,
        "pages": int(saved.get("pages") or 0),
        "nums": int(saved.get("nums") or 0),
        "record_count": int(saved.get("record_count") or 0),
        "time_min": str(saved.get("time_min") or ""),
        "time_max": str(saved.get("time_max") or ""),
        "fetched_at": str(saved.get("fetched_at") or ""),
        "status": "partial" if partial else "success",
        "artifacts": artifacts,
    }
