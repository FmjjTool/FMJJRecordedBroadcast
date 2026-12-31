"""腾讯文档「中间层同步」WebUI 用例（L3）：本地比对预览、TSV 与白名单批量新增。

只读比对：`bridge.build_pending` / `build_live_pending` / `build_song_pending` /
`build_event_pending` / `build_merch_pending` 全部读本地快照与本地采集数据，不联网。

写回：仅允许《封茗囧菌数据汇总库》的「官方动态」（ss_h2uh2s）与「直播记录」
（ss_1xgstm）批量新增，且必须满足刷新门禁（或桌面端跳过同步前刷新）、带二次确认；
写入走与桌面端相同的业务校对和逐条读回流程，记录推送历史。
完整歌曲 / 线下活动 / 周边图鉴在网页端只读预览（仅新增授权未覆盖到 Web）。

「同步前刷新」按所选文档和工作表定向执行。
本模块 Qt-free，只依赖 L3/L4 用例。
"""

from __future__ import annotations

import secrets
from copy import deepcopy

from toolbox import sync_refresh
from toolbox.tcdoc.proofreading import dispatch
from toolbox.tcdoc import bridge, tables
from toolbox.tcdoc import import_pending as pending
from toolbox.tcdoc.import_local import (ImportErrorDetail, LocalImage,
                                        LocalImportClient, ManagedAuth,
                                        validate_target)

DOC_NAME = "封茗囧菌数据汇总库"
MAX_UPLOAD = 50
DAYS_OPTIONS = (("近 7 天", 7), ("近 30 天", 30), ("近 90 天", 90),
                ("近 1 年", 365))
LIVE_DUP_MODES = (("重复：跳过", "skip"), ("重复：只填空", "fill"),
                  ("重复：覆盖自动字段", "overwrite"))
# 网页端允许批量新增的两张表（与 webui_tcdoc_write 的单条写回白名单一致）
APPEND_TARGETS = {
    ("DRnd3bkhkQUR1aEJr", "ss_h2uh2s"): "official",
    ("DRnd3bkhkQUR1aEJr", "ss_1xgstm"): "live",
}


class BridgeCancelled(Exception):
    """上传任务在开始前被取消。"""


def _write_mode(target: dict) -> str:
    if (target["doc_key"], target["tab_id"]) in APPEND_TARGETS:
        return "append"
    return "read_only"


def manual_schema(payload: dict) -> dict:
    """手动录入仅生成 TSV。"""
    from toolbox.tcdoc import manual_entry

    target = _find_target(payload.get("doc_key"), payload.get("tab_id"))
    return {
        "doc_key": target["doc_key"],
        "tab_id": target["tab_id"],
        "tab_name": target.get("tab_name") or "",
        "profile": target.get("profile") or "posts",
        "playlist_allowed": False,
        "fields": [{"name": shown, "internal": internal}
                   for shown, internal in manual_entry.field_pairs(target)],
    }


def manual_tsv(payload: dict) -> dict:
    """手动新增一行的可复制 TSV；不落盘、不加入上传清单、不请求腾讯文档。"""
    from toolbox.tcdoc import manual_entry

    target = _find_target(payload.get("doc_key"), payload.get("tab_id"))
    values = payload.get("values")
    if not isinstance(values, dict):
        raise ValueError("录入内容格式错误")
    row = manual_entry.build_row(target, values)
    pairs = manual_entry.field_pairs(target)
    table_columns = [str(column.get("name") or "")
                     for column in target.get("columns") or []]
    return {
        "tsv": bridge.to_tsv(
            [row], columns=[internal for _shown, internal in pairs],
            doc_key=target["doc_key"], tab_id=target["tab_id"],
            table_columns=table_columns),
        "columns": table_columns,
        "total": 1,
    }


def _playlist_target(payload: dict) -> dict:
    from toolbox.tcdoc import event_playlist

    target = _find_target(payload.get("doc_key"), payload.get("tab_id"))
    if (target["doc_key"], target["tab_id"]) != (
            event_playlist.EVENT_DOC, event_playlist.EVENT_TAB):
        raise ValueError("只有「封茗囧菌数据汇总库 / 线下活动」支持补充活动歌单")
    return target


def event_list(payload: dict) -> dict:
    """线下活动清单（来自本地快照），供手动录入的「补充已有活动歌单」使用。"""
    from music import playlist_service

    _playlist_target(payload)
    events = []
    for event in playlist_service.load_offline_events():
        events.append({
            "row_no": event.get("row_no"),
            "name": event.get("name") or "",
            "date": event.get("date") or "",
            "city": event.get("city") or "",
            "song_count": event.get("song_count") or 0,
        })
    return {"events": events, "total": len(events)}


def write_event_playlist(payload: dict) -> dict:
    """旧网页接口保持拒绝，成功建单后的专用回填由歌单制作处理。"""
    raise ValueError('手工补充歌单未开放，请在歌单制作成功后回填所选活动')


def refresh_state(target):
    if not target:
        return {'allowed': False, 'message': '请先选择本次同步的目标表'}
    allowed, message = sync_refresh.upload_allowed(target['doc_key'], target['tab_id'])
    return {'allowed': bool(allowed), 'message': str(message)}


def overview() -> dict:
    """中间层概览：按文档勾选范围过滤目标，共用桌面的只读快照。"""
    targets = []
    for item in bridge.list_targets():
        targets.append({
            "doc_key": item["doc_key"],
            "doc_name": item.get("doc_name") or "",
            "doc_url": item.get("doc_url") or "",
            "tab_id": item["tab_id"],
            "tab_name": item.get("tab_name") or "",
            "profile": item.get("profile") or "posts",
            "n_rows": int(item.get("n_rows") or 0),
            "columns": len(item.get("columns") or []),
            "write_mode": _write_mode(item), "refresh": refresh_state(item),
        })
    return {
        "doc_name": DOC_NAME,
        "targets": targets,
        "days": [{"label": label, "value": value} for label, value in DAYS_OPTIONS],
        "dup_modes": [{"label": label, "value": value}
                      for label, value in LIVE_DUP_MODES],
        "refresh": targets[0]["refresh"] if targets else refresh_state(None),
        "bypass": bool(sync_refresh.bypass_enabled()),
        "max_upload": MAX_UPLOAD,
        "note": ("比对只读本地快照与本地采集数据；批量上传只限「官方动态」「直播记录」"
                 "两表且仅新增，需要先「同步前刷新」（或桌面端开启跳过同步前刷新）。"),
    }


def preview(payload: dict, on_progress=None, is_cancelled=None) -> dict:
    """按表 / 时间范围 / 账号比对，返回待同步行与 TSV（不写入任何数据）。"""
    _check_cancelled(is_cancelled)
    target = _find_target(payload.get("doc_key"), payload.get("tab_id"),
                          check=lambda: _check_cancelled(is_cancelled))
    _check_cancelled(is_cancelled)
    days = _days(payload.get("days"))
    profile = target["profile"]
    accounts = _accounts(payload.get("accounts"))
    dup_mode = str(payload.get("dup_mode") or "skip")
    if dup_mode not in {value for _label, value in LIVE_DUP_MODES}:
        dup_mode = "skip"
    _progress(on_progress, 0.2, 1, "正在比对本地数据与表格快照")
    _check_cancelled(is_cancelled)
    if profile == "fragments":
        columns = [str(col.get("name") or "") for col in target.get("columns") or []
                   if str(col.get("name") or "")]
        result = bridge.build_fragment_snapshot(target["doc_key"], target["tab_id"], columns)
    elif profile == "lives":
        result = bridge.build_live_pending(days=days, duplicate_mode=dup_mode)
    elif profile == "songs":
        result = bridge.build_song_pending()
    elif profile == "events":
        result = bridge.build_event_pending(days=days)
    elif profile == "merch":
        result = bridge.build_merch_pending(days=days)
    else:
        result = bridge.build_pending(target["doc_key"], target["tab_id"],
                                      days=days, accounts=accounts)
    _check_cancelled(is_cancelled)
    rows = list(result.get("rows") or [])
    existing = list(result.get("existing") or [])
    columns = list(result.get("columns") or [])
    items = ([] if profile == "fragments" else
             [_item(profile, row, index) for index, row in enumerate(rows)])
    tsv = ""
    try:
        tsv = (bridge.to_tsv(rows, columns) if profile == "fragments" else
               bridge.to_tsv(rows, columns, target["doc_key"], target["tab_id"]))
    except Exception:  # noqa: BLE001 - TSV 只是辅助，失败不影响预览
        tsv = ""
    allowed, message = sync_refresh.upload_allowed(target["doc_key"], target["tab_id"])
    write_mode = _write_mode(target)
    _progress(on_progress, 1, 1, "比对完成")
    return {
        "doc_key": target["doc_key"],
        "doc_name": target.get("doc_name") or DOC_NAME,
        "tab_id": target["tab_id"],
        "tab_name": target.get("tab_name") or "",
        "profile": profile,
        "days": days,
        "dup_mode": dup_mode,
        "columns": columns,
        "items": items,
        "snapshot_rows": ([[tables.link_text(str(
                            row.get(name) if row.get(name) is not None else ""))
                            for name in columns] for row in rows]
                          if profile == "fragments" else []),
        "total": len(rows),
        "existing": len(existing),
        "tsv": tsv,
        "stats": _stats(result.get("stats") or {}),
        "can_upload": write_mode == "append",
        "write_mode": write_mode,
        "refresh": {"allowed": bool(allowed), "message": str(message)},
        "note": (result["note"] if profile == "fragments" else
                 "只读比对：不写入腾讯文档。" if write_mode != "append"
                 else "只读比对：勾选后可在页面确认上传，仅新增、不修改已有行。"),
    }


def option_preview(payload: dict) -> dict:
    """按同一方案和实时判重结果计算选项，只读，不签发任何上传许可。"""
    target = _find_target(payload.get('doc_key'), payload.get('tab_id'))
    if target['profile'] != 'posts' or _write_mode(target) != 'append':
        return {'tab_name': target.get('tab_name') or '', 'tab_id': target['tab_id'],
                'columns': [], 'total': 0, 'note': '该表没有需要新建的下拉选项。'}
    _check_keys(payload)
    scope = _request_scope(target, payload)
    result = bridge.build_pending(scope['doc'], scope['tab'], days=scope['days'], accounts=scope['accounts'])
    picked = _pick(result.get('rows') or [], 'posts', scope['keys'])
    records = _records(picked, scope['days'])
    for record in records:
        record.update(_comment_images_prepared=True, _comment_images=[])
    client = _client(target)
    client.connect()
    _, preview = pending.prepare_upload(target, records, profile='posts', source='网页选项检查',
                                         client=client, preview_only=True)
    if preview['errors']:
        raise ValueError('。'.join(preview['errors'][:5]))
    created = preview['new_options']
    columns = [{"column": name, "values": values}
               for name, values in created.items() if values]
    return {
        "tab_name": target.get("tab_name") or "官方动态",
        "doc_name": DOC_NAME,
        "tab_id": target["tab_id"],
        "columns": columns,
        "total": sum(len(item["values"]) for item in columns),
        "note": "仅列出所选新增记录需要的新选项。提交时请再次核对具体值。",
    }


def refresh(payload=None, on_status=None) -> dict:
    """本页只刷新明确选择的目标表。"""
    if not payload:
        raise ValueError('请先选择要刷新的表格')
    target = _find_target(payload.get('doc_key'), payload.get('tab_id'))
    return sync_refresh.run_target(target['doc_key'], target['tab_id'], target.get('tab_name', ''),
                                   on_status=on_status or (lambda _text: None))


def ensure_uploadable(payload: dict, *, preparing=False) -> dict:
    if not preparing and (payload.get('confirmed') is not True or not payload.get('preview_id')):
        raise ValueError('请先核对本批校对结果并确认上传')
    target = _find_target(payload.get('doc_key'), payload.get('tab_id'))
    if _write_mode(target) != 'append':
        raise ValueError('该表在网页端只读')
    try:
        validate_target(target['doc_key'], target['tab_id'])
    except ImportErrorDetail as exc:
        raise ValueError(str(exc)) from None
    allowed, why = sync_refresh.upload_allowed(target['doc_key'], target['tab_id'])
    if not allowed:
        raise ValueError(why)
    _check_keys(payload)
    return target


def _check_keys(payload):
    keys = payload.get('keys')
    if (not isinstance(keys, list) or not 1 <= len(keys) <= MAX_UPLOAD or
            any(type(k) is not str or not k.strip() or k.startswith('row:') for k in keys)
            or len(set(keys)) != len(keys)):
        raise ValueError(f'请明确选择 1 至 {MAX_UPLOAD} 条不重复的有效记录')
    if payload.get('allow_new_options'):
        raise ValueError('请按本次校对结果逐项确认下拉选项')


def _request_scope(target, payload, *, single=False):
    return {'doc': target['doc_key'], 'tab': target['tab_id'], 'profile': target['profile'],
            'keys': list(payload['keys']), 'days': _days(payload.get('days')),
            'dup_mode': str(payload.get('dup_mode') or 'skip'),
            'accounts': _accounts(payload.get('accounts')), 'single': single}


def _pick(rows, profile, keys):
    found = {}
    for index, row in enumerate(rows):
        key = _row_key(profile, row, index)
        if key in keys:
            if key in found:
                raise ValueError('勾选的候选身份重复，请先核对来源')
            found[key] = row
    if set(keys) != set(found):
        raise ValueError('部分候选已变化或已同步，请重新比对')
    return [found[key] for key in keys]


def _records(rows, days):
    sources = bridge.collect_local_items(days)
    catalogue = pending.build_catalogue(pending.ROOT, sources)
    records, _missing = pending.records_from_rows(pending.ROOT, rows, catalogue)
    media = pending.ROOT / 'download/已获取数据'
    for record in records:
        record['_images'] = [LocalImage.inspect(pending.ROOT / path, media)
                             for path in record.get('images') or []]
    if len(records) != len(rows):
        raise ValueError('选中记录与本地候选不一致，请重新比对')
    return records


_WEB_REVIEWS = dispatch.PendingReviews(limit=12)


def _stage(target, records, scope, client):
    client.connect()
    source = 'WebUI 单条上传' if scope['single'] else 'WebUI 中间层上传'
    payload, preview = pending.prepare_upload(target, records, profile=scope['profile'],
                                               source=source, client=client)
    if preview['errors']:
        raise ValueError('请取消勾选有冲突的记录后重试。' + '。'.join(preview['errors'][:5]))
    if scope['single'] and preview['new_options']:
        raise ValueError('单条写回不允许新建选项，请在批量上传中核对新选项')
    scope = dict(scope, options=preview['new_options'])
    checked = dispatch.review(scope['doc'], scope['tab'], 'add', scope)
    token = secrets.token_urlsafe(24)
    _WEB_REVIEWS.remember(token, checked, (payload, preview))
    return {'preview_id': token, 'plan_name': preview['plan_name'],
            'tab_name': target.get('tab_name') or target.get('name') or target['tab_id'],
            'records': deepcopy(pending.describe_upload(payload, preview)),
            'new_options': deepcopy(preview['new_options'])}


def prepare_upload(payload):
    target = ensure_uploadable(payload, preparing=True)
    scope = _request_scope(target, payload)
    if scope['profile'] == 'lives':
        result = bridge.build_live_pending(days=scope['days'], duplicate_mode=scope['dup_mode'])
    else:
        result = bridge.build_pending(scope['doc'], scope['tab'], days=scope['days'], accounts=scope['accounts'])
    rows = _pick(result.get('rows') or [], scope['profile'], scope['keys'])
    records = rows if scope['profile'] == 'lives' else _records(rows, scope['days'])
    return _stage(target, records, scope, _client(target))


def _commit(target, scope, token, approved, client_factory, on_progress=None, is_cancelled=None):
    if not isinstance(token, str) or not token or not isinstance(approved, dict):
        raise ValueError('请先确认有效的校对结果与选项')
    _, (payload, preview) = _WEB_REVIEWS.take(token, dict(scope, options=approved))
    _check_cancelled(is_cancelled)
    client = client_factory(target)
    client.connect()
    ids = [a['source_id'] for a in preview['actions']]
    done = 0

    def emit(event):
        nonlocal done
        if event['phase'] == 'readback':
            done += int(event.get('verified', False))
            _progress(on_progress, done, len(ids), f'已核验 {done}/{len(ids)} 条')

    try:
        receipt = pending.run_proofread(payload, preview, ids, approved_options=approved,
                                         client=client, emit=emit, cancel=is_cancelled)
    except Exception as exc:
        partial = getattr(exc, 'receipt', {})
        if not partial.get('sent') and not partial.get('uploaded_images'):
            if isinstance(exc, InterruptedError):
                raise BridgeCancelled('本次上传已取消') from None
            raise
        receipt = partial
    added = receipt['added']
    verified = [a for a in added if a['verified']]
    skipped = len(receipt['skipped'])
    failed = max(receipt['sent'] - len(verified), int(receipt['unknown_record_outcome']))
    message = f'已核验 {len(verified)} 条，跳过 {skipped} 条，缺图 {receipt["missing_images"]} 张'
    if not receipt['verified']:
        message += '。结果未确认，已停止，请人工核对' if failed else '。已停止后续上传，请重新校对'
    return {'profile': target['profile'], 'tab': APPEND_TARGETS[(scope['doc'], scope['tab'])],
            'tab_name': target.get('tab_name') or target.get('name'), 'doc_name': DOC_NAME,
            'tab_id': scope['tab'], 'added': len(verified), 'updated': 0, 'skipped': skipped,
            'failed_verify': failed, 'duplicates': 0, 'missing_images': receipt['missing_images'],
            'verified': receipt['verified'], 'unknown_record_outcome': receipt['unknown_record_outcome'],
            'sent': receipt['sent'], 'cancelled': receipt['cancelled'], 'summary': message,
            'record_ids': [r['record_id'] for r in verified],
            'created_options': [{'column': name, 'values': values}
                                for name, values in receipt['created_options'].items()]}


def upload(payload: dict, on_progress=None, is_cancelled=None) -> dict:
    target = ensure_uploadable(payload)
    return _commit(target, _request_scope(target, payload), payload['preview_id'],
                   payload.get('approved_options', {}), _client, on_progress, is_cancelled)


def _item(profile: str, row: dict, index: int) -> dict:
    if profile == "lives":
        _label, url = tables.split_link(row.get("直播链接1"))
        flag = str(row.get("_dup") or "")
        if not flag and row.get("_needs_review"):
            flag = "需人工确认"
        return {"key": _row_key(profile, row, index),
                "title": str(row.get("直播标题") or ""),
                "time": str(row.get("开始时间") or ""),
                "account": str(row.get("直播账户") or ""),
                "platform": str(row.get("直播平台") or ""),
                "link": str(url or ""), "images": 0, "flag": flag}
    if profile == "songs":
        return {"key": _row_key(profile, row, index),
                "title": str(row.get("歌曲名称") or ""),
                "time": str(row.get("首发日期") or ""),
                "account": str(row.get("演唱者") or ""),
                "platform": "音乐", "link": "",
                "images": len(row.get("_images") or []), "flag": ""}
    if profile == "events":
        return {"key": _row_key(profile, row, index),
                "title": str(row.get("活动名称") or ""),
                "time": str(row.get("活动日期") or ""),
                "account": str(row.get("城市") or ""),
                "platform": "活动",
                "link": _link_text(row.get("购票链接 1") or row.get("购票链接1")),
                "images": len(row.get("_images") or []),
                "flag": str(row.get("_source") or "")}
    if profile == "merch":
        return {"key": _row_key(profile, row, index),
                "title": str(row.get("周边名称") or ""),
                "time": str(row.get("首发日期") or ""),
                "account": str(row.get("获取方式") or ""),
                "platform": "周边", "link": "",
                "images": len(row.get("_images") or []),
                "flag": str(row.get("_source") or "")}
    link = _link_text(row.get("作品链接") or row.get("动态链接(b站)"))
    return {"key": _row_key(profile, row, index),
            "title": str(row.get("作品标题") or ""),
            "time": str(row.get("发布时间") or ""),
            "account": str(row.get("发布账号") or ""),
            "platform": str(row.get("发布平台") or ""),
            "link": link,
            "images": len(row.get("_images") or []),
            "flag": ""}


def _row_key(profile: str, row: dict, index: int) -> str:
    if profile == "lives":
        return pending.live_key(row)
    if profile == "songs":
        title = str(row.get("歌曲名称") or "").strip()
        return f"song:{title}" if title else f"row:{index}"
    if profile == "events":
        return "event:{}|{}|{}".format(row.get("活动名称") or "",
                                       row.get("活动日期") or "",
                                       row.get("城市") or "")
    if profile == "merch":
        return "merch:" + str(row.get("周边名称") or index)
    link = _link_text(row.get("作品链接") or row.get("动态链接(b站)"))
    return pending.link_key(link) or f"row:{index}"


def _link_text(value) -> str:
    _label, url = tables.split_link(value)
    return str(url or "")


def _stats(raw: dict) -> dict:
    return {
        "local_items": int(raw.get("local_items") or 0),
        "local_groups": int(raw.get("local_groups") or 0),
        "synced_groups": int(raw.get("synced_groups") or 0),
        "filtered_partner": int(raw.get("filtered_partner") or 0),
        "pending": int(raw.get("pending") or 0),
        "with_images": int(raw.get("with_images") or 0),
        "image_count": int(raw.get("image_count") or 0),
        "remote_rows": int(raw.get("remote_rows") or 0),
        "since": str(raw.get("since") or ""),
    }


def _find_target(doc_key, tab_id, *, check=None) -> dict:
    doc_key = str(doc_key or "").strip()
    tab_id = str(tab_id or "").strip()
    if not doc_key or not tab_id:
        raise ValueError("请先选择要同步的表格")
    for item in bridge.list_targets(check=check):
        if item["doc_key"] == doc_key and item["tab_id"] == tab_id:
            return item
    raise ValueError("该表未在当前同步范围内或尚无本地快照，请刷新表格清单后重试")


def _accounts(value):
    """账号过滤：all → 不过滤；default → 只比对腾讯表出现过的账号。"""
    return None if str(value or "default") == "all" else "default"


def _days(value) -> int:
    try:
        days = int(value or 30)
    except (TypeError, ValueError):
        days = 30
    return max(1, min(days, 3650))


def _client(target: dict) -> LocalImportClient:
    cookie = _read_cookie()
    if not cookie:
        raise ValueError("尚未登录，无法写入；请先在桌面端完成登录后重试")
    return LocalImportClient(ManagedAuth(_read_cookie), target["doc_key"],
                             target["tab_id"])


def _read_cookie() -> str:
    import auth as auth_module
    return auth_module.get_cookie("tcdoc_openapi") or ""


def _check_cancelled(is_cancelled) -> None:
    if is_cancelled and is_cancelled():
        raise BridgeCancelled("任务已取消")


def _progress(on_progress, done, total, text) -> None:
    if on_progress:
        on_progress(done, total, text)
