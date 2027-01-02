"""腾讯文档 WebUI 服务：概览、同步状态、本地任务与白名单单条写回。

采集/同步只调用既有 L3 任务并写入本地库；写回固定为「官方动态」「直播记录」
两表的单条新增，经 `webui_tcdoc_write` 用例执行，桌面与 WebUI 共用写锁。
"""

from __future__ import annotations

import secrets
import threading

from toolbox.tcdoc import config
from toolbox.tcdoc import display_config, metrics_reader, push_history, table_cache, table_scope
from toolbox.tcdoc import job as tcdoc_job
from toolbox.webui.errors import Conflict
from toolbox.webui.jobs import JobCancelled

BusyError = Conflict


def _sync_result_counts(result) -> dict:
    """只投影既有逐文档结果，不转发错误全文或文档数据。"""
    if (not isinstance(result, list) or len(result) > display_config.MAX_DOCUMENTS
            or any(not isinstance(item, dict) for item in result)):
        raise ValueError("表格同步结果无法确认，请刷新页面后核对")
    counts = {"count": len(result), "succeeded": 0, "failed": 0, "partial": 0,
              "tables_partial": 0, "excel_failures": 0, "version_failures": 0,
              "image_failures": 0}
    for item in result:
        images = item.get("images") or {}
        if not isinstance(images, dict):
            raise ValueError("表格同步结果无法确认，请刷新页面后核对")
        failed = (item.get("ok") is not True or bool(item.get("error"))
                  or bool(item.get("tables_error")))
        partial = bool(item.get("tables_partial") or item.get("tabs_skipped"))
        excel = bool(item.get("tables_excel_error") or (
            not failed and not item.get("tables_unchanged") and not item.get("tables_excel")))
        version = bool(item.get("version_error"))
        image = bool(item.get("images_error") or images.get("failed"))
        counts["tables_partial"] += int(partial)
        counts["excel_failures"] += int(excel)
        counts["version_failures"] += int(version)
        counts["image_failures"] += int(image)
        if failed:
            counts["failed"] += 1
        elif partial or excel or version or image:
            counts["partial"] += 1
        else:
            counts["succeeded"] += 1
    return counts


class TCDocService:
    def __init__(self, jobs):
        self.jobs = jobs
        self._lock = threading.Lock()
        from toolbox.webui_tcdoc_mapping import MappingSessions
        self._mapping = MappingSessions()
        self._mapping_views: dict[str, tuple[str, str]] = {}
        self._views_lock = threading.Lock()

    def data_protection(self) -> dict:
        from toolbox.tcdoc import data_protection
        return data_protection.describe()

    def save_data_protection(self, payload: dict) -> dict:
        from toolbox.tcdoc import data_protection
        if not isinstance(payload, dict):
            raise ValueError("保存数据防护失败：表单内容不完整，请重新打开后重试")
        return data_protection.save_rules(
            payload.get("rules"), expected_revision=payload.get("expected_revision"))

    def overview(self, doc_key: str = "") -> dict:
        display = display_config.read_display_config()
        docs = display["docs"]
        if doc_key not in {doc.get("key") for doc in docs}:
            doc_key = (docs[0].get("key") if docs else "")
        receipt = metrics_reader.read_overview(docs, selected_key=doc_key, daily_limit=30)
        metrics = metrics_reader.snapshot(receipt)
        view = metrics["view"]
        latest = view["latest"] or {}
        daily = list(reversed(view["daily"]))
        doc_stats = [view["counts"]["daily"], view["counts"]["daily_last"]]
        browser_stats = [view["browser_stats"]["total"], view["browser_stats"]["last"]]
        table_view = (table_cache.read_overview(doc_key) if doc_key else
                      {"stats": {}, "sheets": [], "cache_stamp": ""})
        pushes = push_history.load(20)
        doc_rows = []
        for doc in metrics["documents"]:
            entry = {"key": doc.get("key"), "name": doc.get("name"),
                     "kind": doc.get("kind"),
                     "kind_label": config.kind_label(doc.get("kind")),
                     "url": str(doc.get("url") or ""),
                     "records": doc["records"], "last": doc["last"]}
            doc_rows.append(entry)
        metrics_reader.check_result(receipt)
        return {
            "docs": doc_rows,
            "selected": doc_key,
            # 仅用于决定是否展示回写入口，实际授权仍由云端用例逐表核验。
            "is_writeback_doc": doc_key == table_scope.DOC_KEY,
            "auto": display["auto"],
            "latest": latest,
            "daily": daily,
            "doc_stats": {"records": doc_stats[0], "last": doc_stats[1]},
            "browser_stats": {"records": browser_stats[0], "last": browser_stats[1]},
            "tables": table_view,
            "push_history": pushes,
        }

    def table_rows(self, doc_key: str, tab_id: str, page: int,
                   page_size: int, newest_first: bool = True,
                   sort_column: str = "", direction: str = "",
                   expected_stamp: str = "") -> dict:
        from toolbox import webui_tcdoc_tables
        return webui_tcdoc_tables.table_rows(
            doc_key, tab_id, page, page_size, newest_first, sort_column, direction,
            expected_stamp)

    def recent_changes(self, doc_key: str, limit: int = 60) -> dict:
        from toolbox import webui_tcdoc_tables
        return webui_tcdoc_tables.recent_changes(doc_key, limit)

    def snapshots(self, doc_key: str, limit: int = 500) -> dict:
        """采集明细（本地每次采集的成功 / 失败记录）。"""
        doc_key = str(doc_key or "").strip()
        if not doc_key:
            raise ValueError("缺少文档")
        limit = max(1, min(5000, int(limit)))
        from toolbox.webui_tcdoc_docs import validate_document
        receipt = metrics_reader.read_rows(validate_document(doc_key), "snapshots", limit=limit)
        data = metrics_reader.snapshot(receipt)
        rows = list(reversed(data["rows"]))
        metrics_reader.check_result(receipt)
        return {"rows": rows, "total": len(rows)}

    def revisions(self, doc_key: str, limit: int = 200) -> dict:
        """本地修订记录（只读）。"""
        doc_key = str(doc_key or "").strip()
        if not doc_key:
            raise ValueError("缺少文档")
        limit = max(1, min(2000, int(limit)))
        from toolbox.tcdoc import history_reader
        from toolbox.webui_tcdoc_docs import validate_document
        result = history_reader.read_revisions(validate_document(doc_key), limit=limit)
        data = history_reader.snapshot(result)
        history_reader.check_result(result)
        return {"rows": data["rows"], "total": data["total"], "meta": data["meta"]}

    def members(self, doc_key: str, limit: int = 500) -> dict:
        """本地成员名单（只读）。"""
        doc_key = str(doc_key or "").strip()
        if not doc_key:
            raise ValueError("缺少文档")
        limit = max(1, min(5000, int(limit)))
        from toolbox.tcdoc import history_reader
        from toolbox.webui_tcdoc_docs import validate_document
        result = history_reader.read_members(validate_document(doc_key), limit=limit)
        data = history_reader.snapshot(result)
        history_reader.check_result(result)
        return {"users": data["rows"], "total": data["total"], "meta": data["meta"]}

    def operation_logs(self, doc_key: str, limit: int = 5000) -> dict:
        """本地操作记录（只读）。"""
        doc_key = str(doc_key or "").strip()
        if not doc_key:
            raise ValueError("缺少文档")
        limit = max(1, min(20000, int(limit)))
        from toolbox.tcdoc import operation_log_service
        from toolbox.webui_tcdoc_docs import validate_document
        result = operation_log_service.read_local(validate_document(doc_key), limit=limit)
        if result is None:
            return {"records": [], "total": 0, "meta": None}
        return {"records": result["records"], "total": result["total"],
                "meta": result["meta"]}

    def body(self, doc_key: str) -> dict:
        return _body_module().cached(doc_key)

    def documents(self) -> dict:
        from toolbox import webui_tcdoc_docs as admin
        return self._document_call(admin.list_documents)

    def add_document(self, payload: dict) -> dict:
        from toolbox import webui_tcdoc_docs as admin
        body = self._admin_payload(payload)
        return self._document_call(
            admin.add_document, body.get("name"), body.get("url"),
            expected_revision=body.get("expected_revision"),
            confirmed=body.get("confirmed"))

    def update_document(self, payload: dict) -> dict:
        from toolbox import webui_tcdoc_docs as admin
        body = self._admin_payload(payload)
        return self._document_call(
            admin.update_document, body.get("doc_key"), body.get("name"),
            body.get("url"), expected_revision=body.get("expected_revision"),
            confirmed=body.get("confirmed"))

    def remove_document(self, payload: dict) -> dict:
        from toolbox import webui_tcdoc_docs as admin
        body = self._admin_payload(payload)
        return self._document_call(
            admin.remove_document, body.get("doc_key"),
            expected_revision=body.get("expected_revision"),
            confirmed=body.get("confirmed"))

    @staticmethod
    def _admin_payload(payload) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("操作参数格式错误，请刷新页面后重试")
        return dict(payload)

    def _document_call(self, handler, *args, **kwargs) -> dict:
        from toolbox.webui_tcdoc_docs import AdminBusyError, RevisionConflict
        if not self._lock.acquire(blocking=False):
            raise BusyError("已有采集或同步任务在运行")
        try:
            return handler(*args, **kwargs)
        except (AdminBusyError, RevisionConflict) as exc:
            raise Conflict(str(exc)) from None
        finally:
            self._lock.release()

    def _start_admin(self, kind: str, action, *, identity: bool = False) -> dict:
        from toolbox.webui_tcdoc_docs import AdminCancelled
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        if not self._lock.acquire(blocking=False):
            raise BusyError("已有采集或同步任务在运行")

        def execute(job, step):
            try:
                return step(action)(on_status=step(job.log),
                                    is_cancelled=step(lambda: bool(job.cancel_requested)))
            except AdminCancelled as exc:
                if exc.result:
                    job.result = exc.result
                raise JobCancelled() from None

        def run(job):
            try:
                if not identity:
                    return execute(job, lambda callback: callback)
                from toolbox.tcdoc import http_api, job_runtime
                from toolbox.tcdoc.browser_identity import browser_step
                with http_api.job_identity_scope() as scope:
                    job.bind_publication_guard(scope.check, effect=scope.effect)
                    with job_runtime.bind_caller_checkpoint(job.checkpoint):
                        return browser_step(execute)(job, browser_step)
            finally:
                self._lock.release()

        try:
            return {"job": self.jobs.submit(kind, run).id}
        except Exception:
            self._lock.release()
            raise

    def start_revisions_fetch(self, payload: dict) -> dict:
        from toolbox import webui_tcdoc_revisions
        body = self._admin_payload(payload)
        return self._start_admin(
            "tcdoc_revisions_fetch", lambda **callbacks: webui_tcdoc_revisions.fetch(
                body.get("doc_key"), full=body.get("full", False),
                confirmed=body.get("confirmed"), **callbacks), identity=True)

    def start_operation_log_fetch(self, payload: dict) -> dict:
        from toolbox import webui_tcdoc_operation_logs
        body = self._admin_payload(payload)
        return self._start_admin(
            "tcdoc_operation_log_fetch",
            lambda **callbacks: webui_tcdoc_operation_logs.fetch(
                body.get("doc_key"), confirmed=body.get("confirmed"), **callbacks),
            identity=True)

    def start_members_fetch(self, payload: dict) -> dict:
        from toolbox import webui_tcdoc_maintenance
        body = self._admin_payload(payload)
        return self._start_admin(
            "tcdoc_members_fetch",
            lambda **callbacks: webui_tcdoc_maintenance.collect_members(
                body.get("doc_key"), confirmed=body.get("confirmed"), **callbacks), identity=True)

    def start_reports_rebuild(self, payload: dict) -> dict:
        from toolbox import webui_tcdoc_maintenance
        body = self._admin_payload(payload)
        return self._start_admin(
            "tcdoc_reports_rebuild",
            lambda **callbacks: webui_tcdoc_maintenance.rebuild_metric_reports(
                body.get("doc_keys"), confirmed=body.get("confirmed"), **callbacks), identity=True)

    def versions(self, doc_key: str, *, offset: int = 0, limit: int = 200,
                 expected_index: str = "") -> dict:
        from toolbox import webui_tcdoc_versions
        return webui_tcdoc_versions.overview(
            doc_key, offset=offset, limit=limit, expected_index=expected_index)

    def open_version(self, doc_key: str, version_id: str, *,
                     expected_stamp: str = "") -> dict:
        from toolbox import webui_tcdoc_versions
        return webui_tcdoc_versions.open_version(
            doc_key, version_id, expected_stamp=expected_stamp)

    def version_image(self, doc_key: str, version_id: str,
                      asset_id: str, *, expected_stamp: str = "") -> tuple[bytes, str]:
        from toolbox import webui_tcdoc_versions
        return webui_tcdoc_versions.image(
            doc_key, version_id, asset_id, expected_stamp=expected_stamp)

    def version_table_page(self, doc_key: str, version_id: str, tab_id: str,
                           page: int, sort_column: str, direction: str, *,
                           expected_stamp: str = "") -> dict:
        from toolbox import webui_tcdoc_versions
        if direction not in ("", "asc", "desc"):
            raise ValueError("排序方向无效，请重新选择")
        return webui_tcdoc_versions.table_page(doc_key, version_id, tab_id, page,
            sort_column, direction == "desc", expected_stamp=expected_stamp)

    def version_body_chunk(self, doc_key: str, version_id: str, page_id: str, *,
                           expected_stamp: str, offset: int = 0, limit: int = 65536) -> dict:
        from toolbox import webui_tcdoc_versions
        return webui_tcdoc_versions.body_chunk(doc_key, version_id, page_id,
            expected_stamp=expected_stamp, offset=offset, limit=limit)

    def body_image(self, doc_key: str, page_id: str,
                   image_key: str, *, expected_stamp: str) -> tuple[bytes, str]:
        return _body_module().read_image(doc_key, page_id, image_key, expected_stamp=expected_stamp)

    def start_body_fetch(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        doc_key = str((payload or {}).get("doc_key") or "").strip()
        if not doc_key:
            raise ValueError("请选择文档")
        _body_module().validate_document(doc_key)
        if not self._lock.acquire(blocking=False):
            raise BusyError("已有采集或同步任务在运行")

        def execute(job, step):
            from toolbox.tcdoc.body_images import BodyImagesCancelled
            try:
                result = step(_body_module().fetch)(
                    doc_key, on_status=step(lambda text: None if job.cancel_requested else job.update(str(text))),
                    is_cancelled=step(lambda: bool(job.cancel_requested)))
                log = step(job.log)
                capture = result.get("capture") or {}
                if capture.get("skipped"):
                    log(f"{capture['skipped']} 篇页面抓取失败，已保留可用旧存档")
                if not capture.get("complete", True):
                    log("页面列表未完整读取，缺失页面的旧存档保留")
                if capture.get("snapshot_failed"):
                    log("正文与图片已存入数据库，Markdown 快照写入失败")
                if capture.get("version_failed"):
                    log("正文与图片已存入数据库，采集版本保存失败，请检查磁盘空间后重试")
                return result
            except BodyImagesCancelled as exc:
                saved = getattr(exc, "saved_pages", None)
                message = (f"正文抓取已取消（本轮保存 {saved} 篇）" if saved is not None else
                           "正文抓取已取消；本轮保存数量未确认，已提交的本地结果可能保留")
                raise JobCancelled(message) from exc

        def run(job):
            try:
                from toolbox.tcdoc import http_api
                from toolbox.tcdoc.browser_identity import browser_step
                with http_api.job_identity_scope() as scope:
                    job.bind_publication_guard(scope.check, effect=scope.effect)
                    return browser_step(execute)(job, browser_step)
            finally:
                self._lock.release()

        try:
            job = self.jobs.submit("tcdoc_body", run)
        except Exception:
            self._lock.release()
            raise
        return {"job": job.id}

    def writeback_status(self) -> dict:
        return _write_module().status()

    def writeback_preview(self, tab: str, days: int, limit: int) -> dict:
        return _write_module().preview(tab, days, limit)

    def _mapping_session(self, view):
        """只接受本服务已完成的读取任务所绑定的页面引用。"""
        if isinstance(view, str) and len(view) == 32:
            with self._views_lock:
                entry = self._mapping_views.get(view)
            if entry:
                job = self.jobs.get(entry[0])
                if (job and job.status == "done" and job.kind in {
                        "tcdoc_mapping_cloud_schema", "tcdoc_mapping_cloud_refresh"}):
                    return entry[1]
        raise ValueError("云端表格视图已失效，请刷新页面后重新读取")

    def mapping_cloud_rows(self, session: str, page: int, query: str,
                           sort_column: str, direction: str, visible: list[str]) -> dict:
        return self._mapping.cloud_rows(self._mapping_session(session), page, query,
                                        sort_column, direction, visible)

    def start_mapping_cloud(self, operation: str, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        payload = dict(payload or {})
        reading = operation in {"schema", "refresh"}
        previous = payload.pop("session", "")
        view = secrets.token_hex(16) if reading else ""

        def run(job):
            cancelled = lambda: bool(job.cancel_requested)
            if reading:
                result = self._mapping.cloud_schema(
                    str(payload.get("tab") or "official"), job.log, cancelled,
                    self._mapping_session(previous) if previous else "",
                    preserve_undo=operation == "refresh")
                # 内部编辑会话不进入公开任务结果。只在提交响应中返回独立视图引用，
                # 关联随读取任务回收，字段、预览、确认与写入校验仍由原用例执行。
                session = result.pop("session", None)
                if session and not result.get("cancelled"):
                    with self._views_lock:
                        self._mapping_views = {
                            key: value for key, value in self._mapping_views.items()
                            if key != previous and self.jobs.get(value[0]) is not None}
                        self._mapping_views[view] = (job.id, session)
                return result
            payload["session"] = self._mapping_session(previous)
            if operation == "preview":
                return self._mapping.cloud_preview(payload, job.log, cancelled)
            if operation == "apply":
                return self._mapping.cloud_execute(payload, job.log, cancelled)
            raise ValueError("云端映射操作无效")
        job = self.jobs.submit("tcdoc_mapping_cloud_" + operation, run)
        return {"job": job.id, "view": view} if reading else {"job": job.id}

    def writeback_review(self, payload):
        return _write_module().prepare_upload(payload.get('tab'), payload.get('key'), payload.get('days'))

    def start_writeback_upload(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        tab = str(payload.get("tab") or "")
        if tab not in ("official", "live"):
            raise ValueError("写回目标只支持「官方动态」或「直播记录」")
        key = str(payload.get("key") or "").strip()
        if not key:
            raise ValueError("请选择要写入的记录")
        if payload.get('confirmed') is not True or not payload.get('preview_id'):
            raise ValueError('请先校对并确认写入')
        try:
            days = int(payload.get("days") or 30)
        except (TypeError, ValueError):
            days = 30
        _write_module().ensure_uploadable(tab)
        job = self.jobs.submit(
            "tcdoc_write",
            lambda task: self._writeback_job(task, tab, key, days, payload["preview_id"]))
        return {"job": job.id}

    def _writeback_job(self, job, tab: str, key: str, days: int, preview_id) -> dict:
        module = _write_module()

        def progress(done, total, name) -> None:
            fraction = (float(done) / total) if total else None
            job.update(f"正在写入腾讯文档：{name}", fraction)

        def cancelled() -> bool:
            return bool(job.cancel_requested)

        try:
            return module.upload_single(
                tab, key, confirmed=True, days=days, on_progress=progress, preview_id=preview_id,
                is_cancelled=cancelled)
        except module.TcdocWriteCancelled as exc:
            raise JobCancelled(str(exc)) from exc

    def edit_status(self) -> dict:
        return _edit_module().status()

    def edit_preview(self, payload: dict) -> dict:
        payload = payload or {}
        try:
            limit = int(payload.get("limit") or 200)
        except (TypeError, ValueError):
            limit = 200
        return _edit_module().preview(
            str(payload.get("tab") or ""),
            str(payload.get("query") or ""), limit)

    def edit_review(self, payload):
        return _edit_module().prepare_change(payload.get('tab'), payload.get('mode'),
                                              payload.get('record_ids'), payload.get('values', {}),
                                              payload.get('view_id'))

    def edit_update(self, payload: dict) -> dict:
        payload = payload or {}
        values = payload.get("values")
        if not isinstance(values, dict):
            raise ValueError("修改内容格式错误")
        return _edit_module().update(
            str(payload.get("tab") or ""),
            str(payload.get("record_id") or ""),
            values, payload.get("confirmed"), preview_id=payload.get("preview_id"))

    def edit_delete(self, payload: dict) -> dict:
        payload = payload or {}
        ids = payload.get("record_ids")
        if not isinstance(ids, list):
            raise ValueError("记录清单格式错误")
        return _edit_module().delete(
            str(payload.get("tab") or ""), ids,
            payload.get("confirmed"), preview_id=payload.get("preview_id"))

    def bridge_overview(self) -> dict:
        return _bridge_module().overview()
    def bridge_preview(self, payload: dict) -> dict:
        return _bridge_module().preview(payload)

    def bridge_option_preview(self, payload: dict) -> dict:
        return _bridge_module().option_preview(dict(payload or {}))

    def bridge_manual_schema(self, payload: dict) -> dict:
        return _bridge_module().manual_schema(dict(payload or {}))

    def bridge_manual_tsv(self, payload: dict) -> dict:
        return _bridge_module().manual_tsv(dict(payload or {}))

    def promo_status(self) -> dict:
        return _image_module().status()

    def promo_preview(self, payload: dict) -> dict:
        payload = payload or {}
        try:
            days = int(payload.get("days") or 365)
        except (TypeError, ValueError):
            days = 365
        try:
            limit = int(payload.get("limit") or 200)
        except (TypeError, ValueError):
            limit = 200
        return _image_module().preview(days, str(payload.get("query") or ""),
                                       limit)

    def promo_apply(self, payload: dict) -> dict:
        payload = payload or {}
        keys = payload.get("keys")
        if not isinstance(keys, list):
            raise ValueError("活动清单格式错误")
        try:
            days = int(payload.get("days") or 365)
        except (TypeError, ValueError):
            days = 365
        return _image_module().apply(keys, days, bool(payload.get("confirmed")))

    def bridge_review(self, payload):
        return _bridge_module().prepare_upload(payload)

    def start_bridge_refresh(self, payload=None) -> dict:
        if not payload or not payload.get("doc_key") or not payload.get("tab_id"):
            raise ValueError("请先选择要刷新的表格")
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        if not self._lock.acquire(blocking=False):
            raise BusyError("已有采集 / 同步 / 刷新任务在运行")
        module = _bridge_module()

        def run(job):
            try:
                job.log("正在刷新选中表…")
                result = module.refresh(payload, on_status=lambda text: job.log(str(text)))
                if not result or not result.get("ok"):
                    raise RuntimeError((result or {}).get('message') or '同步前刷新未完成')
                job.log("刷新完成，已允许上传")
                return {"ok": True, "ts": result.get("ts") or "",
                        "steps": result.get("steps") or {}}
            finally:
                self._lock.release()

        try:
            return self.jobs.submit("tcdoc_bridge_refresh", run)
        except Exception:
            self._lock.release()
            raise

    def start_bridge_upload(self, payload: dict) -> dict:
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        module = _bridge_module()
        module.ensure_uploadable(payload)
        job = self.jobs.submit(
            "tcdoc_bridge_upload",
            lambda task: self._bridge_upload_job(task, module, payload))
        return {"job": job.id}

    def bridge_events(self, payload: dict) -> dict:
        return _bridge_module().event_list(dict(payload or {}))

    def start_bridge_playlist(self, payload: dict) -> dict:
        """线下活动歌单链接写入「活动歌单_*」三列（只改这三列）。"""
        if self.jobs is None:
            raise ValueError("任务服务不可用")
        module = _bridge_module()
        job = self.jobs.submit(
            "tcdoc_bridge_playlist",
            lambda task: module.write_event_playlist(dict(payload)))
        return {"job": job.id}

    def _bridge_upload_job(self, job, module, payload: dict) -> dict:
        def progress(done, total, name) -> None:
            fraction = (float(done) / total) if total else None
            job.update(f"正在上传到腾讯文档：{name}", fraction)

        def cancelled() -> bool:
            return bool(job.cancel_requested)

        try:
            return module.upload(dict(payload), on_progress=progress,
                                 is_cancelled=cancelled)
        except module.BridgeCancelled as exc:
            raise JobCancelled(str(exc)) from exc

    def start_collect(self):
        return self._start("tcdoc_collect", "采集腾讯文档", tcdoc_job.collect_all)

    def start_sync(self):
        return self._start("tcdoc_sync", "同步腾讯文档表格", tcdoc_job.sync_tables)

    def _start(self, kind: str, title: str, action):
        if not self._lock.acquire(blocking=False):
            raise BusyError("已有采集或同步任务在运行")
        def run(job):
            try:
                from toolbox.tcdoc import http_api, job_runtime
                from toolbox.tcdoc.browser_identity import browser_step
                with http_api.job_identity_scope() as scope:
                    job.bind_publication_guard(scope.check, effect=scope.effect)
                    job.log(f"{title}…")
                    with job_runtime.bind_caller_checkpoint(job.checkpoint):
                        result = action(on_status=browser_step(
                            lambda text: job.log(str(text))))
                    if kind == "tcdoc_sync":
                        counts = _sync_result_counts(result)
                        job.log(f"{title}结束：成功 {counts['succeeded']}，"
                                f"部分 {counts['partial']}，失败 {counts['failed']}，"
                                f"共 {counts['count']} 项")
                        return counts
                    count = len(result) if isinstance(result, list) else 0
                    version_failures = sum(bool(item.get("version_error")) for item in result
                                           if isinstance(item, dict)) if isinstance(result, list) else 0
                    if version_failures:
                        job.log(f"当前数据已保存，但 {version_failures} 篇采集版本保存失败，请检查磁盘空间后重试")
                    job.log(f"{title}完成，处理 {count} 项")
                    return {"count": count, "version_failures": version_failures}
            finally:
                self._lock.release()
        try:
            return self.jobs.submit(kind, run)
        except Exception:
            self._lock.release()
            raise


def _body_module():
    from toolbox import webui_tcdoc_body
    return webui_tcdoc_body


def _write_module():
    from toolbox import webui_tcdoc_write
    return webui_tcdoc_write


def _bridge_module():
    from toolbox import webui_tcdoc_bridge
    return webui_tcdoc_bridge


def _edit_module():
    from toolbox import webui_tcdoc_edit
    return webui_tcdoc_edit


def _image_module():
    from toolbox import webui_tcdoc_image
    return webui_tcdoc_image
