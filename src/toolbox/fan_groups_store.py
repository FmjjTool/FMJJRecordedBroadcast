"""Fan-group SQLite snapshot owner; avatars and exports stay at the existing root.

Structured snapshots are written to fan_groups.db. Legacy JSON snapshots remain
readable only as a fallback until the explicit import has populated the DB.
This owner has no credential-store access; configuration location is selected
by config_manager and file reads/publications use native no-follow handles.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
import re

from . import config_manager
from .convert_cache_store import config_readonly_session_probe
from .media_file_guard import locked_directory, valid_name
from .recording_file_store import recording_directory
from .sidecar_merge import _decode_bounded

LABELS = {'douyin':'抖音','weibo':'微博','bilibili':'B站','qqgroup':'QQ群'}
MAX_JSON = 8 * 1024**2
MAX_HISTORY_BYTES = 32 * 1024**2
MAX_HISTORY_ROWS = 5000
_HISTORY_NAME = re.compile(r'快照_([0-9]{8}_[0-9]{6})(?:_[0-9a-fA-F]{8})?\.json')


class HistoryReadError(ValueError):
    """A fixed, path-free historical-file rejection suitable for the UI."""


def validate_history_target(platform, owner_id, limit):
    patterns = {'douyin': r'[A-Za-z0-9_-]{2,256}',
                'weibo': r'[0-9]{1,20}', 'bilibili': r'[0-9]{1,20}',
                'qqgroup': r'[0-9]{5,12}'}
    if (type(platform) is not str or platform not in patterns
            or type(owner_id) is not str
            or re.fullmatch(patterns[platform], owner_id) is None
            or not valid_name(owner_id) or type(limit) is not int
            or not 1 <= limit <= 200):
        raise HistoryReadError('粉丝群历史查询参数无效')


def history_time(value):
    from datetime import datetime
    if type(value) is not str or re.fullmatch(
            r'[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}', value) is None:
        raise HistoryReadError('粉丝群历史采集时间无效')
    try:
        datetime.strptime(value, '%Y-%m-%d %H:%M:%S')
    except ValueError:
        raise HistoryReadError('粉丝群历史采集时间无效') from None
    return value


def history_group(row, platform):
    """Project only typed public metadata; legacy private fields stay private."""
    if (type(row) is not dict or row.get('platform', platform) != platform
            or type(row.get('group_id')) is not str
            or re.fullmatch(r'[A-Za-z0-9_-]{1,128}', row['group_id']) is None):
        raise HistoryReadError('粉丝群历史群资料无效')
    result = {'group_id': row['group_id']}
    for key in ('name', 'entry_limit'):
        value = row.get(key, '')
        if (type(value) is not str or len(value) > 8192
                or any(ord(ch) < 32 and ch not in '\n\t' for ch in value)):
            raise HistoryReadError('粉丝群历史群资料无效')
        result[key] = value
    for key in ('member_count', 'member_limit'):
        value = row.get(key)
        if value is not None and (type(value) is not int or not 0 <= value <= 2**53 - 1):
            raise HistoryReadError('粉丝群历史人数无效')
        result[key] = value
    return result


def read_history_snapshots(platform, owner_id, *, limit=200):
    """Read the SQLite snapshot history, with legacy JSON as read-only fallback."""
    validate_history_target(platform, owner_id, limit)
    if platform == 'qqgroup':
        raise HistoryReadError('QQ群历史请使用既有历史库接口')
    database = _db().read_history(platform, owner_id, limit=limit)
    if database['snapshots']:
        return database
    opened = False
    try:
        with session(platform, owner_id) as (owner, _):
            opened = True
            names = owner.names(4096)
            candidates = [name for name in names
                          if name.startswith('快照_') and name.endswith('.json')]
            from datetime import datetime
            for name in candidates:
                match = _HISTORY_NAME.fullmatch(name)
                if match is None:
                    raise HistoryReadError('粉丝群历史快照文件名无效')
                try:
                    datetime.strptime(match.group(1), '%Y%m%d_%H%M%S')
                except ValueError:
                    raise HistoryReadError('粉丝群历史快照文件名无效') from None
            candidates.sort(reverse=True)
            truncated = len(candidates) > limit
            selected = candidates[:limit]
            if not selected and '最新.json' in names:
                selected = ['最新.json']
            snapshots, total_bytes, row_count = [], 0, 0
            for name in selected:
                snap = owner.snapshot(name)
                if snap['size'] > MAX_JSON or total_bytes + snap['size'] > MAX_HISTORY_BYTES:
                    raise HistoryReadError('粉丝群历史超过读取大小上限，请缩小范围')
                data = owner.read(name, min(MAX_JSON, MAX_HISTORY_BYTES-total_bytes), expected=snap)
                total_bytes += len(data)
                payload = decode(data)
                if (type(payload) is not dict or payload.get('platform') != platform
                        or payload.get('owner_id') != owner_id
                        or type(payload.get('groups')) is not list
                        or len(payload['groups']) > 1000):
                    raise HistoryReadError('粉丝群历史快照格式或归属无效')
                fetched_at = history_time(payload.get('fetched_at'))
                groups = [history_group(row, platform) for row in payload['groups']]
                if len({row['group_id'] for row in groups}) != len(groups):
                    raise HistoryReadError('粉丝群历史含重复群编号')
                row_count += len(groups)
                if row_count > MAX_HISTORY_ROWS:
                    raise HistoryReadError('粉丝群历史超过5000条记录，请缩小范围')
                snapshots.append({'fetched_at': fetched_at, 'groups': groups})
            snapshots.sort(key=lambda row: row['fetched_at'], reverse=True)
            return {'snapshots': snapshots, 'truncated': truncated}
    except FileNotFoundError:
        if not opened:
            return {'snapshots': [], 'truncated': False}
        raise HistoryReadError('粉丝群历史文件已变化，请重新查看') from None
    except HistoryReadError:
        raise
    except Exception:
        raise HistoryReadError('无法安全读取粉丝群历史，请稍后重试') from None


def decode(data):
    if type(data) is not bytes or len(data) > MAX_JSON:
        raise ValueError('粉丝群数据超过大小预算')
    return _decode_bounded(data)


def encoded(value):
    data = (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',',':'))+'\n').encode()
    if len(data) > MAX_JSON:
        raise ValueError('粉丝群数据超过大小预算')
    return data


def identity(guard):
    info, _ = guard.native.info(guard.handle)
    return [int(info.volume),int(info.index_high),int(info.index_low)]


@contextmanager
def session(platform, owner_id='', *, write=False, expected=None):
    if platform not in LABELS or (owner_id and (not valid_name(owner_id) or len(owner_id)>256)):
        raise ValueError('粉丝群存储目标无效')
    with ExitStack() as stack:
        document = stack.enter_context(config_manager.open_config_readonly_snapshot(config_readonly_session_probe))
        root = document.get('export_dir') or str(config_manager.get_app_root() / 'download')
        if type(root) is not str:
            raise ValueError('粉丝群导出根目录无效')
        config_hash=hashlib.sha256(encoded(document)).hexdigest()
        if expected is not None and (type(expected) is not dict or expected.get('configuration')!=config_hash):
            raise ValueError('粉丝群配置已变化，请重新查询')
        create=write and expected is None
        base = stack.enter_context(locked_directory(root, create=create))
        category = config_manager.export_category_path('fan_groups', base.path)
        folder = stack.enter_context(locked_directory(category, create=create))
        platform_guard = stack.enter_context(locked_directory(folder.path / LABELS[platform], create=create))
        guard = (stack.enter_context(locked_directory(platform_guard.path / owner_id, create=create))
                 if owner_id else platform_guard)
        owner = stack.enter_context(recording_directory(guard.path, write=write))
        owner.names(4096)
        binding = {'configuration':config_hash,
                   'directory':identity(guard),
                   'location':hashlib.sha256(str(guard.path).casefold().encode()).hexdigest()}
        if expected is not None and binding!=expected:
            raise ValueError('粉丝群目录身份已变化，请重新查询')
        yield owner, binding


@contextmanager
def configuration_scope():
    """Hold the selected configuration fixed across one multi-step use case."""
    with config_manager.open_config_readonly_snapshot(config_readonly_session_probe):
        yield


def safe_groups(platform, owner_id, groups):
    if (platform not in LABELS or type(owner_id) is not str or not valid_name(owner_id)
            or type(groups) is not list or len(groups)>1000):
        raise ValueError('粉丝群资料结构或数量无效')
    total, seen = 0, set()
    for group in groups:
        if group.platform != platform:
            raise ValueError('粉丝群资料平台不一致')
        if (type(group.group_id) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',group.group_id)
                or group.group_id in seen):
            raise ValueError('粉丝群资料编号无效或重复')
        seen.add(group.group_id)
        for key in ('name','group_no','owner_uid','avatar','entry_limit','tags','notice','url','avatar_path'):
            value = getattr(group,key)
            if (type(value) is not str or len(value)>8192 or any(ord(ch)<32 and ch not in '\n\t' for ch in value)):
                raise ValueError('粉丝群资料字段无效')
            total += len(value.encode('utf-8'))
            if total>4*1024**2:
                raise ValueError('粉丝群资料超过累计预算')
        for key in ('member_count','member_limit'):
            value=getattr(group,key)
            if value is not None and (type(value) is not int or not 0<=value<=2**53-1):
                raise ValueError('粉丝群人数无效')
    return groups


def group_rows(value):
    if (type(value) is not list or len(value)>1000
            or any(type(row) is not dict for row in value)):
        raise ValueError('粉丝群接口列表结构或数量无效')
    return value


def _db():
    from . import fan_groups_db
    return fan_groups_db


def read_latest(platform, owner_id):
    result = _db().read_latest(platform, owner_id)
    if result is not None:
        return result
    # Legacy JSON remains readable until an explicit import has populated the DB.
    try:
        with session(platform, owner_id) as (owner,_):
            if owner.snapshot('最新.json', missing_ok=True) is None:
                return None
            result=decode(owner.read('最新.json',MAX_JSON))
            if (type(result) is not dict or result.get('platform')!=platform
                    or result.get('owner_id')!=owner_id or type(result.get('groups')) is not list
                    or len(result['groups'])>1000 or any(type(row) is not dict for row in result['groups'])):
                raise ValueError('粉丝群历史快照结构无效')
            return result
    except FileNotFoundError:
        return None


def read_latest_overall(platform=None):
    """最近一份快照（可指定平台），供页面进入时恢复显示。"""
    return _db().read_latest_overall(platform)


def save_snapshot(platform, owner_id, payload, *, new_snapshot=True):
    return _db().save_snapshot(platform, owner_id, payload, new_snapshot=new_snapshot)




def save_avatar_change(platform, owner_id, group_id, name, data):
    """Save one avatar; if its content changed, rename the old file to <stem>bak<ext>."""
    if type(data) is not bytes or len(data)>2*1024**2 or not valid_name(name):
        raise ValueError('头像格式或大小无效')
    if type(group_id) is not str or not valid_name(group_id):
        raise ValueError('头像群编号无效')
    suffix = '_' + group_id
    with session(platform,owner_id,write=True) as (parent,_):
        with locked_directory(parent.path/'头像',create=True) as guard:
            with recording_directory(guard.path,write=True) as owner:
                names = owner.names(4096)
                existing = [item for item in names
                            if os.path.splitext(item)[0].endswith(suffix)]
                for item in existing:
                    snapshot = owner.snapshot(item)
                    if owner.read(item, 2*1024**2) == data:
                        return owner.path / item
                for item in existing:
                    snapshot = owner.snapshot(item)
                    stem, ext = os.path.splitext(item)
                    backup = stem + 'bak' + ext
                    number = 2
                    while owner.snapshot(backup, missing_ok=True) is not None:
                        backup = f'{stem}bak{number}{ext}'
                        number += 1
                    owner.rename(item, backup, snapshot)
                previous = owner.snapshot(name, missing_ok=True)
                owner.backup_replace(name, data, previous)
                return owner.path / name


def read_avatar(platform,owner_id,*,metadata_only=False):
    try:
        with session(platform,owner_id) as (parent,_):
            with locked_directory(parent.path/'头像') as guard:
                with recording_directory(guard.path) as owner:
                    names=[name for name in owner.names(4096)
                           if re.search(r'\.(?:jpe?g|png|gif|webp)$',name,re.I)]
                    for name in sorted(names):
                        snap=owner.snapshot(name)
                        if 0<snap['size']<=2*1024**2:
                            return True if metadata_only else owner.read(name,2*1024**2)
    except FileNotFoundError:
        pass
    return False if metadata_only else None


def read_group_avatar(platform, owner_id, group_id):
    """Read one group's cached avatar bytes from the existing safe avatar directory."""
    if (platform not in LABELS or type(owner_id) is not str or not owner_id
            or len(owner_id) > 256 or not valid_name(owner_id)
            or type(group_id) is not str or not valid_name(group_id)):
        return None
    suffix = '_' + group_id
    try:
        with session(platform, owner_id) as (parent, _):
            with locked_directory(parent.path / '头像') as guard:
                with recording_directory(guard.path) as owner:
                    names = [name for name in owner.names(4096)
                             if re.search(r'\.(?:jpe?g|png|gif|webp)$', name, re.I)
                             and os.path.splitext(name)[0].endswith(suffix)]
                    for name in sorted(names):
                        snap = owner.snapshot(name)
                        if 0 < snap['size'] <= 2 * 1024 ** 2:
                            return owner.read(name, 2 * 1024 ** 2)
    except FileNotFoundError:
        pass
    return None
