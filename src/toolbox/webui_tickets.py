"""Qt-free ticket use cases with immutable server-held selected snapshots.

Anonymous snapshots live only in this process: 8 MiB each, eight results, 1h.
The shared schema-1 cache is derived; it never authorizes detail or export.
"""
from __future__ import annotations
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import re
import secrets
import threading
import time
from . import ticket_http as http, ticket_store as storage
from .output_privacy import json_bytes, public_payload

_LOCK = threading.RLock()
_SNAPSHOTS = {}
_TTL = 3600


def _public_output(value):
    """Return only the JSON copy accepted by the shared output gate."""
    try:
        return json.loads(json_bytes(public_payload(value)))
    except Exception:
        raise ValueError() from None


class TicketOperationFailure(ValueError):
    def __init__(self, message, result):
        super().__init__(message)
        self.result = result


class TicketOperationCancelled(TicketOperationFailure):
    pass


def _object(payload, allowed, required=()):
    if type(payload) is not dict or set(payload) - set(allowed) or set(required) - set(payload):
        raise ValueError('票务请求字段无效，请刷新页面后重试')
    return payload


def _platforms(value):
    import tickets
    if type(value) is not list or not 1 <= len(value) <= 3:
        raise ValueError('请明确勾选票务平台')
    if any(type(item) is not str or item not in dict(tickets.TICKET_PLATFORM_OPTIONS) for item in value):
        raise ValueError('票务平台选择无效')
    if len(set(value)) != len(value):
        raise ValueError('票务平台不能重复')
    return list(tickets.normalize_ticket_platforms(value))


def prepare_payload(payload):
    payload = _object(payload, ('text', 'platforms', 'scope'), ('platforms',))
    text = payload.get('text', '')
    if (type(text) is not str or len(text) > 4096
            or any(ord(char) < 32 or ord(char) == 127 for char in text)):
        raise ValueError('请输入有效的票务链接或关键词')
    text = text.strip() or '封茗囧菌'
    scope = payload.get('scope', 'all')
    if type(scope) is not str or scope not in ('all', 'recent'):
        raise ValueError('票务查询范围无效')
    return {'text': text, 'platforms': _platforms(payload['platforms']), 'scope': scope}


def prepare_selection(payload):
    payload = _object(payload, ('result_id', 'row_ids', 'platforms'), ('result_id', 'row_ids', 'platforms'))
    result_id, rows = payload['result_id'], payload['row_ids']
    if type(result_id) is not str or re.fullmatch('[0-9a-f]{32}', result_id) is None:
        raise ValueError('票务结果标识无效，请重新解析')
    if (type(rows) is not list or not 1 <= len(rows) <= 30
            or any(type(row) is not str or re.fullmatch('[0-9a-f]{32}', row) is None for row in rows)
            or len(set(rows)) != len(rows)):
        raise ValueError('请勾选 1 至 30 场演出，且不能重复')
    return {'result_id': result_id, 'row_ids': list(rows), 'platforms': _platforms(payload['platforms'])}


def _public_url(url):
    import tickets
    kind, _ = tickets.detect_ticket_platform(url)
    return url if kind and kind != 'unknown_url' else ''


def _row(event, row_id=''):
    import tickets
    def text(value, maximum):
        if type(value) is dict:
            value = value.get('display_name', '')
        if value is None: value = ''
        if type(value) is int: value = str(value)
        if type(value) is not str or len(value) > maximum:
            raise ValueError('票务演出摘要字段无效或过长')
        return value
    result = storage.public_data({
        'row_id': row_id, 'key': row_id, 'platform': tickets.ticket_platform_key(event.platform),
        'platform_label': event.platform_cn or dict(tickets.TICKET_PLATFORM_OPTIONS).get(event.platform, ''),
        'event_id': event.event_id, 'title': text(event.title, 256), 'city': text(event.city, 64),
        'venue': text(event.venue, 256), 'time': text(event.show_time, 128), 'price': text(event.price_range, 128),
        'status': text(event.status, 64), 'url': _public_url(event.url)})
    # The shared privacy owner may remove unsupported identity query keys.
    # Do not offer a link whose sanitized form no longer identifies an event.
    result['url'] = _public_url(result['url'])
    return result


def _validate_events(events, platforms):
    import tickets
    if type(events) not in (list, tuple) or len(events) > 300:
        raise ValueError('票务结果超过 300 场预算')
    output, seen = [], set()
    for event in events:
        if (not isinstance(event, tickets.ShowEvent)
                or tickets.ticket_platform_key(event.platform) not in platforms
                or type(event.event_id) is not str or re.fullmatch('[1-9][0-9]{0,19}', event.event_id) is None
                or type(event.title) is not str or not event.title.strip()):
            raise ValueError('票务平台返回的演出身份或字段无效')
        storage.public_data(event.to_dict())
        _row(event)
        key = (tickets.ticket_platform_key(event.platform), event.event_id)
        if key not in seen:
            seen.add(key)
            output.append(event)
    return output


def _register(events, query, binding):
    size = len(json_bytes([storage.public_data(event.to_dict()) for event in events]))
    if size > 8 * 1024**2:
        raise ValueError('票务查询快照超过大小预算')
    result_id = secrets.token_hex(16)
    held = {secrets.token_hex(16): deepcopy(event) for event in events}
    rows = [_row(event, key) for key, event in held.items()]
    if len(json_bytes(rows)) > 768 * 1024:
        raise ValueError('票务摘要超过响应预算，请缩小查询范围')
    now = time.monotonic()
    with _LOCK:
        for key in list(_SNAPSHOTS):
            if _SNAPSHOTS[key]['expires'] <= now:
                del _SNAPSHOTS[key]
        if len(_SNAPSHOTS) >= 8:
            raise ValueError('票务查询快照已满，请稍后再试')
        _SNAPSHOTS[result_id] = {'events': held, 'binding': deepcopy(binding), 'platforms': list(query['platforms']),
                                'expires': now + _TTL, 'query_hash': hashlib.sha256(json_bytes(query)).hexdigest(),
                                'source': 'anonymous', 'size': size}
    return result_id, rows


def _selected(payload):
    payload = prepare_selection(payload)
    with _LOCK:
        saved = _SNAPSHOTS.get(payload['result_id'])
        if saved is None or saved['expires'] <= time.monotonic():
            _SNAPSHOTS.pop(payload['result_id'], None)
            raise ValueError('票务结果已过期或服务已重启，请重新解析')
        if saved['platforms'] != payload['platforms']:
            raise ValueError('票务平台选择已变化，请重新解析')
        if any(row not in saved['events'] for row in payload['row_ids']):
            raise ValueError('所选演出不属于当前票务结果')
        return payload, deepcopy(saved['binding']), [(row, deepcopy(saved['events'][row])) for row in payload['row_ids']]


def overview():
    import tickets
    result = {'platform_options': [{'key': key, 'label': label} for key, label in tickets.TICKET_PLATFORM_OPTIONS],
              'saved_at': '', 'events': [], 'total': 0, 'folders': [], 'folder_total': 0, 'base': '票务演出',
              'cache_error': '', 'note': '解析后勾选演出，可获取详情或导出；每次最多 30 场。'}
    saved_at_raw = saved_at_full = None
    try:
        with storage.session() as store:
            payload = store.cache()
            labels = {label: key for key, label in tickets.TICKET_PLATFORM_OPTIONS}
            for value in payload['events']:
                data = storage.public_data(value)
                result['events'].append({'title': data.get('标题', ''), 'platform': labels.get(data.get('平台'), ''),
                    'city': data.get('城市', ''), 'venue': data.get('场馆', ''), 'show_time': data.get('时间', ''),
                    'price': data.get('票价', ''), 'status': data.get('状态', ''), 'url': _public_url(data.get('链接', ''))})
            saved_at_raw = payload.get('saved_at', '')
            saved_at_full = str(saved_at_raw)
            result['saved_at'] = saved_at_full[:32]
            result['total'] = len(result['events'])
            result['folders'] = store.outputs()
            result['folder_total'] = len(result['folders'])
    except Exception:
        result['cache_error'] = '票务缓存或目录尚不存在，或未能安全读取；可重新解析。'
    if saved_at_full is not None:
        # repr() can split a secret in a legacy container with escapes.
        if type(saved_at_raw) in (dict, list) and _public_output(saved_at_raw) != saved_at_raw:
            raise ValueError()
        result['saved_at'] = _public_output(saved_at_full)[:32]
    return _public_output(result)


def parse(payload, on_log=None, is_cancelled=None):
    import tickets
    query = prepare_payload(payload)
    with http.scope(is_cancelled):
        with storage.session(write=True) as store:
            kind, _ = tickets.detect_ticket_platform(query['text'])
            if on_log: on_log(_public_output('正在解析所选票务平台…'))
            if kind:
                if kind == 'unknown_url':
                    raise ValueError('无法识别的票务链接，请使用平台官方 HTTPS 链接')
                raw = tickets.parse_ticket_url(query['text'], scope=query['scope'], platforms=query['platforms'])
            else:
                if '/' in query['text'] or ':' in query['text'] or len(query['text']) > 256:
                    raise ValueError('票务关键词或链接格式无效')
                raw = tickets.search_tickets_by_keyword(query['text'], scope=query['scope'], platforms=query['platforms'])
            http.check()
            events, diag = raw if type(raw) is tuple else (raw, {})
            events = _validate_events(events, query['platforms'])
            cache_error = ''
            try:
                store.save_cache({'schema': 1, 'kind': 'ticket_latest', 'saved_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                                  'events': [storage.public_data(event.to_dict()) for event in events]})
            except Exception:
                cache_error = '本次结果可用，但派生缓存未保存，请核对目录后重试。'
            http.check()
            result_id, rows = _register(events, query, store.binding)
            safe_diag = {key: value if type(value) is int else '该平台返回不完整或不可用，请稍后重试'
                         for key, value in (diag.items() if type(diag) is dict else ()) if key in query['platforms']}
            complete = all(type(value) is int for value in safe_diag.values())
            return _public_output({'result_id': result_id, 'events': rows, 'total': len(rows), 'platforms': query['platforms'],
                    'complete': complete, 'query_state': 'present' if rows else 'empty' if complete else 'unknown',
                    'scope': query['scope'], 'scope_label': '近期（在售）' if query['scope'] == 'recent' else '所有（含历史）',
                    'expires_in': _TTL, 'diag': safe_diag, 'cache_error': cache_error,
                    'summary': f'解析到 {len(rows)} 场演出' + ('；部分平台结果未能确认' if not complete else ''),
                    'note': '勾选后获取详情或导出；导出逐场补齐，不重新搜索，不截取前 30 场。'})


def _images(event):
    return {'cover': [event.cover] if event.cover else [], 'poster': [event.poster] if event.poster else [],
            'images': list(event.images), 'seat': list(event.seat_images),
            'venue': [event.venue_image] if event.venue_image else [],
            'guests': [url for guest in event.guests_detail for url in (guest.get('头像'), guest.get('艺人海报')) if url]}


def _nodes(value):
    pending, total = [value], 0
    while pending:
        current = pending.pop()
        total += 1
        if type(current) is dict:
            total += len(current)
            pending.extend(current.values())
        elif type(current) is list:
            pending.extend(current)
    return total


def _operate(payload, *, exporting, on_log=None, is_cancelled=None):
    import tickets
    request, binding, selected = _selected(payload)
    result = {'result_id': request['result_id'], 'total': len(selected), 'ok': 0, 'failed': 0,
              'unprocessed': len(selected), 'events': [], 'receipts': [], 'file': '', 'dir': '票务演出',
              'cancelled': False, 'partial': False}
    result_bytes = result_nodes = 0
    try:
        with http.scope(is_cancelled):
            with storage.session(write=exporting, expected=binding) as store:
                for index, (row_id, event) in enumerate(selected, 1):
                    http.check()
                    if index > 1: http.pause(1.5)
                    if on_log: on_log(_public_output(f'正在补齐所选演出 {index}/{len(selected)}…'))
                    receipt = {'row_id': row_id, 'event_id': event.event_id,
                               'platform': tickets.ticket_platform_key(event.platform), 'state': 'failed'}
                    try:
                        detail = tickets.fetch_ticket_detail(event, platforms=request['platforms'])
                        _validate_events([detail], request['platforms'])
                        data = storage.public_data(detail.to_dict())
                        if '链接' in data:
                            data['链接'] = _public_url(data['链接'])
                        size = len(json_bytes(data))
                        nodes = _nodes(data)
                        if result_bytes + size > 640 * 1024 or result_nodes + nodes > 14000:
                            raise ValueError('所选详情超过响应预算')
                        assets = storage.download_assets(_images(detail), store=store, metadata=data, check=http.check) if exporting else None
                        http.check()
                        item = {'row_id': row_id, 'row': _row(detail, row_id), 'detail': data}
                        if assets is not None: item['assets'] = assets
                        result['events'].append(item)
                        result_bytes += size
                        result_nodes += nodes
                        result['ok'] += 1
                        receipt.update(state='complete', images_saved=(assets or {}).get('saved', 0),
                            images_failed=(assets or {}).get('failed', 0), folder=(assets or {}).get('folder', ''))
                    except http.TicketCancelled as exc:
                        if hasattr(exc, 'assets'):
                            receipt.update(state='cancelled', assets=exc.assets)
                            result['receipts'].append(receipt)
                            result['unprocessed'] -= 1
                        raise
                    except storage.TicketAssetFailure as exc:
                        receipt.update(error='票务图片或旁车输出未能确认，请核对目录', assets=exc.assets)
                        result['failed'] += 1
                    except Exception:
                        http.check()
                        receipt['error'] = '所选演出详情或输出未能安全完成，请核对后重试'
                        result['failed'] += 1
                    result['receipts'].append(receipt)
                    result['unprocessed'] -= 1
                http.check()
                if exporting:
                    content = json_bytes({'schema': 1, 'kind': 'ticket_selected_export', 'source': 'anonymous',
                        'result_id': request['result_id'], 'selected': len(selected), 'events': result['events'], 'receipts': result['receipts']})
                    http.reserve_output(len(content))
                    name = '票务导出_' + datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + secrets.token_hex(4) + '.json'
                    try:
                        result['output'] = store.publish(name, content)
                    except Exception:
                        result['output'] = {'name': name, 'requires_check': True}
                        raise
                    result['file'] = name
                http.check()
    except http.TicketCancelled:
        result.update(cancelled=True, partial=bool(result['events']), summary='票务任务已取消；已完成的图片或输出保留，请核对回执。')
        raise TicketOperationCancelled(result['summary'], result) from None
    except Exception:
        result.update(partial=bool(result['events']), summary='票务任务未完成；已完成的图片或输出保留，请核对回执。')
        raise TicketOperationFailure(result['summary'], result) from None
    result['partial'] = bool(result['failed'] or any(row.get('images_failed') for row in result['receipts']))
    result['summary'] = f'已补齐 {result["ok"]}/{result["total"]} 场演出' + ('，已生成所选 JSON' if exporting else '')
    if result['partial']:
        result['summary'] += '；部分详情或图片未完成，请核对回执。'
        raise TicketOperationFailure(result['summary'], result)
    return _public_output(result)


def details(payload, on_log=None, is_cancelled=None):
    return _operate(payload, exporting=False, on_log=on_log, is_cancelled=is_cancelled)


def export(payload, on_log=None, is_cancelled=None):
    return _operate(payload, exporting=True, on_log=on_log, is_cancelled=is_cancelled)
