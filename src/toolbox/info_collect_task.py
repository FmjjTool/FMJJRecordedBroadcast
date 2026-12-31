"""信息获取 · 作品增量 · Windows 计划任务（每天 / 按间隔）。

- 任务名：FengMingInfoCollect
- 命令：pythonw main.py --info-collect（打包后 FengMingToolbox.exe --info-collect）
- 采集对象：信息获取页账号名单（`config/accounts.txt`）里的全部账号
- 采集方式：与「同步前刷新」同一条链路 —— `toolbox.account_collection.collect_accounts`
  增量抓取后由 `toolbox.collected_store.ingest_items` 入库；只入库不下载媒体文件，
  避免后台任务悄悄占满磁盘。
- 单账号条数：COUNT_PER_ACCOUNT（默认 20，够覆盖停更账号的日常增量）
- 日志：config/info_collect_task.log（1 MiB 写前上限，满额保留旧记录）
"""

from __future__ import annotations

from pathlib import Path

from toolbox import task_run_store
from toolbox.task_progress import cancelled_result
from toolbox import task_scheduler as _scheduler
from toolbox.task_file_log import append_line, clean_message

TASK_NAME = _scheduler.TASK_NAMES["info"]
FLAG = _scheduler.CLI_FLAGS["info"]
COUNT_PER_ACCOUNT = 20
LOG_MAX_BYTES = 1024 * 1024
MAX_TASK_ITEMS = 100_000
MAX_TASK_SECONDS = 3600


def _config_dir() -> Path:
    from toolbox.config_manager import get_config_dir
    return get_config_dir()


# ==================== 日志 ====================

def log(message: str) -> None:
    try:
        from toolbox.config_manager import get_log_path
        append_line(get_log_path("info_collect_task.log", "tasks"), message,
                    max_bytes=LOG_MAX_BYTES)
    except Exception:  # 日志保护失败不改变采集结果。
        pass


# ==================== 采集 ====================

def collect_all(count: int = COUNT_PER_ACCOUNT, progress=None, stats=None,
                failures=None, *, feedback=None) -> tuple[int, int]:
    """抓取全部信息获取账号的最新作品，返回 (账号数, 新增归档条数)。"""
    from accounts_manager import Account, open_registry_session, unique_accounts
    from toolbox.account_collection import collect_accounts, validate_collection_limits
    from toolbox.collected_store import CollectedIngestError, ingest_items
    from platforms import URLRecognizer
    from urllib.parse import urlsplit

    validate_collection_limits(count)
    hosts = {
        "bilibili": {"space.bilibili.com"},
        "acfun": {"acfun.cn", "www.acfun.cn"},
        "douyin": {"douyin.com", "www.douyin.com"},
        "weibo": {"weibo.com", "www.weibo.com", "weibo.cn", "m.weibo.cn"},
        "kuaishou": {"kuaishou.com", "www.kuaishou.com"},
        "xiaohongshu": {"xiaohongshu.com", "www.xiaohongshu.com"},
    }
    added = 0
    failed = False

    def emit(line: str) -> None:
        line = clean_message(line)
        log(line)
        if progress:
            progress(line)

    def persist(posts, incremental):
        nonlocal added
        try:
            receipt = ingest_items(posts, incremental=True, strict=True)
        except CollectedIngestError as exc:
            # 仅记录主库已确认的账号，仍由采集用例按归档失败处理并继续其余账号。
            if stats is not None and exc.primary_saved is True:
                stats["archive_unconfirmed"] += 1
            raise
        added += sum(receipt.values())
        if stats is not None:
            stats["added"] = added
        return "", receipt

    def on_event(event):
        nonlocal failed
        if (event.get("type") == "limited" or
                (event.get("type") == "account" and event.get("status") != "done")):
            failed = True
        if event.get("type") == "account" and stats is not None:
            if event.get("status") == "done":
                stats["done"] = stats.get("done", 0) + 1
            elif event.get("status") == "cancelled":
                stats["cancelled"] = True
            else:
                stats["failed_accounts"] = stats.get("failed_accounts", 0) + 1
            # 只按账号的最终回执计数。抓取进度先于入库，也可能包含跳过的账号。
            if feedback:
                processed = stats.get("done", 0) + stats.get("failed_accounts", 0)
                feedback.report("已处理账号", processed, len(accounts))
        if event.get("type") == "limited" and failures is not None:
            failures.append({"name": "信息获取", "reason": "达到安全预算，结果可能不完整"})
        if event.get("type") == "progress":
            parts = []
            for value in (event.get("done", 0), event.get("total", 0),
                          event.get("label", "")):
                if type(value) is int and value.bit_length() <= 64:
                    value = str(value)
                parts.append(clean_message(value))
            emit(f"进度 {parts[0]}/{parts[1]} {parts[2]}")
        elif event.get("type") == "log":
            text = clean_message(event.get("text", "")).strip()
            if text:
                emit(text)
                if failures is not None and any(
                        word in text for word in ("失败", "错误", "不支持",
                                                  "无法识别", "达到安全预算")):
                    failures.append({"name": "信息获取", "reason": text})

    # Keep the native registry read handle until every worker and persistence
    # callback has finished; validate the complete batch before any submission.
    with open_registry_session() as session:
        accounts = []
        for row in session.items:
            account = Account(**{key: value for key, value in row.items() if key != "_line"})
            try:
                target = urlsplit(account.url)
                platform = URLRecognizer.recognize(account.url)
                if (target.scheme not in ("https", "http") or
                        target.hostname not in hosts.get(platform, ()) or
                        target.username is not None or target.password is not None or
                        target.fragment or "\\" in account.url or
                        target.port not in (None, 443 if target.scheme == "https" else 80)):
                    raise ValueError
            except (TypeError, ValueError):
                raise ValueError("信息获取账号链接无效，请先在账号页核对") from None
            accounts.append(account)
        accounts = unique_accounts([account for account in accounts if account.info_enabled])
        if stats is not None:
            stats.update(accounts=len(accounts), added=0, archive_unconfirmed=0)
        if not accounts:
            return 0, 0
        if feedback:
            feedback.report("已处理账号", 0, len(accounts))
        collect_accounts(
            accounts, count, incremental=True, on_event=on_event, persist_batch=persist,
            cancel_event=feedback,
            max_items=MAX_TASK_ITEMS, max_seconds=MAX_TASK_SECONDS)
        if failed:
            raise RuntimeError("信息获取未全部完成，已入库的完整记录保留")
        return len(accounts), added


def run_once(*, feedback=None) -> dict:
    """定时任务真实执行一次并记录结果（与 Windows 计划任务同一采集链路）。"""
    def work():
        log("===== 信息获取增量定时任务开始 =====")
        stats = {"accounts": 0, "added": 0, "done": 0, "failed_accounts": 0}
        failures = []
        try:
            if feedback:
                feedback.report("读取账号列表")
                if feedback.is_set():
                    return cancelled_result()
            from toolbox.config_manager import init_all_configs
            init_all_configs()
            n, total = collect_all(stats=stats, failures=failures, feedback=feedback)
            if n == 0:
                log("信息获取里没有可用账号，跳过")
                return {"status": "skipped", "ok": True,
                        "summary": "信息获取里没有可用账号，本次跳过",
                        "total": 0, "succeeded": 0, "failed": 0, "failures": []}
            summary = f"作品增量已完成 {n} 个账号，新增归档 {total} 条"
            log(f"===== {summary} =====")
            return {"status": "success", "ok": True,
                    "summary": summary,
                    "total": n, "succeeded": n, "failed": 0, "failures": []}
        except RuntimeError:
            accounts = int(stats.get("accounts") or 0)
            done = int(stats.get("done") or 0)
            if feedback and feedback.is_set() and stats.get("cancelled"):
                return cancelled_result(accounts, done, failures, failed=stats["failed_accounts"])
            status = "partial" if done > 0 else "failed"
            if not failures:
                failures.append({"name": "信息获取", "reason": "部分账号未完成，请查看任务日志"})
            summary = f"作品增量未全部完成，新增归档 {stats['added']} 条"
            unconfirmed = stats.get("archive_unconfirmed", 0)
            if unconfirmed:
                summary += f"。{unconfirmed} 个账号的主数据已保存，归档未确认"
            log(summary)
            return {"status": status, "ok": False,
                    "summary": summary,
                    "total": accounts, "succeeded": done,
                    "failed": max(1, accounts - done), "failures": failures}
        except Exception as exc:  # noqa: BLE001 - 计划任务不能把异常抛到控制台
            log(f"定时任务失败：{type(exc).__name__}: {exc}")
            raise task_run_store.RunFailure("定时任务执行失败，请查看任务日志") from None

    return task_run_store.run_guarded("info", work)


def main() -> int:
    return 0 if run_once().get("ok") else 1


# ==================== 计划任务（统一适配） ====================

_run = _scheduler._run


def _runner_command() -> str:
    return _scheduler._runner_command("info")


def install_daily(time_str: str) -> tuple[bool, str]:
    return _scheduler._install_daily("info", time_str)


def install_interval(minutes: int) -> tuple[bool, str]:
    return _scheduler._install_interval("info", minutes)


def uninstall() -> tuple[bool, str]:
    return _scheduler._uninstall_task("info")


def info() -> dict:
    return _scheduler._task_info("info")


def status() -> tuple[bool, str]:
    data = info()
    if not data:
        return False, "定时任务未安装（关闭软件不会采集）"
    nxt = data.get("Next Run Time") or data.get("下次运行时间") or "-"
    return True, f"定时任务已安装，下次运行：{nxt}"
