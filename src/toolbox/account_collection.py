"""账号采集用例（L3）：并发、平台限流、stdout 捕获、日期过滤与断点回调。

不依赖 Qt。UI 通过 on_event / reveal_items / export_batch 回调接入；
本模块不直接操作页面控件，也不负责渲染。
"""

from __future__ import annotations

import io
import math
import sys
import threading
import time
from collections import deque
from contextlib import nullcontext
from datetime import datetime, timedelta

_STDOUT_LOCK = threading.RLock()
_STDOUT_USERS = 0
_STDOUT_PROXY = None


def validate_collection_limits(count, rate_count=0, rate_interval=0):
    """Validate the actual execution boundary, including bool and nonfinite values."""
    if type(count) is not int or not 0 <= count <= 100_000:
        raise ValueError("每账号条数须为 0–100000 的整数（0 为不限）")
    if type(rate_count) is not int or not 0 <= rate_count <= 100_000:
        raise ValueError("限流条数须为 0–100000 的整数")
    if (type(rate_interval) not in (int, float)
            or not 0 <= rate_interval <= 3600
            or not math.isfinite(rate_interval)):
        raise ValueError("限流秒数须为 0–3600 的有限数值")
    # Either zero explicitly disables throttling; never replace zero with a default.
    return count, rate_count, float(rate_interval)


class _ThreadStdout(io.TextIOBase):
    def __init__(self, original):
        self.original = original
        self.local = threading.local()

    def write(self, value):
        target = getattr(self.local, "buffer", None)
        if target is None:
            return self.original.write(value) if self.original is not None else len(value)
        self.local.buffer = None
        try:
            return target.write(value)
        finally:
            self.local.buffer = target

    def flush(self):
        if getattr(self.local, "buffer", None) is None and self.original is not None:
            self.original.flush()


def _capture_stdout():
    global _STDOUT_PROXY, _STDOUT_USERS
    with _STDOUT_LOCK:
        if _STDOUT_USERS == 0:
            _STDOUT_PROXY = _ThreadStdout(sys.stdout)
            sys.stdout = _STDOUT_PROXY
        _STDOUT_USERS += 1
        return _STDOUT_PROXY


def _release_stdout(proxy):
    global _STDOUT_PROXY, _STDOUT_USERS
    with _STDOUT_LOCK:
        _STDOUT_USERS -= 1
        if _STDOUT_USERS == 0:
            if sys.stdout is proxy:
                sys.stdout = proxy.original
            _STDOUT_PROXY = None


def _parse_publish_ts(text):
    """发布时间字符串 → epoch 秒。解析失败返回 None（对应条目保留不过滤）。"""
    import re as _re
    from datetime import datetime as _dt, timedelta as _td
    s = str(text or "").strip()
    if not s:
        return None
    m = _re.search(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", s)
    if m:
        try:
            hm = _re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", s[m.end():])
            if hm:
                return _dt(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                           int(hm.group(1)), int(hm.group(2)),
                           int(hm.group(3) or 0)).timestamp()
            return _dt(int(m.group(1)), int(m.group(2)), int(m.group(3))).timestamp()
        except ValueError:
            pass
    now = _dt.now()
    if s.startswith(("刚刚", "刚才", "今天")):
        return now.timestamp()
    rm = _re.match(r"(\d+)\s*(秒|分钟|分|小时|时|天|日|周|月)前", s)
    if rm:
        n = int(rm.group(1))
        delta = {"秒": _td(seconds=n), "分钟": _td(minutes=n), "分": _td(minutes=n),
                 "小时": _td(hours=n), "时": _td(hours=n), "天": _td(days=n),
                 "日": _td(days=n), "周": _td(weeks=n),
                 "月": _td(days=30 * n)}[rm.group(2)]
        return (now - delta).timestamp()
    if s.startswith("昨天"):
        return (now - _td(days=1)).timestamp()
    if s.startswith("前天"):
        return (now - _td(days=2)).timestamp()
    return None


def _date_bound_ts(date_str, is_start):
    """'YYYY-MM-DD' → epoch 秒（开始=当天 00:00:00，结束=当天 23:59:59）；空/非法 → None。"""
    if not date_str:
        return None
    try:
        d = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return None
    try:
        return d.timestamp() if is_start else d.replace(hour=23, minute=59, second=59).timestamp()
    except (ValueError, OSError, OverflowError):
        raise ValueError("日期超出系统支持范围") from None


def _filter_posts_by_date(posts, lo_ts, hi_ts):
    """保留发布时间落在 [lo_ts, hi_ts] 的条目；时间解析失败的条目保留（宁多勿漏）。"""
    if lo_ts is None and hi_ts is None:
        return posts
    keep = []
    for p in posts:
        ts = _parse_publish_ts(getattr(p, "publish_time", ""))
        if ts is None:
            keep.append(p)
            continue
        if lo_ts is not None and ts < lo_ts:
            continue
        if hi_ts is not None and ts > hi_ts:
            continue
        keep.append(p)
    return keep


def _newest_publish_ts(posts):
    """本批作品里可解析的最新发布时间（epoch 秒）；无则 None。"""
    newest = None
    for p in posts or []:
        ts = _parse_publish_ts(getattr(p, "publish_time", ""))
        if ts is not None and (newest is None or ts > newest):
            newest = ts
    return newest


def _stored_newest_ts(platform, author_id):
    """已入库同作者的最新发布时间；读取失败返回 None。"""
    if not author_id:
        return None
    try:
        from toolbox import collected_store
        texts = collected_store.newest_publish_times(platform, author_id)
    except Exception:
        return None
    newest = None
    for text in texts:
        ts = _parse_publish_ts(text)
        if ts is not None and (newest is None or ts > newest):
            newest = ts
    return newest


def _freshness_warning(platform, parser, account, posts):
    """本次最新比已入库更旧时给出提示；仅抖音启用，避免其它平台误报。"""
    if platform != "douyin" or not posts:
        return ""
    try:
        author_id = parser.extract_user_id(account.url)
    except Exception:
        author_id = ""
    known = _stored_newest_ts(platform, author_id)
    current = _newest_publish_ts(posts)
    if known is None or current is None or current >= known - 3600:
        return ""

    def _fmt(ts):
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")

    return (f"本次最新 {_fmt(current)} 比已入库的 {_fmt(known)} 更旧，"
            "可能未取到最新（游客态或登录失效时常见）")


def persist_collection_batch(posts, incremental, *, export_files=False):
    """Qt-free 保存用例；页面不直接调用主库或派生归档设施。

    同键仍更新快照；返回的新增归档行数不作为本次结果是否入池的条件。
    主库/归档失败沿用存储 owner 的类型化回执，不吞错或自动重试。
    """
    if type(incremental) is not bool or type(export_files) is not bool:
        raise ValueError("采集保存模式无效")
    from toolbox.collected_store import ingest_items
    added = ingest_items(posts, incremental=incremental)
    if incremental:
        parts = "、".join(f"{platform} +{n}" for platform, n in added.items() if n)
        suffix = f"新建归档行 {parts}" if parts else "作品快照已合并更新"
        return f"本次 {len(posts)} 条已保存到主库及增量归档（{suffix}）", added
    if not export_files or not posts:
        return f"本次 {len(posts)} 条主数据已保存", {}
    from toolbox.config_manager import get_export_subdir
    from exporters import export_per_video_flat
    try:
        paths, skipped = export_per_video_flat(
            posts, output_dir=str(get_export_subdir("video_data")),
            formats=["json", "md"], skip_existing=True)
    except Exception:
        return "主数据已保存；文件导出失败，请检查导出目录后重试", 0
    msg = f"主数据已保存，已导出 {len(paths)} 个文件"
    if skipped:
        msg += f"（保留 {len(skipped)} 个已有文件）"
    return msg, len(paths)


def collection_save_error(error):
    """仅类型化回执可显示细节；不回显底层异常中的路径或凭据。"""
    from toolbox.collected_store import CollectedIngestError
    if isinstance(error, CollectedIngestError):
        return f"保存失败：{error}"
    return "保存失败：本次保存未确认，请核对采集结果后重试"


def collect_accounts(
    accounts, count, *,
    rate_count=0, rate_interval=0, incremental=False,
    on_event=None, pause_event=None, cancel_event=None,
    date_start="", date_end="", round_id=0,
    insert_items=None, reveal_items=None, export_batch=None, persist_batch=None,
    checkpoint=None, execution_scope=None, max_items=None, max_seconds=None,
):
    """采集账号最新内容，返回 (total, log, all_posts)。

    on_event(dict)：实时事件回调，{"type": "log", ...} 或
    {"type": "progress", "done": x, "total": y, "label": ...}。
    insert_items(items)：采集线程早期落库回调（可选，流式解析的逐条预览用）。
    reveal_items(items, round_id)：主线程逐条揭示回调（可选）；接收异常只标记
    当前账号失败，已保存结果仍返回；保存与接收均失败的批次不计入有效结果。
    export_batch(posts, incremental)：单账号即时导出回调，返回 (msg, saved)（可选）。
    persist_batch(posts, incremental)：单账号最终入库回调，返回 (msg, saved)；
    提供时优先于 insert_items / export_batch，主数据与派生投影由它一次完成。
    """
    count, rate_count, rate_interval = validate_collection_limits(
        count, rate_count, rate_interval)
    if type(incremental) is not bool:
        raise ValueError("增量模式须为布尔值")
    for value in (date_start, date_end):
        if type(value) is not str or len(value) > 10:
            raise ValueError("日期须为 YYYY-MM-DD 或留空")
        if value:
            try:
                if datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") != value:
                    raise ValueError
            except ValueError:
                raise ValueError("日期须为有效 YYYY-MM-DD") from None
    if date_start and date_end and date_start > date_end:
        raise ValueError("开始日期不能晚于结束日期")
    if (max_items is not None
            and (type(max_items) is not int or not 1 <= max_items <= 100_000)):
        raise ValueError("采集条目预算不正确")
    if (max_seconds is not None and (type(max_seconds) not in (int, float)
            or not 0 < max_seconds <= 86400 or not math.isfinite(max_seconds))):
        raise ValueError("采集时间预算不正确")
    from accounts_manager import infer_kind_from_url
    from platforms import URLRecognizer, get_parser
    from toolbox.task_file_log import clean_message

    total = 0
    attempted_items = 0
    log = deque(maxlen=300)
    event_lock = threading.RLock()
    deadline = time.monotonic() + max_seconds if max_seconds is not None else None
    limited = threading.Event()

    def _cancelled():
        if deadline is not None and time.monotonic() >= deadline:
            limited.set()
        return limited.is_set() or (cancel_event is not None and cancel_event.is_set())

    def _ready():
        if _cancelled():
            return False
        if checkpoint is not None and not checkpoint():
            return False
        while pause_event is not None and not pause_event.wait(.05):
            if _cancelled():
                return False
        return not _cancelled()

    def _scope():
        return execution_scope() if execution_scope is not None else nullcontext()

    def emit(line):
        line = clean_message(line)
        with event_lock:
            log.append(line)
            if on_event is not None:
                on_event({"type": "log", "text": line})

    date_lo = _date_bound_ts(date_start, True)
    date_hi = _date_bound_ts(date_end, False)
    if date_lo is not None or date_hi is not None:
        emit(f"日期段过滤已启用: {date_start or '从头'} ~ {date_end or '到现在'}（只保留该范围内发布的内容）")

    n = len(accounts)
    if on_event is not None:
        on_event({"type": "progress", "done": 0, "total": n, "label": "准备中..."})
    all_posts = []
    fetch_count = count if count > 0 else 99999999999999
    if max_items is not None:
        fetch_count = min(fetch_count, max_items)

    class _LiveBuf(io.TextIOBase):
        def __init__(self, on_line, prefix):
            self._pending = ""
            self._discarding = False
            self._on_line = on_line
            self._prefix = prefix

        def write(self, s):
            # Providers may write arbitrarily long lines; retain only bounded chunks.
            for offset in range(0, len(s), 2048):
                self._pending += s[offset:offset + 2048]
                self._drain()
                if len(self._pending) > 4096:
                    self._pending = ""
                    if not self._discarding:
                        self._on_line(f"{self._prefix}[日志行超限已省略]")
                    self._discarding = True
            return len(s)

        def _drain(self):
            while "\n" in self._pending:
                line, self._pending = self._pending.split("\n", 1)
                if self._discarding:
                    self._discarding = False
                elif len(line) > 4096:
                    self._on_line(f"{self._prefix}[日志行超限已省略]")
                elif line.strip():
                    self._on_line(f"{self._prefix}{line.rstrip()}")

        def flush_pending(self):
            if not self._discarding and self._pending.strip():
                self._on_line(f"{self._prefix}{self._pending.strip()}")
            self._pending = ""

    proxy = _capture_stdout()

    plat_lock = threading.Lock()
    plat_fetched = {}
    plat_cooldown = {}
    plat_slots = {}
    rate_on = rate_count > 0 and rate_interval > 0

    def _throttle_before(platform: str):
        if not rate_on:
            return
        while True:
            if not _ready():
                return False
            with plat_lock:
                until = plat_cooldown.get(platform, 0.0)
            remain = until - time.monotonic()
            if remain <= 0:
                return True
            time.sleep(min(remain, .05))

    def _throttle_after(platform: str, n_items: int) -> bool:
        if not rate_on or n_items <= 0:
            return False
        with plat_lock:
            plat_fetched[platform] = plat_fetched.get(platform, 0) + n_items
            if plat_fetched[platform] >= rate_count:
                plat_fetched[platform] = 0
                plat_cooldown[platform] = time.monotonic() + rate_interval
                return True
        return False

    def _save_and_reveal(items):
        if not items:
            return
        if insert_items is not None:
            insert_items(items)
        if reveal_items is not None:
            reveal_items(items, round_id)

    def _fetch_one(job):
        with _scope():
            i, account = job
            if not _ready():
                return i, account, "", [], "__cancelled__"
            platform = URLRecognizer.recognize(account.url)
            # Per-platform accounting must reach the next actual call. Otherwise
            # four accounts can all start before the first cooldown is recorded.
            if not rate_on:
                return _fetch_one_scoped(job)
            with plat_lock:
                slot = plat_slots.setdefault(platform, threading.Lock())
            while not slot.acquire(timeout=.05):
                if not _ready():
                    return i, account, platform, [], "__cancelled__"
            try:
                return _fetch_one_scoped(job)
            finally:
                slot.release()

    def _fetch_one_scoped(job):
        i, a = job
        if not _ready():
            return i, a, "", [], "__cancelled__"
        platform = URLRecognizer.recognize(a.url)
        name = a.name or (a.url[:36] if a.url else "未命名")
        if not platform:
            return i, a, "", [], "无法识别链接"
        parser = get_parser(platform)
        if not parser or not hasattr(parser, "fetch_user_posts"):
            return i, a, platform, [], "不支持时间线"
        _throttle_before(platform)
        if not _ready():
            return i, a, platform, [], "__cancelled__"
        account_kind = getattr(a, "kind", "") or infer_kind_from_url(a.url)
        kwargs = {}
        if platform == "bilibili" and account_kind in ("video", "dynamic", "all"):
            kwargs["kind"] = account_kind
        if rate_on and platform in ("douyin", "weibo", "bilibili"):
            kwargs["pause_every"] = rate_count
            kwargs["pause_secs"] = rate_interval
        if platform in ("douyin", "weibo", "bilibili", "kuaishou", "acfun"):
            kwargs["stop_check"] = lambda: not _ready()
        name_s = (name[:16] + "…") if len(name) > 16 else name
        buf = _LiveBuf(emit, f"    [{name_s}] ")
        proxy.local.buffer = buf
        try:
            posts = parser.fetch_user_posts(a.url, count=fetch_count, **kwargs)
            if type(posts) is not list:
                raise ValueError("平台结果格式不正确")
            if len(posts) > fetch_count:
                posts = posts[:fetch_count]
                limited.set()
            if (max_items is not None and (count == 0 or count > max_items)
                    and len(posts) >= max_items):
                limited.set()
                emit("达到单次条目安全预算；结果可能不完整，未宣称平台已耗尽")
            warn = _freshness_warning(platform, parser, a, posts)
            if warn:
                print(f"[提示] {warn}；保留本次已确认的作品，不因库内已有较新作品而丢弃")
        except Exception:  # noqa: BLE001 - provider errors may contain credentials
            return i, a, platform, [], "平台采集失败，请检查平台状态或稍后重试"
        finally:
            proxy.local.buffer = None
            buf.flush_pending()
        if _throttle_after(platform, len(posts)):
            emit(f"    [{name_s}] 限流：{platform} 已抓满 {rate_count} 条，冷却 {rate_interval}s")
        return i, a, platform, posts, ""

    per_platform = {}
    done_order = []
    results = {}
    accepted_posts = {}
    total_added = {}
    total_files = 0
    try:
        workers = min(4, max(1, n))
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_fetch_one, job) for job in enumerate(accounts, 1)]
            for fut in as_completed(futs):
                i, a, platform, posts, error = fut.result()
                results[i] = (a, platform, posts, error)
                done_order.append(i)
                done_cnt = len(done_order)
                name = a.name or (a.url[:36] if a.url else "未命名")
                if on_event is not None:
                    on_event({"type": "progress", "done": done_cnt, "total": n,
                              "label": f"[{done_cnt}/{n}] {platform} · {name}"})
                if error == "__cancelled__":
                    emit(f"[{i}/{n}] ⊘ 已取消，跳过")
                    if on_event is not None:
                        on_event({"type": "account", "status": "cancelled"})
                    continue
                if error == "无法识别链接":
                    emit(f"[{i}/{n}] 无法识别: {a.url[:50]}")
                    if on_event is not None:
                        on_event({"type": "account", "status": "error"})
                    continue
                if error == "不支持时间线":
                    emit(f"[{i}/{n}] {platform} 不支持时间线")
                    if on_event is not None:
                        on_event({"type": "account", "status": "error"})
                    continue
                if error:
                    emit(f"[{i}/{n}] {platform} 失败: {error}")
                    if on_event is not None:
                        on_event({"type": "account", "status": "error"})
                    continue
                if date_lo is not None or date_hi is not None:
                    before_n = len(posts)
                    posts = _filter_posts_by_date(posts, date_lo, date_hi)
                    if len(posts) != before_n:
                        emit(f"[{i}/{n}] 日期段过滤: {before_n} → {len(posts)} 条（范围外 {before_n - len(posts)} 条）")
                    results[i] = (a, platform, posts, error)
                if max_items is not None and len(posts) > max_items - attempted_items:
                    posts = posts[:max(0, max_items - attempted_items)]
                    results[i] = (a, platform, posts, error)
                    limited.set()
                    emit("达到本次条目安全预算；剩余内容未保存，未宣称平台已耗尽")
                # Execution budget is consumed before delivery. A failed save or
                # consumer must not reset the allowance for following accounts.
                attempted_items += len(posts)
                emit(f"[{i}/{n}] {platform} · {name} → 获取到 {len(posts)} 条")
                saved = {}
                save_msg = ""
                # A pause blocks new persistence. Cancellation retains already fetched
                # partial results, matching the desktop's existing cancellation contract.
                save_failed = False
                try:
                    with _scope():
                        if not _cancelled():
                            _ready()
                        if persist_batch is not None:
                            save_msg, saved = persist_batch(posts, incremental)
                        else:
                            if insert_items is not None:
                                insert_items(posts)
                            if export_batch is not None:
                                save_msg, saved = export_batch(posts, incremental)
                except Exception as exc:
                    save_failed = True
                    save_msg = collection_save_error(exc)
                if save_msg:
                    emit(f"[{i}/{n}] {save_msg}")
                if save_failed and reveal_items is None:
                    # 无会话消费者时，不把未确认持久化的结果冒充已入库；其它账号继续。
                    if on_event is not None:
                        on_event({"type": "account", "status": "error"})
                    continue
                reveal_failed = False
                if reveal_items is not None:
                    try:
                        reveal_items(posts, round_id)
                    except Exception:  # noqa: BLE001 - consumer errors may contain secrets
                        reveal_failed = True
                        emit(f"[{i}/{n}] 结果接收失败：本次作品未确认进入结果池；"
                             "已保存的数据保留，其它账号继续")
                if reveal_failed and (save_failed or not any(
                        callback is not None for callback in
                        (persist_batch, insert_items, export_batch))):
                    # Neither persistence nor delivery confirmed this batch.
                    if on_event is not None:
                        on_event({"type": "account", "status": "error"})
                    continue
                accepted_posts[i] = posts
                if incremental and isinstance(saved, dict):
                    for p, cnt in saved.items():
                        total_added[p] = total_added.get(p, 0) + cnt
                elif not incremental and isinstance(saved, int):
                    total_files += saved
                all_posts.extend(posts)
                total += len(posts)
                if on_event is not None:
                    on_event({"type": "account", "status": "error"
                              if save_failed or reveal_failed else "done"})
                per_platform[platform] = per_platform.get(platform, 0) + len(posts)
                dyns = sum(1 for p in posts if getattr(p, "kind", "") == "dynamic")
                videos = len(posts) - dyns
                kind_tag = {"video": "[作品] ", "dynamic": "[动态] "}.get(
                    getattr(a, "kind", "") or infer_kind_from_url(a.url), "")
                if dyns and videos:
                    emit(f"[{i}/{n}] {kind_tag}{platform} 获取到 {len(posts)} 条（作品 {videos} / 动态 {dyns}）")
                elif dyns:
                    emit(f"[{i}/{n}] {kind_tag}{platform} 获取到 {len(posts)} 条（动态 {dyns}）")
                else:
                    emit(f"[{i}/{n}] {kind_tag}{platform} 获取到 {len(posts)} 条（作品 {videos}）")
                for p in posts[:8]:
                    t = (getattr(p, "title", "") or "").strip()
                    d = (getattr(p, "publish_time", "") or "").strip()
                    line = f"      · {d} {t}" if d else f"      · {t}"
                    emit(line[:120] if line.strip() != "·" else "      ·（无标题）")
                if len(posts) > 8:
                    emit(f"      …等共 {len(posts)} 条")
    finally:
        _release_stdout(proxy)
    all_posts = [p for i in sorted(accepted_posts) for p in accepted_posts[i]]
    if all_posts:
        if incremental and persist_batch is None:
            from toolbox import increment_db
            if any(total_added.values()):
                parts = "、".join(f"{p} +{v}" for p, v in total_added.items() if v)
                emit(f"已增量写入数据库: {increment_db.db_path()}（{parts}）")
            else:
                emit("本次结果已保留；同键作品合并更新，未新建归档行")
        elif persist_batch is None:
            from toolbox.config_manager import get_export_subdir
            emit(f"已单独导出 {total_files} 个文件到 {get_export_subdir('video_data')}")
    if on_event is not None:
        cancelled = _cancelled()
        on_event({"type": "progress", "done": n, "total": n,
                  "label": ("达到安全预算，结果可能不完整" if limited.is_set()
                            else "已取消" if cancelled else "全部完成")})
        if limited.is_set():
            on_event({"type": "limited", "reason": "collection_budget"})
    return total, list(log), all_posts
