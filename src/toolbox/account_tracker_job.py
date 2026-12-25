"""网媒/音乐账号追踪 · 无界面定时采集（Windows 计划任务调用）。

与 GUI「获取全部」同一条采集链路，只是不带界面：
- 网媒：逐账号采集指标并追加账号历史数据库，抖音账号顺带抓直播历史
- 音乐：逐账号采集指标并追加账号历史数据库
结果写 config/account_tracker_task.log，退出码 0 = 全部成功。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from toolbox import task_run_store
from toolbox.task_progress import cancelled_result
from toolbox.task_file_log import append_line, clean_message

LOG_MAX_BYTES = 2 * 1024 * 1024
PARALLEL_WORKERS = 4   # 与 GUI 批量采集同款并发波次

_ACCOUNT_HOSTS = {
    "bilibili": {"bilibili.com", "www.bilibili.com", "space.bilibili.com"},
    "weibo": {"weibo.com", "www.weibo.com", "weibo.cn", "m.weibo.cn"},
    "douyin": {"douyin.com", "www.douyin.com"},
    "kuaishou": {"kuaishou.com", "www.kuaishou.com", "m.kuaishou.com"},
    "xiaohongshu": {"xiaohongshu.com", "www.xiaohongshu.com"},
    "netease": {"music.163.com"},
    "qq": {"y.qq.com"},
    "kugou": {"kugou.com", "www.kugou.com", "m.kugou.com"},
    "kuwo": {"kuwo.cn", "www.kuwo.cn"},
    "fivesing": {"5sing.kugou.com"},
}


def _checked_account(account, kind):
    """Bind the stored platform/ID to its official homepage before any work."""
    from toolbox.account_config_store import JsonCodec, text
    JsonCodec().validate([account])
    from tracker.accounts import parse_url as media_url
    from music_account.accounts import parse_url as music_url
    url = account["url"]
    try:
        target = urlsplit(url)
        if (target.scheme not in ("http", "https") or target.username is not None
                or target.password is not None or target.hostname not in {
                    host for hosts in _ACCOUNT_HOSTS.values() for host in hosts}
                or target.port not in (None, 443 if target.scheme == "https" else 80)):
            raise ValueError
        if kind == "tracker":
            platform, pid = media_url(url)
            parsed_kind = ""
        elif kind == "music":
            platform, pid, parsed_kind = music_url(url)
        else:
            raise ValueError
        if not platform or not pid or target.hostname not in _ACCOUNT_HOSTS.get(platform, ()):
            raise ValueError
        stored_platform = account.get("platform", "")
        stored_pid = account.get("platform_id", "")
        stored_kind = account.get("kind", "")
        text(stored_pid, 256)
        text(stored_kind, 40)
        if ((stored_platform and stored_platform != platform)
                or (stored_pid and stored_pid != pid)
                or (kind == "music" and stored_kind and stored_kind != parsed_kind)):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("账号平台、链接或标识不一致，请先在账号页核对") from None
    return dict(account, platform=platform, platform_id=pid,
                **({"kind": parsed_kind} if kind == "music" else {}))


@contextmanager
def _account_session(kind):
    """Use persisted truth, retaining its native read handle through collection."""
    if kind == "tracker":
        from tracker.accounts import open_registry_session
    elif kind == "music":
        from music_account.accounts import open_registry_session
    else:
        raise ValueError("未知账号追踪任务类型")
    with open_registry_session() as session:
        # Validate the complete list before submitting even the first account.
        yield [_checked_account(account, kind) for account in session.items]


# ==================== 日志 ====================

def _log_path() -> Path:
    from toolbox.config_manager import get_log_path
    return get_log_path("account_tracker_task.log", "tasks")


def log(message: str) -> None:
    """过滤后有界追加；满额或不可安全写入时保留现有日志。"""
    try:
        append_line(_log_path(), message, max_bytes=LOG_MAX_BYTES)
    except Exception:  # noqa: BLE001 - 日志失败不能打断采集
        pass


# ==================== 单账号采集 ====================

def _collect_tracker_one(acc: dict) -> tuple[bool, str]:
    from tracker.accounts import collect_account, save_history, parse_url
    from tracker.douyin_live import collect_and_save
    name = "未命名"
    try:
        acc = _checked_account(acc, "tracker")
        name = acc.get("name", "未命名")
        record = collect_account(acc)
        if record.get("error"):
            return False, f"[{name}] 采集失败：{record['error']}"
        save_history(name, record)
        note = ""
        platform = (acc.get("platform") or "").strip() or parse_url(acc.get("url", ""))[0]
        if platform == "douyin":
            try:
                live = collect_and_save(acc, record.get("uid"))
                if live.get("error"):
                    note = f"（直播历史失败：{live['error']}）"
                else:
                    note = f"（直播历史 {live['total']} 场，新增 {live['new']}）"
            except Exception as exc:  # noqa: BLE001 - 直播失败不影响指标采集
                note = f"（直播历史失败：{exc}）"
        return True, f"[{name}] 采集成功{note}"
    except Exception as exc:  # noqa: BLE001 - 单账号失败不影响其它账号
        return False, f"[{name}] 采集异常：{exc}"


def _collect_music_one(acc: dict) -> tuple[bool, str]:
    from music_account.accounts import collect_account, save_history
    name = "未命名"
    try:
        acc = _checked_account(acc, "music")
        name = acc.get("name", "未命名")
        record = collect_account(acc)
        if record.get("error"):
            return False, f"[{name}] 采集失败：{record['error']}"
        save_history(name, record)
        return True, f"[{name}] 采集成功"
    except Exception as exc:  # noqa: BLE001 - 单账号失败不影响其它账号
        return False, f"[{name}] 采集异常：{exc}"


# ==================== 入口 ====================

def collect_tracker_all(on_message=None, failures=None, *, feedback=None) -> tuple[int, int]:
    """采集全部网媒账号（指标 + 抖音直播历史），返回 (成功数, 账号总数)。

    GUI「同步前刷新」与定时任务共用同一条采集链路，避免两套实现漂移。
    failures 可选收集失败账号与原因，供定时任务结果页展示。
    """
    with _account_session("tracker") as accounts:
        return _collect_all(accounts, _collect_tracker_one, on_message, failures, feedback=feedback)


def _collect_all(accounts, worker, on_message=None, failures=None, *, feedback=None):
    if not accounts:
        return 0, 0
    if feedback:
        feedback.report("已处理账号", 0, len(accounts))

    def collect_one(account):
        # 已在途的请求正常收尾，排队的账号在开始前检查取消。
        if feedback and feedback.is_set():
            return None
        return worker(account)

    ok = done = 0
    with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as pool:
        futures = [pool.submit(collect_one, acc) for acc in accounts]
        for fut in as_completed(futures):
            try:
                result = fut.result()
                if result is None:
                    continue
                good, msg = result
            except Exception as exc:  # noqa: BLE001 - 正常已在 worker 内捕获
                good, msg = False, f"采集异常：{exc}"
            ok += 1 if good else 0
            msg = clean_message(msg)
            log(msg)
            if not good and failures is not None:
                failures.append({"name": "账号", "reason": msg})
            done += 1
            if feedback:
                feedback.report("已处理账号", done, len(accounts))
            if on_message is not None:
                try:
                    on_message(msg)
                except Exception:  # noqa: BLE001 - 回调异常不影响采集
                    pass
    return ok, len(accounts)


def run_once(kind: str, *, feedback=None) -> dict:
    """定时任务真实执行一次并记录结果（与 Windows 计划任务同一采集链路）。"""
    if type(kind) is not str or kind not in ("tracker", "music"):
        log("未知账号追踪任务类型")
        return {"status": "failed", "ok": False, "summary": "未知账号追踪任务类型"}

    def work():
        kind_name = "网媒账号追踪" if kind == "tracker" else "音乐账号追踪"
        log(f"===== {kind_name}定时任务开始 =====")
        failures = []
        try:
            if feedback:
                feedback.report("读取账号列表")
                if feedback.is_set():
                    return cancelled_result()
            from toolbox.config_manager import init_all_configs
            init_all_configs()
            if kind == "tracker":
                ok, total = collect_tracker_all(failures=failures, feedback=feedback)
            else:
                with _account_session("music") as accounts:
                    ok, total = _collect_all(accounts, _collect_music_one,
                                             failures=failures, feedback=feedback)
            if feedback and feedback.is_set() and ok + len(failures) < total:
                return cancelled_result(total, ok, failures)
            if total == 0:
                log(f"[{kind_name}] 尚未配置任何账号，跳过")
                return {"status": "skipped", "ok": False,
                        "summary": "尚未配置任何账号，本次跳过",
                        "total": 0, "succeeded": 0, "failed": 0, "failures": []}
            status = "success" if ok == total else ("partial" if ok else "failed")
            summary = f"{kind_name}：成功 {ok}/{total}"
            log(f"===== {kind_name}定时任务结束：成功 {ok}/{total} =====")
            return {"status": status, "ok": status == "success", "summary": summary,
                    "total": total, "succeeded": ok, "failed": total - ok,
                    "skipped": 0, "failures": failures}
        except Exception as exc:  # noqa: BLE001
            log(f"定时任务失败：{exc}")
            raise task_run_store.RunFailure("定时任务执行失败，请查看任务日志") from None

    return task_run_store.run_guarded(kind, work)


def run(kind: str) -> int:
    return 0 if run_once(kind).get("ok") else 1


def main(kind: str) -> int:
    return run(kind)
