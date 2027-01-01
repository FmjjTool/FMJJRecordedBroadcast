"""上传前的「同步前刷新」。

两种刷新范围：
1. `run_target(doc_key, tab_id)`：按当前上传目标定向刷新，只重新拉取目标文档的
   目标子表，不采集信息获取 / 网媒账号，也不触碰其它文档或子表；
2. `run()`：历史全量刷新（信息获取 + 网媒账号追踪 + 全部腾讯文档表格快照），
   仅保留给需要全量清洁的旧调用，不再作为常规上传的前置步骤。

资产页的官方动态作品上传不调用本模块：它在点击「上传选中 / 上传到腾讯文档」时
直接实时读取目标表的字段与记录完成对比和去重，然后上传。

上传成功或超过有效期后记录作废，下次上传必须重新刷新，不允许拿旧快照比对。
例外：用户开启「跳过同步前刷新」（config.json 的 tcdoc_skip_sync_refresh）后，
上传门禁直接放行，用当前本地数据推送；写回仍只新增，不绕过白名单。

状态落在 config/sync_refresh.json：
{ts, ts_epoch, mode: "target"|"full"|"invalid", scope: {doc_key, tab_id}, steps:{...}}。
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

STALE_MINUTES = 60          # 刷新记录有效期：超过就得重刷
STATE_FILE = "sync_refresh.json"
STEP_LABELS = {"info": "信息获取", "tracker": "网媒账号追踪", "tcdoc": "拉取腾讯文档"}
SKIP_CONFIG_KEY = "tcdoc_skip_sync_refresh"   # 跳过同步前刷新（config.json convert 段）


# ==================== 跳过同步前刷新 ====================

def bypass_enabled() -> bool:
    """跳过同步前刷新是否开启：开启后上传不再要求先「同步前刷新」。"""
    from toolbox.config_manager import load_convert_config_readonly
    try:
        return bool(load_convert_config_readonly().get(SKIP_CONFIG_KEY, False))
    except Exception:  # noqa: BLE001 - 配置读不到按关闭处理，保持原有门禁
        return False


def set_bypass(enabled: bool) -> None:
    from toolbox.config_manager import load_convert_config, save_convert_config
    cfg = load_convert_config()
    cfg[SKIP_CONFIG_KEY] = bool(enabled)
    save_convert_config(cfg)


def upload_allowed(doc_key: str = "", tab_id: str = "",
                   *, allow_live: bool = False) -> tuple[bool, str]:
    """上传门禁：跳过同步前刷新直接放行，否则要求当前目标刚刷新过。

    allow_live 只供已通过官方 OpenAPI 实时读取目标行的专用回填使用，不接受
    以实时校验记录代替整表同步刷新后放行其它上传入口。
    """
    if bypass_enabled():
        return True, "已跳过同步前刷新，上传仍须实时校对"
    return is_fresh(doc_key, tab_id, allow_live=allow_live)


def mark_live_verified(doc_key: str, tab_id: str,
                       message: str = "官方接口实时读取校验通过") -> None:
    """登记一次官方接口实时读取校验，仅作为实时回填专用凭证。

    不拉取也不更新本地表格快照；普通上传入口默认不接受这种凭证。
    """
    doc_key, tab_id = str(doc_key or "").strip(), str(tab_id or "").strip()
    if not doc_key or not tab_id:
        raise ValueError("实时校验目标为空")
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _save_state({
        "ts": ts, "ts_epoch": time.time(), "mode": "target",
        "scope": {"doc_key": doc_key, "tab_id": tab_id},
        "steps": {"tcdoc": {"ok": True, "live": True, "msg": str(message or "")[:160]}},
    })


# ==================== 状态文件 ====================

def _state_path() -> Path:
    from toolbox.config_manager import get_config_dir_readonly
    return get_config_dir_readonly() / STATE_FILE


def load_state() -> dict:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(state: dict) -> None:
    path = _state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    except OSError:
        pass


def _step_ok(state: dict, key: str) -> bool:
    steps = state.get("steps") or {}
    return bool((steps.get(key) or {}).get("ok"))


def _age_message(state: dict, prefix: str = "") -> tuple[bool, str]:
    age_min = (time.time() - float(state.get("ts_epoch") or 0)) / 60
    if age_min > STALE_MINUTES:
        return False, (f"{prefix}上次刷新是 {state.get('ts') or '未知时间'}，"
                       f"已超过 {STALE_MINUTES} 分钟，请重新刷新后再上传")
    return True, f"{prefix}数据已于 {state.get('ts')} 刷新（{age_min:.0f} 分钟前）"


def is_fresh(doc_key: str = "", tab_id: str = "",
             *, allow_live: bool = False) -> tuple[bool, str]:
    """当前数据是否可以直接用于上传，返回 (是否新鲜, 给用户看的说明)。

    传入 doc_key + tab_id 时只接受覆盖该目标的刷新记录：定向刷新必须指向同一张表，
    历史全量刷新也可以覆盖任意表。不传目标时只接受历史全量刷新，避免一张表的定向
    刷新顺带放行其它写入入口。普通入口不接受只做了实时读取校验的凭证。
    """
    state = load_state()
    if not state:
        return False, "尚未执行「同步前刷新」：请先按当前目标刷新腾讯文档"
    doc_key, tab_id = str(doc_key or ""), str(tab_id or "")
    scope = state.get("scope") if isinstance(state.get("scope"), dict) else {}
    targeted = bool(doc_key and tab_id and scope.get("doc_key") == doc_key
                    and scope.get("tab_id") == tab_id)
    mode = str(state.get("mode") or "full")
    if mode == "target":
        if not targeted:
            return False, "上次只刷新了另一张表，请先对当前目标执行「同步前刷新」"
        if not _step_ok(state, "tcdoc"):
            return False, "上次刷新未完成（拉取腾讯文档失败），请重新刷新"
        step = (state.get("steps") or {}).get("tcdoc") or {}
        if isinstance(step, dict) and step.get("live") and not allow_live:
            return False, "当前只有实时读取校验记录，未执行整表同步刷新"
        return _age_message(state, "当前表")
    missing = [label for key, label in STEP_LABELS.items() if not _step_ok(state, key)]
    if missing:
        return False, f"上次刷新未完成（{'、'.join(missing)}失败），请重新刷新"
    return _age_message(state)


def invalidate(reason: str = "上传完成") -> None:
    """作废当前刷新记录：上传后必须重新刷新才能再次上传。"""
    _save_state({"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 "ts_epoch": time.time(), "mode": "invalid",
                 "steps": {key: {"ok": False, "msg": reason} for key in STEP_LABELS}})


# ==================== 刷新步骤 ====================

def _refresh_info(emit) -> tuple[bool, str]:
    """信息获取：采集已配置账号的最新作品并入库（增量）。"""
    from accounts_manager import load_accounts
    from toolbox.account_collection import collect_accounts
    from toolbox.collected_store import ingest_items

    accounts = [a for a in load_accounts() if getattr(a, "url", "")]
    if not accounts:
        return True, "未配置账号，跳过"

    def persist(posts, incremental):
        ingest_items(posts, incremental=True)
        return "", {}

    def on_event(event):
        if event.get("type") == "progress":
            emit(f"信息获取：{event.get('done', 0)}/{event.get('total', 0)} 个账号")

    total, _log, _posts = collect_accounts(
        accounts, 10, incremental=True, on_event=on_event, persist_batch=persist)
    return True, f"{len(accounts)} 个账号 / {total} 条内容"


def _refresh_tracker(emit) -> tuple[bool, str]:
    """网媒账号追踪：指标 + 抖音直播历史（与定时任务同一条链路）。"""
    from toolbox import account_tracker_job

    ok, total = account_tracker_job.collect_tracker_all(
        on_message=lambda msg: emit(f"账号追踪：{msg[:60]}"))
    if total == 0:
        return True, "未配置账号，跳过"
    return ok == total, f"成功 {ok}/{total} 个账号"


def _target_doc(doc_key: str) -> dict | None:
    from toolbox.tcdoc import config as tcdoc_cfg

    key = str(doc_key or "").strip()
    return next((dict(doc) for doc in tcdoc_cfg.load_docs()
                 if str(doc.get("key") or "") == key), None)


def _refresh_tcdoc_target(doc_key: str, tab_id: str, tab_name: str, emit) -> tuple[bool, str]:
    """只拉目标文档的目标子表；不导出整篇 Excel、不更新文档版本号。"""
    from toolbox.tcdoc import job

    doc = _target_doc(doc_key)
    if doc is None:
        return False, "目标文档不在腾讯文档清单中"
    label = str(tab_name or tab_id)
    emit(f"拉取腾讯文档：{doc.get('name') or doc_key} · {label}…")
    results = job.sync_tables([doc], tab_ids=[tab_id], light=True)
    if not results:
        return False, "没有返回同步结果"
    item = results[0]
    if not item.get("ok") or item.get("tables_error"):
        return False, str(item.get("error") or item.get("tables_error") or "同步失败")[:120]
    return True, f"{label} 已刷新"


def _refresh_tcdoc(emit) -> tuple[bool, str]:
    """历史全量刷新：全部腾讯文档表格快照（不含浏览量指标）。"""
    from toolbox.tcdoc import job

    emit("拉取腾讯文档：同步表格快照…")
    results = job.sync_tables()
    ok_n = sum(1 for item in results if item.get("ok"))
    return ok_n == len(results), f"{ok_n}/{len(results)} 篇文档"


# ==================== 入口 ====================

def _finish(state: dict, steps: dict, *, scope_label: str = "") -> dict:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    state.update({"ts": ts, "ts_epoch": time.time(), "steps": steps})
    _save_state(state)
    try:
        from toolbox.tcdoc import job
        job.log("同步前刷新：" + "；".join(
            f"{STEP_LABELS.get(k, k)}={'成功' if v['ok'] else '失败'}({v['msg']})"
            for k, v in steps.items()))
    except Exception:  # noqa: BLE001 - 日志失败不影响刷新结果
        pass
    all_ok = bool(steps) and all(v["ok"] for v in steps.values())
    if all_ok:
        message = f"{scope_label}刷新完成，可以上传" if scope_label else "刷新完成，可以上传"
    else:
        failed = next((STEP_LABELS.get(k, k) for k, v in steps.items() if not v["ok"]),
                      "未知步骤")
        message = f"{failed}失败，上传已锁定，请重试"
    return {"ok": all_ok, "steps": steps, "ts": ts, "message": message}


def run_target(doc_key: str, tab_id: str, tab_name: str = "", on_status=None) -> dict:
    """按当前上传目标刷新：只拉目标文档的目标子表，不采集信息获取 / 网媒账号。"""
    emit = on_status or (lambda _text: None)
    doc_key, tab_id = str(doc_key or "").strip(), str(tab_id or "").strip()
    if not doc_key or not tab_id:
        return {"ok": False, "steps": {}, "ts": "", "message": "未指定要刷新的表格"}
    label = "拉取腾讯文档"
    emit(f"刷新：{label}…")
    try:
        ok, msg = _refresh_tcdoc_target(doc_key, tab_id, tab_name, emit)
    except Exception as exc:  # noqa: BLE001 - 单步失败即停，避免脏数据
        ok, msg = False, f"{type(exc).__name__}: {str(exc)[:120]}"
    steps = {"tcdoc": {"ok": bool(ok), "msg": msg}}
    return _finish({"mode": "target", "scope": {"doc_key": doc_key, "tab_id": tab_id}},
                   steps, scope_label=str(tab_name or tab_id) + " ")


def run(on_status=None) -> dict:
    """执行历史全量刷新（阻塞，调用方放后台线程）。返回 {ok, steps, ts, message}。"""
    emit = on_status or (lambda _text: None)
    steps: dict = {}
    for key, fn in (("info", _refresh_info), ("tracker", _refresh_tracker),
                    ("tcdoc", _refresh_tcdoc)):
        label = STEP_LABELS[key]
        emit(f"刷新：{label}…")
        try:
            ok, msg = fn(emit)
        except Exception as exc:  # noqa: BLE001 - 单步失败即停，避免脏数据
            ok, msg = False, f"{type(exc).__name__}: {str(exc)[:120]}"
        steps[key] = {"ok": bool(ok), "msg": msg}
        if not ok:
            break
    return _finish({"mode": "full"}, steps)