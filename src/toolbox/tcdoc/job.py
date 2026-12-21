"""腾讯文档监控 · 采集编排（GUI 与 Windows 定时任务共用同一条链路）。

链路：读文档清单 → 纯 HTTP 采集（指标 + 表格）→ 落库 → 生成各自 Excel → 写日志。
登录、正文预览、诊断仍走 Playwright；浏览量和表格同步不再启动浏览器。

指标只写已验证账户的完整采集代；旧版独立库不自动导入或归属账户。
旧登录快照不复制、不补登记，授权只由统一管理器当前有效凭据决定。
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from toolbox import task_file_log, task_run_store

from . import (browse, config as cfg_mod, http_api, images, members, report,
               job_runtime, metrics_generations as metrics_store, resource_guard, revision, schedule_settings, session, storage, storage_guard, tables)

LOG_MAX_BYTES = 2 * 1024 * 1024
PARALLEL_WORKERS = 2   # 定时任务并发路数（历史/表格混合，HTTP 请求）
ARCHIVE_INTERVAL_SECONDS = 0.2  # 修订/成员按文档低频串行，不与指标/表格并发


# ==================== 日志 ====================

def log(message: str) -> None:
    """Best-effort append through the shared bounded final-line sink."""
    try:
        task_file_log.append_line(cfg_mod.log_path(), message, max_bytes=LOG_MAX_BYTES)
    except Exception:  # noqa: BLE001 - logging must not interrupt collection
        pass


# ==================== 首次就绪：导旧数据 + 建库 ====================

def _migrate_legacy_once() -> str:
    """Legacy roots remain unbound; collection never adopts or marks them."""
    return ""


def ensure_ready() -> str:
    """Compatibility no-op: opening pages/tables must not create metrics data."""
    return ""


# ==================== 采集 ====================

def _identity_call(func, *args, **kwargs):
    """每个采集/保存阶段前后复验；不代表owner内部事务可撤回。"""
    http_api.check_job_identity()
    try:
        result = func(*args, **kwargs)
    except http_api.SessionStopped:
        raise
    except Exception:
        http_api.check_job_identity()
        raise
    http_api.check_job_identity()
    return result


@http_api.job_identity
@job_runtime.supervised("collect_all")
def collect_all(*, docs=None, on_status=None) -> list[dict]:
    """Sample the fixed ordered request batch, then publish complete packages."""
    selected = metrics_store.normalize_docs(_identity_call(cfg_mod.load_docs) if docs is None else docs)
    log(f"开始采集历史记录，共 {len(selected)} 个文档（纯 HTTP）")
    samples = [_identity_call(metrics_store.collect_sample, doc,
                 include_browsers=True, on_status=on_status) for doc in selected]
    return _store_history_results(samples)


def _collect_browse(*args, **kwargs):
    """Unsealed raw browse maps cannot acquire metrics write authority."""
    raise metrics_store._error()


def _store_history_results(samples) -> list[dict]:
    """Only owner-issued samples; publication errors stop with prior currents kept."""
    http_api.check_job_identity()
    ts, day = storage.now_str(), storage.today_str()
    results = []
    for sample in samples:
        result = _identity_call(metrics_store.publish_sample, sample, ts=ts, day=day)
        metrics_store.check_result(result)
        results.append(result)
        state = "成功" if result["ok"] else "失败已留档"
        log(f"[{result['name']}] 指标采集{state}，完整采集代 {result['sequence']}")
        try:
            from . import dashboard_metrics
            dashboard_metrics.sync_after_metrics_capture(
                result.get("doc_key"), result.get("name") or result.get("doc_key"),
                result.get("ok") is True, result.get("views"), result.get("members"),
                log=log)
        except Exception:
            pass  # 写回失败只记录日志，不改变指标采集回执与主流程
        try:
            from . import dashboard_metrics
            dashboard_metrics.sync_schedule_after_metrics_capture(
                result.get("doc_key"), result.get("name") or result.get("doc_key"),
                result.get("ok") is True, log=log)
        except Exception:
            pass
    ok_n = sum(1 for item in results if item["ok"])
    log(f"历史采集结束：成功 {ok_n}，失败 {len(results)-ok_n}")
    http_api.check_job_identity()
    return results


class _TableCapture(dict):
    """仅内存携带本地签发代次，不信任远端响应中的同名字段。"""

    def __init__(self, result: dict, generation: int):
        super().__init__(result)
        self.generation = generation


def _store_tables(item: dict, info: dict, on_status=None, *, tab_ids: set | None = None,
                  light: bool = False) -> None:
    with storage_guard.workflow_gate(tables.db_path()):
        _store_tables_locked(item, info, on_status, tab_ids=tab_ids, light=light)


def _store_tables_locked(item: dict, info: dict, on_status=None, *, tab_ids: set | None = None,
                         light: bool = False) -> None:
    """把表格同步结果落库并导出 Excel（失败只记录，不影响历史采集）。

    tab_ids：本次只保存这些子表；None = 按自动维护勾选范围。
    light：按上传目标定向刷新时只更新目标子表，不导出整篇 Excel、不更新文档版本号、
    不下载表格图片，避免一次上传顺带做完全部维护工作。
    """
    http_api.check_job_identity()
    if not info.get("ok"):
        item["tables_error"] = info.get("error") or "表格同步失败"
        log(f"[{item['name']}] 表格同步失败：{item['tables_error']}")
        return
    if not isinstance(info, _TableCapture):
        raise storage_guard.StaleCaptureError("表格采集回执无效，未保存")
    generation = info.generation
    _identity_call(tables.assert_capture_ticket, item["doc_key"], generation)
    # 子表范围：定向刷新用调用方明确给出的 tab_ids；否则按自动维护勾选范围。
    selected = None
    if tab_ids is None:
        selected = _identity_call(cfg_mod.selected_tabs, item["doc_key"])
        tab_ids = _identity_call(tables.tab_ids_for, item["doc_key"], selected)
    if selected is not None:
        pulled = [s["tab_name"] for s in info.get("sheets", [])]
        all_tabs = pulled or [s["tab_name"] for s in tables.sheets_of(item["doc_key"])]
        skipped = [t for t in all_tabs if t not in selected]
        if skipped:
            item["tabs_skipped"] = len(skipped)
            log(f"[{item['name']}] 按勾选跳过 {len(skipped)} 张子表："
                f"{'、'.join(skipped[:6])}{'…' if len(skipped) > 6 else ''}"
                "（本地数据保留，未删除）")
    if info.get("unchanged"):
        item["tables_unchanged"] = True
        log(f"[{item['name']}] 文档未变化（rev={info.get('rev') or '-'}），跳过拉取")
        if not light:
            _download_images(item, on_status, tab_ids)
            _capture_table_version(item, complete=selected is None)
        return
    try:
        stats = _identity_call(tables.save_doc, dict(info), tab_ids=tab_ids,
                               expected_generation=generation)
        item["tables_delta"] = stats["tabs"]
        detail = "  ".join(f"{t['tab_name']}({t['rows']})" for t in stats["tabs"][:6])
        added = sum(t["added"] for t in stats["tabs"])
        updated = sum(t["updated"] for t in stats["tabs"])
        removed = sum(t["removed"] for t in stats["tabs"])
        pending = sum(t.get("pending") or 0 for t in stats["tabs"])
        partial = [t["tab_name"] for t in stats["tabs"] if not t.get("complete", True)]
        if partial:
            # 没拉全的表一律不删本地数据，避免接口截断导致误删
            item["tables_partial"] = "、".join(partial[:6])
            log(f"[{item['name']}] 注意：{'、'.join(partial)} 本次未拉全，"
                f"{pending} 条已保留（未执行删除）")
        log(f"[{item['name']}] 表格同步：{len(stats['tabs'])} 张 / "
            f"新增 {added} 修改 {updated} 删除 {removed}｜{detail}")
        item["tables_rows"] = sum(t["rows"] for t in stats["tabs"])
        if light:
            # 定向刷新只服务当前上传目标：不导出整篇 Excel、不动版本号、不下载图片。
            return
        excel_ok = True
        try:
            item["tables_excel"] = str(_identity_call(
                tables.export_excel, item["doc_key"], item["name"]))
        except http_api.SessionStopped:
            raise
        except Exception as exc:  # noqa: BLE001 - Excel 被占用
            excel_ok = False
            item["tables_excel_error"] = f"表格 Excel 写入失败：{exc}"
            log(f"[{item['name']}] {item['tables_excel_error']}")
        # 未拉全时清除版本缓存：即使远端版本不再变化，下次也必须补采。
        if partial:
            _identity_call(tables.set_rev, item["doc_key"], "")
        elif excel_ok and info.get("rev"):
            _identity_call(tables.set_rev, item["doc_key"], info["rev"])
        _download_images(item, on_status, tab_ids)
        _capture_table_version(item, complete=not partial and selected is None)
    except http_api.SessionStopped:
        raise
    except resource_guard.ResourceLimitError:
        raise
    except Exception as exc:  # noqa: BLE001
        item["tables_error"] = f"表格落库失败：{exc}"
        log(f"[{item['name']}] {item['tables_error']}")


def _version_failure_detail(exc: Exception) -> str:
    """版本存档失败的固定可读原因；不回传可能含本地路径的任意异常文本。"""
    try:
        from . import versions
        version_error = versions.VersionError
    except Exception:  # noqa: BLE001 - 导入失败时仍按异常类型反馈
        version_error = ()
    if version_error and isinstance(exc, version_error):
        return str(exc).strip()[:120] or "采集版本格式校验失败"
    if isinstance(exc, MemoryError):
        return "内存不足"
    if isinstance(exc, OSError):
        reason = getattr(exc, "strerror", "") or ""
        return "文件写入失败" + (f"（{reason}）" if reason else "")
    return f"内部错误（{type(exc).__name__}）"


def _capture_table_version(item: dict, *, complete: bool) -> None:
    """图片采集结束后保存不可变本地版本；失败不影响已提交的当前数据。"""
    try:
        from . import versions
        item["version"] = _identity_call(versions.capture_tables,
            {"key": item["doc_key"], "name": item.get("name")}, complete=complete)
    except http_api.SessionStopped:
        raise
    except resource_guard.ResourceLimitError:
        raise
    except Exception as exc:  # noqa: BLE001 - 版本存档失败必须单独反馈，不覆盖当前采集结果
        detail = _version_failure_detail(exc)
        item["version_error"] = f"当前表格已保存，但采集版本保存失败（{detail}），请稍后重试"
        log(f"[{item.get('name')}] {item['version_error']}")


def _download_images(item: dict, on_status=None, tab_ids: set | None = None) -> None:
    """表格同步/未变化时都补采缺失图片（已下载自动跳过）；tab_ids 限定子表范围。"""
    try:
        image_stats = _identity_call(images.download_doc, item["doc_key"], item["name"],
                                          on_status=on_status, tab_ids=tab_ids)
        item["images"] = image_stats
        if image_stats["total"]:
            log(f"[{item['name']}] 表格图片：共 {image_stats['total']} 张，"
                f"本次下载 {image_stats['downloaded']}，失败 {image_stats['failed']}")
            details = list(image_stats.get("errors") or [])[:20]
            for detail in details:
                log(f"[{item['name']}] {detail}")
            hidden = image_stats["failed"] - len(details)
            if hidden > 0:
                log(f"[{item['name']}] 其余 {hidden} 张图片失败未逐条列出，可在图片记录中查看")
    except http_api.SessionStopped:
        raise
    except resource_guard.ResourceLimitError:
        raise
    except Exception as exc:  # noqa: BLE001 - 图片采集失败不影响表格同步
        item["images_error"] = f"图片采集失败：{exc}"
        log(f"[{item['name']}] {item['images_error']}")


def _store_table_results(results: list[dict], on_status=None, *, tab_ids: set | None = None,
                         light: bool = False) -> list[dict]:
    """把表格同步结果逐篇落库/导出；调用方保证在主线程/单线程执行。"""
    http_api.check_job_identity()
    for item in results:
        http_api.check_job_identity()
        if item.get("ok"):
            _store_tables(item, item, on_status, tab_ids=tab_ids, light=light)
        else:
            log(f"[{item.get('name')}] 表格同步失败：{item.get('error')}")
    ok_n = sum(1 for item in results if item.get("ok"))
    changed_n = sum(1 for item in results
                    if item.get("ok") and not item.get("tables_unchanged"))
    log(f"表格同步结束：成功 {ok_n}（变更 {changed_n}，"
        f"未变化 {ok_n - changed_n}），失败 {len(results) - ok_n}")
    try:
        from . import dashboard_metrics
        main_events = [
            item for item in results if item.get("ok")
            and (item.get("doc_key") or item.get("key")) == dashboard_metrics.DASHBOARD_DOC_KEY
            and (tab_ids is None or dashboard_metrics.EVENT_TABLE_TAB_ID in tab_ids)
        ]
        if main_events:
            dashboard_metrics.sync_schedule_from_snapshot(
                log=log, label=main_events[0].get("name") or "")
    except Exception:
        pass  # 近期日程写回失败只记录日志，不影响表格同步结果
    http_api.check_job_identity()
    return results


def _known_revs(docs: list[dict]) -> dict[str, str]:
    """只对「本地已有表格数据」的文档使用 rev 跳过，避免空库永远同步不到。"""
    out: dict[str, str] = {}
    for doc in docs:
        key = doc.get("key") or tables.doc_key_of(doc.get("url"))
        if not key:
            continue
        try:
            if tables.has_data(key):
                rev = tables.get_rev(key)
                if rev:
                    out[key] = rev
        except Exception:  # noqa: BLE001 - 版本记录异常按首次同步处理
            continue
    return out


@http_api.job_identity
@job_runtime.supervised("sync_tables")
def sync_tables(docs: list[dict] | None = None, on_status=None, cancel=None, *,
                tab_ids: list[str] | None = None, light: bool = False) -> list[dict]:
    """只同步表格数据（不动浏览量）。公开文档不需要登录态也能读。

    tab_ids：只拉取这些子表（上传前按当前目标定向刷新）；None = 全部可同步子表。
    light：定向刷新模式，只保存目标子表数据，不导出 Excel / 不更新版本号 / 不下载图片。
    """
    docs = docs or [d for d in _identity_call(cfg_mod.load_docs)
                    if (d.get("kind") or "").lower() in tables.SYNC_KINDS]
    if not docs:
        raise RuntimeError("清单里没有可同步的表格文档（需要「表格」或「智能表格」类型）")
    wanted = None
    if tab_ids is not None:
        wanted = set(tab_ids)
        if not wanted:
            raise RuntimeError("未指定要同步的子表")
    log(f"开始同步表格，共 {len(docs)} 个文档（纯 HTTP）")
    generations = {}
    for doc in docs:
        key = str(doc.get("key") or tables.doc_key_of(doc.get("url")) or "")
        generations[key] = _identity_call(tables.capture_ticket, key)
    # 手动「更新本地表格快照」一律真拉取：不按 rev 跳过（rev 相同也重读一遍），
    # 只用于人工兜底；定时任务仍按 rev 跳过未变化文档。
    results = _identity_call(http_api.collect_tables, docs, on_status=on_status,
                            known_revs={}, tab_ids=wanted)
    captured = []
    for result in results:
        key = str(result.get("doc_key") or "")
        if key not in generations:
            raise storage_guard.StaleCaptureError("表格采集目标不一致，未保存")
        captured.append(_TableCapture(result, generations[key]))
    return _store_table_results(captured, on_status=on_status, tab_ids=wanted,
                                light=light)


def tables_excel_path(doc: dict) -> Path:
    """取（或按库里数据即时生成）该文档的表格 Excel。"""
    path = cfg_mod.table_file(doc)
    if not path.exists():
        tables.export_excel(doc["key"], doc["name"], target=path)
    return path


def rebuild_reports(*, docs=None) -> int:
    """Rebuild configured documents from fixed views; retain removed history."""
    selected = _identity_call(cfg_mod.load_docs) if docs is None else docs
    if not selected:
        return 0
    selected = metrics_store.normalize_docs(selected)
    # Complete input/view preflight before publishing the first replacement.
    fixed = [(doc, metrics_store.open_view(doc["key"])) for doc in selected]
    count = 0
    for doc, view in fixed:
        if view is not None:
            result = metrics_store.rebuild(doc["key"], view=view, doc_name=doc["name"])
            metrics_store.check_result(result)
            count += 1
    log(f"已重建 {count} 个文档的报表")
    return count


def report_path(doc: dict, *, view=None) -> Path:
    """Return the validated artifact in one fixed generation; never lazy-write."""
    doc = metrics_store.normalize_doc(doc)
    fixed = metrics_store.open_view(doc["key"]) if view is None else view
    if fixed is None:
        raise FileNotFoundError("该文档尚无已发布的指标历史")
    metrics_store._view_metadata(fixed, doc["key"])
    return fixed._path / metrics_store.FILES[2]


# ==================== 定时任务入口 ====================

def _fetch_history_one(doc: dict):
    """HTTP pool returns only a same-scope sealed sample, never a raw dict."""
    return _identity_call(metrics_store.collect_sample, doc, include_browsers=False)


def _fetch_table_one(doc: dict, rev: str = "") -> dict:
    """定时任务的一个表格同步任务（纯 HTTP，只抓不落库）。"""
    try:
        key = doc.get("key") or tables.doc_key_of(doc.get("url"))
        generation = _identity_call(tables.capture_ticket, key)
        known = {key: rev} if key and rev else {}
        items = _identity_call(http_api.collect_tables, [doc], known_revs=known)
        if items:
            if items[0].get("doc_key") != key:
                raise storage_guard.StaleCaptureError("表格采集目标不一致，未保存")
            return _TableCapture(items[0], generation)
        return {"doc_key": key, "name": doc.get("name"),
                "url": doc.get("url"), "ok": False, "error": "同步无返回",
                "sheets": [], "skipped": []}
    except http_api.SessionStopped:
        raise
    except Exception as exc:  # noqa: BLE001 - 单篇失败不影响其它任务
        return {"doc_key": doc.get("key"), "name": doc.get("name"),
                "url": doc.get("url"), "ok": False, "error": str(exc),
                "sheets": [], "skipped": []}


def _collect_scheduled_archive(action: str, doc: dict) -> bool:
    """复用原 owner 拉取/保存单文档；部分名单不覆盖完整快照。"""
    label = "修订记录" if action == "revisions" else "成员名单"
    name = doc.get("name") or doc.get("key") or "未命名文档"
    try:
        http_api.check_job_identity()
        key = str(doc.get("key") or tables.doc_key_of(doc.get("url")) or "")
        if not key:
            log(f"[{name}] {label}目标无效，未采集")
            return False
        from . import history
        def validate_result(result):
            if (type(result) is not dict or result.get("doc_key") != key
                    or result.get("ok") is False or result.get("error")
                    or result.get("complete") is not True):
                raise ValueError("定时历史采集结果不完整，保留完整旧代")
            if action == "members" and (type(result.get("users")) is not list
                                         or not result["users"]):
                raise ValueError("定时成员名单为空或无效，保留完整旧代")
        saved = _identity_call(history.capture_current, action, doc,
                               incremental=True, validate_result=validate_result)
        history.check_result(saved)
        if (saved.get("doc_key") != key
                or saved.get("ok") is False or saved.get("error")):
            log(f"[{name}] {label}采集代回执异常，请检查当前存档")
            return False
        failed_exports = [kind for kind in ("json", "excel")
                          if saved.get(f"{kind}_error")]
        if failed_exports:
            log(f"[{name}] {label}已入库，但 {' / '.join(failed_exports).upper()}"
                " 导出未完成；保留已保存结果，继续其余任务")
            return False
        if action == "revisions":
            log(f"[{name}] 修订记录增量完成：新增 {saved.get('added', 0)}，"
                f"更新 {saved.get('updated', 0)}"
                + ("（无变化，跳过导出）" if saved.get("skipped_export") else ""))
        else:
            log(f"[{name}] 成员名单全量完成：{saved.get('unique', 0)} 人")
        http_api.check_job_identity()
        return True
    except http_api.SessionStopped:
        raise
    except Exception as exc:  # noqa: BLE001 - 单文档失败继续；不记录网络异常正文/凭据
        log(f"[{name}] {label}采集或存档失败（{type(exc).__name__}），"
            "未确认采集代成功，保留现场且不自动重试；继续其余任务")
        return False


def _stored_ok(item) -> bool:
    return bool(item.get("ok")) and not any(item.get(key) for key in (
        "report_error", "tables_error", "tables_excel_error",
        "tables_partial", "images_error", "version_error"))


def _failure_reason(item, fallback: str) -> str:
    """结果明细里优先展示实际落盘 / 图片 / 版本错误，而不是笼统失败。"""
    if not isinstance(item, dict):
        return fallback
    reasons = []
    for key in ("error", "tables_error", "tables_excel_error", "images_error",
                "version_error", "report_error"):
        value = item.get(key)
        if value:
            reasons.append(str(value))
    partial = item.get("tables_partial")
    if partial:
        reasons.append("部分子表未同步：" + str(partial))
    return "；".join(dict.fromkeys(reasons)) or fallback


def run_quick_once() -> dict:
    """只同步腾讯文档表格（不补图片、不生成采集版本），用于快速验证。"""
    started_at = task_run_store.begin("tcdoc")
    try:
        with task_run_store.exclusive_run("tcdoc"):
            results = sync_tables(light=True)
    except task_run_store.RunBusy:
        return task_run_store.finish("tcdoc", {
            "status": "busy", "ok": False,
            "summary": "同类任务正在运行，本次未重复执行",
        }, started_at=started_at)
    except Exception as exc:  # noqa: BLE001
        log(f"快速测试失败：{type(exc).__name__}: {exc}")
        return task_run_store.fail("tcdoc", "腾讯文档快速测试失败，请查看任务日志",
                                   started_at=started_at)
    failures = [{"name": str(item.get("name") or "表格文档"),
                 "reason": _failure_reason(item, "表格采集或存档失败")}
                for item in results if not _stored_ok(item)]
    ok = len(results) - len(failures)
    status = "success" if not failures else ("partial" if ok else "failed")
    summary = f"腾讯文档快速测试：表格 {ok}/{len(results)}"
    log(summary)
    return task_run_store.finish("tcdoc", {
        "status": status, "ok": status == "success", "summary": summary,
        "total": len(results), "succeeded": ok, "failed": len(failures),
        "skipped": 0, "failures": failures,
    }, started_at=started_at)


def run_once() -> dict:
    """定时任务真实执行一次并记录结果（与 Windows 计划任务同一采集链路）。"""
    started_at = task_run_store.begin("tcdoc")
    try:
        with task_run_store.exclusive_run("tcdoc"):
            code = run_scheduled()
    except task_run_store.RunBusy:
        return task_run_store.finish("tcdoc", {
            "status": "busy", "ok": False,
            "summary": "同类任务正在运行，本次未重复执行",
        }, started_at=started_at)
    except http_api.SessionStopped:
        log("定时采集安全校验失败，任务已停止；可能已有部分本地结果")
        return task_run_store.fail("tcdoc", "定时采集安全校验失败，任务已停止",
                                   started_at=started_at)
    except Exception as exc:  # noqa: BLE001
        log(f"定时采集失败：{exc}")
        return task_run_store.fail("tcdoc", "定时采集执行异常，请查看任务日志",
                                   started_at=started_at)
    current = task_run_store.last("tcdoc")
    if (current and current.get("status") != "running"
            and current.get("started_at") == started_at):
        return current
    ok = code == 0
    return task_run_store.finish("tcdoc", {
        "status": "success" if ok else "failed", "ok": ok,
        "summary": "腾讯文档监控已完成" if ok else "腾讯文档监控未完成，请查看任务日志",
    }, started_at=started_at)


def run_scheduled() -> int:
    """同一系统计划按已选内容采集（纯 HTTP，不启动浏览器）。

    历史与表格任务交错提交到同一个线程池（默认 2 路并发），写库/报表统一
    回主线程串行，避免 SQLite 并发写；表格按 rev 跳过未变化的文档。
    修订/成员在其后低频串行，单文档/动作失败继续；修订默认增量。
    自动维护总开关关闭时整轮跳过（计划任务保留，不删除）。
    本入口只初始化所需数据 owner，不调用可能迁移/补登记凭据的 ensure_ready。
    """
    if not cfg_mod.auto_sync_enabled():
        log("自动维护已关闭（总开关），本次定时采集跳过；手动「立即采集 / 表格同步」不受影响")
        task_run_store.finish("tcdoc", {
            "status": "skipped", "ok": True,
            "summary": "自动维护已关闭，本次定时采集跳过",
        })
        return 0
    return _run_scheduled()


@http_api.job_identity
@job_runtime.supervised("run_scheduled")
def _run_scheduled() -> int:
    """仅活动采集建立身份边界；关闭的计划不读取账户状态。"""
    try:
        actions = schedule_settings.get_actions(cfg_mod.load_cfg())
    except ValueError:
        log("定时采集内容无效，未执行；请在任务设置中至少勾选一项有效内容")
        task_run_store.finish("tcdoc", {
            "status": "failed", "ok": False,
            "summary": "定时采集内容无效，未执行；请在任务设置中至少勾选一项有效内容",
        })
        return 1
    docs = _identity_call(cfg_mod.load_docs)
    if not docs:
        log("定时采集失败：尚未配置任何腾讯文档")
        task_run_store.finish("tcdoc", {
            "status": "failed", "ok": False, "summary": "尚未配置任何腾讯文档",
        })
        return 1
    history_docs = docs if "history" in actions else []
    table_docs = ([d for d in docs
                   if (d.get("kind") or "").lower() in tables.SYNC_KINDS]
                  if "tables" in actions else [])
    failed = False
    # 本机库模式（桌面默认）：指标 / 修订 / 成员直接写本机旧库，不走账户
    # 采样与代次发布；否则生产主体契约为空会让每次定时任务固定失败。
    try:
        from . import metrics_reader
        local_history = bool(history_docs) and metrics_reader.local_metrics_enabled()
    except Exception:  # noqa: BLE001 - 导入/配置异常按账户路径处理
        local_history = False
    if local_history:
        try:
            from . import metrics_reader
            with http_api.job_identity_scope():
                results, notes = metrics_reader._capture_local(
                    [dict(doc) for doc in history_docs], None, None, include_history=True)
            ok_count = sum(1 for item in results if item.get("ok"))
            log(f"定时采集（本机库）：历史 {len(history_docs)} 篇，成功 {ok_count} 篇")
            for note in notes[:4]:
                log(f"定时采集备注：{note}")
        except Exception as exc:  # noqa: BLE001 - 失败如实记录，不阻塞表格任务
            log(f"定时采集失败：{str(exc)[:80]}")
            failed = True
        history_docs = []
    known = _identity_call(_known_revs, table_docs) if table_docs else {}

    tasks: list[tuple[str, dict]] = []
    for i in range(max(len(history_docs), len(table_docs))):
        if i < len(history_docs):
            tasks.append(("history", history_docs[i]))
        if i < len(table_docs):
            tasks.append(("table", table_docs[i]))

    log(f"定时任务开始：表格 {len(table_docs)} 篇，"
        f"并发 {PARALLEL_WORKERS}（纯 HTTP）"
        + ("；历史已在上面按本机库完成" if not history_docs and local_history else ""))
    history_results: list[dict] = []
    table_results: list[dict] = []
    with http_api.job_identity_scope() as scope, ThreadPoolExecutor(
            max_workers=PARALLEL_WORKERS) as pool:
        futures = {}
        try:
            for kind, doc in tasks:
                scope.check()
                if kind == "history":
                    fut = pool.submit(http_api.run_with_job_identity, scope,
                                      _fetch_history_one, doc)
                else:
                    key = doc.get("key") or tables.doc_key_of(doc.get("url"))
                    fut = pool.submit(http_api.run_with_job_identity, scope,
                                      _fetch_table_one, doc, known.get(key, ""))
                futures[fut] = (kind, doc)
            for fut in as_completed(futures):
                scope.check()
                kind, doc = futures[fut]
                try:
                    item = fut.result()
                except http_api.SessionStopped:
                    raise
                except Exception as exc:  # noqa: BLE001 - 普通表格失败保留
                    scope.check()
                    if kind == "history":
                        # No sample means no proof to record a failure snapshot.
                        raise
                    item = {"doc_key": doc.get("key"), "name": doc.get("name"),
                            "url": doc.get("url"), "ok": False, "error": str(exc)}
                scope.check()
                label = "历史" if kind == "history" else "表格"
                status = item._values() if kind == "history" else item
                state = "成功" if status.get("ok") else (status.get("error") or "失败")
                if status.get("tables_unchanged"):
                    state = "未变化"
                log(f"[{doc.get('name')}] {label}采集{state}")
                (history_results if kind == "history" else table_results).append(item)
        except http_api.SessionStopped:
            # 已运行的同步I/O仍须等待返回；只取消尚未开始的任务。
            for fut in futures:
                fut.cancel()
            raise

    # 逐文档交给既有 owner，避免某篇落库异常中断后续动作。
    history_results = _store_history_results(history_results) if history_results else []
    for results, store, label in (
            (table_results, _store_table_results, "表格"),):
        for item in results:
            try:
                _identity_call(store, [item])
            except http_api.SessionStopped:
                raise
            except resource_guard.ResourceLimitError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单文档落盘失败继续
                item["ok"] = False
                log(f"[{item.get('name')}] {label}存档失败（{type(exc).__name__}），"
                    "保留已保存结果并继续其余任务")

    stored_ok = _stored_ok

    ok_h = sum(1 for item in history_results if stored_ok(item))
    ok_t = sum(1 for item in table_results if stored_ok(item))
    archive_results = {"revisions": [], "members": []}
    archive_tasks = [(action, doc) for doc in docs
                     for action in archive_results if action in actions]
    for index, (action, doc) in enumerate(archive_tasks):
        http_api.check_job_identity()
        if index:
            time.sleep(ARCHIVE_INTERVAL_SECONDS)
        archive_results[action].append(_identity_call(_collect_scheduled_archive, action, doc))
    ok_r = sum(archive_results["revisions"])
    ok_m = sum(archive_results["members"])
    summary = (f"腾讯文档监控：历史 {ok_h}/{len(history_results)}，"
               f"表格 {ok_t}/{len(table_results)}，"
               f"修订 {ok_r}/{len(archive_results['revisions'])}，"
               f"成员 {ok_m}/{len(archive_results['members'])}")
    log(f"定时任务结束：历史 {ok_h}/{len(history_results)}，"
        f"表格 {ok_t}/{len(table_results)}，"
        f"修订 {ok_r}/{len(archive_results['revisions'])}，"
        f"成员 {ok_m}/{len(archive_results['members'])}")
    success = (not failed and ok_h == len(history_results)
               and ok_t == len(table_results)
               and ok_r == len(archive_results["revisions"])
               and ok_m == len(archive_results["members"]))
    failures = []
    if failed:
        failures.append({"name": "本机库历史", "reason": "历史采集失败，请查看任务日志"})
    for item in history_results:
        if not stored_ok(item):
            failures.append({"name": str(item.get("name") or "历史文档"),
                             "reason": _failure_reason(item, "历史采集或存档失败")})
    for item in table_results:
        if not stored_ok(item):
            failures.append({"name": str(item.get("name") or "表格文档"),
                             "reason": _failure_reason(item, "表格采集或存档失败")})
    for action, flags in archive_results.items():
        action_label = "修订记录" if action == "revisions" else "成员名单"
        docs_by_action = [doc for act, doc in archive_tasks if act == action]
        for doc, good in zip(docs_by_action, flags):
            if not good:
                failures.append({"name": str(doc.get("name") or action_label),
                                 "reason": action_label + "采集未完成，请查看任务日志"})
    total = (len(history_results) + len(table_results)
             + len(archive_results["revisions"]) + len(archive_results["members"]))
    succeeded = ok_h + ok_t + ok_r + ok_m
    status = "success" if success else ("partial" if succeeded else "failed")
    task_run_store.finish("tcdoc", {
        "status": status, "ok": status == "success", "summary": summary,
        "total": total, "succeeded": succeeded, "failed": max(0, total - succeeded),
        "skipped": 0, "failures": failures,
    })
    http_api.check_job_identity()
    return 0 if success else 1


def main() -> int:
    """无界面采集（Windows 计划任务 / 打包 exe --tcdoc-collect 调用）。"""
    return 0 if run_once().get("ok") else 1
