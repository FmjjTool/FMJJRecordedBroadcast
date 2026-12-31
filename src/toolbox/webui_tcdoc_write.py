"""腾讯文档 WebUI 写回用例（L3）：白名单两表只读预览 + 单条新增。

范围硬编码为《封茗囧菌数据汇总库》的「官方动态」（ss_h2uh2s）与
「直播记录」（ss_1xgstm），只允许各新增 1 条；不提供批量、修改、删除、
新建下拉选项或图片评论生成。写入前要求「同步前刷新」门禁（或桌面端
跳过同步前刷新），写后读回校验并记录推送历史；并发写入由 import_pending
的共用写锁拦截。本模块 Qt-free，只调用既有 L3/L4 用例。
"""

from __future__ import annotations

from toolbox import sync_refresh, webui_tcdoc_bridge as reviewed
from toolbox.tcdoc import bridge, tables
from toolbox.tcdoc import import_pending as pending
from toolbox.tcdoc.import_local import (ImportErrorDetail,
                                        LocalImportClient, ManagedAuth,
                                        validate_target)

DOC_NAME = "封茗囧菌数据汇总库"
TARGETS = {
    "official": {
        "name": "官方动态",
        "doc_key": "DRnd3bkhkQUR1aEJr",
        "tab_id": "ss_h2uh2s",
        "profile": "posts",
    },
    "live": {
        "name": "直播记录",
        "doc_key": "DRnd3bkhkQUR1aEJr",
        "tab_id": "ss_1xgstm",
        "profile": "lives",
    },
}
DEFAULT_DAYS = 30


class TcdocWriteCancelled(Exception):
    """写入任务在开始前被取消。"""


def status() -> dict:
    """写回入口状态：固定目标、刷新门禁与范围说明。"""
    return {
        "doc_name": DOC_NAME,
        "targets": [
            {"key": key, "name": item["name"], "tab_id": item["tab_id"], "refresh": reviewed.refresh_state(item)}
            for key, item in TARGETS.items()
        ],
        "refresh": reviewed.refresh_state(TARGETS["official"]),
        "bypass": bool(sync_refresh.bypass_enabled()),
        "note": "只允许向「官方动态」「直播记录」各新增单条记录；"
                "写入前需数据刚刷新过（或在桌面端开启跳过同步前刷新），"
                "写入后读回校验并记录推送历史，不提供修改 / 删除 / 批量。",
    }


def preview(tab: str, days: int = DEFAULT_DAYS, limit: int = 100) -> dict:
    """只读预览待写记录（白名单两表），不发送任何写请求。"""
    target = _target(tab)
    days = _days(days)
    limit = max(1, min(int(limit or 100), 500))
    allowed, message = sync_refresh.upload_allowed(target["doc_key"], target["tab_id"])
    if target["profile"] == "lives":
        result = bridge.build_live_pending(days=days)
        rows = list(result.get("rows") or [])
        items = [_live_item(row) for row in rows[:limit]]
        stats = result.get("stats") or {}
    else:
        result = bridge.build_pending(target["doc_key"], target["tab_id"],
                                      days=days)
        rows = list(result.get("rows") or [])
        items = [_post_item(row) for row in rows[:limit]]
        stats = result.get("stats") or {}
    return {
        "tab": tab,
        "name": target["name"],
        "doc_name": DOC_NAME,
        "tab_id": target["tab_id"],
        "days": days,
        "rows": items,
        "total": len(rows),
        "truncated": len(rows) > limit,
        "stats": {
            "pending": int(stats.get("pending") or 0),
            "duplicates": int(stats.get("duplicates") or 0),
            "remote_rows": int(stats.get("remote_rows") or 0),
            "with_images": int(stats.get("with_images") or 0),
            "image_count": int(stats.get("image_count") or 0),
            "since": str(stats.get("since") or ""),
        },
        "refresh": {"allowed": bool(allowed), "message": str(message)},
        "note": "只读预览：不会写入腾讯文档；每条记录单独确认后才会新增 1 条。",
    }


def ensure_uploadable(tab: str) -> dict:
    """提交写回任务前的同步校验：目标白名单与刷新门禁。

    在请求线程执行，确保门禁不通过时直接返回 400，而不是先建任务再失败。
    """
    target = _target(tab)
    try:
        validate_target(target["doc_key"], target["tab_id"])
    except ImportErrorDetail as exc:
        raise ValueError(str(exc)) from exc
    allowed, message = sync_refresh.upload_allowed(target["doc_key"], target["tab_id"])
    if not allowed:
        raise ValueError(
            f"当前数据未刷新，暂不允许写入：{message}。"
            "请先在桌面端完成「同步前刷新」，或在桌面端开启跳过同步前刷新。")
    return target


def _scope(target, key, days):
    if not isinstance(key, str) or not key.strip() or key.startswith('row:'):
        raise ValueError('请选择有唯一身份的记录')
    return reviewed._request_scope(target, {'days': _days(days), 'keys': [key]}, single=True)


def prepare_upload(tab, key, days=DEFAULT_DAYS):
    target = ensure_uploadable(tab)
    scope = _scope(target, key, days)
    if target['profile'] == 'lives':
        result = bridge.build_live_pending(days=scope['days'])
        records = reviewed._pick(result.get('rows') or [], 'lives', [key])
    else:
        result = bridge.build_pending(target['doc_key'], target['tab_id'], days=scope['days'])
        rows = [r for r in result.get('rows') or [] if _post_key(r) == key]
        if len(rows) != 1:
            raise ValueError('待写记录已变化或不唯一，请重新预览')
        records = reviewed._records(rows, scope['days'])
    return reviewed._stage(target, records, scope, _client(target))


def upload_single(tab: str, key: str, confirmed: bool = False,
                  days: int = DEFAULT_DAYS, on_progress=None,
                  is_cancelled=None, *, preview_id='') -> dict:
    if confirmed is not True or not preview_id:
        raise ValueError('请先校对并确认本次写入')
    target = ensure_uploadable(tab)
    try:
        return reviewed._commit(target, _scope(target, key, days), preview_id,
                                {}, _client, on_progress, is_cancelled)
    except reviewed.BridgeCancelled as exc:
        raise TcdocWriteCancelled(str(exc)) from None


def _post_item(row: dict) -> dict:
    link = _row_link(row.get("作品链接") or row.get("动态链接(b站)"))
    return {
        "key": _post_key(row),
        "title": str(row.get("作品标题") or ""),
        "time": str(row.get("发布时间") or ""),
        "account": str(row.get("发布账号") or ""),
        "platform": str(row.get("发布平台") or ""),
        "link": link,
        "images": len(row.get("_images") or []),
        "flag": "",
    }


def _live_item(row: dict) -> dict:
    _label, url = tables.split_link(row.get("直播链接1"))
    flag = str(row.get("_dup") or "")
    if not flag and row.get("_needs_review"):
        flag = "需人工确认"
    return {
        "key": pending.live_key(row),
        "title": str(row.get("直播标题") or ""),
        "time": str(row.get("开始时间") or ""),
        "account": str(row.get("直播账户") or ""),
        "platform": str(row.get("直播平台") or ""),
        "link": str(url or ""),
        "images": 0,
        "flag": flag,
    }


def _post_key(row: dict) -> str:
    link = _row_link(row.get("作品链接") or row.get("动态链接(b站)"))
    return pending.link_key(link) or ""


def _row_link(value) -> str:
    _label, url = tables.split_link(value)
    return str(url or "")


def _target(tab: str) -> dict:
    key = str(tab or "")
    target = TARGETS.get(key)
    if target is None:
        raise ValueError("写回目标只支持「官方动态」或「直播记录」")
    return target


def _days(days) -> int:
    try:
        value = int(days or DEFAULT_DAYS)
    except (TypeError, ValueError):
        value = DEFAULT_DAYS
    return max(1, min(value, 3650))


def _client(target: dict) -> LocalImportClient:
    if not _read_cookie():
        raise ValueError("尚未登录，无法写入；请先在桌面端完成登录后重试")
    return LocalImportClient(ManagedAuth(_read_cookie), target["doc_key"],
                             target["tab_id"])


def _read_cookie() -> str:
    import auth as auth_module
    return auth_module.get_cookie("tcdoc_openapi") or ""


def _check_cancelled(is_cancelled) -> None:
    if is_cancelled and is_cancelled():
        raise TcdocWriteCancelled("任务已取消")


def _progress(on_progress, done, total, text) -> None:
    if on_progress:
        on_progress(done, total, text)
