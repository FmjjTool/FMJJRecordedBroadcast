"""Document-level member collection and explicit metric-report maintenance.

Uses existing data owners without readiness/authentication migration. These
operations write local document-level archives, not the two-table cloud API.
An agent's development/test authorization does not authorize real archive runs.
"""

from __future__ import annotations

from toolbox.tcdoc import job_runtime
from toolbox.webui_tcdoc_docs import (
    _artifact, _check_cancelled, _confirmed, _key, _operation, _same_document,
    _status, validate_document,
)


def collect_members(doc_key: str, *, confirmed: bool = False,
                    on_status=None, is_cancelled=None) -> dict:
    """Keep the collector's real completeness, including its 100-page limit."""
    _confirmed(confirmed)
    doc_key = _key(doc_key)
    from toolbox.tcdoc import http_api
    from toolbox.tcdoc.browser_identity import browser_step

    with _operation(), http_api.job_identity_scope():
        if job_runtime.is_worker():
            return browser_step(_collect_members)(doc_key, on_status, is_cancelled)
        with job_runtime.bind_caller_checkpoint(lambda: _check_cancelled(is_cancelled)):
            return _supervised_members(doc_key, confirmed=confirmed, on_status=on_status)


@job_runtime.supervised("web_members")
def _supervised_members(doc_key, *, confirmed=False, on_status=None):
    _confirmed(confirmed)
    from toolbox.tcdoc.browser_identity import browser_step

    return browser_step(_collect_members)(doc_key, on_status, None)


def _collect_members(doc_key, on_status, is_cancelled):
    from toolbox.tcdoc import history, http_api
    from toolbox.tcdoc.browser_identity import browser_step

    http_api.check_job_identity()
    notify = browser_step(on_status) if on_status else None
    status = browser_step(lambda text: _status(notify, text))
    cancelled = browser_step(is_cancelled) if is_cancelled else None
    browser_step(_check_cancelled)(cancelled)
    doc = browser_step(validate_document)(doc_key)
    status("正在读取文档成员；可在落盘前取消")
    def before_save():
        browser_step(_check_cancelled)(cancelled)
        browser_step(_same_document)(doc)
        status("正在保存完整成员采集代")
    try:
        saved = history.capture_current("members", doc,
            on_status=lambda _text: status("正在读取成员名单；可在落盘前取消"),
            before_save=before_save)
        history.check_result(saved)
    except http_api.SessionStopped:
        raise
    except Exception:
        raise ValueError("成员采集代未确认成功；请检查当前存档，勿自动重试") from None
    if saved.get("doc_key") != doc["key"]:
        http_api.check_job_identity()
        raise ValueError("成员存档回执的目标不一致；可能已有部分本地结果，请先检查")
    artifacts = {
        "database": {"saved": True},
        "json": browser_step(_artifact)(
            saved.get("json"), error=bool(saved.get("json_error")), label="成员 JSON"),
        "excel": browser_step(_artifact)(
            saved.get("excel"), error=bool(saved.get("excel_error")), label="成员 Excel"),
    }
    complete = saved.get("complete") is True
    partial = not complete or any(a.get("error") for a in artifacts.values())
    return {
        "doc_key": doc["key"], "name": doc["name"], "complete": complete,
        "pages": int(saved.get("pages") or 0), "added": int(saved.get("added") or 0),
        "records": int(saved.get("records") or 0), "unique": int(saved.get("unique") or 0),
        "roles": {str(k): int(v) for k, v in (saved.get("roles") or {}).items()},
        "status": "partial" if partial else "success", "artifacts": artifacts,
    }


def validate_report_documents(doc_keys) -> list[dict]:
    """Validate the entire explicit batch before any history/export mutation."""
    if type(doc_keys) is not list or not 1 <= len(doc_keys) <= 1000:
        raise ValueError("请明确选择至少一个要重建指标报告的文档")
    keys = [_key(key) for key in doc_keys]
    if len(set(keys)) != len(keys):
        raise ValueError("文档清单含重复项，请重新选择")
    return [validate_document(key) for key in keys]


def rebuild_metric_reports(doc_keys, *, confirmed: bool = False,
                           on_status=None, is_cancelled=None) -> dict:
    """Publish complete metric generations for one explicit supervised batch.

    A stopped or unconfirmed run returns no partial result DTO. Generations
    already published by the owner remain retained and are never rolled back.
    """
    _confirmed(confirmed)
    with _operation():
        _check_cancelled(is_cancelled)
        docs = validate_report_documents(doc_keys)
        for doc in docs:
            _check_cancelled(is_cancelled)
            _same_document(doc)
        from toolbox.tcdoc import metrics_reader

        def checkpoint():
            _check_cancelled(is_cancelled)

        def status(text):
            checkpoint()
            _status(on_status, text)
            checkpoint()

        with job_runtime.bind_caller_checkpoint(checkpoint):
            receipt = metrics_reader.rebuild_reports(docs, on_status=status)
        result = metrics_reader.snapshot(receipt)
        checkpoint()
        metrics_reader.check_result(receipt)
        return result
