"""Document-level member collection and explicit metric-report maintenance.

Uses existing data owners without readiness/authentication migration. These
operations write local document-level archives, not the two-table cloud API.
An agent's development/test authorization does not authorize real archive runs.
"""

from __future__ import annotations

from toolbox.tcdoc import job_runtime
from toolbox.webui_tcdoc_docs import (
    _archive_guard, _artifact, _check_cancelled, _confirmed, _key, _operation, _same_document,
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
    from toolbox.tcdoc import http_api, members
    from toolbox.tcdoc.browser_identity import browser_step

    http_api.check_job_identity()
    notify = browser_step(on_status) if on_status else None
    status = browser_step(lambda text: _status(notify, text))
    cancelled = browser_step(is_cancelled) if is_cancelled else None
    browser_step(_check_cancelled)(cancelled)
    doc = browser_step(validate_document)(doc_key)
    paths = browser_step(_archive_guard)("members", doc)
    status("正在读取文档成员；可在落盘前取消")
    try:
        generation = browser_step(members.capture_ticket)(doc["key"], path=paths["database"])
        result = browser_step(members.collect)(
            doc, on_status=lambda _text: status("正在读取成员名单；可在落盘前取消"))
    except http_api.SessionStopped:
        raise
    except Exception:
        raise ValueError("成员名单读取失败，请检查登录状态、文档权限或网络后重试") from None
    browser_step(_check_cancelled)(cancelled)
    browser_step(_same_document)(doc)
    if not isinstance(result, dict) or result.get("doc_key") != doc["key"]:
        raise ValueError("成员名单返回的目标不一致，未保存")
    status("正在保存成员名单及导出文件")
    try:
        browser_step(_archive_guard)("members", doc, paths)
        saved = browser_step(members.save)(
            result, path=paths["database"], expected_generation=generation)
    except http_api.SessionStopped:
        raise
    except Exception:
        raise ValueError("成员存档未完成，可能已有部分本地结果；请检查后重试") from None
    if type(saved) is not dict or saved.get("doc_key") != doc["key"]:
        http_api.check_job_identity()
        raise ValueError("成员存档回执的目标不一致；可能已有部分本地结果，请先检查")
    artifacts = {
        "database": {"saved": True},
        "json": browser_step(_artifact)(
            saved.get("json"), error=bool(saved.get("json_error")), label="成员 JSON"),
        "excel": browser_step(_artifact)(
            saved.get("excel"), error=bool(saved.get("excel_error")), label="成员 Excel"),
    }
    complete = result.get("complete") is True
    partial = not complete or any(a.get("error") for a in artifacts.values())
    return {
        "doc_key": doc["key"], "name": doc["name"], "complete": complete,
        "pages": int(result.get("pages") or 0), "added": int(saved.get("added") or 0),
        "records": int(saved.get("records") or 0), "unique": int(saved.get("unique") or 0),
        "roles": {str(k): int(v) for k, v in (saved.get("roles") or {}).items()},
        "status": "partial" if partial else "success", "artifacts": artifacts,
    }


def validate_report_documents(doc_keys) -> list[dict]:
    """Validate the entire explicit batch before any history/export mutation."""
    if not isinstance(doc_keys, list) or not doc_keys:
        raise ValueError("请明确选择至少一个要重建指标报告的文档")
    keys = [_key(key) for key in doc_keys]
    if len(set(keys)) != len(keys):
        raise ValueError("文档清单含重复项，请重新选择")
    return [validate_document(key) for key in keys]


def rebuild_metric_reports(doc_keys, *, confirmed: bool = False,
                           on_status=None, is_cancelled=None) -> dict:
    """Recompute deltas and Excel only for a nonempty, fully validated batch."""
    _confirmed(confirmed)
    with _operation():
        _check_cancelled(is_cancelled)
        docs = validate_report_documents(doc_keys)
        from toolbox.tcdoc import report, storage

        paths = [_archive_guard("reports", doc) for doc in docs]
        db = paths[0]["database"]
        if not db.is_file():
            raise ValueError("本地暂无指标历史，无法重建报告")
        receipt = {"requested": len(docs), "succeeded": 0, "failed": 0,
                   "complete": False, "cancelled": False, "results": []}
        for index, doc in enumerate(docs, 1):
            _check_cancelled(is_cancelled, receipt)
            _status(on_status, f"正在重建指标报告 {index}/{len(docs)}")
            item = {"doc_key": doc["key"], "name": doc["name"], "status": "failed",
                    "deltas_updated": False,
                    "report": {"saved": False, "path": "", "error": ""}}
            try:
                _same_document(doc)
            except ValueError:
                item["report"]["error"] = "目标文档清单已变化，未处理该文档；请刷新后重新确认"
                receipt["failed"] += 1
                receipt["results"].append(item)
                continue
            try:
                current = _archive_guard("reports", doc, paths[index - 1])
                storage.refresh_deltas(db, doc["key"])
                item["deltas_updated"] = True
                _archive_guard("reports", doc, paths[index - 1])
                target = report.build_report(db, current["excel"], doc["key"], doc["name"])
                item["report"] = _artifact(target, label="指标报告")
                item["status"] = "success" if item["report"]["saved"] else "failed"
            except Exception:
                item["report"]["error"] = "指标重算或报告写入未完成，请检查历史库、可用空间及文件占用"
            if item["status"] == "success":
                receipt["succeeded"] += 1
            else:
                receipt["failed"] += 1
            receipt["results"].append(item)
        receipt["complete"] = receipt["failed"] == 0
        return receipt
