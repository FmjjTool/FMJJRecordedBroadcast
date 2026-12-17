"""L3 read-only account choices for Douyin emoji collection.

AccountConfigOperations owns the persisted account view and its safe owner
sessions. This module derives a bounded DTO in memory, never reads credentials
or room caches, and does not persist, resolve on the network or modify accounts.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

_MAX_ACCOUNTS = 2000
_LOAD_ERROR = '账号配置无法完整读取，请稍后刷新'
_UNBOUND = '尚未配置直播间'
_INVALID_ROOM = '直播间信息无效，请核对账号配置'
_ACCOUNT_ID = re.compile(r'acc_[0-9a-f]{12}')
_REVISION = re.compile(r'[0-9a-f]{64}')
_ROOM = re.compile(r'[A-Za-z0-9_-]{1,128}')


def _name(value):
    if (type(value) is not str or len(value) > 300
            or any(ord(char) < 32 or ord(char) == 127
                   or char in '\u0085\u2028\u2029'
                   or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise ValueError
    return value


def _valid_room(value):
    return (type(value) is str and _ROOM.fullmatch(value) is not None
            and not value.startswith('MS4w')
            and not value.casefold().startswith('acc_'))


def _direct_room_url(value):
    """Only select complete live links for the existing offline parser."""
    if (type(value) is not str or len(value) > 2048 or '\\' in value
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127
                   for char in value)):
        return False
    try:
        parts = urlsplit(value)
        return (parts.scheme in ('http', 'https')
                and parts.netloc.lower() == 'live.douyin.com'
                and parts.hostname == 'live.douyin.com'
                and parts.username is None and parts.password is None
                and parts.port is None
                and re.fullmatch(r'/[0-9]{1,128}/?', parts.path) is not None)
    except ValueError:
        return False


def _parsed_room(operations, account_id, revision):
    result = operations.parse_live_room(
        {'id': account_id, 'revision': revision, 'text': ''})
    if (type(result) is not dict or type(result.get('ok')) is not bool
            or result.get('id') != account_id
            or result.get('revision') != revision
            or result.get('source') != 'account'):
        raise ValueError
    if not result['ok']:
        return '', _INVALID_ROOM
    room = result.get('room')
    if result.get('status') != 'complete' or not _valid_room(room):
        raise ValueError
    return room, ''


def load_accounts(*, operations=None):
    """Return only registered Douyin identities, including unbound accounts.

    A failed or incomplete owner snapshot yields no choices. Names and rooms
    never determine account identity, so equal names or rooms remain separate.
    The optional operations object is the same read-only account-use contract
    used for isolated tests; production callers need no arguments.
    """
    try:
        if operations is None:
            from toolbox.account_config_operations import AccountConfigOperations
            operations = AccountConfigOperations()
        snapshot = operations.overview()
        if (type(snapshot) is not dict or snapshot.get('complete') is not True
                or type(snapshot.get('accounts')) is not list
                or len(snapshot['accounts']) > _MAX_ACCOUNTS
                or type(snapshot.get('revision')) is not str
                or _REVISION.fullmatch(snapshot['revision']) is None):
            raise ValueError
        accounts, seen = [], set()
        for account in snapshot['accounts']:
            if type(account) is not dict or type(account.get('platform')) is not str:
                raise ValueError
            if account['platform'] != 'douyin':
                continue
            account_id = account.get('id')
            if (type(account_id) is not str
                    or _ACCOUNT_ID.fullmatch(account_id) is None
                    or account_id in seen or account.get('ambiguous', False) is not False):
                raise ValueError
            seen.add(account_id)
            name = _name(account.get('name', ''))
            room, error = account.get('live_room', ''), ''
            if type(room) is str and room == '':
                if _direct_room_url(account.get('url')):
                    room, error = _parsed_room(operations, account_id, snapshot['revision'])
                else:
                    error = _UNBOUND
            elif not _valid_room(room):
                room, error = '', _INVALID_ROOM
            accounts.append({'id': account_id, 'name': name, 'room': room, 'error': error})
        return {'complete': True, 'accounts': accounts, 'error': ''}
    except Exception:
        # Owner and parser errors may include paths or account data. Never
        # expose raw exceptions or fall back to legacy discovery sources.
        return {'complete': False, 'accounts': [], 'error': _LOAD_ERROR}
