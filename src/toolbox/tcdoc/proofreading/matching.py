"""业务校对的记录身份、批内重复与实时匹配。只读已传入的字段和记录。"""
from __future__ import annotations

from datetime import datetime
import re
from urllib.parse import urlsplit

from .. import bridge, field_maps
from ..import_local import BEIJING, weibo_key
from .contracts import ProofreadError

PROFILE_TABS = {"posts": "ss_h2uh2s", "lives": "ss_1xgstm", "songs": "ss_ktwk0t",
                "events": "ss_e1kkm2", "merch": "ss_ekd4cz"}
NAMES = {"posts": "作品标题", "lives": "直播标题", "songs": "歌曲名称",
         "events": "活动名称", "merch": "周边名称"}


def canonical_link(link):
    # B 站同一条动态既有 t 链接，也有新版 opus 链接。
    match = re.fullmatch(r"https?://(?:(?:m|www)\.)?bilibili\.com/opus/(\d+)/?(?:[?#].*)?", link)
    return f"https://t.bilibili.com/{match[1]}" if match else link


def link_key(link: str) -> str | None:
    """按平台分开主键，禁止标题相同的跨平台作品相互去重。"""
    link = canonical_link(str(link or "").strip())
    key = weibo_key(link)
    if key:
        return key
    try:
        url = urlsplit(str(link).strip())
    except ValueError:
        return None
    host = (url.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    if url.scheme not in {"https", "http"}:
        return None
    patterns = {
        "bilibili.com": ("bilibili:video:", r"^/video/(BV[0-9A-Za-z]+|av\d+)/?$"),
        "t.bilibili.com": ("bilibili:dynamic:", r"^/(\d+)/?$"),
        "douyin.com": ("douyin:", r"^/(?:video|note)/(\d+)/?$"),
        "kuaishou.com": ("kuaishou:", r"^/short-video/([A-Za-z0-9_-]+)/?$"),
        "xiaohongshu.com": ("xiaohongshu:", r"^/(?:explore|discovery/item)/([A-Fa-f0-9]+)/?$"),
    }
    if host not in patterns:
        return None
    prefix, pattern = patterns[host]
    match = re.match(pattern, url.path)
    if not match:
        return None
    key = prefix + match[1]
    return key.lower() if prefix == "xiaohongshu:" else key


def columns(profile, doc, tab, fields, *, direct=False):
    """在预览阶段固定实际列名，读回时不再解释旧配置。"""
    if PROFILE_TABS.get(profile) != tab:
        raise ProofreadError('业务与目标表不一致，请重新选择')
    by_title = {f['fieldTitle']: f for f in fields}
    if not by_title or len(by_title) != len(fields):
        raise ProofreadError('目标列为空或重名，请重新核对')
    names = {k: field_maps.target(doc, tab, k) for k in
             (*field_maps.INTERNAL_FIELDS[profile], '作品ID', '作品时长', '开始时间')}
    if profile == 'posts':
        if names['作品链接'] == '作品链接':
            if '作品链接' in by_title and '链接' in by_title:
                raise ProofreadError('无法唯一确定作品链接列')
            if '作品链接' not in by_title and '链接' in by_title:
                names['作品链接'] = '链接'
        links = [names[k] for k in bridge.LINK_COLUMNS]
        valid = [name for name in links if name and by_title.get(name, {}).get('fieldType') == 8]
        if not valid or direct and len(set(valid)) != 2 or len(valid) != len(set(valid)):
            raise ProofreadError('无法唯一核对作品链接和动态链接，请检查目标列')
    return names


def day(value):
    text = bridge._cell_text(value).strip()
    if text.isdigit() and len(text) in (10, 13):
        try:
            return datetime.fromtimestamp(int(text) / (1000 if len(text) == 13 else 1), BEIJING).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return ''
    return bridge._date_key(text)


def identities(profile, names, values):
    def cell(name):
        title = names.get(name, name)
        return values.get(title) if title else ''

    def text(name):
        return bridge._cell_text(cell(name)).strip()

    keys = {}
    if profile == 'posts':
        for name in bridge.LINK_COLUMNS:
            raw = cell(name)
            for part in raw if isinstance(raw, list) else [raw]:
                if isinstance(part, dict):
                    part = part.get('link') or part.get('text')
                if part is None:
                    continue
                if not isinstance(part, str):
                    raise ProofreadError('云端作品链接格式异常，请检查官方动态表')
                key = link_key(part)
                if key:
                    keys[key] = name
        platform, vid = text('发布平台').lower(), text('作品ID')
        platform = bridge.CN_TO_PLATFORM.get(platform, platform)
        if platform in bridge.PLATFORM_TO_CN and re.fullmatch(r'[a-zA-Z0-9_-]+', vid):
            item = {'platform': platform, 'video_id': vid}
            key = link_key(bridge._page_url(item) or bridge._dyn_url(item))
            if key:
                keys.setdefault(key, '平台与作品 ID')
    elif profile == 'lives':
        url = bridge._norm_url(bridge._live_link_value(cell('直播链接1')))
        title, date = bridge._norm_live_title(text('直播标题')), day(cell('开始时间'))
        if url:
            keys['link:' + url] = '直播回放链接'
        if date and title:
            keys[f'date:{date}|{title}'] = '开始日期与直播标题'
    else:
        title = NAMES[profile]
        key = bridge._song_title_key(text(title))
        if key:
            keys[{'songs': 'song:', 'events': 'event:', 'merch': 'merch:'}[profile] + key] = title
    return keys


def cell_titles(values, schema):
    """行可以按列名或字段 ID 返回，两份值出现冲突时不替用户选择。"""
    if not isinstance(values, dict):
        raise ProofreadError('云端记录缺少有效的字段值，请重新读取')
    out = {}
    for key, value in values.items():
        title = schema[key]['fieldTitle'] if key in schema else key
        if title in out and out[title] != value:
            raise ProofreadError('同一列返回两种不同的值，已暂停本次校对')
        out[title] = value
    return out


def index(profile, names, records, cancel=None, *, explain=False, fields=()):
    if not isinstance(records, list):
        raise ProofreadError('云端记录格式异常，请重新读取')
    by_key, by_id, why = {}, {}, {}
    schema = {field["fieldID"]: field for field in fields}
    for record in records:
        if cancel and cancel():
            raise InterruptedError('校对已取消')
        if not isinstance(record, dict) or not isinstance(record.get('values'), dict):
            raise ProofreadError('云端记录格式异常，请重新读取')
        rid = record.get('recordID')
        if not isinstance(rid, str) or not rid.strip() or rid in by_id:
            raise ProofreadError('云端记录缺少唯一身份，请重新读取')
        by_id[rid] = cell_titles(record['values'], schema)
        for key, reason in identities(profile, names, by_id[rid]).items():
            by_key.setdefault(key, []).append(rid)
            if explain:
                why.setdefault(key, reason)
    return by_key, why if explain else by_id


def conflicts(profile, names, rows):
    """同一批存在相同主键、不同版本时，首行也需要暂停，防止顺序决定写入结果。"""
    if profile not in ('events', 'songs', 'lives', 'merch'):
        return {}
    groups, blocked = {}, {}
    for i, values in enumerate(rows):
        if not values:
            continue
        keys = identities(profile, names, values)
        if profile == 'events':
            version = day(values.get(names.get('活动日期')))
            reason = '本批有不同日期的同名活动，请核对场次'
        elif profile == 'lives':
            version = next((k for k in keys if k.startswith('link:')), '')
            reason = '本批同日同标题的直播回放不同，请核对场次'
        else:
            version = bridge._cell_text(values.get(names[NAMES[profile]])).strip().casefold()
            reason = '本批有同名不同版本的歌曲，请核对' if profile == 'songs' else '本批有相似周边名称，请核对'
        for key in keys:
            versions = groups.setdefault(key, {})
            versions.setdefault(version, []).append(i)
    for versions in groups.values():
        if len(versions) > 1:
            blocked.update({i: reason for indexes in versions.values() for i in indexes})
    return blocked


def compare(profile, names, values, cloud, seen, *, same_day=False):
    """强身份命中只跳过。弱证据或版本、日期冲突不自动写入。"""
    keys = identities(profile, names, values)
    if not keys:
        raise ProofreadError('最终字段缺少可核对的记录身份')
    primary = next(iter(keys))
    by_key, by_id = cloud
    duplicates = set(keys) & seen
    seen.update(keys)
    if duplicates:
        return primary, [], 'skip', '本批重复，已跳过'
    found = [k for k in keys if k in by_key]
    if profile == 'lives' and primary.startswith('link:') and primary in found:
        found = [primary]
    ids = sorted({rid for key in found for rid in by_key[key]})
    if ids:
        reasons = identities(profile, names, by_id[ids[0]])
        why = '、'.join(dict.fromkeys(reasons.get(k, keys[k]) for k in found))
        if len(ids) > 1:
            return primary, ids, 'error', f'{why}匹配多条记录，请人工核对'
        old = by_id[ids[0]]
        if profile == 'events':
            col = names.get('活动日期')
            d1, d2 = day(values.get(col)), day(old.get(col) or old.get(names.get('开始时间')))
            if d1 and d2 and d1 != d2:
                return primary, ids, 'error', '同名活动的日期不同，请核对场次'
        if profile == 'songs':
            col = names.get('歌曲名称')
            if bridge._cell_text(values.get(col)).strip().casefold() != bridge._cell_text(old.get(col)).strip().casefold():
                return primary, ids, 'error', '歌曲同名但版本标注不同，请核对'
        if profile == 'lives' and primary not in found:
            old_links = identities(profile, names, old)
            if any(k.startswith('link:') for k in old_links) or same_day:
                return primary, ids, 'error', '同日同标题但回放不一致，请核对直播场次'
        return primary, ids, 'skip', f'已按{why}匹配，保留原记录'
    if profile in ('events', 'merch'):
        title = bridge._cell_text(values.get(names[NAMES[profile]]))
        candidate = {'name': title, 'date': day(values.get(names.get('活动日期'))),
                     'city': bridge._cell_text(values.get(names.get('城市'))),
                     'type': bridge._cell_text(values.get(names.get('活动类型')))}
        check = bridge._event_synced if profile == 'events' else bridge._merch_synced
        for rid, old in by_id.items():
            adapted = {col: day(old.get(col)) if name in ('活动日期', '开始时间')
                       else bridge._cell_text(old.get(col)) for name, col in names.items()
                       if col and name in ('活动日期', '开始时间', '活动名称', '活动类型', '周边名称')}
            if check(candidate, [{'values': adapted}], names=names):
                return primary, [rid], 'error', '有相似的既有记录，请核对后再处理'
    return primary, [], 'add', '未匹配到已有记录，可新增'
