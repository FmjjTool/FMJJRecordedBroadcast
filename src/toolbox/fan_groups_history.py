"""Qt-free, read-only fan-group history use cases for the desktop page.

SQLite fan-group snapshots are the primary source; legacy JSON and the QQ history owner remain read-only fallbacks.
This module neither stores a second history nor accesses credentials/network.
"""
from __future__ import annotations

import re
from collections import Counter

from . import fan_groups_store as store

PLATFORM_LABELS = dict(store.LABELS)


def resolve_owner(platform, text):
    """Resolve a pasted account locally using the existing platform parsers."""
    if (type(platform) is not str or platform not in store.LABELS
            or type(text) is not str or not 0 < len(text) <= 2048
            or any(ord(ch) < 32 for ch in text)):
        raise ValueError('请提供有效的平台和主页链接或编号')
    from platforms import fan_groups as fg
    parsers = {'douyin': fg.extract_douyin_sec_uid, 'weibo': fg.extract_weibo_uid,
               'bilibili': fg.extract_bili_mid, 'qqgroup': fg.extract_qq_group_no}
    try:
        owner_id = parsers[platform](text.strip())
        store.validate_history_target(platform, owner_id, 200)
        return owner_id
    except Exception:
        raise ValueError('未识别到当前平台的主页链接或编号') from None


def _qq_history(limit):
    """Read every QQ group's history in one safe session.

    Each group has its own refresh sequence, so changes compare only against
    that same group's previous record; same-second rows remain ambiguous.
    """
    from . import qq_groups_service
    try:
        rows = qq_groups_service.safe_history_all(limit + 1)
        if type(rows) is not list or len(rows) > 100000:
            raise ValueError
        grouped = {}
        for row in rows:
            if type(row) is not dict:
                raise ValueError
            group = store.history_group(row, 'qqgroup')
            fetched_at = store.history_time(row.get('fetched_at'))
            grouped.setdefault(group['group_id'], []).append(
                dict(group, fetched_at=fetched_at,
                     member_count=row.get('member_count'),
                     member_limit=row.get('member_limit')))
        truncated = any(len(items) > limit for items in grouped.values())
        groups, records = [], []
        for group_id, items in grouped.items():
            items = items[:limit]
            times = Counter(item['fetched_at'] for item in items)
            groups.append({'group_id': group_id, 'name': items[0]['name']})
            for index, item in enumerate(items):
                earlier = items[index + 1] if index + 1 < len(items) else None
                change = None
                if (earlier is not None
                        and type(item['member_count']) is int
                        and type(earlier['member_count']) is int
                        and times[item['fetched_at']] == 1
                        and times[earlier['fetched_at']] == 1
                        and item['fetched_at'] > earlier['fetched_at']):
                    change = item['member_count'] - earlier['member_count']
                records.append(dict(item, change=change))
        records.sort(key=lambda row: row['fetched_at'], reverse=True)
        return {'groups': groups, 'records': records,
                'snapshot_count': max((len(items) for items in grouped.values()),
                                      default=0),
                'truncated': truncated}
    except Exception:
        raise ValueError('无法安全读取QQ群人数历史，请稍后重试') from None


def load_history(platform, owner_id, *, limit=200):
    """Return latest-first public rows and changes against adjacent snapshots.

    QQ groups read every group; other platforms read one owner's batch history.
    Missing groups, unknown counts and ambiguous same-second snapshots have no
    numeric change. A smaller limit explicitly reports a truncated window.
    """
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError('粉丝群历史查询参数无效')
    if platform == 'qqgroup':
        if type(owner_id) is not str or (
                owner_id not in ('', 'all')
                and re.fullmatch(r'[0-9]{5,12}', owner_id) is None):
            raise ValueError('粉丝群历史查询参数无效')
        return _qq_history(limit)
    store.validate_history_target(platform, owner_id, limit)
    history = store.read_history_snapshots(platform, owner_id, limit=limit)
    snapshots = history['snapshots']
    times = Counter(snapshot['fetched_at'] for snapshot in snapshots)
    groups, records = {}, []
    for index, snapshot in enumerate(snapshots):
        previous_snapshot = snapshots[index+1] if index+1 < len(snapshots) else None
        # A truncated oldest timestamp may hide another same-second snapshot.
        comparable = (previous_snapshot is not None
                      and times[snapshot['fetched_at']] == 1
                      and times[previous_snapshot['fetched_at']] == 1
                      and not (history['truncated'] and index+2 == len(snapshots))
                      and snapshot['fetched_at'] > previous_snapshot['fetched_at'])
        earlier = ({row['group_id']: row for row in previous_snapshot['groups']}
                   if comparable else {})
        for row in snapshot['groups']:
            group_id = row['group_id']
            groups.setdefault(group_id, {'group_id': group_id, 'name': row['name']})
            previous = earlier.get(group_id, {}).get('member_count')
            current = row['member_count']
            change = current-previous if type(current) is int and type(previous) is int else None
            records.append(dict(row, fetched_at=snapshot['fetched_at'], change=change))
    return {'groups': list(groups.values()), 'records': records,
            'snapshot_count': len(snapshots), 'truncated': history['truncated']}


def load_group_preview(platform, owner_id, group_id):
    """Read local preview fields and cached avatar bytes for one non-QQ group."""
    if (platform not in ('douyin', 'weibo', 'bilibili')
            or type(group_id) is not str
            or re.fullmatch(r'[A-Za-z0-9_-]{1,128}', group_id) is None):
        return None
    store.validate_history_target(platform, owner_id, 1)
    from platforms import fan_groups as fg
    latest = fg.load_latest(platform, owner_id)
    if type(latest) is not dict:
        return None
    row = next((item for item in latest.get('groups') or []
                if type(item) is dict and item.get('group_id') == group_id), None)
    if row is None:
        return None
    preview = {'group_id': group_id, 'platform': platform}
    for key in ('name', 'group_no', 'owner_uid', 'entry_limit',
                'tags', 'notice', 'url', 'avatar'):
        value = row.get(key, '')
        preview[key] = (
            value if type(value) is str and len(value) <= 8192
            and not any(ord(ch) < 32 and ch not in '\n\t' for ch in value)
            else '')
    for key in ('member_count', 'member_limit'):
        value = row.get(key)
        preview[key] = (value if type(value) is int
                        and 0 <= value <= 2 ** 53 - 1 else None)
    try:
        preview['avatar_bytes'] = store.read_group_avatar(platform, owner_id, group_id)
    except Exception:
        preview['avatar_bytes'] = None
    return preview
