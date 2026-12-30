"""腾讯文档监控 · 采集编排（GUI 与 Windows 定时任务共用同一条链路）。

链路：读文档清单 → 纯 HTTP 采集（指标 + 表格）→ 落库 → 生成各自 Excel → 写日志。
登录、正文预览、诊断仍走 Playwright；浏览量和表格同步不再启动浏览器。

指标只写已验证账户的完整采集代；旧版独立库不自动导入或归属账户。
旧登录快照不复制、不补登记，授权只由统一管理器当前有效凭据决定。
"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from uuid import uuid4

from toolbox import task_file_log, task_run_store

from . import (
    config as cfg_mod, http_api, images, job_runtime, metrics_generations as metrics_store,
    resource_guard, schedule_settings, storage, storage_guard, tables,
)

from .task_progress import Reporter, decode, receiver

LOG_MAX_BYTES = 2 * 1024 * 1024
PARALLEL_WORKERS = 2   # 定时任务并发路数（历史/表格混合，HTTP 请求）
ARCHIVE_INTERVAL_SECONDS = 0.2  # 修订/成员按文档低频串行，不与指标/表格并发


# ==================== 日志 ====================

def log(message: str) -> None:
    """Best-effort append through the shared bounded final-line sink."""
    try:
        run_id = job_runtime.task_log_id()
        if run_id and type(message) is str:
            message = f"[运行记录 {run_id}] {message}"
        task_file_log.append_line(cfg_mod.log_path(), message, max_bytes=LOG_MAX_BYTES)
    except Exception:  # noqa: BLE001 - logging must not interrupt collection
        pass


class _RunTrace:
    """任务回调只更新已校验的进度。限量暂存阶段变化，独立线程写日志。"""

    _PROGRESS_SECONDS = 15
    _HEARTBEAT_SECONDS = 30

    def __init__(self, label: str):
        self.run_id = uuid4().hex[:12]
        self.marker = f"[运行记录 {self.run_id}]"
        self._label = label
        self._wake = threading.Condition()
        self._pending = deque(maxlen=64)
        self._closed = False
        self._thread = None
        self._stage = "尚未收到阶段进度"
        self._done = self._total = 0
        self._started = self._since = self._changed = self._reported = time.monotonic()

    def _write(self, text: str) -> None:
        log(f"{self.marker} {self._label} · {text}")

    def start(self) -> None:
        self._write("开始")
        try:
            thread = threading.Thread(target=self._watch, name="tcdoc-trace", daemon=True)
            thread.start()
            self._thread = thread
        except RuntimeError:
            # 无法启动心跳时仍采集，结束记录里保留最后收到的进度。
            pass

    def _progress(self) -> str:
        return f"{self._stage} {self._done}/{self._total}" if self._total else self._stage

    def update(self, stage: str, done: int, total: int) -> None:
        with self._wake:
            if self._closed or (stage, done, total) == (self._stage, self._done, self._total):
                return
            now = self._changed = time.monotonic()
            stage_changed = stage != self._stage
            self._stage, self._done, self._total = stage, done, total
            if stage_changed:
                text = f"进入阶段：{self._progress()} · 上一步用时 {now - self._since:.1f} 秒"
                self._since = now
            elif now - self._reported >= self._PROGRESS_SECONDS:
                text = f"进度：{self._progress()} · 本阶段用时 {now - self._since:.1f} 秒"
            else:
                return
            self._reported = now
            self._pending.append(text)
            self._wake.notify()

    def _watch(self) -> None:
        heartbeat = self._started + self._HEARTBEAT_SECONDS
        while True:
            with self._wake:
                now = time.monotonic()
                if self._pending:
                    text = self._pending.popleft()
                elif self._closed:
                    return
                elif now < heartbeat:
                    self._wake.wait(heartbeat - now)
                    continue
                else:
                    text = (f"仍在执行：{self._progress()} · 本阶段用时 {now - self._since:.1f} 秒"
                            f" · 距进度变化 {now - self._changed:.1f} 秒")
                    heartbeat = now + self._HEARTBEAT_SECONDS
            self._write(text)

    def finish(self, result: dict | None) -> None:
        labels = {"success": "成功", "partial": "部分成功", "failed": "失败",
                  "cancelled": "已取消", "skipped": "跳过", "busy": "未重复执行"}
        record = result if type(result) is dict else {}
        status = labels.get(record.get("status"), "未完成")
        succeeded, total = record.get("succeeded"), record.get("total")
        if type(succeeded) is int and type(total) is int and 0 <= succeeded <= total <= 10_000_000:
            status += f" · 成功 {succeeded}/{total}"
        with self._wake:
            self._closed = True
            now = time.monotonic()
            text = (f"结束：{status} · 总用时 {now - self._started:.1f} 秒"
                    f" · 最后阶段 {self._progress()} · 本阶段用时 {now - self._since:.1f} 秒"
                    f" · 距最后进度变化 {now - self._changed:.1f} 秒")
            if self._thread is not None:
                self._pending.append(text)
                self._wake.notify()
        if self._thread is None:
            self._write(text)
        else:
            # 同一线程按序写完，慢盘不拖住任务回执。
            self._thread.join(timeout=0.5)


# ==================== 首次就绪：导旧数据 + 建库 ====================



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




def _store_history_results(samples, *, defer_schedule=False, progress=None) -> list[dict]:
    """Only owner-issued samples; publication errors stop with prior currents kept."""
    http_api.check_job_identity()
    ts, day = storage.now_str(), storage.today_str()
    results = []
    for sample in samples:
        if progress:
            progress.stage("保存历史指标", len(results), len(samples))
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
        except http_api.SessionStopped:
            raise
        except Exception:
            log("管理后台指标写回未完成，未自动重试")
        if progress:
            progress.finished += 1
    if not defer_schedule:
        _refresh_schedule(history=results)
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
                  light: bool = False, use_auto_selection: bool = False) -> None:
    with storage_guard.workflow_gate(tables.db_path()):
        _store_tables_locked(item, info, on_status, tab_ids=tab_ids, light=light,
                             use_auto_selection=use_auto_selection)


class _TableScopeError(ValueError):
    """可安全显示的本地子表范围校验错误。"""


def _table_save_scope(item: dict, info: dict, tab_ids: set | None,
                      use_auto_selection: bool) -> tuple[set | None, set, bool]:
    """根据本次采集清单确定保存范围；自动选择不影响手动全量更新。"""
    sheets = (_identity_call(tables.sheets_of, item["doc_key"]) if info.get("unchanged")
              else info.get("sheets") or [])
    available = [sheet for sheet in sheets if sheet.get("kind") in tables.TABLE_KINDS]
    ids = [sheet.get("tab_id") for sheet in available]
    if not ids or any(type(key) is not str or not key for key in ids) or len(set(ids)) != len(ids):
        raise _TableScopeError("未取得完整有效的子表清单，未保存")
    all_ids = set(ids)
    complete = tab_ids is None
    if tab_ids is None and use_auto_selection:
        from . import table_scope
        selection = _identity_call(table_scope.read_selection, item["doc_key"])
        selected = selection["value"]
        if selected is not None:
            if type(selected) is dict:
                tab_ids = {tab["id"] for tab in selected["tabs"]}
                if tab_ids - all_ids:
                    raise _TableScopeError("自动同步选择的子表不存在，请重新选择")
            else:
                if set(selected) - {sheet.get("tab_name") for sheet in available}:
                    raise _TableScopeError("自动同步选择的子表不存在或已更名，请重新选择")
                tab_ids = {sheet["tab_id"] for sheet in available if sheet.get("tab_name") in selected}
            complete = tab_ids == all_ids
    if tab_ids == set() and use_auto_selection:
        item["tabs_skipped"] = len(all_ids)
        return set(), set(), False
    if tab_ids is not None and (not tab_ids or not tab_ids <= all_ids):
        raise _TableScopeError("本次未完整取得指定子表，未保存")
    expected = all_ids if tab_ids is None else set(tab_ids)
    complete = complete and not any(sheet.get("skipped") for sheet in available
                                    if sheet["tab_id"] in expected)
    skipped = [sheet["tab_name"] for sheet in available if sheet["tab_id"] not in expected]
    if skipped:
        item["tabs_skipped"] = len(skipped)
        log(f"[{item['name']}] 按勾选跳过 {len(skipped)} 张子表："
            f"{'、'.join(skipped[:6])}{'…' if len(skipped) > 6 else ''}"
            "（本地数据保留，未删除）")
    return tab_ids, expected, complete


def _store_tables_locked(item: dict, info: dict, on_status=None, *, tab_ids: set | None = None,
                         light: bool = False, use_auto_selection: bool = False) -> None:
    """把表格同步结果落库并导出 Excel（失败只记录，不影响历史采集）。

    tab_ids：本次只保存这些子表；None = 全部可同步子表。
    use_auto_selection：定时任务按自动维护勾选范围保存。
    light：按上传目标定向刷新时只更新目标子表，不导出整篇 Excel、不确认已同步版本、
    不下载表格图片；来源目录变更仍使旧跳过版本失效，留待下次完整同步更新导出。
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
    try:
        tab_ids, expected, complete_scope = _table_save_scope(
            item, info, tab_ids, use_auto_selection)
    except (http_api.SessionStopped, job_runtime.JobCancelled, resource_guard.ResourceLimitError):
        raise
    except _TableScopeError as exc:
        item["tables_error"] = f"表格保存范围核对失败：{exc}"
        log(f"[{item['name']}] {item['tables_error']}")
        return
    except Exception:
        item["tables_error"] = "表格保存范围核对失败，未保存"
        log(f"[{item['name']}] {item['tables_error']}")
        return
    if not expected:
        item["tables_skipped_by_scope"] = True
        log(f"[{item['name']}] 未勾选同步子表，跳过保存与补图（本地数据保留）")
        return
    if info.get("unchanged"):
        # The directory may have moved even when the content revision did not.
        # Keep the same capture ticket/lock and update metadata without touching rows.
        ordered = {}
        if "tab_order" in info:
            ordered = _identity_call(tables.save_doc, dict(info), tab_ids=tab_ids,
                                     expected_generation=generation)
        item["tables_unchanged"] = True
        log(f"[{item['name']}] 文档未变化（rev={info.get('rev') or '-'}），跳过拉取")
        if not light:
            if ordered.get("order_changed"):
                try:
                    item["tables_excel"] = str(_identity_call(
                        tables.export_excel, item["doc_key"], item["name"],
                        on_status=on_status if isinstance(on_status, Reporter) else None))
                    if complete_scope and info.get("rev"):
                        _identity_call(tables.set_rev, item["doc_key"], info["rev"])
                except (http_api.SessionStopped, job_runtime.JobCancelled):
                    raise
                except Exception:
                    item["tables_excel_error"] = "目录顺序已保存，表格 Excel 更新失败"
                    log(f"[{item['name']}] {item['tables_excel_error']}")
            _capture_table_assets(item, on_status, tab_ids, complete=complete_scope)
        return
    try:
        stats = _identity_call(tables.save_doc, dict(info), tab_ids=tab_ids,
                               expected_generation=generation)
        saved_ids = [tab.get("tab_id") for tab in stats["tabs"]]
        if len(saved_ids) != len(expected) or set(saved_ids) != expected:
            raise ValueError("子表保存回执不完整，未发布导出或采集版本")
        item["tables_delta"] = stats["tabs"]
        detail = "  ".join(f"{t['tab_name']}({t['rows']})" for t in stats["tabs"][:6])
        added = sum(t["added"] for t in stats["tabs"])
        updated = sum(t["updated"] for t in stats["tabs"])
        removed = sum(t["removed"] for t in stats["tabs"])
        pending = sum(t.get("pending") or 0 for t in stats["tabs"])
        partial = [t["tab_name"] for t in stats["tabs"]
                   if t.get("complete") is not True or t.get("pending")]
        if partial:
            # 没拉全的表一律不删本地数据，避免接口截断导致误删
            item["tables_partial"] = "、".join(partial[:6])
            log(f"[{item['name']}] 注意：{'、'.join(partial)} 本次未拉全，"
                f"{pending} 条已保留（未执行删除）")
        log(f"[{item['name']}] 表格同步：{len(stats['tabs'])} 张 / "
            f"新增 {added} 修改 {updated} 删除 {removed}｜{detail}")
        item["tables_rows"] = sum(t["rows"] for t in stats["tabs"])
        if light:
            # 定向刷新不确认整篇版本；目录变更的失效状态留待完整同步恢复。
            return
        if isinstance(on_status, Reporter):
            on_status.stage("导出表格")
        excel_ok = True
        try:
            item["tables_excel"] = str(_identity_call(
                tables.export_excel, item["doc_key"], item["name"],
                on_status=on_status if isinstance(on_status, Reporter) else None))
        except (http_api.SessionStopped, job_runtime.JobCancelled):
            raise
        except Exception as exc:  # noqa: BLE001 - Excel 被占用
            excel_ok = False
            item["tables_excel_error"] = f"表格 Excel 写入失败：{exc}"
            log(f"[{item['name']}] {item['tables_excel_error']}")
        # 未拉全时清除版本缓存：即使远端版本不再变化，下次也必须补采。
        if partial or not complete_scope:
            _identity_call(tables.set_rev, item["doc_key"], "")
        elif excel_ok and info.get("rev"):
            _identity_call(tables.set_rev, item["doc_key"], info["rev"])
        _capture_table_assets(item, on_status, tab_ids, complete=not partial and complete_scope)
    except (http_api.SessionStopped, job_runtime.JobCancelled):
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


def _capture_table_assets(item: dict, on_status, tab_ids, *, complete: bool) -> None:
    """同一轮校验仅在内存中共享，版本仍重新读取并核对原图内容。"""
    from .table_image_batch import table_batch
    with table_batch(item["doc_key"]):
        if isinstance(on_status, Reporter):
            on_status.stage("登记表格图片")
        _download_images(item, on_status, tab_ids)
        if isinstance(on_status, Reporter):
            on_status.stage("生成采集版本")
        _capture_table_version(item, complete=complete, on_status=on_status)


def _capture_table_version(item: dict, *, complete: bool, on_status=None) -> None:
    """图片采集结束后保存不可变本地版本；失败不影响已提交的当前数据。"""
    try:
        from . import versions
        item["version"] = _identity_call(versions.capture_tables,
            {"key": item["doc_key"], "name": item.get("name")}, complete=complete, on_status=on_status)
    except (http_api.SessionStopped, job_runtime.JobCancelled):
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
                f"复用 {image_stats['existing']}，本次下载 {image_stats['downloaded']}，失败 {image_stats['failed']}")
            details = list(image_stats.get("errors") or [])[:20]
            for detail in details:
                log(f"[{item['name']}] {detail}")
            hidden = image_stats["failed"] - len(details)
            if hidden > 0:
                log(f"[{item['name']}] 其余 {hidden} 张图片失败未逐条列出，可在图片记录中查看")
    except (http_api.SessionStopped, job_runtime.JobCancelled):
        raise
    except resource_guard.ResourceLimitError:
        raise
    except Exception as exc:  # noqa: BLE001 - 图片采集失败不影响表格同步
        item["images_error"] = f"图片采集失败：{exc}"
        log(f"[{item['name']}] {item['images_error']}")


def _refresh_schedule(*, history=(), synced=(), tab_ids=None) -> None:
    """本轮只尝试一次日程同步。表格触发以实际落库的完整线下活动子表为准。"""
    http_api.check_job_identity()
    try:
        from . import dashboard_metrics as dashboard
        target = dashboard.DASHBOARD_DOC_KEY
        events = dashboard.EVENT_TABLE_TAB_ID
        main = next((item for item in history if item.get("doc_key") == target
                     and item.get("ok") is True), None)
        for item in synced:
            if (item.get("doc_key") != target or item.get("tables_unchanged")
                    or (tab_ids is not None and events not in tab_ids)):
                continue
            for tab in item.get("tables_delta") or ():
                if tab.get("tab_id") != events:
                    continue
                if (item.get("ok") is not True or item.get("tables_error")
                        or tab.get("complete") is not True or tab.get("pending")):
                    log("线下活动表未完整保存，已跳过近期日程同步")
                    return
                main = item
        if main is not None:
            dashboard.sync_schedule_from_snapshot(log=log, label=main.get("name") or "")
    except http_api.SessionStopped:
        raise
    except Exception:
        log("近期日程同步未完成，未自动重试")
    http_api.check_job_identity()


def _store_table_results(results: list[dict], on_status=None, *, tab_ids: set | None = None,
                         light: bool = False, defer_schedule=False,
                         use_auto_selection: bool = False) -> list[dict]:
    """把表格同步结果逐篇落库/导出；调用方保证在主线程/单线程执行。"""
    http_api.check_job_identity()
    for index, item in enumerate(results):
        http_api.check_job_identity()
        if isinstance(on_status, Reporter):
            on_status.stage("保存表格", index if light else 0, len(results) if light else 0)
        if item.get("ok"):
            _store_tables(item, item, on_status, tab_ids=tab_ids, light=light,
                          use_auto_selection=use_auto_selection)
        else:
            log(f"[{item.get('name')}] 表格同步失败：{item.get('error')}")
        if isinstance(on_status, Reporter):
            on_status.finished += 1
    ok_n = sum(1 for item in results if _stored_ok(item))
    changed_n = sum(1 for item in results
                    if _stored_ok(item) and not item.get("tables_unchanged"))
    log(f"表格同步结束：成功 {ok_n}（变更 {changed_n}，"
        f"未变化 {ok_n - changed_n}），失败 {len(results) - ok_n}")
    if not light and not defer_schedule:
        _refresh_schedule(synced=results, tab_ids=tab_ids)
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
    if docs is None:
        docs = [d for d in _identity_call(cfg_mod.load_docs)
                if (d.get("kind") or "").lower() in tables.SYNC_KINDS]
    if not docs:
        raise RuntimeError("清单里没有可同步的表格文档（需要「表格」或「智能表格」类型）")
    wanted = None
    if tab_ids is not None:
        if any(type(key) is not str or not key for key in tab_ids):
            raise RuntimeError("指定的同步子表无效")
        wanted = set(tab_ids)
        if not wanted:
            raise RuntimeError("未指定要同步的子表")
    log(f"开始同步表格，共 {len(docs)} 个文档（纯 HTTP）")
    keys = [str(doc.get("key") or tables.doc_key_of(doc.get("url")) or "") for doc in docs]
    if not all(keys) or len(set(keys)) != len(keys):
        raise storage_guard.StaleCaptureError("表格采集目标清单无效，未执行")
    generations = {}
    for key in keys:
        generations[key] = _identity_call(tables.capture_ticket, key)
    # 手动「更新本地表格快照」一律真拉取：不按 rev 跳过（rev 相同也重读一遍），
    # 只用于人工兜底；定时任务仍按 rev 跳过未变化文档。
    results = _identity_call(http_api.collect_tables, docs, on_status=on_status,
                            known_revs={}, tab_ids=wanted)
    result_keys = [str(result.get("doc_key") or "") for result in results]
    if len(result_keys) != len(keys) or set(result_keys) != set(keys):
        raise storage_guard.StaleCaptureError("表格采集目标不完整或重复，未保存")
    captured = []
    for result in results:
        key = str(result.get("doc_key") or "")
        if key not in generations:
            raise storage_guard.StaleCaptureError("表格采集目标不一致，未保存")
        captured.append(_TableCapture(result, generations[key]))
    return _store_table_results(captured, on_status=on_status, tab_ids=wanted, light=light)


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
        # A stable content revision alone does not prove a stable directory.
        # Reuse only tabs whose captured ID and kind still match the source.
        known_tabs = {}
        if known:
            local_tabs = _identity_call(tables.sheets_of, key)
            known_tabs[key] = {tab["tab_id"]: tab.get("kind") for tab in local_tabs}
        items = _identity_call(http_api.collect_tables, [doc], known_revs=known,
                               known_tabs=known_tabs)
        if len(items) == 1:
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


def _archive_error(exc: Exception, phase: str) -> str:
    """只解释已知的本地类别，未知异常、返回正文和文件路径不进入任务结果。"""
    from .revision import RevisionError
    if isinstance(exc, RevisionError) and len(exc.args) == 1 and type(exc.args[0]) is str:
        message = exc.args[0]
        page = re.fullmatch(r"第 ([1-9][0-9]{0,3}) 页(拉取失败|接口拒绝访问)", message)
        if page:
            detail = "请求失败" if page[2] == "拉取失败" else "接口拒绝访问，请核对查看权限"
            return f"第 {int(page[1])} 页{detail}"
        known = {
            "文档骨架里没有 padId（可能无权限 / 文档已删除）": "未取得文档标识，请核对文档是否可访问",
            "成员名单接口请求失败": "请求失败，请检查网络或稍后再试",
            "成员名单接口拒绝访问": "接口拒绝访问，请核对成员管理权限",
            "成员名单未完整返回，已保留原有名单": "返回不完整，已保留原有名单",
            "本地记录数超出单次处理限制": "本地记录数超过单次处理上限",
            "成员记录数超出单次处理限制": "记录数超过单次处理上限",
            "修订记录数超出单次处理限制": "记录数超过单次处理上限",
            "导出文件超出单次大小限制": "导出文件超过大小上限",
            "历史工作簿结构不可用": "导出的工作簿未通过校验",
        }
        if message in known:
            return known[message]
    if isinstance(exc, PermissionError):
        return f"{phase}时无法访问本地文件，请检查占用和权限"
    if isinstance(exc, TimeoutError):
        return f"{phase}超时"
    if isinstance(exc, http_api.HttpError):
        return "请求失败，请检查网络或稍后再试"
    if isinstance(exc, OSError):
        return f"{phase}时读写失败"
    if isinstance(exc, resource_guard.ResourceLimitError):
        return f"{phase}时达到处理上限"
    if isinstance(exc, ValueError):
        return f"{phase}时数据校验未通过"
    return f"{phase}未完成，未确认存档成功"


def _collect_scheduled_archive(action: str, doc: dict, *, position: int, failures: list) -> bool:
    """复用原 owner 拉取/保存单文档，失败明细和日志使用同一固定原因。"""
    label = "修订记录" if action == "revisions" else "成员名单"
    name = doc.get("name") or doc.get("key") or "未命名文档"
    phase = "采集"
    rejected = ""
    started = time.monotonic()

    def fail(detail: str) -> bool:
        reason = f"{label}：{detail}"
        log(f"第 {position} 篇文档 · {reason}（耗时 {time.monotonic() - started:.1f} 秒）")
        if len(failures) < task_run_store.MAX_FAILURES:
            failures.append({"name": str(name), "reason": reason})
        return False

    try:
        http_api.check_job_identity()
        key = str(doc.get("key") or tables.doc_key_of(doc.get("url")) or "")
        if not key:
            return fail("文档标识无效，未采集")
        from . import history

        def validate_result(result):
            nonlocal rejected
            if type(result) is not dict or result.get("doc_key") != key:
                rejected = "返回的文档不匹配，未保存"
            elif result.get("ok") is False or result.get("error"):
                rejected = "接口返回失败，未保存"
            elif result.get("complete") is not True:
                rejected = "返回不完整，未覆盖原有记录"
            elif action == "members":
                if type(result.get("users")) is not list:
                    rejected = "名单格式无效，未覆盖原有名单"
                elif not result["users"]:
                    rejected = ("接口未返回成员，已保留旧名单。请核对管理权限"
                                if result.get("total_records") == 0 else
                                "没有可用的成员记录，已保留原有名单")
            if rejected:
                raise ValueError("采集结果未通过保存前校验")

        def before_save():
            nonlocal phase
            phase = "保存"

        saved = _identity_call(history.capture_current, action, doc, incremental=True,
                               validate_result=validate_result, before_save=before_save)
        phase = "核对存档"
        history.check_result(saved)
        if (saved.get("doc_key") != key
                or saved.get("ok") is False or saved.get("error")):
            return fail("保存回执异常，请检查当前存档")
        failed_exports = [kind for kind in ("json", "excel")
                          if saved.get(f"{kind}_error")]
        if failed_exports:
            return fail(f"已入库，但 {' / '.join(failed_exports).upper()} 导出未完成")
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
        return fail(rejected or _archive_error(exc, phase))


def _stored_ok(item) -> bool:
    return bool(item.get("ok")) and not any(item.get(key) for key in (
        "report_error", "tables_error", "tables_excel_error",
        "tables_partial", "images_error", "version_error")) and not (
            isinstance(item.get("images"), dict) and item["images"].get("failed"))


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
    image_stats = item.get("images")
    images_failed = image_stats.get("failed") if isinstance(image_stats, dict) else None
    if type(images_failed) is int and images_failed > 0:
        reasons.append(f"图片采集失败 {images_failed} 张")
    return "；".join(dict.fromkeys(reasons)) or fallback


def _task_failure(label: str, exc: Exception) -> dict:
    """任务页和日志共用固定原因，不透传异常正文、请求参数或本地路径。"""
    if isinstance(exc, job_runtime.JobRuntimeError):
        reason = exc.reason
    elif isinstance(exc, http_api.SessionStopped):
        reason = http_api.session_reason(exc)
    elif isinstance(exc, resource_guard.ResourceLimitError):
        reason = "quota"
    else:
        reason = "operation"
    summary = f"{label}失败：{job_runtime.failure_message(reason)}"
    if reason == "timeout":
        summary = f"{label}已达到整轮时间上限（{int(job_runtime.MAX_SECONDS // 60)} 分钟）。"
        try:
            stage, done, total = decode(exc.task_status)
        except ValueError:
            pass
        else:
            count = f" {done}/{total}" if total else ""
            summary += f"最后进度：{stage}{count}。"
        summary += "已提交的本地结果可能保留。"
    log(summary)
    return {"status": "failed", "ok": False, "summary": summary}


def _run_task(label, collect, on_progress, is_cancelled):
    trace = _RunTrace(label)

    def traced_progress(stage, done=0, total=0):
        trace.update(stage, done, total)
        if on_progress is not None:
            on_progress(stage, done, total)

    def work():
        try:
            payload = collect(traced_progress, is_cancelled)
        except job_runtime.JobCancelled:
            summary = "腾讯文档采集已取消，已保存的结果保留"
            log(summary)
            payload = {"status": "cancelled", "ok": False, "summary": summary}
        except Exception as exc:  # noqa: BLE001 - 只向任务页返回固定的安全原因
            payload = _task_failure(label, exc)
        # 由结果存储统一过滤。弹窗和「上次采集」能定位同一轮，忙时不改原记录。
        return {**payload, "summary": f"{payload['summary']} {trace.marker}"}

    result = None
    trace.start()
    try:
        with job_runtime.bind_task_log(trace.run_id):
            result = task_run_store.run_guarded("tcdoc", work)
        return result
    finally:
        trace.finish(result)


def run_once(*, on_progress=None, is_cancelled=None) -> dict:
    """定时任务真实执行一次并记录结果（与 Windows 计划任务同一采集链路）。"""
    return _run_task("定时采集", _scheduled_result, on_progress, is_cancelled)


def run_scheduled() -> int:
    """保留无界面调用的整数退出码，任务详情由父进程直接接收并记录。"""
    return 0 if run_once().get("ok") else 1


def _scheduled_result(on_progress=None, is_cancelled=None) -> dict:
    """同一系统计划按已选内容采集（纯 HTTP，不启动浏览器）。

    历史与表格任务交错提交到同一个线程池（默认 2 路并发），写库/报表统一
    回主线程串行，避免 SQLite 并发写；表格按 rev 跳过未变化的文档。
    修订/成员在其后低频串行，单文档/动作失败继续；修订默认增量。
    自动维护总开关关闭时整轮跳过（计划任务保留，不删除）。
    本入口只初始化所需数据 owner，不调用可能迁移/补登记凭据的 ensure_ready。
    """
    if not cfg_mod.auto_sync_enabled():
        log("自动维护已关闭（总开关），本次定时采集跳过；手动「立即采集 / 表格同步」不受影响")
        return {"status": "skipped", "ok": True,
                "summary": "自动维护已关闭，本次定时采集跳过"}
    outcome = _run_scheduled(on_status=receiver(on_progress), cancel=is_cancelled, task_feedback=True)
    counts = outcome["counts"]
    succeeded = sum(pair[0] for pair in counts.values())
    total = sum(pair[1] for pair in counts.values())
    status = "success" if succeeded == total else ("partial" if succeeded else "failed")
    labels = (("history", "历史"), ("tables", "表格"), ("revisions", "修订"), ("members", "成员"))
    detail = "，".join(f"{label} {counts[key][0]}/{counts[key][1]}" for key, label in labels)
    images_summary = outcome.get("images")
    if images_summary and sum(images_summary.values()):
        detail += (f"。图片复用 {images_summary['existing']}，新增 {images_summary['downloaded']}，"
                   f"失败 {images_summary['failed']}")
        if images_summary["failed"] and status == "success":
            status = "partial"
    log(f"定时任务结束：{detail}")
    return {
        "status": status, "ok": status == "success", "summary": f"腾讯文档监控：{detail}",
        "total": total, "succeeded": succeeded, "failed": total - succeeded,
        "skipped": 0, "failures": outcome["failures"],
    }


@http_api.job_identity
@job_runtime.supervised("run_scheduled")
def _run_scheduled(on_status=None, cancel=None, *, task_feedback: bool = False) -> dict:
    """仅活动采集建立身份边界；关闭的计划不读取账户状态。"""
    try:
        actions = schedule_settings.get_actions(cfg_mod.load_cfg())
    except ValueError:
        raise job_runtime.JobRuntimeError("schedule_actions") from None
    docs = _identity_call(cfg_mod.load_docs)
    if not docs:
        raise job_runtime.JobRuntimeError("no_documents")
    history_docs = docs if "history" in actions else []
    table_docs = ([d for d in docs
                   if (d.get("kind") or "").lower() in tables.SYNC_KINDS]
                  if "tables" in actions else [])
    planned = len(history_docs) + len(table_docs) + len(docs) * sum(
        action in actions for action in ("revisions", "members"))
    progress = Reporter(on_status, cancel, planned)
    progress.stage("准备采集")
    local_results: list[dict] = []
    # 本机库模式（桌面默认）：指标 / 修订 / 成员直接写本机旧库，不走账户
    # 采样与代次发布；否则生产主体契约为空会让每次定时任务固定失败。
    try:
        from . import metrics_reader
        local_history = bool(history_docs) and metrics_reader.local_metrics_enabled()
    except Exception:  # noqa: BLE001 - 导入/配置异常按账户路径处理
        local_history = False
    if local_history:
        progress.stage("读取历史指标", 0, len(history_docs))

        def stored(item):
            local_results.append(item)
            progress.finished += 1
            progress.stage("保存历史指标", len(local_results), len(history_docs))

        try:
            with http_api.job_identity_scope():
                # 修订与成员由下面的勾选任务单独采一次，指标阶段只保存指标。
                metrics_reader._capture_local(
                    [dict(doc) for doc in history_docs], include_history=False,
                    on_status=progress, cancel=cancel, on_stored=stored, defer_schedule=True)
            progress.check()
        except (http_api.SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobCancelled):
            raise
        except Exception:  # noqa: BLE001 - 已提交的文档仍计入结果，剩余文档不重试
            log("本机库历史采集或存档中断，保留已保存的结果")
        for doc in history_docs[len(local_results):]:
            local_results.append({"name": doc.get("name"), "ok": False,
                                  "error": "本机库历史采集或存档未完成"})
        progress.finished = len(local_results)
        ok_count = sum(1 for item in local_results if item.get("ok"))
        log(f"定时采集（本机库）：历史 {len(history_docs)} 篇，成功 {ok_count} 篇")
        history_docs = []
    known = _identity_call(_known_revs, table_docs) if table_docs else {}

    tasks: list[tuple[str, dict]] = []
    for i in range(max(len(history_docs), len(table_docs))):
        if i < len(history_docs):
            tasks.append(("history", history_docs[i]))
        if i < len(table_docs):
            tasks.append(("table", table_docs[i]))

    log(f"定时任务开始：表格 {len(table_docs)} 篇，并发 {PARALLEL_WORKERS}（纯 HTTP）")
    if tasks:
        progress.stage("读取文档", 0, len(tasks))
    history_results: list[dict] = []
    table_results: list[dict] = []
    with http_api.job_identity_scope() as scope, ThreadPoolExecutor(
            max_workers=PARALLEL_WORKERS) as pool:
        futures = {}
        try:
            for kind, doc in tasks:
                progress.check()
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
                progress.stage("读取文档", len(history_results) + len(table_results), len(tasks))
        except (http_api.SessionStopped, job_runtime.JobCancelled):
            # 已运行的同步I/O仍须等待返回；只取消尚未开始的任务。
            for fut in futures:
                fut.cancel()
            raise

    # 逐文档交给既有 owner，避免某篇落库异常中断后续动作。
    # 本机库回执已在采集时逐篇落库，只参与汇总，不再发布到账号库。
    history_results = (_store_history_results(history_results, defer_schedule=True, progress=progress)
                       if history_results else local_results)
    for item in table_results:
        try:
            _identity_call(_store_table_results, [item], on_status=progress, defer_schedule=True,
                           use_auto_selection=True)
        except (http_api.SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobCancelled):
            raise
        except Exception as exc:  # noqa: BLE001 - 单文档落盘失败继续
            progress.finished += 1
            item["ok"] = False
            log(f"[{item.get('name')}] 表格存档失败（{type(exc).__name__}），"
                "保留已保存结果并继续其余任务")
    if history_results or table_results:
        progress.stage("核对近期日程")
        _refresh_schedule(history=history_results, synced=table_results)

    stored_ok = _stored_ok

    ok_h = sum(1 for item in history_results if stored_ok(item))
    ok_t = sum(1 for item in table_results if stored_ok(item))
    archive_results = {"revisions": [], "members": []}
    archive_failures = []
    archive_tasks = [(action, doc) for doc in docs
                     for action in archive_results if action in actions]
    for index, (action, doc) in enumerate(archive_tasks):
        progress.stage("采集修订记录" if action == "revisions" else "采集成员名单",
                       len(archive_results[action]), len(docs))
        http_api.check_job_identity()
        if index:
            time.sleep(ARCHIVE_INTERVAL_SECONDS)
        progress.check()
        archive_results[action].append(_identity_call(
            _collect_scheduled_archive, action, doc,
            position=len(archive_results[action]) + 1, failures=archive_failures))
        progress.finished += 1
    progress.stage("汇总结果")
    ok_r = sum(archive_results["revisions"])
    ok_m = sum(archive_results["members"])
    counts = {"history": [ok_h, len(history_results)], "tables": [ok_t, len(table_results)],
              "revisions": [ok_r, len(archive_results["revisions"])],
              "members": [ok_m, len(archive_results["members"])]}
    failures = []
    for item in history_results:
        if not stored_ok(item):
            failures.append({"name": str(item.get("name") or "历史文档"),
                             "reason": _failure_reason(item, "历史采集或存档失败")})
    for item in table_results:
        if not stored_ok(item):
            failures.append({"name": str(item.get("name") or "表格文档"),
                             "reason": _failure_reason(item, "表格采集或存档失败")})
    failures.extend(archive_failures)
    # 发送前复用任务记录的脱敏和长度限制，不将采集对象、凭据或文件路径作为回执。
    details = task_run_store._record("tcdoc", {"status": "failed", "failures": failures})["failures"]
    http_api.check_job_identity()
    if not task_feedback:
        return {"counts": counts, "failures": details}
    image_counts = {key: sum((item.get("images") or {}).get(key, 0) for item in table_results)
                    for key in ("existing", "downloaded", "failed")}
    return {"counts": counts, "failures": details, "images": image_counts}


def main() -> int:
    """无界面采集（Windows 计划任务 / 打包 exe --tcdoc-collect 调用）。"""
    return run_scheduled()
