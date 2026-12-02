"""腾讯文档监控 · 采集编排（GUI 与 Windows 定时任务共用同一条链路）。

链路：读文档清单 → 纯 HTTP 采集（指标 + 表格）→ 落库 → 生成各自 Excel → 写日志。
登录、正文预览、诊断仍走 Playwright；浏览量和表格同步不再启动浏览器。

首次调用时只导入旧版独立工具的历史数据，历史曲线保持连续。
旧登录快照不复制、不补登记，授权只由统一管理器当前有效凭据决定。
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from toolbox import output_privacy

from . import (browse, config as cfg_mod, http_api, images, members, report,
               job_runtime, resource_guard, revision, schedule_settings, session, storage, storage_guard, tables)

LOG_MAX_BYTES = 2 * 1024 * 1024
PARALLEL_WORKERS = 2   # 定时任务并发路数（历史/表格混合，HTTP 请求）
ARCHIVE_INTERVAL_SECONDS = 0.2  # 修订/成员按文档低频串行，不与指标/表格并发


# ==================== 日志 ====================

def log(message: str) -> None:
    """追加一行采集日志（pythonw / 无控制台环境下也能留痕）。"""
    safe_message = "[日志内容已拒绝]"
    try:
        if (type(message) is str and len(message) <= 65536
                and len(message.encode("utf-8")) <= 65536):
            cleaned = output_privacy.clean_text(message)
            if (type(cleaned) is str and len(cleaned) <= 65536
                    and len(cleaned.encode("utf-8")) <= 65536):
                safe_message = cleaned
    except Exception:  # noqa: BLE001 - 过滤失败只写固定安全占位，不回显原文
        pass
    try:
        path = cfg_mod.log_path()
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            backup = path.with_suffix(".1.log")
            try:
                if backup.exists():
                    backup.unlink()
                path.rename(backup)
            except OSError:
                pass
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{stamp} {safe_message}\n")
    except Exception:  # noqa: BLE001 - 日志失败不能打断采集
        pass


# ==================== 首次就绪：导旧数据 + 建库 ====================

def _migrate_legacy_once() -> str:
    """旧版数据导入（只跑一次）。返回给用户看的说明，无动作时返回空串。"""
    if cfg_mod.load_cfg().get("tcdoc_legacy_migrated"):
        return ""
    legacy = cfg_mod.find_legacy_dir()
    messages: list[str] = []
    if legacy is not None:
        history = cfg_mod.legacy_db(legacy)
        daily_n, snap_n = storage.import_legacy(history, cfg_mod.db_path())
        if daily_n:
            # 并入旧行后，新旧行之间的增量要按时间顺序重算（否则增量是导入时的旧口径）
            db = cfg_mod.db_path()
            for doc in cfg_mod.load_docs():
                storage.refresh_deltas(db, doc["key"])
            messages.append(f"已导入旧版历史记录 {daily_n} 条")
    cfg_mod.save_cfg(tcdoc_legacy_migrated=True)
    if messages:
        log("旧版数据导入：" + "；".join(messages))
    return "；".join(messages)


def ensure_ready() -> str:
    """建库 + 一次性旧数据导入，返回迁移说明（可能为空串）。"""
    storage.init_db(cfg_mod.db_path())
    note = _migrate_legacy_once()
    return note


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
def collect_all(on_status=None) -> list[dict]:
    """采集全部文档的浏览/成员历史并落库 / 出报表；表格数据单独同步。

    手动入口会额外拉取「已查看」浏览人明细（昵称 + 最近浏览时间），
    只在这里执行，不进每日定时任务（浏览记录重翻页，耗时约 5 秒/千条）。
    """
    _identity_call(ensure_ready)
    docs = _identity_call(cfg_mod.load_docs)
    if not docs:
        raise RuntimeError("尚未配置任何腾讯文档，请先在「文档管理」里添加")

    log(f"开始采集历史记录，共 {len(docs)} 个文档（纯 HTTP）")
    results = _identity_call(http_api.collect_metrics, docs, on_status=on_status)
    browse_map = _collect_browse(docs, results, on_status)
    return _store_history_results(results, browse_map)


def _collect_browse(docs: list[dict], results: list[dict], on_status=None) -> dict[str, dict]:
    """逐文档拉浏览人明细；失败只记录，不影响浏览量 / 成员数采集。"""
    ok_keys = {str(item.get("doc_key") or "") for item in results if item.get("ok")}
    by_key = {str(item.get("doc_key") or ""): item for item in results}
    out: dict[str, dict] = {}
    for doc in docs:
        key = str(doc.get("key") or tables.doc_key_of(doc.get("url")) or "")
        if key not in ok_keys:
            continue
        try:
            out[key] = _identity_call(browse.collect, doc, on_status=on_status)
        except http_api.SessionStopped:
            raise
        except Exception as exc:  # noqa: BLE001 - 浏览记录失败不阻断指标采集
            item = by_key.get(key)
            if item is not None:
                item["browse_error"] = str(exc)
            log(f"[{doc.get('name')}] 浏览记录采集失败：{exc}")
    http_api.check_job_identity()
    return out


def _store_history_results(results: list[dict],
                           browse_map: dict[str, dict] | None = None) -> list[dict]:
    """把历史采集结果落库并出报表；调用方保证在主线程/单线程执行。"""
    http_api.check_job_identity()
    browse_map = browse_map or {}
    db = cfg_mod.db_path()
    ts, day = storage.now_str(), storage.today_str()
    for item in results:
        if not item.get("ok"):
            _identity_call(storage.add_snapshot, db, item["doc_key"], ts, None, None, None,
                                 False, item.get("error", ""))
            item["date"] = day
            log(f"[{item['name']}] 采集失败：{item.get('error') or '未知错误'}")
            continue

        browse_info = browse_map.get(str(item.get("doc_key") or ""))
        if browse_info is not None:
            try:
                stats = _identity_call(storage.save_browsers, db, item["doc_key"],
                                              browse_info.get("rows") or [], ts)
                item["browse"] = stats
                log(f"[{item['name']}] 浏览记录：{stats['total']} 人"
                    f"（新增 {stats['added']}，更新 {stats['updated']}）")
            except http_api.SessionStopped:
                raise
            except Exception as exc:  # noqa: BLE001 - 浏览人入库失败不影响报表主体
                item["browse_error"] = f"浏览记录入库失败：{exc}"
                log(f"[{item['name']}] {item['browse_error']}")

        note = ""
        if item.get("views") is None and "未读取到浏览量" in (item.get("source") or ""):
            note = item["source"]
        _identity_call(storage.add_snapshot, db, item["doc_key"], ts, item["views"], item["members"],
                             item.get("readers"), True, note)
        _identity_call(storage.append_daily, db, item["doc_key"], ts, day,
                             item["views"], item["members"], item.get("readers"))
        item["date"] = day
        try:
            out = _identity_call(report.build_report, db, cfg_mod.report_file(item),
                                      item["doc_key"], item["name"])
            item["report"] = str(out)
        except http_api.SessionStopped:
            raise
        except Exception as exc:  # noqa: BLE001 - Excel 被 WPS 占用等
            item["report_error"] = f"报表写入失败（文件可能正被打开）：{exc}"
            log(f"[{item['name']}] {item['report_error']}")

        row = _identity_call(storage.latest, db, item["doc_key"])
        views = "-" if row["views"] is None else row["views"]
        vdelta = "-" if row["views_delta"] is None else f"{row['views_delta']:+d}"
        mdelta = "-" if row["members_delta"] is None else f"{row['members_delta']:+d}"
        browse = item.get("browse") or {}
        browse_note = (f" 浏览人={browse.get('total')}(新增 {browse.get('added')}"
                       f" 更新 {browse.get('updated')})" if browse else "")
        log(f"[{item['name']}] 日期={day} 浏览量={views}({vdelta}) "
            f"成员数={row['members']}({mdelta}) 已查看={item.get('readers')} "
            f"来源={item.get('source')}{browse_note}")

    ok_n = sum(1 for item in results if item.get("ok"))
    log(f"历史采集结束：成功 {ok_n}，失败 {len(results) - ok_n}")
    http_api.check_job_identity()
    return results


class _TableCapture(dict):
    """仅内存携带本地签发代次，不信任远端响应中的同名字段。"""

    def __init__(self, result: dict, generation: int):
        super().__init__(result)
        self.generation = generation


def _store_tables(item: dict, info: dict, on_status=None) -> None:
    with storage_guard.workflow_gate(tables.db_path()):
        _store_tables_locked(item, info, on_status)


def _store_tables_locked(item: dict, info: dict, on_status=None) -> None:
    """把表格同步结果落库并导出 Excel（失败只记录，不影响历史采集）。"""
    http_api.check_job_identity()
    if not info.get("ok"):
        item["tables_error"] = info.get("error") or "表格同步失败"
        log(f"[{item['name']}] 表格同步失败：{item['tables_error']}")
        return
    if not isinstance(info, _TableCapture):
        raise storage_guard.StaleCaptureError("表格采集回执无效，未保存")
    generation = info.generation
    _identity_call(tables.assert_capture_ticket, item["doc_key"], generation)
    # 子表范围（自动维护按勾选同步）；None = 全部子表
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
    except Exception:  # noqa: BLE001 - 版本存档失败必须单独反馈，不覆盖当前采集结果
        item["version_error"] = "当前表格已保存，但采集版本保存失败，请检查磁盘空间后重试"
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
    except http_api.SessionStopped:
        raise
    except resource_guard.ResourceLimitError:
        raise
    except Exception as exc:  # noqa: BLE001 - 图片采集失败不影响表格同步
        item["images_error"] = f"图片采集失败：{exc}"
        log(f"[{item['name']}] {item['images_error']}")


def _store_table_results(results: list[dict], on_status=None) -> list[dict]:
    """把表格同步结果逐篇落库/导出；调用方保证在主线程/单线程执行。"""
    http_api.check_job_identity()
    for item in results:
        http_api.check_job_identity()
        if item.get("ok"):
            _store_tables(item, item, on_status)
        else:
            log(f"[{item.get('name')}] 表格同步失败：{item.get('error')}")
    ok_n = sum(1 for item in results if item.get("ok"))
    changed_n = sum(1 for item in results
                    if item.get("ok") and not item.get("tables_unchanged"))
    log(f"表格同步结束：成功 {ok_n}（变更 {changed_n}，"
        f"未变化 {ok_n - changed_n}），失败 {len(results) - ok_n}")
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
def sync_tables(docs: list[dict] | None = None, on_status=None) -> list[dict]:
    """只同步表格数据（不动浏览量）。公开文档不需要登录态也能读。"""
    _identity_call(ensure_ready)
    docs = docs or [d for d in _identity_call(cfg_mod.load_docs)
                    if (d.get("kind") or "").lower() in tables.SYNC_KINDS]
    if not docs:
        raise RuntimeError("清单里没有可同步的表格文档（需要「表格」或「智能表格」类型）")
    log(f"开始同步表格，共 {len(docs)} 个文档（纯 HTTP）")
    generations = {}
    for doc in docs:
        key = str(doc.get("key") or tables.doc_key_of(doc.get("url")) or "")
        generations[key] = _identity_call(tables.capture_ticket, key)
    results = _identity_call(http_api.collect_tables, docs, on_status=on_status,
                            known_revs=_identity_call(_known_revs, docs))
    captured = []
    for result in results:
        key = str(result.get("doc_key") or "")
        if key not in generations:
            raise storage_guard.StaleCaptureError("表格采集目标不一致，未保存")
        captured.append(_TableCapture(result, generations[key]))
    return _store_table_results(captured, on_status=on_status)


def tables_excel_path(doc: dict) -> Path:
    """取（或按库里数据即时生成）该文档的表格 Excel。"""
    path = cfg_mod.table_file(doc)
    if not path.exists():
        tables.export_excel(doc["key"], doc["name"], target=path)
    return path


def rebuild_reports() -> int:
    """按数据库重建全部文档报表，返回文档数。"""
    ensure_ready()
    db, count = cfg_mod.db_path(), 0
    for doc in cfg_mod.load_docs():
        storage.refresh_deltas(db, doc["key"])
        report.build_report(db, cfg_mod.report_file(doc), doc["key"], doc["name"])
        count += 1
    log(f"已重建 {count} 个文档的报表")
    return count


def report_path(doc: dict) -> Path:
    """取当前文档报表路径；不存在则按库里数据即时生成。"""
    path = cfg_mod.report_file(doc)
    if not path.exists():
        storage.refresh_deltas(cfg_mod.db_path(), doc["key"])
        report.build_report(cfg_mod.db_path(), path, doc["key"], doc["name"])
    return path


# ==================== 定时任务入口 ====================

def _fetch_history_one(doc: dict) -> dict:
    """定时任务的一个历史指标任务（纯 HTTP）。"""
    try:
        items = _identity_call(http_api.collect_metrics, [doc])
        if items:
            return items[0]
        return {"doc_key": doc.get("key"), "name": doc.get("name"),
                "url": doc.get("url"), "ok": False, "error": "采集无返回"}
    except http_api.SessionStopped:
        raise
    except Exception as exc:  # noqa: BLE001 - 单篇失败不影响其它任务
        return {"doc_key": doc.get("key"), "name": doc.get("name"),
                "url": doc.get("url"), "ok": False, "error": str(exc)}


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
        owner = revision if action == "revisions" else members
        generation = _identity_call(owner.capture_ticket, key)
        result = (_identity_call(owner.collect, doc, incremental=True)
                  if action == "revisions" else _identity_call(owner.collect, doc))
        if not isinstance(result, dict) or result.get("doc_key") != key:
            log(f"[{name}] {label}返回目标不一致，未保存")
            return False
        if result.get("ok") is False or result.get("error"):
            log(f"[{name}] {label}采集失败，未保存")
            return False
        if result.get("complete") is not True:
            log(f"[{name}] {label}未采集完整，保留已有存档且不保存本次结果")
            return False
        if action == "members" and (not isinstance(result.get("users"), list)
                                    or not result["users"]):
            log(f"[{name}] 成员名单为空或无效（可能无管理权限），"
                "保留已有存档且不保存本次结果")
            return False
        saved = _identity_call(owner.save, result, expected_generation=generation)
        if (not isinstance(saved, dict) or saved.get("doc_key") != key
                or saved.get("ok") is False or saved.get("error")):
            log(f"[{name}] {label}存档回执异常，可能已有部分本地结果，请检查")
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
            "可能已有部分本地结果，继续其余任务")
        return False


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
        return 1
    docs = _identity_call(cfg_mod.load_docs)
    if not docs:
        log("定时采集失败：尚未配置任何腾讯文档")
        return 1
    history_docs = docs if "history" in actions else []
    table_docs = ([d for d in docs
                   if (d.get("kind") or "").lower() in tables.SYNC_KINDS]
                  if "tables" in actions else [])
    failed = False
    if history_docs:
        try:
            _identity_call(storage.init_db, cfg_mod.db_path())
        except http_api.SessionStopped:
            raise
        except Exception as exc:  # noqa: BLE001 - 不阻断其他动作
            log(f"指标历史库初始化失败（{type(exc).__name__}），本轮跳过指标采集")
            history_docs = []
            failed = True
    known = _identity_call(_known_revs, table_docs) if table_docs else {}

    tasks: list[tuple[str, dict]] = []
    for i in range(max(len(history_docs), len(table_docs))):
        if i < len(history_docs):
            tasks.append(("history", history_docs[i]))
        if i < len(table_docs):
            tasks.append(("table", table_docs[i]))

    log(f"定时任务开始：历史 {len(history_docs)} 篇，表格 {len(table_docs)} 篇，"
        f"并发 {PARALLEL_WORKERS}（纯 HTTP）")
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
                except Exception as exc:  # noqa: BLE001 - 普通单项失败保留
                    scope.check()
                    item = {"doc_key": doc.get("key"), "name": doc.get("name"),
                            "url": doc.get("url"), "ok": False, "error": str(exc)}
                scope.check()
                label = "历史" if kind == "history" else "表格"
                state = "成功" if item.get("ok") else (item.get("error") or "失败")
                if item.get("tables_unchanged"):
                    state = "未变化"
                log(f"[{doc.get('name')}] {label}采集{state}")
                (history_results if kind == "history" else table_results).append(item)
        except http_api.SessionStopped:
            # 已运行的同步I/O仍须等待返回；只取消尚未开始的任务。
            for fut in futures:
                fut.cancel()
            raise

    # 逐文档交给既有 owner，避免某篇落库异常中断后续动作。
    for results, store, label in (
            (history_results, _store_history_results, "指标历史"),
            (table_results, _store_table_results, "表格")):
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

    def stored_ok(item):
        return bool(item.get("ok")) and not any(item.get(key) for key in (
            "report_error", "tables_error", "tables_excel_error",
            "tables_partial", "images_error", "version_error"))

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
    log(f"定时任务结束：历史 {ok_h}/{len(history_results)}，"
        f"表格 {ok_t}/{len(table_results)}，"
        f"修订 {ok_r}/{len(archive_results['revisions'])}，"
        f"成员 {ok_m}/{len(archive_results['members'])}")
    success = (not failed and ok_h == len(history_results)
               and ok_t == len(table_results)
               and ok_r == len(archive_results["revisions"])
               and ok_m == len(archive_results["members"]))
    http_api.check_job_identity()
    return 0 if success else 1


def main() -> int:
    """无界面采集（Windows 计划任务 / 打包 exe --tcdoc-collect 调用）。"""
    try:
        return run_scheduled()
    except http_api.SessionStopped:
        log("定时采集安全校验失败，任务已停止；可能已有部分本地结果")
        return 1
    except Exception as exc:  # noqa: BLE001
        log(f"定时采集失败：{exc}")
        return 1
