"""Qt-free collection requests, trusted account scopes and cooperative controls.

No independent account/configuration store is created. Optional downloads consume
only verified store read-backs through the shared controlled media owner.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from toolbox.account_collection import validate_collection_limits
from toolbox.output_privacy import json_bytes, public_payload
from toolbox.task_file_log import clean_message

MAX_ACCOUNTS = 1000
MAX_ITEMS = 10_000
MAX_SECONDS = 1800
QUALITY_LABELS = ("最高画质", "8K", "杜比视界", "HDR", "4K",
                  "1080P60", "1080P", "720P", "480P")
THREAD_OPTIONS = (1, 2, 4, 8, 16, 32, 64)
_FIELDS = frozenset({"scope", "urls", "group_id", "count", "rate_count",
                     "rate_interval", "incremental", "auto_download",
                     "date_start", "date_end", "quality", "threads"})
_HOSTS = frozenset({"space.bilibili.com", "m.bilibili.com",
                    "www.douyin.com", "douyin.com", "www.iesdouyin.com",
                    "iesdouyin.com", "weibo.com", "www.weibo.com",
                    "m.weibo.cn", "weibo.cn", "www.weibo.cn",
                    "www.kuaishou.com", "kuaishou.com",
                    "www.xiaohongshu.com", "xiaohongshu.com",
                    "www.acfun.cn", "acfun.cn"})


def _public(value):
    try:
        return json.loads(json_bytes(public_payload(value)))
    except Exception:
        raise ValueError("采集输出校验失败") from None


def _payload(value, fields=_FIELDS):
    if type(value) is not dict or not set(value) <= fields:
        raise ValueError("采集参数格式不正确")
    return value


def _boolean(value, label):
    if type(value) is not bool:
        raise ValueError(label + "须为布尔值")
    return value


def _dates(start, end):
    for value in (start, end):
        if type(value) is not str or len(value) > 10:
            raise ValueError("日期须为 YYYY-MM-DD 或留空")
        if value:
            try:
                if datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") != value:
                    raise ValueError
            except ValueError:
                raise ValueError("日期须为有效 YYYY-MM-DD") from None
    if start and end and start > end:
        raise ValueError("开始日期不能晚于结束日期")
    return start, end


def _group_id(value):
    if type(value) is not str or not re.fullmatch(r"([0-9])\1", value):
        raise ValueError("请选择已保存的分组")
    return value


def _url(value):
    if type(value) is not str or not value or len(value) > 2048:
        raise ValueError("账号链接格式不正确")
    try:
        parsed = urlsplit(value)
        if (value != value.strip() or any(ord(c) < 33 for c in value)
                or parsed.scheme not in ("https", "http")
                or parsed.hostname not in _HOSTS or parsed.username is not None
                or parsed.password is not None or parsed.port is not None
                or parsed.fragment or not parsed.path or parsed.path == "/"):
            raise ValueError
    except (ValueError, UnicodeError):
        raise ValueError("账号链接不属于支持的平台主页") from None
    return value


def _config():
    from toolbox.config_manager import load_convert_config_readonly
    cfg = load_convert_config_readonly()
    if type(cfg) is not dict:
        raise ValueError("采集设置不可用")
    return cfg


def _manager():
    import accounts_manager
    return accounts_manager


def capabilities():
    return {"scopes": ["all", "selected", "group"], "pause": True,
            "pause_mode": "cooperative_checkpoint", "count_min": 0,
            "pause_note": "暂停在账号/分页/入库/下载检查点生效；在途请求返回或下载批次停稳前显示正在暂停",
            "count_max": 100_000, "rate_count_max": 100_000,
            "rate_interval_max": 3600, "zero_rate_disables": True,
            "item_budget": MAX_ITEMS, "seconds_budget": MAX_SECONDS,
            "unlimited_note": "0 不限请求条数，仍受平台分页能力及单次10000条/30分钟安全预算约束；达到预算明确标为不完整",
            "budget_resume": False,
            "budget_resume_reason": "现有平台接口没有可持久续传的游标；预算结束后重新采集仍受同一上限，不保证推进到更旧历史",
            "auto_download": True,
            "auto_download_note": "先完成本批采集入库与回读，再下载已核实记录；下载失败不会回滚采集结果。复用采集开始后的30分钟与累计下载预算，不自动重试未知回执",
            "download_thread_mode": "parallel_files", "download_resume": False,
            "download_note": "B站仅受控 progressive 流；DASH 合并、未核实画质及过期直链刷新明确返回不支持，不回退旧下载链路",
            "qualities": list(QUALITY_LABELS), "threads_min": 1,
            "threads_max": 64, "threads": list(THREAD_OPTIONS), "default_quality": "最高画质",
            "default_threads": 8}


@dataclass(frozen=True)
class AccountSnapshot:
    url: str
    name: str
    kind: str
    group_ids: tuple


@dataclass(frozen=True)
class CollectionRequest:
    options: dict
    accounts: tuple


def _snapshot(account):
    url = getattr(account, "url", "")
    if not url:
        return None  # Existing group placeholders are never collection targets.
    name = getattr(account, "name", "")
    kind = getattr(account, "kind", "") or ""
    groups = getattr(account, "group_ids", [])
    if (type(name) is not str or len(name) > 1024
            or type(kind) is not str or kind not in ("", "auto", "video", "dynamic", "all")
            or type(groups) not in (list, tuple) or len(groups) > 10):
        raise ValueError("已保存账号格式不正确")
    return AccountSnapshot(_url(url), name, kind, tuple(_group_id(g) for g in groups))


def _selected(options):
    manager = _manager()
    raw = manager.load_accounts()
    if type(raw) is not list or len(raw) > MAX_ACCOUNTS:
        raise ValueError("账号清单超出单次安全预算")
    accounts = tuple(row for account in raw if (row := _snapshot(account)) is not None)
    by_url = {account.url: account for account in accounts}
    if len(by_url) != len(accounts):
        raise ValueError("账号清单含重复链接，请先在账号配置核对")
    scope = options["scope"]
    if scope == "selected":
        urls = options["urls"]
        if not urls:
            raise ValueError("请先勾选要采集的账号")
        if any(url not in by_url for url in urls):
            raise ValueError("选中账号已变化，请刷新后重选")
        accounts = tuple(by_url[url] for url in urls)
    elif scope == "group":
        groups = manager.get_groups()
        if type(groups) is not dict or options["group_id"] not in groups:
            raise ValueError("分组已变化，请刷新后重选")
        accounts = tuple(a for a in accounts if options["group_id"] in a.group_ids)
    if not accounts:
        raise ValueError("当前范围没有可采集账号")
    return accounts


def prepare_collection(payload):
    payload = _payload(payload)
    count, rate_count, interval = validate_collection_limits(
        payload.get("count", 10), payload.get("rate_count", 10),
        payload.get("rate_interval", 10))
    urls = payload.get("urls", [])
    if type(urls) is not list or len(urls) > MAX_ACCOUNTS:
        raise ValueError("所选账号格式不正确")
    urls = [_url(url) for url in urls]
    if len(set(urls)) != len(urls):
        raise ValueError("所选账号不能重复")
    scope = payload.get("scope", "selected" if urls else "all")
    if type(scope) is not str or scope not in ("all", "selected", "group"):
        raise ValueError("采集范围不正确")
    group = payload.get("group_id", "")
    if type(group) is not str or (scope != "group" and group) or (scope != "selected" and urls):
        raise ValueError("采集范围参数冲突")
    if scope == "group":
        group = _group_id(group)
    quality = payload.get("quality", "最高画质")
    threads = payload.get("threads", 8)
    if type(quality) is not str or quality not in QUALITY_LABELS:
        raise ValueError("画质选项不正确")
    if type(threads) is not int or threads not in THREAD_OPTIONS:
        raise ValueError("下载线程须为 1、2、4、8、16、32 或 64")
    for name in ("incremental", "auto_download"):
        if name in payload:
            _boolean(payload[name], name)
    for name in ("date_start", "date_end"):
        if name in payload:
            _dates(payload[name], "")
    cfg = _config()
    incremental = _boolean(payload.get("incremental", cfg.get("inc_db_checked", True)), "增量模式")
    auto = _boolean(payload.get("auto_download", cfg.get("auto_dl_checked", False)), "自动下载")
    start, end = _dates(payload.get("date_start", cfg.get("fetch_date_start", "")),
                        payload.get("date_end", cfg.get("fetch_date_end", "")))
    options = {"scope": scope, "urls": urls, "group_id": group, "count": count,
               "rate_count": rate_count, "rate_interval": interval,
               "incremental": incremental, "auto_download": auto,
               "date_start": start, "date_end": end,
               "quality": quality, "threads": threads}
    return CollectionRequest(options, _selected(options))


class CollectionControl:
    """Pause acknowledgement follows actual participating worker checkpoints."""
    def __init__(self, is_cancelled=None, *, seconds=MAX_SECONDS):
        if type(seconds) not in (int, float) or not 0 < seconds <= MAX_SECONDS:
            raise ValueError("采集控制时间预算不正确")
        self._condition = threading.Condition(threading.RLock())
        self._paused = False
        self._cancelled = False
        self._finished = False
        self._limited = False
        self._active = {}
        self._waiting = set()
        self._external_cancel = is_cancelled
        self._seconds = seconds
        self._deadline = None

    def start(self):
        with self._condition:
            if self._finished:
                raise ValueError("采集控制已结束")
            if self._deadline is None:
                self._deadline = time.monotonic() + self._seconds

    def bind_cancel(self, callback):
        with self._condition:
            if not callable(callback) or self._deadline is not None or self._external_cancel is not None:
                raise ValueError("采集取消绑定不正确")
            self._external_cancel = callback

    def is_set(self):
        with self._condition:
            if not self._finished and self._deadline is not None and time.monotonic() >= self._deadline:
                self._limited = True
            if self._external_cancel is not None:
                try:
                    cancelled = self._external_cancel()
                    if type(cancelled) is not bool:
                        raise ValueError
                    self._cancelled = self._cancelled or cancelled
                except Exception:
                    self._cancelled = True
            return self._cancelled or self._limited or self._finished

    @contextmanager
    def participant(self):
        ident = threading.get_ident()
        with self._condition:
            self._active[ident] = self._active.get(ident, 0) + 1
        try:
            yield
        finally:
            with self._condition:
                if self._active[ident] == 1:
                    self._active.pop(ident)
                    self._waiting.discard(ident)
                else:
                    self._active[ident] -= 1
                self._condition.notify_all()

    def checkpoint(self):
        ident = threading.get_ident()
        with self._condition:
            try:
                while self._paused and not self.is_set():
                    self._waiting.add(ident)
                    self._condition.notify_all()
                    self._condition.wait(.05)
                return not self.is_set()
            finally:
                self._waiting.discard(ident)

    def set(self):
        with self._condition:
            self._cancelled = True
            self._condition.notify_all()

    def command(self, action):
        if type(action) is not str or action not in ("pause", "resume"):
            raise ValueError("仅支持暂停或继续采集")
        with self._condition:
            if self.is_set():
                raise ValueError("采集已结束或正在停止")
            self._paused = action == "pause"
            self._condition.notify_all()
            return self.snapshot()

    def snapshot(self):
        with self._condition:
            cancelled = self.is_set()
            state = ("finished" if self._finished else "stopping" if cancelled
                     else "paused" if self._paused and set(self._active) <= self._waiting
                     else "pause_requested" if self._paused else "running")
            return {"state": state, "paused": state == "paused",
                    "pause_requested": self._paused and not cancelled,
                    "limited": self._limited, "finished": self._finished}

    def finish(self):
        with self._condition:
            self._finished = True
            self._condition.notify_all()


class _AutomaticDownload:
    """One collection owns one cumulative media session and bounded public receipt.

    Records enter only after the collection owner persisted and read them back.
    Download effects never determine whether that persistence is acknowledged.
    """
    def __init__(self, options, control):
        self.options, self.control = options, control
        self.items, self.keys = [], set()
        self.session = None
        self.result = {"enabled": options["auto_download"], "available": True,
                       "complete": not options["auto_download"],
                       "status": "pending" if options["auto_download"] else "disabled",
                       "records": 0, "batches": 0, "resumable": False,
                       "thread_mode": "parallel_files", "single_file_segments": False,
                       "quality": options["quality"], "threads": options["threads"],
                       "downloaded": 0, "skipped": 0, "failed": 0,
                       "unsupported": 0, "cancelled_files": 0, "unstarted": 0,
                       "published_unverified": 0, "unknown_records": 0,
                       "files": [], "files_omitted": 0}
        if options["auto_download"]:
            try:
                from toolbox.download_ops import ControlledDownloadSession
                # Start this deadline with collection, not once per batch.
                self.session = ControlledDownloadSession(
                    is_cancelled=control.is_set, checkpoint=self._checkpoint)
            except Exception:
                self.result.update(available=False, reason="受控下载保护不可用；仅保留采集入库结果")

    def _checkpoint(self):
        # CollectionControl returns False rather than raising. The media budget
        # requires an exception to prevent an effect after pause/cancel releases.
        if not self.control.checkpoint():
            raise ValueError("采集已停止，后续下载不再执行")

    def remember(self, stored, keys):
        if not self.result["enabled"]:
            return
        for key in keys:
            if key not in self.keys:
                if len(self.items) >= MAX_ITEMS:
                    raise ValueError("已核实下载记录超过采集预算")
                self.keys.add(key)
                self.items.append(stored[key])

    def _files(self, rows, offset=0):
        for row in rows:
            public = dict(row)
            if type(public.get("record")) is int and public["record"] >= 0:
                public["record"] += offset
            if len(self.result["files"]) < 2000:
                self.result["files"].append(public)
            else:
                self.result["files_omitted"] += 1

    def execute(self, log=None, on_progress=None):
        result = self.result
        if not result["enabled"]:
            return result
        result["records"] = len(self.items)
        limited = cancelled = False
        incomplete = not result["available"]
        for offset in range(0, len(self.items), 500):
            remaining = len(self.items) - offset
            reason = self.session.budget.reason if self.session is not None else None
            if self.session is None or reason is not None or self.control.is_set():
                result["unstarted"] += remaining
                self._files([{"record": i, "status": "unstarted",
                              "message": "采集或下载保护已停止后续执行；已入库记录保留"}
                             for i in range(offset, len(self.items))])
                incomplete = True
                break
            batch = self.items[offset:offset + 500]
            try:
                from toolbox.download_ops import download_trusted_items
                # The coordinator remains a participant until every transfer
                # returns. Pausing cannot prematurely report an in-flight media
                # batch as fully quiescent; effects block at media checkpoints.
                with self.control.participant():
                    self._checkpoint()
                    observed = download_trusted_items(
                        batch, quality_label=self.options["quality"],
                        threads=self.options["threads"], session=self.session,
                        log=log, on_progress=on_progress)
                result["batches"] += 1
                for name in ("downloaded", "skipped", "failed", "unsupported",
                             "cancelled_files", "unstarted", "published_unverified"):
                    result[name] += observed[name]
                self._files(observed["files"], offset)
                limited = limited or observed.get("limited") is True
                cancelled = cancelled or observed.get("cancelled") is True
                incomplete = incomplete or observed.get("complete") is not True
            except Exception:
                # An exception may follow publication. Never label the affected
                # batch as untouched or replay it, and never undo persistence.
                result["unknown_records"] += len(batch)
                self._files([{"record": offset+i, "status": "unknown",
                              "message": "下载回执未确认，请核对服务端文件；不会自动重试"}
                             for i in range(len(batch))])
                incomplete = True
                try:
                    self.session.budget.stop("checkpoint", "下载回执未确认，剩余操作停止")
                except Exception:
                    pass
        reason = self.session.budget.reason if self.session is not None else None
        limited = limited or bool(reason and reason[0] in ("timeout", "budget", "checkpoint"))
        cancelled = cancelled or bool(reason and reason[0] == "cancelled")
        if self.control.is_set():
            limited = limited or self.control.snapshot()["limited"]
            cancelled = cancelled or not self.control.snapshot()["limited"]
        cancelled = cancelled and not limited
        result.update(complete=not (incomplete or limited or cancelled),
                      cancelled=cancelled, limited=limited,
                      status="limited" if limited else "cancelled" if cancelled else
                             "partial" if incomplete else "done",
                      bytes_received=self.session.budget.received if self.session else 0,
                      requests=self.session.budget.requests if self.session else 0)
        result["summary"] = (f"自动下载：已下载 {result['downloaded']}，保留已有 {result['skipped']}，"
                             f"失败 {result['failed']}，不支持 {result['unsupported']}，"
                             f"未开始 {result['unstarted']}，待核对 {result['published_unverified'] + result['unknown_records']}"
                             + ("；已取消" if cancelled else "；达到安全预算或保护边界" if limited else ""))
        return result


def run_collection(request, *, log=None, on_progress=None, is_cancelled=None, control=None):
    from toolbox.account_collection import collect_accounts
    from toolbox import collected_store
    from toolbox.dedup import collect_key

    if type(request) is not CollectionRequest:
        raise ValueError("缺少已核验的采集请求")
    validated = prepare_collection(request.options)
    if request.accounts != validated.accounts or request.options != validated.options:
        raise ValueError("采集账号或分组已变化，请刷新后重新提交")
    control = control or CollectionControl(is_cancelled)
    control.start()
    automatic = _AutomaticDownload(request.options, control)
    logs = deque(maxlen=300)
    events = {"limited": False, "completed": 0, "failed": 0}

    def event(value):
        kind = value.get("type")
        if kind == "log":
            text = clean_message(value.get("text"))
            logs.append(text)
            if log is not None:
                log(text)
        elif kind == "progress":
            done, total = value.get("done"), value.get("total")
            if on_progress is not None and type(done) is int and type(total) is int:
                on_progress(done, total, clean_message(value.get("label")))
        elif kind == "limited":
            events["limited"] = True
        elif kind == "account":
            events["completed"] += value.get("status") == "done"
            events["failed"] += value.get("status") == "error"

    def persist(posts, incremental):
        # Resolve all publication identities on the server. Browser-supplied posts,
        # output paths or media URLs never enter this API. Verify the actual store
        # read-back before treating a batch as safely persisted.
        keys = [collect_key(item) for item in posts]
        if any(type(key) is not str or not key or len(key) > 2048 for key in keys):
            raise ValueError("采集条目缺少稳定身份")
        added = collected_store.ingest_items(posts, incremental=incremental)
        stored = collected_store.read_by_keys(keys, include_raw=request.options["auto_download"])
        if any(key not in stored for key in keys):
            raise ValueError("采集写入未通过回读核验；请先核对采集结果")
        for post, key in zip(posts, keys):
            if (getattr(stored[key], "platform", None) != getattr(post, "platform", None)
                    or collect_key(stored[key]) != key):
                raise ValueError("采集写入身份核验失败；请先核对采集结果")
        automatic.remember(stored, keys)
        return f"已入库并核对 {len(posts)} 条", added if incremental else len(posts)

    try:
        options = request.options
        total, _, posts = collect_accounts(
            request.accounts, options["count"], rate_count=options["rate_count"],
            rate_interval=options["rate_interval"], incremental=options["incremental"],
            date_start=options["date_start"], date_end=options["date_end"],
            on_event=event, cancel_event=control, checkpoint=control.checkpoint,
            execution_scope=control.participant, max_items=MAX_ITEMS,
            max_seconds=MAX_SECONDS, persist_batch=persist)
        collection_limited = events["limited"] or control.snapshot()["limited"]
        collection_cancelled = control.is_set() and not collection_limited
        failed = events["failed"]
        download = automatic.execute(
            log=lambda text: event({"type": "log", "text": text}), on_progress=on_progress)
        limited = collection_limited or control.snapshot()["limited"] or download.get("limited", False)
        cancelled = (control.is_set() and not limited) or download.get("cancelled", False)
        download_incomplete = download["enabled"] and not download["complete"]
        status = ("limited" if limited else "cancelled" if cancelled else
                  "partial" if failed or download_incomplete else "done")
        return _public({"ok": status == "done", "status": status,
                        "cancelled": cancelled, "limited": limited,
                        "complete": status == "done", "accounts": len(request.accounts),
                        "requested_count": options["count"],
                        "platform_exhaustion_verified": False,
                        "resumable": False, "restartable": True,
                        "completed_accounts": events["completed"], "failed_accounts": failed,
                        "items": total, "logs": list(logs),
                        "collection": {"complete": not (collection_limited or collection_cancelled or failed),
                                       "cancelled": collection_cancelled,
                                       "limited": collection_limited, "items": total},
                        "auto_download": download,
                        "summary": (f"本次已入库并核对 {total} 条" +
                                    ("；达到安全预算，结果可能不完整；可重新采集但仍受同一上限（不是断点续传）" if limited
                                     else "；已取消，剩余账号跳过" if cancelled
                                     else f"；{failed} 个账号失败" if failed else
                                     "；本批完成，按平台现有分页能力返回，不保证账号历史完整" if options["count"] == 0
                                     else "；采集完成")
                                    + ("；" + download["summary"] if download["enabled"] else ""))})
    finally:
        control.finish()


def collect(payload, log=None, on_progress=None, is_cancelled=None):
    return run_collection(prepare_collection(payload), log=log, on_progress=on_progress,
                          is_cancelled=is_cancelled)


def save_settings(payload):
    from toolbox.config_manager import save_collection_config_settings
    payload = _payload(payload, frozenset({"incremental", "auto_download", "date_start", "date_end"}))
    if not payload:
        raise ValueError("没有待保存的采集设置")
    for name in ("incremental", "auto_download"):
        if name in payload:
            _boolean(payload[name], name)
    # Missing fields are merged from the current document while the owner holds
    # its native transaction lock, never from an earlier whole-config snapshot.
    _dates(payload.get("date_start", ""), payload.get("date_end", ""))
    try:
        observed = save_collection_config_settings(dict(payload))
        fields = {"incremental", "auto_download", "date_start", "date_end"}
        if type(observed) is not dict or set(observed) != fields:
            raise ValueError
        _boolean(observed["incremental"], "incremental")
        _boolean(observed["auto_download"], "auto_download")
        _dates(observed["date_start"], observed["date_end"])
        if any(observed[key] != value for key, value in payload.items()):
            raise ValueError
    except Exception:
        # A failed acknowledgement can follow a committed native write. The
        # caller keeps the form and refreshes; this use case never replays it.
        raise ValueError("采集设置保存未确认；请刷新核对后再决定是否重试") from None
    return _public(dict(observed, ok=True))


def collection_view(view):
    if type(view) is not dict:
        raise ValueError("采集概览不可用")
    manager = _manager()
    groups = manager.get_groups()
    if type(groups) is not dict or len(groups) > 10:
        raise ValueError("采集分组不可用")
    accounts = manager.load_accounts()
    by_url = {a.url: a for a in accounts if getattr(a, "url", "")}
    result = dict(view)
    result["accounts"] = [dict(row, group_ids=list(getattr(by_url.get(row.get("url")), "group_ids", [])))
                           for row in view.get("accounts", [])]
    result["groups"] = [{"id": _group_id(gid), "name": clean_message(name)}
                         for gid, name in groups.items() if type(name) is str]
    result["capabilities"] = capabilities()
    return _public(result)
