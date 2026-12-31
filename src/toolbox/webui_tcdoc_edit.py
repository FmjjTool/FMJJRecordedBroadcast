"""腾讯文档 WebUI 编辑用例（L3）：白名单两表的行级修改与删除。

范围硬编码为《封茗囧菌数据汇总库》的「官方动态」（ss_h2uh2s）与
「直播记录」（ss_1xgstm），按 recordID 逐条操作，不碰表结构、不批量覆盖。
每次写入前后都由 `LocalImportClient` 的 `validate_target` 校验白名单，
并与桌面上传共用 `import_pending` 的写入锁。

按当前表检查同步前刷新。校对和执行分别读取实时值，写入后按 ID 核验。
"""

from __future__ import annotations

import secrets
from copy import deepcopy

from toolbox import sync_refresh
from toolbox.tcdoc import data_protection, table_scope
from toolbox.tcdoc.proofreading import changes, dispatch
from toolbox.tcdoc import import_pending as pending
from toolbox.tcdoc.import_local import (ImportErrorDetail, LocalImportClient,
                                        ManagedAuth, UnknownWriteResult)
from toolbox.tcdoc.openapi import display_value, encode_value, normalize_fields

DOC_NAME = "封茗囧菌数据汇总库"
TARGETS = {
    "official": {
        "name": "官方动态",
        "doc_key": "DRnd3bkhkQUR1aEJr",
        "tab_id": "ss_h2uh2s",
        "keys": ("作品标题", "发布时间", "发布账号", "发布平台"),
    },
    "live": {
        "name": "直播记录",
        "doc_key": "DRnd3bkhkQUR1aEJr",
        "tab_id": "ss_1xgstm",
        "keys": ("直播标题", "开始时间", "直播账户", "直播平台"),
    },
}
EDITABLE_TYPES = (1, 7, 16)   # 文本类字段
MAX_ROWS = 300
MAX_DELETE = 20


def status() -> dict:
    return {
        "doc_name": DOC_NAME,
        "targets": [{"key": key, "name": item["name"],
                     "tab_id": item["tab_id"], "refresh": _refresh_state(item)}
                    for key, item in TARGETS.items()],
        "max_delete": MAX_DELETE,
        "refresh": _refresh_state(TARGETS["official"]),
        "bypass": bool(sync_refresh.bypass_enabled()),
        "note": "只允许「官方动态」「直播记录」的行级修改与删除，按 recordID "
                "逐条操作；不碰表结构、不改下拉选项。修改仅限文本列，"
                "删除与修改都需要预览 + 二次确认，写后读回核对；"
                "与上传同样需要「同步前刷新」门禁（或桌面端跳过同步前刷新）。",
    }


def preview(tab: str, query: str = "", limit: int = MAX_ROWS) -> dict:
    """读取云端当前记录（实时），返回可编辑 / 可删除的行。"""
    target = _target(tab)
    query = str(query or "").strip().lower()
    limit = max(1, min(int(limit or MAX_ROWS), MAX_ROWS))
    client = _client(target)
    fields, records = _read_all(client)
    text_fields = [field for field in fields
                   if int(field.get("fieldType") or 0) in EDITABLE_TYPES]
    rows = []
    for record in records:
        values = record.get("values") or {}
        summary = {}
        for title in target["keys"]:
            field = _by_title(fields, title)
            summary[title] = display_value(field, _cell(values, field)) \
                if field else ""
        texts = {}
        for field in text_fields:
            title = str(field.get("fieldTitle") or "")
            if not title:
                continue
            texts[title] = display_value(field, _cell(values, field))
        haystack = " ".join([str(record.get("recordID") or "")]
                            + list(summary.values()) + list(texts.values()))
        if query and query not in haystack.lower():
            continue
        rows.append({
            "record_id": str(record.get("recordID") or ""),
            "summary": summary,
            "values": texts,
        })
    total = len(rows)
    view_id = ''
    if table_scope.write_access(target['doc_key'], target['tab_id']):
        view_id = secrets.token_urlsafe(24)
        shown = {r['record_id'] for r in rows[:limit]}
        snapshots = {r['recordID']: _identity(fields, r) for r in records if r.get('recordID') in shown}
        checked = dispatch.review(target['doc_key'], target['tab_id'], 'edit', {'tab': tab, 'view': view_id})
        _VIEWS.remember(view_id, checked, (dispatch.connection(client), snapshots))
    return {'view_id': view_id,
        "tab": tab,
        "name": target["name"],
        "doc_name": DOC_NAME,
        "tab_id": target["tab_id"],
        "fields": [{"title": str(field.get("fieldTitle") or ""),
                    "type": int(field.get("fieldType") or 0)}
                   for field in text_fields
                   if str(field.get("fieldTitle") or "")],
        "rows": rows[:limit],
        "total": total,
        "shown": min(total, limit),
        "query": query,
        "refresh": _refresh_state(target),
        "note": "只读预览：读取的是云端当前记录；修改 / 删除都要再确认一次。",
    }


_VIEWS = dispatch.PendingReviews(limit=32)
_CHANGES = dispatch.PendingReviews(limit=32)


def _cell(values, field):
    title, fid = field['fieldTitle'], field['fieldID']
    if title in values and fid in values and values[title] != values[fid]:
        raise ValueError('同一字段存在不一致的值，无法核对')
    return values.get(title, values.get(fid))


def _identity(fields, record):
    return dispatch.fingerprint([changes.field_signature(fields), record]).hex()


def _request(tab, mode, ids, values):
    target = _target(tab)
    if (mode not in ('edit', 'delete') or not isinstance(ids, list) or
            not 1 <= len(ids) <= (1 if mode == 'edit' else MAX_DELETE) or
            any(type(rid) is not str or not rid.strip() or rid.strip() != rid for rid in ids)
            or len(ids) != len(set(ids))):
        raise ValueError('修改限一条，删除限 1 至 20 条，必须提供不重复的记录 ID')
    if not isinstance(values, dict) or (bool(values) != (mode == 'edit')):
        raise ValueError('请核对修改字段与当前动作')
    _ensure_gate(target)
    return target, {'tab': tab, 'mode': mode, 'ids': ids, 'values': values}


def prepare_change(tab, mode, ids, values, view_id):
    """只接受刚刚展示的记录。删除和编辑分别确认，筛选条件不参与生成动作。"""
    target, request = _request(tab, mode, ids, values)
    if not isinstance(view_id, str) or not view_id:
        raise ValueError('请先读取云端记录')
    connection, snapshots = _VIEWS.inspect(view_id, {'tab': tab, 'view': view_id})
    if any(rid not in snapshots for rid in ids):
        raise ValueError('仅能操作已展示且明确选择的记录')
    data_protection.validate_batch_count(len(ids))
    client = _client(target)
    dispatch.check_connection(client, connection)
    fields, records = _read_all(client)
    prepared, details = [], []
    for rid in ids:
        row = changes.unique(records, rid)
        if _identity(fields, row) != snapshots[rid]:
            raise ValueError('所选记录或列已变化，请重新读取后核对')
        title = _title_of(row, fields, target)
        plan, changeset = {}, []
        if mode == 'edit':
            for name, raw in values.items():
                field = _by_title(fields, name)
                if (not field or int(field.get('fieldType') or 0) not in EDITABLE_TYPES
                        or not isinstance(raw, str)):
                    raise ValueError('请选择已有且唯一的文本列')
                original = _cell(row['values'], field)
                old = display_value(field, original)
                if old == raw:
                    continue
                ok, encoded = encode_value(field, raw)
                if not ok or encoded is None:
                    raise ValueError('文本列内容无效，不能通过此操作清空字段')
                key = name if name in row['values'] else field['fieldID']
                plan[key] = encoded
                changeset.append({'title': name, 'field_id': field['fieldID'], 'old': old, 'value': raw})
            if not plan:
                raise ValueError('没有需要提交的修改')
        body = dispatch.row_update(rid, plan) if mode == 'edit' else dispatch.row_delete(rid)
        data_protection.validate_write(target['doc_key'], target['tab_id'], body, fields=fields)
        prepared.append({'record_id': rid, 'snapshot': snapshots[rid], 'body': body})
        details.append({'record_id': rid, 'title': title, 'changes': changeset})
    token = secrets.token_urlsafe(24)
    checked = dispatch.review(target['doc_key'], target['tab_id'], mode, request)
    _CHANGES.remember(token, checked, (connection, deepcopy(prepared), deepcopy(details)))
    return {'preview_id': token, 'rows': details, 'mode': mode, 'tab': tab, 'name': target['name']}


def _execute(tab, mode, ids, values, confirmed, preview_id):
    if confirmed is not True or type(preview_id) is not str or not preview_id:
        raise ValueError('请先校对并确认本次操作')
    target, request = _request(tab, mode, ids, values)
    checked, (connection, plans, details) = _CHANGES.take(preview_id, request)
    client = _client(target)
    dispatch.check_connection(client, connection)
    verified = []
    with pending._write_lock():
        _ensure_gate(target)
        fields, rows = _read_all(client)
        for plan in plans:
            if _identity(fields, changes.unique(rows, plan['record_id'])) != plan['snapshot']:
                raise ValueError('所选记录或列在校对后已改变，未提交操作')
        for index, plan in enumerate(plans):
            rid, body = plan['record_id'], plan['body']
            if index:
                fields, rows = _read_all(client)
                if _identity(fields, changes.unique(rows, rid)) != plan['snapshot']:
                    raise ValueError(f'后续记录已变化，停止删除。已核验 {len(verified)} 条')
            with dispatch.sending(client, checked, request, body):
                if not index:
                    sync_refresh.invalidate('网页修改或删除即将提交')
                    if sync_refresh.is_fresh(target['doc_key'], target['tab_id'])[0]:
                        raise ValueError('刷新凭证未能作废，已停止提交')
                try:
                    if mode == 'delete':
                        client.delete_record(rid)
                    else:
                        client.update_record(rid, body['updateRecords']['records'][0]['values'])
                    after_fields, after = _read_all(client)
                    if changes.field_signature(fields) != changes.field_signature(after_fields):
                        raise UnknownWriteResult('读回列定义变化')
                    if mode == 'delete':
                        if any(r.get('recordID') == rid for r in after):
                            raise UnknownWriteResult('删除结果无法确认')
                    else:
                        saved = changes.unique(after, rid)['values']
                        for change in details[0]['changes']:
                            field = _by_title(fields, change['title'])
                            actual = display_value(field, _cell(saved, field))
                            if actual != change['value']:
                                raise UnknownWriteResult('修改读回不一致')
                            change.update(after=actual, ok=True)
                    verified.append(rid)
                except dispatch.ProtectionError:
                    raise
                except Exception:
                    raise ValueError(f'已核验 {len(verified)} 条。记录 {rid} 的结果未确认，已停止，不会自动重试') from None
    common = {'tab': tab, 'tab_name': target['name'], 'doc_name': DOC_NAME,
              'tab_id': target['tab_id'], 'verified': True}
    if mode == 'edit':
        return {**common, 'record_id': ids[0], 'updated': len(details[0]['changes']),
                'fields': details[0]['changes'], 'summary': '已修改并逐字段读回确认'}
    return {**common, 'record_ids': verified, 'deleted': len(verified), 'leftover': [],
            'titles': {r['record_id']: r['title'] for r in details},
            'summary': f'已删除 {len(verified)} 条并逐条读回确认'}


def update(tab, record_id, values, confirmed=False, *, preview_id=''):
    return _execute(tab, 'edit', [record_id], values, confirmed, preview_id)


def delete(tab, record_ids, confirmed=False, *, preview_id=''):
    return _execute(tab, 'delete', record_ids, {}, confirmed, preview_id)


def _refresh_state(target) -> dict:
    if not table_scope.write_access(target['doc_key'], target['tab_id']):
        return {'allowed': False, 'message': '尚未明确勾选该表，当前仅供查看', 'bypass': False}
    allowed, message = sync_refresh.upload_allowed(target['doc_key'], target['tab_id'])
    return {'allowed': allowed, 'message': message, 'bypass': bool(sync_refresh.bypass_enabled())}


def _ensure_gate(target):
    state = _refresh_state(target)
    if not state['allowed']:
        raise ValueError(state['message'])


def _read_all(client):
    try:
        return normalize_fields(client.get_fields()), client.get_records()
    except ImportErrorDetail as exc:
        raise ValueError(str(exc)) from exc


def _target(tab: str) -> dict:
    target = TARGETS.get(str(tab or ""))
    if target is None:
        raise ValueError("只支持「官方动态」或「直播记录」")
    return target


def _client(target: dict) -> LocalImportClient:
    cookie = _read_cookie()
    if not cookie:
        raise ValueError("尚未登录腾讯文档，请先在桌面端完成登录后重试")
    try:
        client = LocalImportClient(ManagedAuth(_read_cookie), target["doc_key"],
                                   target["tab_id"])
        client.connect()
    except ImportErrorDetail as exc:
        raise ValueError(str(exc)) from exc
    return client


def _read_cookie() -> str:
    import auth as auth_module
    return auth_module.get_cookie("tcdoc_openapi") or ""


def _by_title(fields: list, title: str):
    return next((field for field in fields
                 if str(field.get("fieldTitle") or "") == title), None)


def _title_of(record: dict, fields: list, target: dict) -> str:
    values = record.get("values") or {}
    for name in target["keys"]:
        field = _by_title(fields, name)
        if field is None:
            continue
        text = display_value(field, _cell(values, field)).strip()
        if text:
            return text
    return str(record.get("recordID") or "")
