"""L3 account configuration plans and verified per-owner receipts (Qt-free).

All effects flow through canonical owner sessions. Plans bind complete persisted
snapshots, are bounded and consumed before any attempt. Partial/unknown outcomes
are never rolled back or replayed automatically. No credentials are read here.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import re
import secrets
import threading
import time
from urllib.parse import parse_qsl, urlsplit

from toolbox import account_registry as registry
from toolbox.account_config_store import MAX_RECOVERIES, _tree, text
from toolbox.recording_file_store import RecordingPartialError

_BASE = ('info', 'tracker', 'music')
_STORES = ('info', 'tracker', 'music', 'fan_groups', 'live',
           'info_groups', 'tracker_groups', 'music_groups')
_OPS = {'add', 'update', 'remove', 'module', 'groups', 'move', 'kind', 'live',
        'group_save', 'group_delete', 'group_move'}
_MAX_PLANS, _PLAN_SECONDS = 32, 180
_MAX_PLAN_BYTES, _MAX_PENDING_BYTES = 8 * 1024**2, 32 * 1024**2
_NAME_ERRORS = {
    'unsupported': '此平台暂不支持获取公开名称',
    'busy': '公开名称查询繁忙，请稍后重试',
    'unavailable': '公开名称查询未完成，请稍后重试',
    'parse_changed': '公开名称内容无法核实',
    'response_limited': '公开名称超过查询预算',
}


def _name_failure(status):
    return {'ok': False, 'status': status, 'name': '', 'message': _NAME_ERRORS[status]}


_ROOM_HOSTS = {
    'live.bilibili.com': 'bilibili', 'space.bilibili.com': 'bilibili',
    'live.douyin.com': 'douyin', 'www.douyin.com': 'douyin', 'douyin.com': 'douyin',
    'live.kuaishou.com': 'kuaishou', 'www.kuaishou.com': 'kuaishou', 'kuaishou.com': 'kuaishou',
    'live.weibo.com': 'weibo', 'www.weibo.com': 'weibo', 'weibo.com': 'weibo',
    'www.xiaohongshu.com': 'xiaohongshu', 'xiaohongshu.com': 'xiaohongshu',
    'look.163.com': 'netease', 'h5.look.163.com': 'netease', 'm.look.163.com': 'netease',
    'h5.iplay.163.com': 'netease', 'iplay.163.com': 'netease', 'music.163.com': 'netease',
}
_ROOM_SHORT_HOSTS = {'v.douyin.com': 'douyin', 'b23.tv': 'bilibili', 'bili2233.cn': 'bilibili'}
_ROOM_MESSAGES = {
    'invalid_input': '房间内容格式无效，请填写纯房间号或一条完整直播间链接',
    'platform_mismatch': '直播间链接与所选账号平台不一致，请核对后重试',
    'unknown_host': '此链接地址无法核实，请填写对应平台的完整直播间链接',
    'not_room_link': '未从此链接识别到房间号，请填写直播间链接或手工房间号',
    'network_required': '此链接需要联网转换，当前不自动转换；请填写完整直播间链接或房间号',
    'no_offline_mapping': '此账号主页无法直接提取房间号，请填写直播间链接或手工房间号',
    'platform_unsupported': '此账号平台不支持直播绑定',
}


def _room_id(platform, value):
    pattern = r'[1-9][0-9]{0,19}' if platform == 'bilibili' else (
        r'[A-Za-z0-9:_-]{1,128}' if platform == 'weibo' else r'[A-Za-z0-9_-]{1,128}')
    return type(value) is str and re.fullmatch(pattern, value) is not None


def _offline_room(platform, raw, *, source='input'):
    # This boundary intentionally never expands links, resolves a profile on
    # the network, imports login state, or reads/writes the legacy room cache.
    if platform not in registry.LIVE_PLATFORMS:
        return 'unsupported', '', 'platform_unsupported'
    try:
        value = _clean(raw, 2048)
    except ValueError:
        return 'invalid', '', 'invalid_input'
    if source == 'input' and _room_id(platform, value):
        return 'complete', value, 'room_id'
    try:
        if ('\\' in value or any(c.isspace() for c in value)
                or re.search(r'%(?![0-9a-fA-F]{2})', value)):
            raise ValueError
        parts = urlsplit(value)
        host = (parts.hostname or '').lower()
        if (parts.scheme not in ('http', 'https') or not host
                or parts.username or parts.password or parts.port is not None
                or parts.netloc.lower() != host):
            raise ValueError
        pairs = parse_qsl(parts.query, keep_blank_values=True,
                          max_num_fields=32, errors='strict')
        if len({key for key, _ in pairs}) != len(pairs):
            raise ValueError
        for key, item in pairs:
            text(key, 256, empty=False)
            text(item, 2048)
            if '://' in key or '://' in item:
                raise ValueError
    except (ValueError, UnicodeError):
        return 'invalid', '', 'invalid_input'
    target = _ROOM_HOSTS.get(host) or _ROOM_SHORT_HOSTS.get(host)
    if not target:
        return 'invalid', '', 'unknown_host'
    if target != platform:
        return 'invalid', '', 'platform_mismatch'
    if host in _ROOM_SHORT_HOSTS:
        return 'unsupported', '', 'network_required'
    path, query = parts.path.rstrip('/'), dict(pairs)
    if parts.fragment and not (source == 'account' and platform == 'netease'
            and host == 'music.163.com' and path in ('', '/')
            and re.fullmatch(r'/(?:artist|user/home|djradio)\?id=[1-9][0-9]{0,19}', parts.fragment)):
        return 'invalid', '', 'invalid_input'
    if source == 'account':
        if platform == 'bilibili' and host == 'space.bilibili.com':
            return 'unsupported', '', 'network_required'
        if platform == 'douyin' and host in ('www.douyin.com', 'douyin.com'):
            return 'unsupported', '', 'network_required'
        if platform in ('weibo', 'xiaohongshu', 'netease') and not (
                '/livestream/' in path or '/wblive/' in path or host == 'live.weibo.com' or path == '/live'):
            return 'unsupported', '', 'no_offline_mapping'
    valid = False
    normalized = parts.scheme + '://' + host + path
    if platform == 'bilibili' and host == 'live.bilibili.com':
        valid = re.fullmatch(r'/[1-9][0-9]{0,19}', path) is not None
    elif platform == 'douyin' and host == 'live.douyin.com':
        valid = re.fullmatch(r'/[0-9]{1,128}', path) is not None
    elif platform == 'kuaishou':
        prefix = r'/u/' if host == 'live.kuaishou.com' else r'/(?:profile|u)/'
        valid = re.fullmatch(prefix + r'[A-Za-z0-9_-]{1,128}', path) is not None
    elif platform == 'weibo':
        if host == 'live.weibo.com' and path in ('/show', '/room'):
            valid = _room_id(platform, query.get('id'))
            if valid:
                normalized += '?id=' + query['id']
        elif host in ('weibo.com', 'www.weibo.com'):
            valid = re.fullmatch(r'/l/wblive/p/show/[A-Za-z0-9:_-]{1,128}', path) is not None
    elif platform == 'xiaohongshu':
        valid = re.fullmatch(
            r'/livestream/(?:[A-Za-z0-9_-]{1,64}/)?[A-Za-z0-9_-]{1,128}',
            path) is not None
    elif platform == 'netease' and path == '/live':
        for key in ('id', 'liveRoomNo', 'liveRoomId', 'roomId', 'roomNo'):
            room = query.get(key)
            if _room_id(platform, room):
                valid = True
                normalized += '?id=' + room
                break
    if not valid:
        return 'unrecognized', '', 'not_room_link'
    # Reuse only existing deterministic parsers after exact URL validation.
    # Never call parse_room_input: its short-link branch performs network I/O.
    from toolbox.live_room_resolver import parse_account_url, kuaishou_principal
    parsed_platform, room, _, _ = parse_account_url(normalized)
    parsed_platform = 'bilibili' if parsed_platform == 'bili' else parsed_platform
    if platform == 'kuaishou':
        room = kuaishou_principal(normalized)
        parsed_platform = platform if room else ''
    if parsed_platform != platform or not _room_id(platform, room):
        return 'unrecognized', '', 'not_room_link'
    return 'complete', room, 'account_link' if source == 'account' else 'room_link'

_SCHEMAS = {
    'add': (('name', 'url', 'modules', 'group_ids', 'kind'), ('name', 'url', 'modules', 'group_ids')),
    'update': (('id', 'name', 'url', 'kind'), ('id',)),
    'remove': (('id',), ('id',)),
    'module': (('id', 'module', 'enabled'), ('id', 'module', 'enabled')),
    'groups': (('id', 'group_ids'), ('id', 'group_ids')),
    'move': (('id', 'delta'), ('id', 'delta')),
    'kind': (('id', 'kind'), ('id', 'kind')),
    'live': (('id', 'room', 'enabled'), ('id', 'room')),
    'group_save': (('gid', 'name'), ('gid', 'name')),
    'group_delete': (('gid',), ('gid',)),
    'group_move': (('gid', 'delta'), ('gid', 'delta')),
}


def _payload(value, allowed, required=()):
    if type(value) is not dict or set(value) - set(allowed) or set(required) - set(value):
        raise ValueError('账号操作参数无效或不完整')
    _tree(value)
    return value


def _clean(value, maximum=120, *, empty=False):
    value = text(value, maximum, empty=empty).strip()
    if not empty and not value:
        raise ValueError('账号操作字段不能为空')
    return value


def _id(value):
    if type(value) is not str or re.fullmatch(r'acc_[0-9a-f]{12}', value) is None:
        raise ValueError('账号标识无效')
    return value


def _gid(value):
    if type(value) is not str or re.fullmatch(r'([0-9])\1', value) is None:
        raise ValueError('组编号须为重复的两位数字')
    return value


def _gids(value):
    if type(value) is not list or len(value) > 10 or len(set(map(str, value))) != len(value):
        raise ValueError('账号分组参数无效')
    return [_gid(item) for item in value]


def _url(value):
    value = _clean(value, 2048)
    try:
        parts = urlsplit(value)
        if (parts.scheme not in ('https', 'http') or not parts.hostname
                or parts.username or parts.password or parts.port is not None):
            raise ValueError
        platform = ('fivesing' if parts.hostname.lower() in ('5sing.kugou.com', '5sing.com', 'www.5sing.com')
                    else registry.platform_of(value))
    except ValueError:
        raise ValueError('账号链接须为有效的平台主页链接') from None
    if not platform:
        raise ValueError('无法识别账号平台')
    return value, platform


def _key(row, module):
    value = row.get('input', '') if module == 'fan_groups' else row.get('url', '')
    if module == 'fan_groups' and row.get('platform') == 'qqgroup':
        return ''
    if type(value) is not str or not value:
        raise ValueError('账号存储含缺失身份的条目')
    platform = row.get('platform') or registry.platform_of(value)
    return registry._account_id(platform, value)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


def _same_document(left, right):
    # Group order is persisted semantics; ordinary dict equality ignores it.
    return json.dumps(left, ensure_ascii=False) == json.dumps(right, ensure_ascii=False)


class _FanSession:
    def __init__(self, session):
        self.session, self.items = session, session.items
        self.binding = dict(session.binding, snapshot=deepcopy(session.snapshot))

    def commit(self, items):
        owner = self.session.owner
        if sum(name.startswith('fan_groups_targets.json.fmjj-recovery-')
               and name.endswith('.bak') for name in owner.names(4096)) >= MAX_RECOVERIES:
            raise ValueError('粉丝群恢复副本达到保留上限，请先人工核对')
        result = self.session._commit(items)
        return dict(result, status='done', verified=True)


def _default_sessions():
    import accounts_manager
    from tracker import accounts as tracker
    from music_account import accounts as music
    from toolbox import fan_groups_task, live_record

    @contextmanager
    def fan(*, write=False):
        with fan_groups_task.safe_target_session(write=write) as session:
            yield _FanSession(session)

    def live(*, write=False):
        safe = getattr(live_record, 'open_account_binding_session', None)
        if safe is None:
            raise ValueError('直播绑定的安全存储入口尚未接入')
        return safe(write=write)

    sessions = {'fan_groups': fan, 'live': live}
    for module, owner in (('info', accounts_manager), ('tracker', tracker), ('music', music)):
        sessions[module] = lambda *, write=False, owner=owner: owner.open_registry_session(write=write)
        sessions[module + '_groups'] = lambda *, write=False, owner=owner: owner.open_registry_session('groups', write=write)
    return sessions


def _live_rows(document):
    if type(document) is not dict or type(document.get('platforms', {})) is not dict:
        raise ValueError('直播绑定文档结构无效')
    total, seen = 0, set()
    for platform, state in document.get('platforms', {}).items():
        if type(state) is not dict or type(state.get('anchors', [])) is not list:
            raise ValueError('直播主播列表结构无效')
        for row in state.get('anchors', []):
            total += 1
            if total > 2000 or type(row) is not dict:
                raise ValueError('直播主播列表超限或无效')
            aid = row.get('account_id')
            if aid:
                _id(aid)
                text(row.get('name', ''), 300)
                text(str(row.get('room') or ''), 128)
                text(row.get('url', ''), 2048)
                if aid in seen:
                    raise ValueError('直播账号绑定重复，请先在桌面核对')
                seen.add(aid)
                yield platform, row


def _live_idle(row):
    # Fail closed on persisted monitoring/recording intent. This does not stop
    # or reconfigure an existing recorder instance.
    if any(row.get(key) for key in ('recording', 'monitoring', 'want_record')):
        raise ValueError('该主播仍有监控或录制设置，请先在直播端停止并核对')


def _records(documents):
    merged = {}
    for module in ('info', 'tracker', 'music', 'fan_groups'):
        for row in documents[module]:
            aid = _key(row, module)
            if not aid:
                continue
            value = row.get('input') if module == 'fan_groups' else row['url']
            platform = row.get('platform') or registry.platform_of(value)
            record = merged.setdefault(aid, {'id': aid, 'platform': platform,
                'url': registry._canonical(platform, value), 'name': '', 'modules': {},
                'group_ids': [], 'ambiguous': False})
            # Existing NetEase normalization collapses user/artist identities.
            # Detect it without migrating IDs or orphaning bindings.
            identity_kind = 'user' if re.search(r'/user(?:/home)?[?]', value.replace('#/', '/')) else 'artist'
            if platform == 'netease':
                previous = record.setdefault('_netease_kind', identity_kind)
                record['ambiguous'] |= previous != identity_kind
            gids = row.get('group_ids')
            if gids is None:
                gids = [gid for gid in str(row.get('group_id') or '').split(',') if gid]
            kind = row.get('kind') or ''
            if module == 'info':
                enabled = row.get('info_enabled', True)
                if type(enabled) is not bool:
                    raise ValueError('信息获取用途状态无效')
                if platform == 'bilibili':
                    from accounts_manager import infer_kind_from_url
                    kind = kind or infer_kind_from_url(value) or 'all'
                retained = record.setdefault('info_profile', {
                    'url': value, 'name': row.get('name') or '', 'group_ids': [], 'kind': kind})
                if not retained['name']:
                    retained['name'] = row.get('name') or ''
                retained['kind'] = registry._merge_kind(retained['kind'], kind)
                retained['group_ids'].extend(gid for gid in gids if gid not in retained['group_ids'])
            else:
                enabled = True
            previous = record['modules'].get(module, {})
            if enabled:
                record['modules'][module] = {'name': row.get('name') or '', 'url': value,
                    'group_ids': list(dict.fromkeys([*previous.get('group_ids', []), *gids])),
                    'kind': registry._merge_kind(previous.get('kind', ''), kind)}
            if not record['name']:
                record['name'] = row.get('name') or ''
            for gid in gids:
                if gid not in record['group_ids']:
                    record['group_ids'].append(gid)
    for platform, row in _live_rows(documents['live']):
        aid = row['account_id']
        plat = 'bilibili' if platform == 'bili' else platform
        if aid not in merged:
            value = row.get('url') or ''
            if not value or registry._account_id(plat, value) != aid:
                raise ValueError('存在无法核实身份的直播绑定，请先在桌面核对')
            merged[aid] = {'id': aid, 'platform': plat, 'url': value,
                          'name': row.get('name') or '', 'modules': {},
                          'group_ids': [], 'ambiguous': False}
        record = merged[aid]
        record['modules']['live'] = {'room': row.get('room') or '',
            'name': row.get('name') or '', 'group_ids': [], 'kind': '', 'url': row.get('url') or ''}
    for record in merged.values():
        record.pop('_netease_kind', None)
        record['allowed_modules'] = list(registry.allowed_modules(record['platform']))
        record['platform_name'] = registry.platform_name(record['platform'])
        record['profile_editable'] = not record['ambiguous']
        record['collection_kind'] = record.get('info_profile', {}).get('kind', '')
    return list(merged.values())


class AccountConfigOperations:
    def __init__(self, sessions=None, *, clock=None, adapter=None):
        self._sessions, self._clock = sessions, clock or time.monotonic
        self._adapter = adapter
        self._plans, self._lock = {}, threading.RLock()

    def _factories(self):
        if self._sessions is None:
            self._sessions = _default_sessions()
        return self._sessions

    def _read(self):
        documents, bindings, receipts = {}, {}, []
        for store in _STORES:
            try:
                with self._factories()[store](write=False) as session:
                    documents[store] = deepcopy(session.items)
                    bindings[store] = deepcopy(session.binding)
                receipts.append({'store': store, 'status': 'ready'})
            except Exception:
                receipts.append({'store': store, 'status': 'unavailable',
                                 'message': '此存储无法安全读取，未作修改'})
        return documents, bindings, receipts

    @staticmethod
    def _groups(documents):
        groups = {}
        for module in _BASE:
            for gid, name in documents[module + '_groups'].items():
                groups.setdefault(gid, name)
        return groups

    def overview(self):
        with self._lock:
            documents, bindings, stores = self._read()
            complete = len(documents) == len(_STORES)
            if not complete:
                return {'accounts': [], 'groups': {}, 'group_order': [], 'revision': '',
                        'complete': False, 'stores': stores, 'capabilities': self.capabilities()}
            accounts, groups = _records(documents), self._groups(documents)
            for account in accounts:
                # Keep existing consumers' modules list; richer editors use
                # the new uses mapping for kind, binding and per-use details.
                account['uses'] = account['modules']
                account['modules'] = list(account['uses'])
                account['other_uses'] = []
                account['live_room'] = account['uses'].get('live', {}).get('room', '')
            return {'accounts': accounts, 'groups': groups, 'group_order': list(groups),
                    'revision': _digest(bindings), 'complete': True, 'stores': stores,
                    'capabilities': self.capabilities()}

    def capabilities(self):
        return {'modules': list(registry.MODULES), 'operations': sorted(_OPS),
                'plan_ttl_seconds': _PLAN_SECONDS, 'single_use': True,
                'search': bool(self._adapter), 'auto_name': bool(self._adapter),
                'live_room_parse': True,
                'search_platforms': ['netease', 'qq', 'kuwo'] if self._adapter else [],
                'auto_name_platforms': ['bilibili', 'netease'] if self._adapter else []}

    def parse_live_room(self, payload):
        data = deepcopy(_payload(payload, ('id', 'revision', 'text'), ('id', 'revision', 'text')))
        aid = _id(data['id'])
        revision = data['revision']
        if type(revision) is not str or re.fullmatch(r'[0-9a-f]{64}', revision) is None:
            raise ValueError('请先刷新账号配置，取得完整快照')
        with self._lock:
            documents, bindings, _ = self._read()
            if len(documents) != len(_STORES):
                raise ValueError('无法完整核验全部账号存储，解析已拒绝')
            if _digest(bindings) != revision:
                raise ValueError('账号配置已变化，请刷新后重新解析')
            account = next((row for row in _records(documents) if row['id'] == aid), None)
            if account is None or account['ambiguous']:
                raise ValueError('账号不存在或身份有歧义，请先刷新并核对')
            source = 'account' if type(data['text']) is str and not data['text'].strip() else 'input'
            raw = account['url'] if source == 'account' else data['text']
            status, room, reason = _offline_room(account['platform'], raw, source=source)
            return {'version': 1, 'ok': status == 'complete', 'status': status,
                    'id': aid, 'revision': revision, 'room': room, 'source': source, 'reason': reason}

    def plan(self, payload):
        allowed = ('operation', 'revision', 'id', 'name', 'url', 'modules', 'group_ids',
                   'module', 'enabled', 'kind', 'room', 'delta', 'gid')
        data = deepcopy(_payload(payload, allowed, ('operation', 'revision')))
        operation = data['operation']
        if type(operation) is not str or operation not in _OPS:
            raise ValueError('未知账号操作')
        schema, required = _SCHEMAS[operation]
        _payload(data, tuple(schema) + ('operation', 'revision'),
                 tuple(required) + ('operation', 'revision'))
        if type(data['revision']) is not str or re.fullmatch(r'[0-9a-f]{64}', data['revision']) is None:
            raise ValueError('请先刷新账号配置，取得完整快照')
        with self._lock:
            documents, bindings, receipts = self._read()
            if len(documents) != len(_STORES):
                raise ValueError('无法完整核验全部账号存储，操作已拒绝')
            if _digest(bindings) != data['revision']:
                raise ValueError('账号配置已变化，请刷新后重新确认')
            after = deepcopy(documents)
            summary = self._transform(operation, data, after)
            now = self._clock()
            self._plans = {key: value for key, value in self._plans.items() if value['expires'] > now}
            if len(self._plans) >= _MAX_PLANS:
                raise ValueError('待确认账号操作过多，请稍后刷新')
            name_resolution = None
            if operation == 'add':
                # _transform has validated every input and target use before
                # this guest-only lookup. apply only publishes this snapshot.
                name_resolution = self._plan_add_name(data, after)
                summary = '添加账号「' + name_resolution['name'] + '」到所选用途'
            live_resolution = None
            if operation == 'live':
                rows = [row for _, row in _live_rows(after['live']) if row['account_id'] == data['id']]
                live_resolution = {'id': data['id'], 'room': rows[0]['room'] if rows else '', 'enabled': bool(rows)}
                summary = ('保存直播房间「' + live_resolution['room'] + '」绑定'
                           if live_resolution['enabled'] and live_resolution['room'] else
                           '保存待解析直播绑定' if live_resolution['enabled'] else '解除直播绑定')
            changes = [store for store in _STORES if not _same_document(after[store], documents[store])]
            planned = {store: after[store] for store in changes}
            size = len(json.dumps(planned, ensure_ascii=False).encode('utf-8'))
            if size > _MAX_PLAN_BYTES or sum(value['bytes'] for value in self._plans.values()) + size > _MAX_PENDING_BYTES:
                raise ValueError('待确认账号数据超过内存预算，请稍后刷新')
            now = self._clock()
            token = secrets.token_urlsafe(32)
            self._plans[token] = {'expires': now + _PLAN_SECONDS, 'bindings': bindings,
                                  'after': planned, 'bytes': size,
                                  'operation': operation, 'summary': summary,
                                  'name_resolution': deepcopy(name_resolution),
                                  'live_resolution': deepcopy(live_resolution)}
            result = {'ok': True, 'plan': token, 'operation': operation, 'summary': summary,
                      'stores': changes, 'expires_in': _PLAN_SECONDS, 'single_use': True,
                      'warning': '各存储依次保存；部分失败或结果未知时请刷新核对，不会自动重试'}
            if name_resolution is not None:
                result['name_resolution'] = name_resolution
            if live_resolution is not None:
                result['live_resolution'] = live_resolution
            return result

    def _plan_add_name(self, data, documents):
        name = _clean(data['name'], 120, empty=True)
        resolution = {'status': 'manual', 'name': name, 'reason': ''}
        if not name.strip():
            public = self.auto_name({'url': data['url']})
            if public['ok']:
                resolution = {'status': 'resolved', 'name': public['name'], 'reason': ''}
            else:
                resolution = {'status': 'fallback', 'name': '未命名', 'reason': public['status']}
        for module in data['modules']:
            documents[module][-1]['name'] = resolution['name']
        return resolution

    def apply(self, payload):
        data = _payload(payload, ('plan',), ('plan',))
        token = _clean(data['plan'], 100)
        with self._lock:
            # Consume before reading or writing, including rejected/unknown attempts.
            plan = self._plans.pop(token, None)
            if plan is None or plan['expires'] <= self._clock():
                raise ValueError('此确认已使用或过期，请刷新后重新预览')
            documents, bindings, _ = self._read()
            if len(documents) != len(_STORES) or bindings != plan['bindings']:
                return {'ok': False, 'outcome': 'rejected', 'message': '账号配置已变化，未执行保存',
                        'stores': [{'store': store, 'status': 'not_attempted'} for store in plan['after']],
                        'retry_allowed': False, 'refresh_required': True}
            receipts, stopped, uncertain = [], False, False
            for store, items in plan['after'].items():
                if stopped:
                    receipts.append({'store': store, 'status': 'not_attempted'})
                    continue
                entered = False
                try:
                    with self._factories()[store](write=True) as session:
                        if session.binding != plan['bindings'][store]:
                            raise ValueError('存储已变化')
                        entered = True
                        receipt = session.commit(deepcopy(items))
                        if type(receipt) is not dict or receipt.get('verified') is not True:
                            raise RecordingPartialError({'verified': False})
                    # Only expose the owner outcome, never paths, source data or config.
                    receipts.append({'store': store, 'status': receipt.get('status', 'done'),
                                     'verified': True, 'recovery_retained': bool(receipt.get('backup'))})
                except RecordingPartialError:
                    receipts.append({'store': store, 'status': 'unknown',
                                     'message': '保存结果无法核实，请刷新后人工核对'})
                    stopped, uncertain = True, True
                except Exception:
                    # Once the commit boundary is entered a generic exception may
                    # follow publication. Conservatively call it unknown.
                    status = 'unknown' if entered else 'rejected'
                    receipts.append({'store': store, 'status': status,
                                     'message': '存储保存未完成，请刷新核对'})
                    stopped, uncertain = True, entered
            done = sum(row['status'] in ('done', 'noop') for row in receipts)
            outcome = 'unknown' if uncertain else ('partial' if stopped and done else 'rejected' if stopped else 'complete')
            return {'ok': not stopped, 'outcome': outcome, 'stores': receipts,
                    'message': '已核验全部保存结果' if not stopped else '部分操作未完成，请刷新并逐项核对',
                    'retry_allowed': False, 'refresh_required': True, 'operation': plan['operation']}

    def execute(self, operation, **values):
        overview = self.overview()
        preview = self.plan(dict(values, operation=operation, revision=overview['revision']))
        return self.apply({'plan': preview['plan']})

    def _transform(self, operation, data, documents):
        accounts = _records(documents)
        by_id = {row['id']: row for row in accounts}
        groups = self._groups(documents)
        if operation.startswith('group_'):
            gid = _gid(data.get('gid'))
            if operation == 'group_save':
                name = _clean(data.get('name'), 120)
                for module in _BASE:
                    documents[module + '_groups'][gid] = name
                    if module == 'info':
                        for row in documents[module]:
                            if row.get('group_ids', [None])[:1] == [gid]:
                                row['group_name'] = name
                return '保存分组及对应主组名'
            if gid not in groups:
                raise ValueError('分组不存在，请刷新')
            delta = data.get('delta')
            if operation == 'group_move' and (type(delta) is not int or delta not in (-1, 1)):
                raise ValueError('移动方向无效')
            for module in _BASE:
                source = documents[module + '_groups']
                if operation == 'group_delete':
                    source.pop(gid, None)
                    for row in documents[module]:
                        if module == 'music':
                            if row.get('group_id') == gid:
                                row['group_id'] = ''
                        else:
                            row_gids = row.get('group_ids', [])
                            if gid in row_gids:
                                row['group_ids'] = [item for item in row_gids if item != gid]
                                if module == 'info':
                                    row['group_name'] = groups.get(row['group_ids'][0], '') if row['group_ids'] else ''
                elif gid in source:
                    keys = list(source)
                    index = keys.index(gid)
                    other = index + delta
                    if 0 <= other < len(keys):
                        keys[index], keys[other] = keys[other], keys[index]
                        documents[module + '_groups'] = {key: source[key] for key in keys}
            return '删除分组并保留账号' if operation == 'group_delete' else '调整分组顺序'
        if operation == 'add':
            url, platform = _url(data.get('url'))
            aid = registry._account_id(platform, url)
            if aid in by_id:
                raise ValueError('该账号已存在，请编辑现有账号用途')
            name = _clean(data.get('name', ''), empty=True)
            modules = data.get('modules')
            if (type(modules) is not list or not modules or len(modules) > 4
                    or len(set(map(str, modules))) != len(modules)
                    or any(type(module) is not str or module == 'live'
                           or module not in registry.allowed_modules(platform) for module in modules)):
                raise ValueError('账号用途无效；直播绑定须在账号建立后单独确认')
            gids = _gids(data.get('group_ids', []))
            if any(gid not in groups for gid in gids):
                raise ValueError('所选分组不存在，请先创建分组')
            kind = data.get('kind', '')
            if type(kind) is not str or kind not in ('', 'video', 'dynamic', 'all'):
                raise ValueError('采集类型无效')
            for module in modules:
                self._append(documents, module, platform, name, url, gids, groups, kind)
            return '添加账号到所选用途'
        aid = _id(data.get('id'))
        account = by_id.get(aid)
        if account is None or account['ambiguous']:
            raise ValueError('账号不存在或身份有歧义，请先刷新并在桌面核对')
        matches = {module: [row for row in documents[module] if _key(row, module) == aid]
                   for module in ('info', 'tracker', 'music', 'fan_groups')}
        live = [(platform, row) for platform, row in _live_rows(documents['live']) if row['account_id'] == aid]
        if operation in ('remove', 'update', 'live') or (operation == 'module' and data.get('module') == 'live'):
            for _, row in live:
                _live_idle(row)
        if operation == 'remove':
            for module in matches:
                documents[module] = [row for row in documents[module] if row not in matches[module]]
            self._remove_live(documents, aid)
            return '从全部用途移除该账号（不删除采集或录制文件）'
        if operation in ('update', 'kind'):
            if operation == 'kind':
                if not matches['info']:
                    raise ValueError('该账号尚无信息获取配置')
                data = dict(data, kind=data.get('kind'))
            if not set(data) & {'name', 'url', 'kind'}:
                raise ValueError('没有需要保存的修改')
            name = _clean(data.get('name'), empty=True) if 'name' in data else None
            url, platform = _url(data['url']) if 'url' in data else (None, account['platform'])
            kind = data.get('kind')
            if 'kind' in data and (type(kind) is not str or kind not in ('', 'video', 'dynamic', 'all')):
                raise ValueError('采集类型无效')
            if url is not None:
                if platform != account['platform'] or any(module not in registry.allowed_modules(platform) for module in account['modules']):
                    raise ValueError('修改链接须保持平台及全部现有用途兼容')
                new_id = registry._account_id(platform, url)
                if new_id != aid and new_id in by_id:
                    raise ValueError('新链接已存在于另一个账号')
            else:
                new_id = aid
            for module, rows in matches.items():
                for row in rows:
                    if name is not None:
                        row['name'] = name
                    if url is not None:
                        row['input' if module == 'fan_groups' else 'url'] = url
                    if module == 'info' and 'kind' in data:
                        row['kind'] = kind
            for _, row in live:
                if name is not None:
                    row['name'] = name
                if url is not None:
                    row['url'], row['account_id'] = url, new_id
            return '保存账号名称、链接或采集类型'
        if operation == 'groups':
            gids = _gids(data.get('group_ids'))
            if any(gid not in groups for gid in gids):
                raise ValueError('所选分组不存在')
            for module in _BASE:
                for row in matches[module]:
                    if module == 'music':
                        row['group_id'] = gids[0] if gids else ''
                    else:
                        row['group_ids'] = list(gids)
                        if module == 'info':
                            row['group_name'] = groups[gids[0]] if gids else ''
            return '保存全部现有用途的分组（音乐仅第一组）'
        if operation == 'move':
            delta = data.get('delta')
            if type(delta) is not int or delta not in (-1, 1):
                raise ValueError('移动方向无效')
            for module in _BASE:
                rows = documents[module]
                selected = [row for row in rows if row in matches[module]]
                if not selected:
                    continue
                index = min(rows.index(row) for row in selected)
                remaining = [row for row in rows if row not in selected]
                target = max(0, min(len(remaining), index + delta))
                documents[module] = remaining[:target] + selected + remaining[target:]
            return '调整账号在现有用途中的顺序'
        if operation == 'live':
            room = _clean(data.get('room', ''), 2048, empty=True)
            if room:
                status, room, reason = _offline_room(account['platform'], room)
                if status != 'complete':
                    raise ValueError(_ROOM_MESSAGES[reason])
            enabled = data.get('enabled', bool(room))
            if type(enabled) is not bool:
                raise ValueError('直播绑定开关无效')
            if room and not _room_id(account['platform'], room):
                raise ValueError('直播房间号格式无效')
            if 'live' not in account['allowed_modules']:
                raise ValueError('该平台不支持直播录制')
            if enabled and not room:
                from toolbox.live_room_resolver import can_resolve_room
                if not can_resolve_room(account['platform'], account['url']):
                    raise ValueError('该账号需要填写直播房间号')
            if enabled and room:
                platform_key = 'bili' if account['platform'] == 'bilibili' else account['platform']
                anchors = documents['live'].get('platforms', {}).get(platform_key, {}).get('anchors', [])
                if any(str(row.get('room') or '') == room and row.get('account_id') != aid for row in anchors):
                    raise ValueError('该直播间已存在，不能接管其它主播')
            if not enabled:
                self._remove_live(documents, aid)
            elif live:
                live[0][1]['room'] = room
            else:
                platform = 'bili' if account['platform'] == 'bilibili' else account['platform']
                state = documents['live'].setdefault('platforms', {}).setdefault(platform, {})
                anchors = state.setdefault('anchors', [])
                if any(str(row.get('room') or '') == room for row in anchors):
                    raise ValueError('该直播间已存在，不能接管其它主播')
                anchors.append({'platform': platform, 'account_id': aid, 'room': room, 'name': account['name'],
                    'url': account['url'], 'monitoring': False, 'recording': False})
            return '保存直播绑定；不启动录制、不删除文件'
        if operation == 'module':
            module, enabled = data.get('module'), data.get('enabled')
            if type(module) is not str or module not in account['allowed_modules'] or type(enabled) is not bool:
                raise ValueError('账号用途参数无效')
            if module == 'live':
                if enabled:
                    raise ValueError('请单独设置直播房间绑定')
                self._remove_live(documents, aid)
            elif module == 'info' and matches['info']:
                for row in matches['info']:
                    row['info_enabled'] = enabled
            elif enabled and not matches[module]:
                self._append(documents, module, account['platform'], account['name'], account['url'],
                             account['group_ids'], groups, account['collection_kind'])
            elif not enabled:
                documents[module] = [row for row in documents[module] if row not in matches[module]]
            return '保存账号用途'
        raise ValueError('未知账号操作')

    @staticmethod
    def _remove_live(documents, aid):
        for state in documents['live'].get('platforms', {}).values():
            state['anchors'] = [row for row in state.get('anchors', []) if row.get('account_id') != aid]

    @staticmethod
    def _append(documents, module, platform, name, url, gids, groups, kind=''):
        row = {'url': url, 'name': name}
        if module == 'info':
            row.update(group_ids=list(gids), group_name=groups.get(gids[0], '') if gids else '',
                       note='', kind=kind, info_enabled=True)
        elif module == 'tracker':
            row.update(platform=platform, group_ids=list(gids))
        elif module == 'music':
            from music_account.accounts import parse_url
            found, _, music_kind = parse_url(url)
            if found != platform:
                raise ValueError('无法核实该音乐账号主页类型')
            row.update(platform=platform, kind=music_kind or '', group_id=gids[0] if gids else '')
        elif module == 'fan_groups':
            from platforms.fan_groups import extract_owner_id, profile_url
            value = profile_url(platform, extract_owner_id(platform, url))
            row = {'platform': platform, 'input': value, 'name': name}
        else:
            raise ValueError('未知账号用途')
        documents[module].append(row)

    def search(self, payload):
        data = _payload(payload, ('query', 'platform'), ('query',))
        query = _clean(data['query'], 120)
        platform = _clean(data.get('platform', ''), 40, empty=True)
        if self._adapter is None:
            return {'ok': False, 'status': 'unsupported', 'results': [],
                    'message': '此平台尚无经核验的安全搜索适配器'}
        return self._adapter.search(platform, query)

    def auto_name(self, payload):
        data = _payload(payload, ('url',), ('url',))
        url, platform = _url(data['url'])
        if self._adapter is None:
            return _name_failure('unsupported')
        try:
            result = self._adapter.name(platform, url)
        except Exception:
            return _name_failure('unavailable')
        if type(result) is not dict or type(result.get('ok')) is not bool:
            return _name_failure('parse_changed')
        status = result.get('status')
        if result['ok'] is not True:
            return _name_failure(status if type(status) is str and status in _NAME_ERRORS else 'unavailable')
        try:
            if status != 'complete':
                raise ValueError
            # Reuse only the desktop's pure suffix rule, never its legacy
            # network/auth/browser lookup chain.
            from platforms.account_names import _append_platform
            name = _clean(result.get('name'), 120)
            name = text(_append_platform(name, registry.platform_name(platform)), 120, empty=False)
        except Exception:
            return _name_failure('parse_changed')
        return {'ok': True, 'status': 'complete', 'name': name,
                'message': '已取得公开账号名称并附加平台标签'}


_DEFAULT = None
_DEFAULT_LOCK = threading.Lock()


def default_operations():
    global _DEFAULT
    with _DEFAULT_LOCK:
        if _DEFAULT is None:
            from platforms.account_identity import AccountIdentityAdapter
            _DEFAULT = AccountConfigOperations(adapter=AccountIdentityAdapter())
        return _DEFAULT
