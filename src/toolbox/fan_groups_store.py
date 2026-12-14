"""Pinned fan-group derived files; snapshots stay at the existing export root.

This owner has no credential-store access. Configuration location is selected
by config_manager; all file reads/publications then use native no-follow handles.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import hashlib
import json
from pathlib import Path
import re

from . import config_manager
from .convert_cache_store import config_readonly_session_probe
from .media_file_guard import locked_directory, valid_name
from .recording_file_store import recording_directory
from .sidecar_merge import _decode_bounded

LABELS = {'douyin':'抖音','weibo':'微博','bilibili':'B站','qqgroup':'QQ群'}
MAX_JSON = 8 * 1024**2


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


def read_latest(platform, owner_id):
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


def save_snapshot(platform, owner_id, payload, *, new_snapshot=True):
    from datetime import datetime
    import secrets
    data=encoded(payload)
    with session(platform,owner_id,write=True) as (owner,_):
        previous=owner.snapshot('最新.json',missing_ok=True)
        if previous is not None:
            old=decode(owner.read('最新.json',MAX_JSON))
            if type(old) is not dict or old.get('platform')!=platform or old.get('owner_id')!=owner_id:
                raise ValueError('粉丝群旧快照结构无效，已保留')
        if new_snapshot:
            name=f'快照_{datetime.now():%Y%m%d_%H%M%S}_{secrets.token_hex(4)}.json'
            owner.backup_replace(name,data,None)
        else:
            name='最新.json'
        owner.backup_replace('最新.json',data,previous)
        return owner.path/name


def save_avatar(platform, owner_id, name, data, *, force=False):
    if type(data) is not bytes or len(data)>2*1024**2 or not valid_name(name):
        raise ValueError('头像格式或大小无效')
    with session(platform,owner_id,write=True) as (parent,_):
        with locked_directory(parent.path/'头像',create=True) as guard:
            with recording_directory(guard.path,write=True) as owner:
                owner.names(4096)
                previous=owner.snapshot(name,missing_ok=True)
                if previous is None or force:
                    owner.backup_replace(name,data,previous)
                return owner.path/name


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
