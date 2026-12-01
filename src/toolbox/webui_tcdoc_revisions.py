"""Explicit document-level revision collection using the existing owners.

This is a development interface, not an authorization for an agent to operate on
real documents. It never calls readiness, login-state migration, or cloud writes.
Cancellation is checked before collection and before saving, not inside paging.
"""

from __future__ import annotations

from toolbox.webui_tcdoc_docs import (
    _archive_guard, _artifact, _check_cancelled, _confirmed, _operation, _same_document, _status,
    validate_document,
)


def fetch(doc_key: str, *, full: bool = False, confirmed: bool = False,
          on_status=None, is_cancelled=None) -> dict:
    """Collect incremental/full history, then return a path-safe local receipt."""
    _confirmed(confirmed)
    if not isinstance(full, bool):
        raise ValueError("修订拉取模式无效")
    from toolbox.tcdoc import http_api
    from toolbox.tcdoc.browser_identity import browser_step

    with _operation(), http_api.job_identity_scope():
        return browser_step(_fetch)(doc_key, full, on_status, is_cancelled)


def _fetch(doc_key, full, on_status, is_cancelled):
    from toolbox.tcdoc import http_api, revision
    from toolbox.tcdoc.browser_identity import browser_step

    http_api.check_job_identity()
    notify = browser_step(on_status) if on_status else None
    status = browser_step(lambda text: _status(notify, text))
    cancelled = browser_step(is_cancelled) if is_cancelled else None
    browser_step(_check_cancelled)(cancelled)
    doc = browser_step(validate_document)(doc_key)
    paths = browser_step(_archive_guard)("revisions", doc)
    status("正在全量读取修订记录" if full else "正在增量读取修订记录")
    try:
        # An absent archive has no incremental position. Avoid asking the
        # owner's known-row reader to create a DB before the network read.
        incremental = not full and browser_step(paths["database"].is_file)()
        browser_step(_archive_guard)("revisions", doc, paths)
        generation = browser_step(revision.capture_ticket)(doc["key"], path=paths["database"])
        result = browser_step(revision.collect)(
            doc, incremental=incremental,
            on_status=lambda _text: status("正在读取修订记录；可在落盘前取消"))
    except http_api.SessionStopped:
        raise
    except Exception:
        raise ValueError("修订记录读取失败，请检查登录状态、文档权限或网络后重试") from None
    browser_step(_check_cancelled)(cancelled)
    browser_step(_same_document)(doc)
    if not isinstance(result, dict) or result.get("doc_key") != doc["key"]:
        raise ValueError("修订记录返回的目标不一致，未保存")
    status("正在保存修订记录及导出文件")
    try:
        browser_step(_archive_guard)("revisions", doc, paths)
        saved = browser_step(revision.save)(
            result, path=paths["database"], expected_generation=generation)
    except http_api.SessionStopped:
        raise
    except Exception:
        raise ValueError("修订存档未完成，可能已有部分本地结果；请检查后重试") from None
    skipped = bool(saved.get("skipped_export"))
    artifacts = {
        "database": {"saved": True},
        "json": browser_step(_artifact)(
            saved.get("json"), error=bool(saved.get("json_error")),
            skipped=skipped, label="修订 JSON"),
        "excel": browser_step(_artifact)(
            saved.get("excel"), error=bool(saved.get("excel_error")),
            skipped=skipped, label="修订 Excel"),
    }
    complete = result.get("complete") is True
    partial = not complete or any(a.get("error") for a in artifacts.values())
    return {
        "doc_key": doc["key"], "name": doc["name"], "full": full,
        "complete": complete, "pages": int(result.get("pages") or 0),
        "added": int(saved.get("added") or 0), "updated": int(saved.get("updated") or 0),
        "versions": int(saved.get("versions") or 0), "total": int(saved.get("total") or 0),
        "stopped_at_page": int(saved.get("stopped_at_page") or 0),
        "skipped_export": skipped, "status": "partial" if partial else "success",
        "artifacts": artifacts,
    }
