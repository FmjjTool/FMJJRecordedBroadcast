"""L3 media classification plans, bound to desktop settings and native files.

Capabilities are process-local, expiring and single-use. A confirmed execution
returns per-item observed effects; neither failures nor missing HTTP responses
authorize an automatic retry. Desktop settings and cache remain canonical.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import copy
import json
from datetime import datetime
import os
from pathlib import Path
import re
import secrets
import threading
import time

from image_sorter.constants import BUILTIN_FOLDERS, SUPPORTED_IMAGE_FORMATS, SUPPORTED_FORMATS
from image_sorter.core.classification import render_auto_rename_stem
from image_sorter.core import safe_cache
from image_sorter.core.shortcut_spec import browser_spec
from image_sorter.core import rename_library_spec as library
from . import image_sorter_guard as guard
from . import image_sorter_media as media
from . import media_tree_delete as tree_delete
from .image_sorter_guard import recording_directory
from .recording_file_store import RecordingPartialError

_LOCK = threading.RLock()
_SCANS, _PLANS = {}, {}
_TTL, _RECEIPT_TTL, _CAP = 300, 86400, 32
_TOKEN = re.compile(r'^[a-f0-9]{32}$')
_MAX_BATCH = 200
_NO_CONTINUATION = object()
_CLEAR_CONFIRMATION = 'permanent_clear_contents'
_MAX_CLEAR_DTO = 512 * 1024


def payload(raw, allowed, required=()):
    if type(raw) is not dict or set(raw) - set(allowed) or set(required) - set(raw):
        raise ValueError('媒体请求字段不正确，请刷新页面')
    return raw


@contextmanager
def context():
    from .config_manager import image_sorter_context_readonly_session
    with image_sorter_context_readonly_session() as value:
        if not value:
            raise ValueError('媒体设置不可用，请先完成初始设置')
        yield value


def _trim(table, ttl):
    now = time.monotonic()
    for key in list(table):
        item = table[key]
        age = now - item['created']
        if (not item.get('running') and not item.get('undo_claim')
                and age > (_RECEIPT_TTL if item.get('receipt') else ttl)):
            if table is _PLANS and item.get('action')=='undo':
                _release_undo(item,consumed=False)
            del table[key]


def _put(table, value):
    with _LOCK:
        _trim(table, _TTL)
        if len(table) >= _CAP:
            raise ValueError('媒体会话已达上限，请稍后重试')
        token = secrets.token_hex(16)
        table[token] = dict(value, created=time.monotonic())
        return token


def _stamp(value):
    return datetime.fromtimestamp(value / 1e9).strftime('%Y-%m-%d %H:%M:%S')


def _date_rows(rows, cache_root, budget):
    # Desktop fast grouping: a stat-matching cached timestamp, otherwise mtime.
    # Date strings are host-local, as in the desktop resolver; browsers must not
    # reinterpret them in their own timezone. This read never persists misses.
    with safe_cache.grouping_session(cache_root, check=budget.check) as cache:
        for row in rows:
            snapshot = row['snapshot']
            value = cache.timestamp(str(Path(row['base']) / row['rel']),
                                    snapshot['size'], snapshot['mtime_ns'], row['created_ns'])
            row['grouping_timestamp'] = snapshot['mtime_ns'] / 1e9 if value is None else value
            row['date_source'] = 'mtime' if value is None else 'cache'
            try:
                value = row['grouping_timestamp']
                date = datetime.fromtimestamp(value) if value > 0 else None
            except (ValueError, OSError, OverflowError):
                date = None
            if date is None:
                row['date_keys'] = ['date/unknown', 'date/unknown/month', 'date/unknown/day']
                row['date_labels'] = ['未知', '??', '??']
                row['date_label'] = '未知日期'
            else:
                year, month, day = date.strftime('%Y'), date.strftime('%m'), date.strftime('%d')
                row['date_keys'] = ['date/' + year, 'date/' + year + '/' + month,
                                    'date/' + year + '/' + month + '/' + day]
                row['date_labels'] = [year + '年', month + '月', day + '日']
                row['date_label'] = date.strftime('%Y-%m-%d')


def _date_groups(items, rows):
    groups = {}
    for index, row in rows:
        for depth, key in enumerate(row['date_keys']):
            group = groups.setdefault(key, {'key': key, 'parent': row['date_keys'][depth - 1] if depth else '',
                'label': row['date_labels'][depth], 'depth': depth, 'count': 0})
            group['count'] += 1
    return sorted(groups.values(), key=lambda group: (group['key'].startswith('date/unknown'),
                  tuple(-int(part) for part in group['key'].split('/')[1:]) if not group['key'].startswith('date/unknown') else (), group['depth']))


def _target(root, name):
    return str(Path(root) / guard.relative(name))


def targets(settings, folder=''):
    base = settings['work_dir']
    if not base:
        return []
    base = guard.root(base)
    folder=guard.relative(folder) if folder else ''
    result, observed = [], {}
    with recording_directory(base,folder) as owner:
        names = owner.names(guard.MAX_ENTRIES)
        for name in names:
            if name.startswith('.'):
                continue
            try:
                with recording_directory(base, guard.relative(folder+'/'+name if folder else name)) as child:
                    observed[name] = child.directory_snapshot()
            except ValueError:
                # Plain regular files may coexist in the classification root;
                # links/unsupported nodes must never become target folders.
                owner.snapshot(name)
    for name in dict.fromkeys([*(BUILTIN_FOLDERS.values() if not folder else []), *observed]):
        result.append({'name': name, 'target': folder+'/'+name if folder else name,
                       'builtin': not folder and name in BUILTIN_FOLDERS.values(),
                       'semantic_key': next((key for key, value in BUILTIN_FOLDERS.items()
                                             if not folder and value == name), ''),
                       'exists': name in observed})
    return result


def folder_overview(folder=''):
    if type(folder) is not str:
        raise ValueError('分类目录不正确')
    folder=guard.relative(folder) if folder else ''
    with context() as ctx:
        return {'folder':folder,'parent':folder.rpartition('/')[0],
                'targets':targets(ctx['settings'],folder)}


def overview():
    with context() as ctx:
        settings = copy.deepcopy(ctx['settings'])
        folders = []
        for index, base in enumerate(settings['source_folders']):
            with recording_directory(guard.root(base)):
                folders.append({'index': index, 'path': base})
        return {'folders': folders, 'work_dir': settings['work_dir'],
                'work_dir_name': Path(settings['work_dir']).name if settings['work_dir'] else '',
                'targets': targets(settings), 'can_write': bool(settings['work_dir']),
                'settings': settings, 'revision': ctx['revision'],
                'shortcut_spec': browser_spec(settings.get('shortcuts', {}),
                                              valid=ctx.get('shortcuts_valid', False)),
                'rename_library_spec': dict(library.browser_spec(),
                    valid=ctx.get('rename_library_valid', False),
                    reason=ctx.get('rename_library_reason', '')),
                'note': '写操作先预览再确认；删除移入「删除」目录。视频预览为首帧，另存不会覆盖源文件。'}


def _take_continuation(token):
    if type(token) is not str or _TOKEN.fullmatch(token) is None:
        raise ValueError('续扫描回执标识不正确')
    with _LOCK:
        _trim(_PLANS, _TTL)
        stored = _PLANS.get(token)
        if (stored is None or stored.get('running') or stored.get('after_scan_used')
                or stored.get('undo_claim') or stored.get('undo_consumed')
                or stored.get('undo_version', 0) != 0):
            raise ValueError('续扫描回执已失效或已经使用，请手动重新扫描')
        result, rows = stored.get('receipt'), stored.get('rows', [])
        info = stored.get('_continuation')
        if (stored.get('action') not in {'copy', 'move', 'delete'} or not info
                or type(result) is not dict or result.get('status') != 'completed'
                or result.get('plan_id') != token or not rows
                or type(result.get('ok')) is not int or result['ok'] != len(rows)
                or type(result.get('failed')) is not int or result['failed'] != 0
                or type(result.get('items')) is not list or len(result['items']) != len(rows)):
            raise ValueError('仅完整核实的分类成功回执可自动前进')
        expected = [row['ref'] for row in rows]
        actual = result['items']
        if (len(set(expected)) != len(expected)
                or [item.get('ref') for item in actual if type(item) is dict] != expected
                or any(type(item) is not dict or item.get('status') != 'completed'
                       or item.get('verified') is not True
                       or item.get('classified_recorded') is not True for item in actual)):
            raise ValueError('分类逐项回执不完整，请手动核对后重新扫描')
        # Consume before any scan, cancellation or filesystem read. A lost
        # response authorizes manual reread, never another automatic attempt.
        stored['after_scan_used'] = True
        _SCANS.pop(info['source_scan'], None)
        return copy.deepcopy(info)


def scan(kind='all', keyword='', limit=500, *, sort_order=None, sample_size=None,
         review_target='', after_plan_id=_NO_CONTINUATION,
         is_cancelled=None, on_progress=None):
    continuation = None
    if after_plan_id is not _NO_CONTINUATION:
        if (kind, keyword, limit, sort_order, sample_size, review_target) != ('all', '', 500, None, None, ''):
            raise ValueError('续扫描不能覆盖原会话查询')
        continuation = _take_continuation(after_plan_id)
        query = continuation['query']
        kind, keyword, limit = query['kind'], query['keyword'], query['limit']
        sort_order, sample_size, review_target = query['sort_order'], query['sample_size'], query['review_target']
    if type(kind) is not str or kind not in {'all', 'image', 'video'}:
        raise ValueError('媒体类型不正确')
    if type(keyword) is not str or len(keyword) > 200 or any(ord(c) < 32 for c in keyword):
        raise ValueError('搜索词不正确')
    if type(limit) is not int or not 1 <= limit <= 2000:
        raise ValueError('显示数量应为 1–2000')
    if sort_order is not None and (type(sort_order) is not str or sort_order not in {'path', 'create_time', 'random'}):
        raise ValueError('媒体排序不正确')
    if sample_size is not None and (type(sample_size) is not int or not 1 <= sample_size <= 2000):
        raise ValueError('抽样数量应为 1–2000')
    if type(review_target) is not str:
        raise ValueError('复检目录不正确')
    budget = guard.Budget(is_cancelled, on_progress)
    with context() as ctx:
        settings = ctx['settings']
        if continuation:
            if ctx['revision'] != continuation['revision']:
                raise ValueError('媒体设置已经变化，请手动重新扫描')
            target = continuation['work_root']
            with recording_directory(target['base']) as owner:
                if owner.root_identity != target['identity']:
                    raise ValueError('分类工作根目录已经变化，请手动重新扫描')
        bases = settings['source_folders']
        if review_target:
            if not settings['work_dir']:
                raise ValueError('请先设置分类工作目录')
            bases = [_target(settings['work_dir'], review_target)]
        rows, seen, roots = [], set(), []
        for base in bases:
            observed = guard.observe(base, formats=SUPPORTED_FORMATS, budget=budget)
            roots.append({'base': observed['root'], 'identity': observed['identity']})
            if continuation and roots[-1] not in continuation['roots']:
                raise ValueError('媒体源根目录已经变化，请手动重新扫描')
            for row in observed['rows']:
                identity = tuple(row['snapshot']['identity'])
                if identity in seen:
                    continue
                seen.add(identity)
                parent, _, name = row['rel'].rpartition('/')
                rows.append(dict(row, base=observed['root'], root_identity=observed['identity'],
                                 directory=observed['entries'][parent], name=name,
                                 kind='image' if Path(name).suffix.lower() in SUPPORTED_IMAGE_FORMATS else 'video'))
            budget.report(len(rows), max(1, len(rows)), '媒体目录已完整扫描')
        if continuation and roots != continuation['roots']:
            raise ValueError('媒体源根目录已经变化，请手动重新扫描')
        _date_rows(rows, ctx['cache_root'], budget)
        order = sort_order or settings['sort_order']
        if order == 'random':
            secrets.SystemRandom().shuffle(rows)
        elif order == 'create_time':
            rows.sort(key=lambda row: (-row['grouping_timestamp'], str(Path(row['base']) / row['rel']).lower()))
        else:
            rows.sort(key=lambda row: (row['base'].casefold(), row['rel'].casefold(), row['rel']))
        matches = [(index, row) for index, row in enumerate(rows)
                   if (kind == 'all' or row['kind'] == kind)
                   and keyword.casefold() in row['name'].casefold()]
        if continuation:
            by_identity = {tuple(row['snapshot']['identity']): (index, row) for index, row in matches}
            matches = [by_identity[tuple(identity)] for identity in continuation['members']
                       if tuple(identity) in by_identity]
        elif sample_size is not None:
            matches = secrets.SystemRandom().sample(matches, min(sample_size, len(matches)))
        session = {'revision': ctx['revision'], 'roots': roots,
                   'query': {'kind': kind, 'keyword': keyword, 'limit': limit,
                             'sort_order': order, 'sample_size': sample_size, 'review_target': review_target},
                   'members': [row['snapshot']['identity'] for _, row in matches[:limit]]}
        token = _put(_SCANS, {'revision': ctx['revision'], 'rows': rows, 'continuation': session})
        items = [dict(ref=f'{token}:{index}', name=row['name'], folder=Path(row['base']).name,
                      kind=row['kind'], is_image=row['kind']=='image', size=row['snapshot']['size'],
                      mtime=_stamp(row['snapshot']['mtime_ns']),
                       created=_stamp(row['created_ns']), date_key=row['date_keys'][-1],
                       date_keys=row['date_keys'], date_label=row['date_label'], date_source=row['date_source'])
                 for index, row in matches[:limit]]
        result = {'scan_id': token, 'kind': kind, 'keyword': keyword, 'items': items,
                'date_groups': _date_groups(items, matches[:limit]), 'date_groups_scope': 'shown',
                'shown': len(items), 'total_files':len(rows),
                'images':sum(row['kind']=='image' for row in rows),
                'videos':sum(row['kind']=='video' for row in rows),
                'bytes':sum(row['snapshot']['size'] for row in rows),
                'truncated':len(matches)>limit, 'limit':limit, 'sort_order':order,
                'review_target':review_target, 'sample_size':sample_size,
                'note':'扫描标识五分钟内有效；复检与抽样不改变源目录设置。'}
        if continuation:
            preferred = tuple(continuation.get('preferred') or ())
            result['after_plan_id'] = after_plan_id
            result['next_ref'] = next((f'{token}:{index}' for index, row in matches[:limit]
                                       if tuple(row['snapshot']['identity']) == preferred),
                                      items[0]['ref'] if items else '')
        return result


def _selected(refs, revision, maximum=_MAX_BATCH):
    if type(refs) is not list or not 1 <= len(refs) <= maximum:
        raise ValueError(f'请选择 1–{maximum} 个媒体')
    selected, seen = [], set()
    with _LOCK:
        _trim(_SCANS, _TTL)
        for ref in refs:
            if type(ref) is not str or re.fullmatch('[a-f0-9]{32}:[0-9]{1,5}', ref) is None:
                raise ValueError('媒体标识无效，请重新扫描')
            token, index = ref.split(':')
            stored = _SCANS.get(token)
            if stored is None or stored['revision'] != revision or int(index) >= len(stored['rows']):
                raise ValueError('扫描或设置已过期，请重新扫描')
            row = copy.deepcopy(stored['rows'][int(index)])
            identity = tuple(row['snapshot']['identity'])
            if identity in seen:
                raise ValueError('选择中包含同一媒体的重复标识')
            seen.add(identity)
            selected.append(dict(row, ref=ref))
    return selected


@contextmanager
def _opened(row, *, write=False):
    with guard.opened_file(row['base'], row['rel'], write=write,
                          expected_root=row['root_identity'], expected=row['snapshot']) as opened:
        owner, name, snapshot = opened
        guard.namespace(owner, row['directory'], root_identity=row['root_identity'])
        yield owner, name, snapshot


def read_media(ref, *, details=False, is_cancelled=None):
    budget = guard.Budget(is_cancelled)
    with context() as ctx:
        row = _selected([ref], ctx['revision'])[0]
        with _opened(row) as (owner, name, snapshot):
            snapshot = dict(guard.meta(snapshot), sha256=guard.digest(owner, name, snapshot, budget))
            return {'info': media.metadata(owner,name,snapshot,cancel=is_cancelled)} if details else media.preview(owner,name,snapshot,cancel=is_cancelled)


_PLAYBACK_MIMES = {'.mp4': 'video/mp4', '.m4v': 'video/mp4',
    '.mov': 'video/quicktime', '.mkv': 'video/x-matroska', '.webm': 'video/webm',
    '.avi': 'video/x-msvideo', '.flv': 'video/x-flv', '.ts': 'video/mp2t',
    '.mts': 'video/mp2t', '.m2ts': 'video/mp2t'}


class _PlaybackSource:
    """Trusted source factory; configuration/validation pins do not span idle.

    The dedicated input retains its file/ancestor pins. Every range read
    rechecks the scan, revision and namespace while configuration is pinned
    only for that short operation, never for the browser's idle lifetime.
    """
    def __init__(self, ref):
        if type(ref) is not str or re.fullmatch('[a-f0-9]{32}:[0-9]{1,5}', ref) is None:
            raise ValueError('媒体标识无效，请重新扫描')
        self._ref, self._reader = ref, None
        self._used = self._ready = self._close_attempted = False
        self._close_ok = True
        self.size, self.content_type = 0, ''

    @staticmethod
    def _check(check):
        if not callable(check) or check() is not None:
            raise ValueError('媒体播放已停止')

    def open(self, check, charge):
        from .media_playback_input import MediaPlaybackInput, PlaybackReceipt
        if self._used or self._close_attempted:
            raise ValueError('媒体播放源已使用')
        self._used = True
        self._check(check)
        if not callable(charge):
            raise ValueError('媒体读取预算不可用')
        budget = guard.Budget(lambda: self._check(check))
        with context() as ctx:
            row = _selected([self._ref], ctx['revision'])[0]
            mime = _PLAYBACK_MIMES.get(Path(row['name']).suffix.lower())
            if row['kind'] != 'video' or mime is None:
                raise ValueError('此媒体不支持普通视频播放')
            with _opened(row) as (owner, name, snapshot):
                # Both the existing W18 digest and the independent input's
                # verification are charged before consuming any source bytes.
                charge(2 * snapshot['size'])
                value = dict(guard.meta(snapshot), sha256=guard.digest(owner, name, snapshot, budget))
                self._row, self._revision, self._snapshot = copy.deepcopy(row), ctx['revision'], value
                self.size, self.content_type = value['size'], mime
                receipt = PlaybackReceipt(tuple(value['identity']), value['size'],
                                          value['mtime_ns'], value['sha256'])
                # The original W18 owner still pins the exact name/namespace
                # while the new read-only owner opens and verifies its stream.
                self._reader = MediaPlaybackInput(owner.path / name, receipt)
                self._reader.open(check)
                self._check(check)
        self._ready = True
        return self

    @contextmanager
    def _validated(self, check):
        if not self._ready or self._close_attempted:
            raise ValueError('媒体播放源已停止')
        self._check(check)
        with context() as ctx:
            if ctx['revision'] != self._revision:
                raise ValueError('媒体设置已变化，请重新扫描')
            row = _selected([self._ref], ctx['revision'])[0]
            if row != self._row:
                raise ValueError('媒体扫描内容已变化，请重新扫描')
            with _opened(row) as (_, _, snapshot):
                if guard.meta(snapshot) != guard.meta(self._snapshot):
                    raise ValueError('媒体内容已变化，请重新扫描')
                self._check(check)
                yield
                self._check(check)

    def check(self, check):
        with self._validated(check):
            self._reader.check(check)

    def read_at(self, offset, count, check):
        with self._validated(check):
            return self._reader.read_at(offset, count, check)

    def close(self):
        if self._close_attempted:
            return self._close_ok
        self._close_attempted, self._ready = True, False
        try:
            self._close_ok = self._reader is None or self._reader.close() is True
        except BaseException:
            self._close_ok = False
        return self._close_ok


class _LivePlaybackSource(_PlaybackSource):
    """One LIVP source and its canonical, permanently published video.

    The existing extractor owns publication; this source only owns the two
    consumer leases. An unconfirmed derived close keeps the original pinned.
    """
    def __init__(self, ref):
        super().__init__(ref)
        self._derived = None
        self._extraction_uncertain = False
        self._config_selection = None

    def open(self, check, charge):
        from .media_playback_input import MediaPlaybackInput, PlaybackReceipt
        from .config_manager import image_sorter_playback_context_readonly_session
        from image_sorter.core.media_info_extractor import (
            MediaInfoExtractor, LivePhotoVideoError, live_photo_cache_path,
            MAX_LIVP_ARCHIVE_BYTES, MAX_LIVP_VIDEO_BYTES)
        from .archive_output import ArchivePublishedFile
        if self._used or self._close_attempted:
            raise ValueError('媒体播放源已使用')
        self._used = True
        self._check(check)
        if not callable(charge):
            raise ValueError('媒体读取预算不可用')
        budget = guard.Budget(lambda: self._check(check))
        with image_sorter_playback_context_readonly_session() as (ctx, selection):
            self._config_selection = selection
            row = _selected([self._ref], ctx['revision'])[0]
            if row['kind'] != 'image' or Path(row['name']).suffix.lower() != '.livp':
                raise ValueError('此媒体不支持实况视频播放')
            with _opened(row) as (owner, name, snapshot):
                if type(snapshot['size']) is not int or not 0 < snapshot['size'] <= MAX_LIVP_ARCHIVE_BYTES:
                    raise ValueError('实况图片超过读取预算')
                # The original digest and independent input verification are
                # reserved before either pass, just as for ordinary videos.
                if charge(2 * snapshot['size']) is not None:
                    raise ValueError('媒体读取预算不可用')
                self._check(check)
                value = dict(guard.meta(snapshot), sha256=guard.digest(owner, name, snapshot, budget))
                self._row, self._revision, self._snapshot = copy.deepcopy(row), ctx['revision'], value
                receipt = PlaybackReceipt(tuple(value['identity']), value['size'],
                                          value['mtime_ns'], value['sha256'])
                original = owner.path / name
                self._reader = MediaPlaybackInput(original, receipt)
                self._reader.open(check)

                def prepare_check():
                    self._check(check)
                    self._reader.check(check)

                prepare_check()
                output = live_photo_cache_path(original, ctx['cache_root'])
                # An exception outside the strict cleanup contract is unknown.
                # Only a positively classified rejection releases this pin.
                self._extraction_uncertain = True
                try:
                    self._derived = MediaInfoExtractor.extract_live_photo_video(
                        original, output, keep_pinned=True, check=prepare_check,
                        charge=charge, strict=True)
                except LivePhotoVideoError as error:
                    self._extraction_uncertain = error.cleanup_ok is not True
                    raise
                if type(self._derived) is not ArchivePublishedFile:
                    raise ValueError('实况视频发布结果未核实')
                self._extraction_uncertain = False
                prepare_check()
                self._derived.check()
                size = self._derived.size
                mime = _PLAYBACK_MIMES.get(self._derived.path.suffix.lower())
                if type(size) is not int or not 0 < size <= MAX_LIVP_VIDEO_BYTES or mime is None:
                    raise ValueError('实况视频发布结果未核实')
                self.size, self.content_type = size, mime
                prepare_check()
                self._derived.check()
        self._ready = True
        return self

    @contextmanager
    def _validated(self, check):
        from .config_manager import image_sorter_playback_context_readonly_session
        if not self._ready or self._close_attempted or self._config_selection is None:
            raise ValueError('媒体播放源已停止')
        self._check(check)
        with image_sorter_playback_context_readonly_session(self._config_selection) as (ctx, selection):
            if selection is not self._config_selection or ctx['revision'] != self._revision:
                raise ValueError('媒体设置已变化，请重新扫描')
            row = _selected([self._ref], ctx['revision'])[0]
            if row != self._row:
                raise ValueError('媒体扫描内容已变化，请重新扫描')
            with _opened(row) as (_, _, snapshot):
                if guard.meta(snapshot) != guard.meta(self._snapshot):
                    raise ValueError('媒体内容已变化，请重新扫描')
                self._check(check)
                yield
                self._check(check)

    def check(self, check):
        with self._validated(check):
            self._reader.check(check)
            self._derived.check()
            self._reader.check(check)

    def read_at(self, offset, count, check):
        with self._validated(check):
            self._reader.check(check)
            block = self._derived.read_at(offset, count, lambda: self._reader.check(check))
            self._reader.check(check)
            return block

    def close(self):
        if self._close_attempted:
            return self._close_ok
        self._close_attempted, self._ready = True, False
        self._close_ok = False
        if self._extraction_uncertain:
            return False
        try:
            # Derived close is single-shot. Never release the original source
            # or its manager slot while the derived cleanup remains unknown.
            if self._derived is not None and self._derived.close() is not True:
                return False
            self._close_ok = self._reader is None or self._reader.close() is True
        except BaseException:
            self._close_ok = False
        return self._close_ok


class _SelectingPlaybackSource:
    """Defer all location/scan reads until the admitted preparation."""
    def __init__(self, ref):
        # Reuse the ordinary source's no-IO reference validation.
        self._ordinary = _PlaybackSource(ref)
        self._ref, self._source = ref, None
        self._used = self._close_attempted = False
        self._close_ok = True
        self.size, self.content_type = 0, ''

    def _check(self, check):
        if self._close_attempted:
            raise ValueError('媒体播放源已停止')
        _PlaybackSource._check(check)
        if self._close_attempted:
            raise ValueError('媒体播放源已停止')

    def open(self, check, charge):
        if self._used or self._close_attempted:
            raise ValueError('媒体播放源已使用')
        self._used = True
        self._check(check)
        if not callable(charge):
            raise ValueError('媒体读取预算不可用')
        with context() as ctx:
            self._check(check)
            row = _selected([self._ref], ctx['revision'])[0]
            live = row['kind'] == 'image' and Path(row['name']).suffix.lower() == '.livp'
            self._check(check)
        self._check(check)
        self._source = _LivePlaybackSource(self._ref) if live else self._ordinary
        self._source.open(lambda: self._check(check), charge)
        self._check(check)
        self.size, self.content_type = self._source.size, self._source.content_type
        return self

    def check(self, check):
        self._check(check)
        if self._source is None:
            raise ValueError('媒体播放源未准备')
        self._source.check(lambda: self._check(check))

    def read_at(self, offset, count, check):
        self._check(check)
        if self._source is None:
            raise ValueError('媒体播放源未准备')
        return self._source.read_at(offset, count, lambda: self._check(check))

    def close(self):
        if self._close_attempted:
            return self._close_ok
        self._close_attempted = True
        try:
            self._close_ok = self._source is None or self._source.close() is True
        except BaseException:
            self._close_ok = False
        return self._close_ok


def playback_source(ref):
    """Internal L3 factory; the instance manager owns open/close admission."""
    return _SelectingPlaybackSource(ref)



def _unique(name, occupied):
    guard.leaf(name)
    candidate = name
    for number in range(10001):
        if candidate.casefold() not in occupied:
            occupied.add(candidate.casefold())
            return candidate
        path = Path(name)
        candidate = f'{path.stem} ({number+1}){path.suffix}'
        guard.leaf(candidate)
    raise ValueError('同名文件过多，请更换目标目录')


def _target_state(settings, name, *, allow_builtin=False,allow_missing=False):
    if not settings['work_dir']:
        raise ValueError('请先设置分类工作目录')
    base, name = guard.root(settings['work_dir']), guard.relative(name)
    folder,_,leaf=name.rpartition('/')
    with recording_directory(base,folder) as parent:
        root_state = {'identity':parent.directory_snapshot()['identity'], 'names':parent.names(guard.MAX_ENTRIES)}
        root_id = parent.root_identity
        if leaf not in root_state['names']:
            if not allow_missing and (not allow_builtin or name not in BUILTIN_FOLDERS.values()):
                raise ValueError('目标分类目录不存在')
            return {'base':base,'name':name,'leaf':leaf,'folder':folder,
                    'exists':False,'root_identity':root_id,'parent':root_state}
        with recording_directory(base,name) as target:
            state={'identity':target.directory_snapshot()['identity'],'names':target.names(guard.MAX_ENTRIES)}
    return {'base':base,'name':name,'leaf':leaf,'folder':folder,
            'exists':True,'root_identity':root_id,'parent':root_state,'directory':state}


def _clear_public(value):
    """Full manifest must survive the final output policy without rewriting."""
    from .output_privacy import json_bytes
    encoded = json_bytes(value)
    if type(encoded) is not bytes or len(encoded) > _MAX_CLEAR_DTO:
        raise ValueError('清空名单超过完整确认预算，请缩小目录范围')
    decoded = json.loads(encoded)
    nodes = 0
    def same(left,right):
        nonlocal nodes
        nodes += 1
        if nodes > 18000 or type(left) is not type(right):
            return False
        if type(left) is dict:
            nodes += len(left)
            return set(left)==set(right) and all(same(v,right[k]) for k,v in left.items())
        if type(left) is list:
            return len(left)==len(right) and all(same(a,b) for a,b in zip(left,right))
        return type(left) in (str,int,bool,type(None)) and left==right
    if not same(value,decoded):
        raise ValueError('清空名单无法完整准确展示，已拒绝操作')
    return value


def _clear_counts(items):
    return {'files':sum(v['kind']!='directory' for v in items),
        'media_files':sum(v['kind']=='media' for v in items),
        'other_files':sum(v['kind']=='other_file' for v in items),
        'directories':sum(v['kind']=='directory' for v in items),
        'bytes':sum(v['size'] for v in items if v['kind']!='directory')}


def _clear_forbidden(ctx):
    # Native deletion owner pins these configured directories without reading
    # their contents. Alias/ancestor comparisons use native identities.
    return list(dict.fromkeys([*ctx['settings']['source_folders'],
        str(Path(ctx['cache_root']).parent)]))


def _clear_receipt_base(token,stored):
    rows=stored['clear_items'];hashes=stored['clear_snapshot']['media_md5']
    count=stored['clear_counts']['media_files']
    return {'plan_id':token,'action':'folder_clear','name':stored['name'],
        'status':'rejected','irreversible':True,'root_retained':None,
        'can_retry':False,'count':len(rows),'counts':copy.deepcopy(stored['clear_counts']),
        'ok':0,'failed':len(rows),
        'ledger':{'state':'not_started' if count else 'not_applicable',
            'media_files':count,'unique_hashes':len(hashes),'verified_hashes':0},
        'items':[{'entry_id':row['entry_id'],'rel':row['rel'],'kind':row['kind'],
            'status':'not_attempted','deletion_verified':False,
            'classified_recorded':False if row['ledger_required'] else None} for row in rows],
        'summary':'清空尚未开始；不会自动重试或继续删除。'}


def _plan_folder_clear(raw,budget,cancel,progress):
    payload(raw,{'action','name'},{'action','name'})
    name=guard.relative(raw['name'])
    with context() as ctx:
        if not ctx['settings']['work_dir']:
            raise ValueError('请先设置分类工作目录')
        base=guard.root(ctx['settings']['work_dir'])
        def notify(value):
            budget.report(value['entries'],tree_delete.MAX_ENTRIES,'校验完整清空名单')
        snapshot=tree_delete.observe(base,name,formats=SUPPORTED_FORMATS,
            forbidden_roots=_clear_forbidden(ctx),cancel=cancel,progress=notify)
        budget.check()
        items=[]
        for row in snapshot['entries']:
            directory=row['kind']=='directory'
            required=not directory and bool(row['md5'])
            items.append({'entry_id':row['entry_id'],'rel':row['path'],
                'kind':'directory' if directory else 'media' if required else 'other_file',
                'size':0 if directory else row['size'],'ledger_required':required})
        if sum(len(v['rel'].encode('utf-8')) for v in items)>65536:
            raise ValueError('清空名单名称超过完整确认预算，请缩小范围')
        stored={'revision':ctx['revision'],'action':'folder_clear','name':name,'rows':[],
            'clear_base':base,'clear_snapshot':snapshot,'clear_items':items,
            'clear_counts':_clear_counts(items),'cache_root':ctx['cache_root']}
        result={'plan_id':'0'*32,'expires_in':_TTL,'action':'folder_clear','name':name,
            'count':len(items),'items':copy.deepcopy(items),'counts':copy.deepcopy(stored['clear_counts']),
            'irreversible':True,'confirmation':_CLEAR_CONFIRMATION,
            'non_media_policy':'included_explicitly',
            'md5_policy':'commit_all_supported_media_before_delete',
            'summary':'永久删除此目录的全部内容，保留目录本身；非媒体文件也包含在内，不支持撤销。'}
        _clear_public(result)
        # Prove even the largest terminal receipt is displayable before minting
        # deletion authority. No partial/truncated list may become executable.
        _clear_public(_clear_receipt_base('0'*32,stored))
        result['plan_id']=_put(_PLANS,stored)
        return _clear_public(result)


def _execute_folder_clear(token,stored,budget,cancel,progress):
    result=_clear_receipt_base(token,stored)
    owner=None;native_result=None;ledger_attempted=False
    try:
        _clear_public(result)
        with context() as ctx:
            if (ctx['revision']!=stored['revision'] or ctx['cache_root']!=stored['cache_root']
                    or guard.root(ctx['settings']['work_dir'])!=stored['clear_base']):
                raise ValueError('清空设置已变化')
            def notify(value):
                budget.report(value['entries'],tree_delete.MAX_ENTRIES,'核验永久清空实际结果')
            with ExitStack() as stack:
                owner=stack.enter_context(tree_delete.pinned_tree(stored['clear_base'],stored['name'],
                    stored['clear_snapshot'],formats=SUPPORTED_FORMATS,
                    forbidden_roots=_clear_forbidden(ctx),cancel=cancel,progress=notify))
                budget.check()
                hashes=stored['clear_snapshot']['media_md5']
                if hashes:
                    ledger_attempted=True
                    result['ledger']['state']='uncertain'
                    with safe_cache.session(ctx['cache_root'],check=budget.check,verified_close=True) as cache:
                        cache.mark(hashes)
                    result['ledger'].update(state='recorded',verified_hashes=len(hashes))
                    for item in result['items']:
                        if item['kind']=='media':
                            item['classified_recorded']=True
                native_result=owner.delete_all(before_delete=lambda:
                    result['ledger']['state'] in {'recorded','not_applicable'})
            # Tree finalizers update the same receipt only after every owned
            # close is verified. Never publish a pre-close successful result.
            if owner.close_status!='verified':
                raise ValueError('清空会话关闭未核实')
        if native_result is None or owner.close_status!='verified':
            raise ValueError('清空回执未核实')
        result['status']=native_result['status']
    except (guard.Cancelled,media.MediaCancelled,tree_delete.TreeCancelled):
        result['status']='partial' if result['ledger']['state']=='recorded' else 'uncertain' if ledger_attempted else 'cancelled'
    except Exception as exc:
        uncertain=(ledger_attempted and result['ledger']['state']!='recorded'
            or getattr(exc,'close_status','')=='uncertain'
            or owner is not None and owner.close_status!='verified')
        result['status']='uncertain' if uncertain else 'partial' if result['ledger']['state']=='recorded' else 'rejected'
    finally:
        if native_result is not None:
            by_id={v['entry_id']:v for v in native_result['entries']}
            for item in result['items']:
                actual=by_id[item['entry_id']]
                item['deletion_verified']=actual['deletion_verified'] is True
                item['status']='completed' if item['deletion_verified'] else actual['status']
            if native_result['status']=='uncertain' or native_result['close_status']=='uncertain':
                result['status']='uncertain'
            elif (result['status'] in {'cancelled','rejected'}
                    and (result['ledger']['state']=='recorded'
                         or any(v['deletion_verified'] for v in result['items']))):
                result['status']='partial'
            if native_result['target_verified'] and native_result['close_status']=='verified':
                result['root_retained']=True
        if result['ledger']['state']=='uncertain':
            for item in result['items']:
                if item['kind']=='media':
                    item['classified_recorded']=None
        result['ok']=sum(v['deletion_verified'] for v in result['items'])
        result['failed']=len(result['items'])-result['ok']
        result['summary']=(f'永久清空实际删除并核实 {result["ok"]} 项，未完成 {result["failed"]} 项；'
            f'MD5 状态 {result["ledger"]["state"]}，清空状态 {result["status"]}。不会自动重试，不支持撤销。')
        with _LOCK:
            stored['running']=False
            stored['receipt']=copy.deepcopy(result)
    return _public_receipt(token,stored)


def plan(raw, *, is_cancelled=None, on_progress=None):
    payload(raw, {'action','refs','target','name','new_name','options','original_plan_id','next_ref','template_name','tags'}, {'action'})
    action=raw['action']
    if type(action) is not str or action not in {'copy','move','delete','rename','output','folder_create','folder_rename','folder_archive','folder_clear','undo'}:
        raise ValueError('媒体操作不正确')
    budget=guard.Budget(is_cancelled,on_progress)
    if action=='undo':
        return _plan_undo(raw,budget)
    if action=='folder_clear':
        return _plan_folder_clear(raw,budget,is_cancelled,on_progress)
    with context() as ctx:
        settings=ctx['settings']
        folder=action.startswith('folder_')
        allowed=({'action','name','new_name'} if action=='folder_rename' else
                 {'action','name'} if folder else
                 {'action','refs','name','template_name','tags'} if action=='rename' else
                 {'action','refs','options','target'} if action=='output' else
                 {'action','refs'} if action=='delete' else {'action','refs','target'})
        if action in {'copy','move','delete'}:
            allowed = allowed | {'next_ref'}
        payload(raw,allowed,{'action','name'} if folder else {'action','refs'})
        if folder:
            name=guard.relative(raw.get('name'))
            if name in BUILTIN_FOLDERS.values() and action!='folder_create':
                raise ValueError('内置分类目录不能改名或归档')
            target=_target_state(settings,name,allow_missing=action=='folder_create')
            base=target['base']
            state=target['parent']
            if action=='folder_create':
                if target['leaf'].casefold() in {value.casefold() for value in state['names']}:
                    raise ValueError('同名目录或文件已经存在')
                new_name=name
                new_leaf=target['leaf']
            else:
                target['tree']=guard.observe(_target(base,name),formats=None,budget=budget)
                new_leaf=(guard.leaf(raw.get('new_name')) if action=='folder_rename'
                          else '.fmjj-image-sorter-archived-'+secrets.token_hex(12))
                new_name=target['folder']+'/'+new_leaf if target['folder'] else new_leaf
                if new_leaf.casefold() in {value.casefold() for value in state['names']}:
                    raise ValueError('同名目录或文件已经存在')
            rows=[]
            visible=[{'name':name,'target_name':new_name,'target':Path(base).name}]
            stored={'revision':ctx['revision'],'action':action,'target':target,'name':name,
                    'new_name':new_name,'new_leaf':new_leaf,'rows':rows}
        else:
            rows=_selected(raw['refs'],ctx['revision'])
            continuation = None
            if 'next_ref' in raw:
                hint = raw['next_ref']
                if type(hint) is not str:
                    raise ValueError('下一媒体提示不正确')
                source_scan = rows[0]['ref'].split(':')[0]
                if any(row['ref'].split(':')[0] != source_scan for row in rows):
                    raise ValueError('自动前进仅支持同一次扫描的媒体')
                with _LOCK:
                    source = _SCANS.get(source_scan)
                    continuation = copy.deepcopy((source or {}).get('continuation'))
                if not continuation or continuation['revision'] != ctx['revision']:
                    raise ValueError('自动前进会话已失效，请重新扫描')
                members = {tuple(identity) for identity in continuation['members']}
                removed = {tuple(row['snapshot']['identity']) for row in rows}
                if not removed.issubset(members):
                    raise ValueError('自动前进媒体不在本轮显示范围')
                preferred = None
                if hint:
                    candidate = _selected([hint],ctx['revision'])[0]
                    preferred = tuple(candidate['snapshot']['identity'])
                    if hint.split(':')[0] != source_scan or preferred not in members or preferred in removed:
                        raise ValueError('下一媒体提示不属于本轮剩余媒体')
                continuation['members'] = [identity for identity in continuation['members']
                                           if tuple(identity) not in removed]
                continuation.update(source_scan=source_scan, preferred=preferred)
            if action=='rename' and len(rows)!=1:
                raise ValueError('每次只能重命名一个媒体')
            if action=='rename':
                if ('name' in raw) == ('template_name' in raw):
                    raise ValueError('请在手动名称与已保存模板中选择一种')
                template = None
                if 'template_name' in raw or 'tags' in raw:
                    if not ctx.get('rename_library_valid', False):
                        raise ValueError('重命名库无法核实，请先明确重置并保存')
                    selected_tags = library.selected_tags(raw.get('tags', []), settings['rename_tags'])
                else:
                    selected_tags = []
                if 'template_name' in raw:
                    key = raw['template_name']
                    if type(key) is not str or key not in settings['rename_templates']:
                        raise ValueError('所选模板不存在，请重新读取设置')
                    template = settings['rename_templates'][key]
                    name = None
                else:
                    name=guard.leaf(raw['name'])
                    if not Path(name).suffix:
                        name+=Path(rows[0]['name']).suffix
                    if Path(name).suffix.lower() != Path(rows[0]['name']).suffix.lower():
                        raise ValueError('重命名不能改变媒体扩展名')
                target=None
            else:
                target=_target_state(settings,BUILTIN_FOLDERS['deleted'] if action=='delete' else raw.get('target'),allow_builtin=True)
            options=media.output_options(raw.get('options')) if action=='output' else None
            occupied=set(value.casefold() for value in (target.get('directory',{}).get('names',[]) if target else rows[0]['directory']['names']))
            visible=[]
            for index,row in enumerate(rows):
                budget.report(index,len(rows),'校验媒体计划')
                if target and os.path.normcase(str(Path(row['base'])/Path(row['rel']).parent))==os.path.normcase(_target(target['base'],target['name'])):
                    raise ValueError('媒体已在目标分类目录，请选择其它目录')
                with _opened(row) as (owner,source,snapshot):
                    if snapshot['size']<=0:
                        raise ValueError('空媒体文件不能分类，请先核对源文件')
                    snapshot=dict(guard.meta(snapshot),sha256=guard.digest(owner,source,snapshot,budget))
                    row['snapshot']=snapshot
                    if action!='rename':
                        row['md5']=guard.digest(owner,source,snapshot,budget,'md5')
                    output_name=name if action=='rename' else row['name']
                    if action=='rename':
                        suffix = Path(row['name']).suffix if template is not None else Path(name).suffix
                        if template is not None:
                            info=media.metadata(owner,source,snapshot,cancel=is_cancelled)
                            source_path=Path(row['base'])/row['rel']
                            stem=render_auto_rename_stem(template,source_path,source_path,info)
                            if not stem:
                                raise ValueError('模板命名结果为空，请修改模板')
                        else:
                            stem=Path(name).stem
                        output_name=library.append_tags(stem,selected_tags,settings['rename_tags'])+suffix
                    elif action=='output':
                        if row['kind']!=options['kind']:
                            raise ValueError('另存选项与媒体类型不一致')
                        output_name=Path(row['name']).stem+'.'+options['format']
                    elif action in {'copy','move','delete'} and settings['auto_rename_enabled']:
                        info=media.metadata(owner,source,snapshot,cancel=is_cancelled)
                        stem=render_auto_rename_stem(settings['auto_rename_pattern'],Path(_target(target['base'],target['name']))/row['name'],Path(row['base'])/row['rel'],info)[:150].rstrip(' ._')
                        if not stem:
                            raise ValueError('自动命名结果为空，请修改模板')
                        output_name=stem+Path(row['name']).suffix
                    if action=='rename':
                        if output_name.casefold() in occupied:
                            raise ValueError('新名称已存在或仅大小写不同')
                        guard.leaf(output_name)
                        row['target_name']=output_name
                    else:
                        row['target_name']=_unique(output_name,occupied)
                visible.append({'ref':row['ref'],'name':row['name'],'target_name':row['target_name'],'target':target['name'] if target else '原目录'})
            stored={'revision':ctx['revision'],'action':action,'target':target,'options':options,'rows':rows,'cache_root':ctx['cache_root']}
            if continuation is not None:
                continuation['work_root'] = {'base': target['base'], 'identity': target['root_identity']}
                stored['_continuation'] = continuation
        token=_put(_PLANS,stored)
        return {'plan_id':token,'expires_in':_TTL,'action':action,'count':len(visible),'items':visible,
                'summary':f'待确认 {len(visible)} 项媒体操作；执行前将重新核验内容与目标目录。'}


def receipt(token):
    if type(token) is not str or _TOKEN.fullmatch(token) is None:
        raise ValueError('计划标识不正确')
    with _LOCK:
        _trim(_PLANS,_TTL)
        item=_PLANS.get(token)
        if item is None:
            raise ValueError('计划已过期或服务已重启；请先核对目录，勿自动重试')
        if item.get('receipt') is not None:
            return _public_receipt(token,item)
        return {'plan_id':token,'status':'running' if item.get('running') else 'ready','ok':0,'failed':0,'items':[],
                'summary':'操作正在执行，请等待实际回执' if item.get('running') else '计划尚未执行'}


def _open_execution(stored,stack,budget):
    action,target=stored['action'],stored['target']
    owners={}
    def acquire(base,folder,write):
        key=(os.path.normcase(base),folder.casefold(),write)
        if key not in owners:
            owners[key]=stack.enter_context(recording_directory(base,folder,write=write))
        return owners[key]
    if target:
        parent=acquire(target['base'],target['folder'],True)
        guard.namespace(parent,target['parent'],root_identity=target['root_identity'])
        if target['exists']:
            destination=acquire(target['base'],target['name'],True)
            guard.namespace(destination,target['directory'],root_identity=target['root_identity'])
        else:
            destination=None
    else:
        destination=None
    for row in stored['rows']:
        budget.check()
        folder,_,name=row['rel'].rpartition('/')
        owner=acquire(row['base'],folder,action in {'move','delete','rename'})
        guard.namespace(owner,row['directory'],root_identity=row['root_identity'])
        snapshot=owner.snapshot(name)
        if not guard.same(row['snapshot'],snapshot) or guard.digest(owner,name,snapshot,budget)!=row['snapshot']['sha256']:
            raise ValueError('媒体内容与已确认计划不一致，请重新扫描')
        row['owner']=owner
    if target and not target['exists']:
        budget.check()
        guard.create_folder(parent,target['leaf'])
        stored['created_target']=True
        destination=acquire(target['base'],target['name'],True)
    return destination


def _capture_undo(stored,destination,stack,budget,observed):
    """Capture inverse authority before the original execution leases close.

    Moved files remain owned by their original native pin. Reopening the new
    pathname would both lose that authority and conflict with deny-delete
    sharing, so all post-effect content checks use the retained file owner.
    """
    directories,owners,keys=[],[],{}
    def directory(base,folder,owner):
        key=(os.path.normcase(base),folder.casefold())
        if key not in keys:
            keys[key]=len(directories);owners.append(owner)
            directories.append({'base':base,'folder':folder,'root_identity':owner.root_identity,
                'state':{'identity':owner.directory_snapshot()['identity'],'names':owner.names(guard.MAX_ENTRIES)}})
        return keys[key]
    def endpoint(base,folder,name,namespace_owner,file_owner,snapshot):
        index=directory(base,folder,namespace_owner)
        if snapshot is None:
            if name.casefold() in {value.casefold() for value in namespace_owner.names(guard.MAX_ENTRIES)}:
                raise ValueError('原媒体位置未核实为空')
            current=None
        else:
            current=file_owner.snapshot(name,expected=guard.meta(snapshot))
            digest=guard.digest(file_owner,name,current,budget)
            if digest!=snapshot['sha256']:
                raise ValueError('媒体写后内容未核实')
            current=dict(guard.meta(current),sha256=digest)
        return {'directory':index,'name':name,'snapshot':current}
    action=stored['action'];retained=action in {'copy','output'}
    proof={'revision':stored['revision'],'action':action,'directories':directories,'rows':[]}
    for row,actual,file_owner in observed:
        budget.check();folder=row['rel'].rpartition('/')[0];source=row['owner']
        original=endpoint(row['base'],folder,row['name'],source,source,row['snapshot'] if retained else None)
        target=stored['target']
        current=endpoint(target['base'] if target else row['base'],target['name'] if target else folder,
            row['target_name'],destination if target else source,file_owner,actual)
        proof['rows'].append({'ref':row['ref'],'name':row['target_name'],
            'target_name':row['target_name'] if retained else row['name'],
            'current':current,'original':original})
    if retained:
        base=stored['target']['base']
        owner=stack.enter_context(recording_directory(base))
        proof['work_directory']=directory(base,'',owner)
    for descriptor,owner in zip(directories,owners):
        guard.namespace(owner,descriptor['state'],root_identity=descriptor['root_identity'])
    return proof


def _release_undo(stored,*,consumed):
    # Caller holds _LOCK. Expiry and a proven no-effect attempt may release a
    # claim; any possible effect permanently consumes the original authority.
    original=_PLANS.get(stored.get('original_plan_id'))
    if (original is not None and original.get('undo_claim')==stored.get('claim')
            and original.get('undo_version')==stored.get('original_version')):
        original.pop('undo_claim',None);original.pop('undo_plan_id',None)
        original['undo_version']+=1
        if consumed:
            original['undo_consumed']=True


def _undo_info(stored):
    if stored.get('action')=='undo':
        return None
    if stored.get('undo_consumed'):
        return {'available':False,'state':'consumed','reason':'文件撤销已产生或可能产生变化；请核对回执，不能再次撤销。'}
    if stored.get('undo_claim'):
        child=_PLANS.get(stored.get('undo_plan_id'))
        state='running' if child and child.get('running') else 'planned'
        return {'available':False,'state':state,'reason':'此回执已有文件撤销计划，请完成该计划或等待计划过期。'}
    if stored.get('receipt',{}).get('status')!='completed' or not stored.get('_undo_proof'):
        return {'available':False,'state':'unavailable','reason':'仅本次服务中带完整文件证据的成功回执可预览文件撤销；目录操作与历史回执暂不支持。'}
    return {'available':True,'state':'available','reason':'仅撤销文件变化；MD5 分类记录保留，已创建的分类目录保留。'}


def _public_receipt(token,stored):
    result=copy.deepcopy(stored['receipt'])
    if stored['action']=='folder_clear':
        return _clear_public(result)
    undo=_undo_info(stored)
    if undo is not None:
        result['undo']=undo
    return result


def _open_undo(proof,stack,budget):
    """Pin and preflight the complete inverse batch before any effect."""
    owners=[]
    for descriptor in proof['directories']:
        budget.check()
        owner=stack.enter_context(recording_directory(descriptor['base'],descriptor['folder'],write=True))
        guard.namespace(owner,descriptor['state'],root_identity=descriptor['root_identity'])
        owners.append(owner)
    for row in proof['rows']:
        for endpoint in (row['original'],row['current']):
            budget.check();owner=owners[endpoint['directory']];name=endpoint['name'];expected=endpoint['snapshot']
            if expected is None:
                if name.casefold() in {value.casefold() for value in owner.names(guard.MAX_ENTRIES)}:
                    raise ValueError('原媒体位置已被占用，文件撤销不会覆盖')
            else:
                current=owner.snapshot(name,expected=guard.meta(expected))
                if guard.digest(owner,name,current,budget)!=expected['sha256']:
                    raise ValueError('媒体版本与原回执不一致，已拒绝文件撤销')
        current=owners[row['current']['directory']]
        target=owners[proof['work_directory'] if proof['action'] in {'copy','output'} else row['original']['directory']]
        if current.root_identity[0]!=target.root_identity[0]:
            raise ValueError('文件撤销目前仅支持同一 NTFS 卷')
    for descriptor,owner in zip(proof['directories'],owners):
        guard.namespace(owner,descriptor['state'],root_identity=descriptor['root_identity'])
    budget.check()
    return owners


def _plan_undo(raw,budget):
    payload(raw,{'action','original_plan_id'},{'action','original_plan_id'})
    original_id=raw['original_plan_id']
    if type(original_id) is not str or _TOKEN.fullmatch(original_id) is None:
        raise ValueError('原回执标识不正确')
    with _LOCK:
        _trim(_PLANS,_TTL);original=_PLANS.get(original_id)
        if (original is None or original.get('running') or original.get('action')=='undo'
                or original.get('receipt',{}).get('status')!='completed'
                or not original.get('_undo_proof') or original.get('undo_consumed')
                or original.get('undo_claim')):
            raise ValueError('此回执不能新建文件撤销计划；请核对原回执或已有撤销计划')
        claim=secrets.token_hex(16);original['undo_claim']=claim
        original['undo_version']=original.get('undo_version',0)+1
        version=original['undo_version'];proof=copy.deepcopy(original['_undo_proof'])
    stored={'revision':proof['revision'],'action':'undo','original_plan_id':original_id,
        'claim':claim,'original_version':version,'proof':proof,'rows':[]}
    try:
        with context() as ctx:
            if ctx['revision']!=proof['revision']:
                raise ValueError('媒体设置已经变化，请核对原操作')
            with ExitStack() as stack:
                owners=_open_undo(proof,stack,budget)
                recovery=None
                if proof['action'] in {'copy','output'}:
                    recovery=guard.leaf('撤销恢复-'+secrets.token_hex(12))
                    root_owner=owners[proof['work_directory']]
                    if recovery.casefold() in {value.casefold() for value in root_owner.names(guard.MAX_ENTRIES)}:
                        raise ValueError('恢复目录名称冲突，请重新预览')
                stored['recovery_dir']=recovery
                visible=[{'ref':row['ref'],'name':row['name'],'target_name':row['target_name'],
                    'target':recovery or '原目录'} for row in proof['rows']]
                stored['rows']=visible
                token=_put(_PLANS,stored)
                with _LOCK:
                    original['undo_plan_id']=token
        return {'plan_id':token,'expires_in':_TTL,'action':'undo','count':len(visible),'items':visible,
            'original_plan_id':original_id,'recovery_dir':recovery,'classification_records':'retained_unproven',
            'summary':'待确认文件撤销；移动、删除及改名恢复原位置，复制和另存产物移入专用恢复目录。MD5 分类记录与已创建目录保留。'}
    except Exception:
        with _LOCK:
            _release_undo(stored,consumed=False)
        raise


def _execute_undo(token,stored,budget):
    proof=stored['proof'];rows=proof['rows'];effect=False;possible=False
    result={'plan_id':token,'action':'undo','original_plan_id':stored['original_plan_id'],
        'status':'rejected','ok':0,'failed':0,'items':[],'classification_records':'retained_unproven'}
    try:
        with context() as ctx:
            if ctx['revision']!=stored['revision']:
                raise ValueError('媒体设置已经变化，请重新核对原回执')
            with ExitStack() as stack:
                owners=_open_undo(proof,stack,budget)
                recovery=None
                if stored['recovery_dir']:
                    root_owner=owners[proof['work_directory']];budget.check();possible=True
                    actual=guard.create_folder(root_owner,stored['recovery_dir']);effect=True
                    result['recovery_dir']=stored['recovery_dir']
                    descriptor=proof['directories'][proof['work_directory']]
                    recovery=stack.enter_context(recording_directory(descriptor['base'],stored['recovery_dir'],write=True))
                    if recovery.directory_snapshot()['identity']!=actual['identity'] or recovery.names(guard.MAX_ENTRIES):
                        raise RecordingPartialError({'recovery_created':True,'verified':False})
                for index,row in enumerate(rows):
                    budget.report(index,len(rows),'执行已确认的文件撤销')
                    current=row['current'];owner=owners[current['directory']]
                    target=recovery or owners[row['original']['directory']]
                    item={key:row[key] for key in ('ref','name','target_name')}
                    item.update(status='uncertain',verified=False,classified_recorded=False)
                    result['items'].append(item);possible=True
                    try:
                        actual=guard.move_file(owner,current['name'],current['snapshot'],target,row['target_name'],budget)
                        effect=True
                        # The moved file is still pinned by owner. Validate that
                        # pin and both namespace effects before releasing it.
                        verified=owner.snapshot(row['target_name'],expected=guard.meta(actual))
                        if (guard.digest(owner,row['target_name'],verified,budget)!=current['snapshot']['sha256']
                                or current['name'].casefold() in {name.casefold() for name in owner.names(guard.MAX_ENTRIES)}
                                or row['target_name'] not in target.names(guard.MAX_ENTRIES)):
                            raise RecordingPartialError({'moved':True,'verified':False})
                        item.update(status='completed',verified=True)
                    except RecordingPartialError as exc:
                        item['effect']=exc.receipt
                        raise
        result['status']='completed'
    except (guard.Cancelled,media.MediaCancelled):
        result['status']='partial' if effect else 'uncertain' if possible else 'cancelled'
        result['reason']='文件撤销已取消，请核对逐项回执'
    except RecordingPartialError as exc:
        possible=True;result['status']='uncertain'
        result['reason']='文件或恢复目录可能已变化，写后核对未完成；不能再次撤销'
        result['effect']=exc.receipt
    except Exception as exc:
        result['status']='partial' if effect else 'uncertain' if possible else 'rejected'
        result['reason']=str(exc) if isinstance(exc,ValueError) else '文件撤销未完成，请核对实际回执'
    finally:
        attempted={item['ref'] for item in result['items']}
        for row in rows:
            if row['ref'] not in attempted:
                result['items'].append({key:row[key] for key in ('ref','name','target_name')}|
                    {'status':'not_attempted','verified':False,'classified_recorded':False})
        result['ok']=sum(item['status']=='completed' and item.get('verified') for item in result['items'])
        result['failed']=len(rows)-result['ok'];result['can_repreview']=not (effect or possible)
        result['summary']=f'文件撤销实际完成 {result["ok"]} 项，未完成 {result["failed"]} 项；MD5 分类记录保留。状态 {result["status"]}'
        with _LOCK:
            _release_undo(stored,consumed=effect or possible)
            stored['running']=False;stored['receipt']=copy.deepcopy(result)
    return result


def _folder_effect(stored,budget):
    budget.check()
    target=stored['target']
    base=target['base']
    proof={'name':stored['name'],'target_name':stored['new_name'],'changed':False,'verified':False}
    try:
        with recording_directory(base,target['folder'],write=True) as owner:
            guard.namespace(owner,target['parent'],root_identity=target['root_identity'])
            if stored['action']=='folder_create':
                budget.check()
                actual=guard.create_folder(owner,stored['new_leaf'])
            else:
                before=target['tree']
                after=guard.observe(_target(base,stored['name']),formats=None,budget=budget)
                if before!=after:
                    raise ValueError('分类目录内容已经变化，请重新预览')
                actual=guard.rename_folder(base,stored['name'],stored['new_leaf'],target['directory'],budget,internal=True)
            proof['changed']=True
            with recording_directory(base,stored['new_name']) as observed:
                if observed.directory_snapshot()['identity']!=actual['identity']:
                    raise ValueError('分类目录写后身份未核实')
        return {'name':stored['name'],'target_name':stored['new_name'],'status':'completed','verified':True}
    except RecordingPartialError:
        raise
    except Exception:
        if proof['changed']:
            raise RecordingPartialError(proof) from None
        raise


def execute(raw, *, is_cancelled=None, on_progress=None):
    payload(raw,{'plan_id','confirmed','irreversible_confirmation'},{'plan_id','confirmed'})
    token=raw['plan_id']
    if raw['confirmed'] is not True or type(token) is not str or _TOKEN.fullmatch(token) is None:
        raise ValueError('请确认有效的媒体预览计划')
    with _LOCK:
        _trim(_PLANS,_TTL)
        stored=_PLANS.get(token)
        if stored is None:
            raise ValueError('计划已过期，请核对目录后重新预览')
        if stored.get('running') or stored.get('receipt'):
            raise ValueError('此计划已提交；请查看原计划回执，不要重复执行')
        if stored['action']=='folder_clear':
            if (type(raw.get('irreversible_confirmation')) is not str
                    or raw['irreversible_confirmation']!=_CLEAR_CONFIRMATION):
                raise ValueError('请明确确认永久清空目录内容，操作不可撤销')
        elif 'irreversible_confirmation' in raw:
            raise ValueError('此媒体操作不接受永久清空确认字段')
        if stored['action']=='undo':
            original=_PLANS.get(stored['original_plan_id'])
            if (original is None or original.get('undo_claim')!=stored['claim']
                    or original.get('undo_version')!=stored['original_version']
                    or original.get('undo_consumed')):
                raise ValueError('文件撤销授权已变化，请核对原回执')
        stored['running']=True
    budget=guard.Budget(is_cancelled,on_progress)
    if stored['action']=='undo':
        return _execute_undo(token,stored,budget)
    if stored['action']=='folder_clear':
        return _execute_folder_clear(token,stored,budget,is_cancelled,on_progress)
    rows=stored['rows']
    result={'plan_id':token,'status':'rejected','ok':0,'failed':0,'items':[]}
    effect=False
    try:
        with context() as ctx:
            if ctx['revision']!=stored['revision']:
                raise ValueError('媒体设置已经变化，请重新预览')
            if stored['action'].startswith('folder_'):
                try:
                    item=_folder_effect(stored,budget)
                except RecordingPartialError as exc:
                    effect=True
                    result['items'].append({'name':stored['name'],'target_name':stored['new_name'],
                                            'status':'uncertain','verified':False,'effect':exc.receipt})
                    raise
                effect=True
                result['items'].append(item)
            else:
                with ExitStack() as stack:
                    cache=(stack.enter_context(safe_cache.session(ctx['cache_root'],check=budget.check))
                           if stored['action']!='rename' else None)
                    destination=_open_execution(stored,stack,budget)
                    effect=bool(stored.get('created_target'))
                    observed=[]
                    for index,row in enumerate(rows):
                        budget.report(index,len(rows),'执行已确认的媒体操作')
                        owner=row['owner']
                        item={key:row[key] for key in ('ref','name','target_name')}
                        item.update(status='uncertain',verified=False,classified_recorded=False)
                        try:
                            if stored['action']=='rename':
                                owner.rename(row['name'],row['target_name'],expected=row['snapshot'])
                                effect=True
                                try:
                                    actual=owner.snapshot(row['target_name'])
                                    verified=actual['identity']==row['snapshot']['identity'] and owner.hash(row['target_name'],max_bytes=guard.MAX_FILE_BYTES,check=budget.check)==row['snapshot']['sha256']
                                    if not verified:
                                        raise ValueError('媒体改名后内容未核实')
                                except Exception:
                                    raise RecordingPartialError({'renamed':True,'verified':False})
                            elif stored['action']=='output':
                                actual=media.output(owner,row['name'],row['snapshot'],destination,row['target_name'],stored['options'],cancel=is_cancelled,on_progress=on_progress)
                            elif stored['action']=='copy':
                                actual=guard.copy_file(owner,row['name'],row['snapshot'],destination,row['target_name'],budget)
                            else:
                                actual=guard.move_file(owner,row['name'],row['snapshot'],destination,row['target_name'],budget)
                            effect=True
                            item.update(status='completed',verified=True)
                            result['items'].append(item)
                            observed.append((row,dict(guard.meta(actual),sha256=actual.get('sha256',row['snapshot']['sha256'])),
                                destination if stored['action'] in {'copy','output'} else owner))
                            if cache is not None:
                                # Another save is not the same content as its source.
                                value=row['md5']
                                if stored['action']=='output':
                                    value=guard.digest(destination,row['target_name'],actual,budget,'md5')
                                cache.mark([value,row['md5']])
                                item['classified_recorded']=True
                        except RecordingPartialError as exc:
                            effect=True
                            item.update(status='uncertain',effect=exc.receipt,reason='文件已发生变化，写后核对未完成')
                            if item not in result['items']:
                                result['items'].append(item)
                            raise
                        except Exception:
                            if item not in result['items']:
                                item['status']='failed'
                                result['items'].append(item)
                            raise
                    try:
                        stored['_undo_proof']=_capture_undo(stored,destination,stack,budget,observed)
                    except Exception:
                        # A file success is not inverse authority. If any final
                        # proof cannot be retained under these leases, disable
                        # undo without fabricating a post-lease observation.
                        stored.pop('_undo_proof',None)
        result['status']='completed'
    except (guard.Cancelled,media.MediaCancelled):
        result['status']='partial' if effect else 'cancelled'
        result['reason']='操作已取消，请核对逐项回执'
    except RecordingPartialError as exc:
        effect=True
        if not any(item['status']=='uncertain' for item in result['items']):
            result['items'].append({'name':stored.get('name',(stored.get('target') or {}).get('name','')),
                                    'status':'uncertain','verified':False,'effect':exc.receipt})
        result['status']='uncertain'
        result['reason']='文件或目录可能已经变化，写后核对未完成；请先核对实际回执'
    except Exception as exc:
        effect=effect or bool(stored.get('created_target'))
        uncertain=any(item['status']=='uncertain' for item in result['items'])
        result['status']='uncertain' if uncertain else 'partial' if effect else 'rejected'
        result['reason']=str(exc) if isinstance(exc,ValueError) else '媒体操作未完成，请核对实际回执'
    finally:
        for row in rows:
            row.pop('owner',None)
        attempted={item.get('ref') for item in result['items']}
        for row in rows:
            if row['ref'] not in attempted:
                result['items'].append({key:row[key] for key in ('ref','name','target_name')} | {
                    'status':'not_attempted','verified':False,'classified_recorded':False})
        result['ok']=sum(item['status']=='completed' and item.get('verified') for item in result['items'])
        result['failed']=len(rows or [None])-result['ok']
        result['summary']=f'实际完成 {result["ok"]} 项，未完成 {result["failed"]} 项；状态 {result["status"]}'
        if stored.get('created_target'):
            result['created_target']=stored['target']['name']
    # Configuration CAS must happen after the read-only settings pin closes.
    if result['status']=='completed' and stored['action'] in {'folder_rename','folder_archive'}:
        try:
            from .config_manager import save_image_sorter_settings
            with context() as current:
                configured=list(current['settings']['classified_target_folders'])
                revision=current['revision']
                if revision!=stored['revision']:
                    raise ValueError('目录已经变化，但设置版本已变化')
            old_path=str(Path(stored['target']['base'])/stored['name'])
            old=os.path.normcase(old_path)
            replacement=str(Path(stored['target']['base'])/stored['new_name'])
            changed=[]
            for value in configured:
                key=os.path.normcase(os.path.normpath(value))
                if key==old or key.startswith(old+os.sep):
                    changed.append(replacement+os.path.normpath(value)[len(old_path):]
                                   if stored['action']=='folder_rename' else None)
                else:
                    changed.append(value)
            if changed!=configured:
                save_image_sorter_settings({'classified_target_folders':[value for value in changed if value is not None]},revision)
        except Exception:
            result.update(status='partial',reason='目录已变化，但分类目录记录未同步；请核对设置')
            result['summary']=f'目录已变化；分类目录记录未同步，状态 partial'
    with _LOCK:
        stored['running']=False
        stored['receipt']=copy.deepcopy(result)
        return _public_receipt(token,stored)


def save_settings(raw):
    payload(raw,{'revision','patch','confirmed'},{'revision','patch','confirmed'})
    if raw['confirmed'] is not True:
        raise ValueError('请确认设置变更')
    from .config_manager import save_image_sorter_settings
    patch=raw['patch']
    if type(patch) is not dict:
        raise ValueError('媒体设置不正确')
    with ExitStack() as stack:
        for key in ('source_folders','classified_target_folders'):
            if key in patch:
                if type(patch[key]) is not list or len(patch[key])>(32 if key=='source_folders' else 128):
                    raise ValueError('目录列表不正确')
                for value in patch[key]:
                    stack.enter_context(recording_directory(guard.root(value)))
        if patch.get('work_dir'):
            stack.enter_context(recording_directory(guard.root(patch['work_dir'])))
        with context() as current:
            work=patch.get('work_dir',current['settings']['work_dir'])
            if 'classified_target_folders' in patch:
                for value in patch['classified_target_folders']:
                    if not work or os.path.commonpath([guard.root(work),guard.root(value)]).casefold()!=guard.root(work).casefold() or guard.root(value).casefold()==guard.root(work).casefold():
                        raise ValueError('分类目录必须位于工作目录内')
        saved=save_image_sorter_settings(patch,raw['revision'])
    return {'settings':saved['settings'],'revision':saved['revision'],'summary':'媒体设置已按版本保存'}


def _classified_roots(settings):
    if not settings['work_dir']:
        return []
    work=guard.root(settings['work_dir'])
    result=[]
    candidates=[str(Path(work)/name) for name in BUILTIN_FOLDERS.values()]+settings['classified_target_folders']
    for value in candidates:
        base=guard.root(value)
        try:
            rel=Path(base).relative_to(Path(work)).as_posix()
        except ValueError:
            raise ValueError('已分类目录超出工作目录，请先核对媒体设置') from None
        rel=guard.relative(rel)
        state=_target_state(settings,rel,allow_missing=True)
        if not state['exists']:
            continue
        key=os.path.normcase(base)
        if any(key==os.path.normcase(old) or key.startswith(os.path.normcase(old)+os.sep) for old in result):
            continue
        result=[old for old in result if not os.path.normcase(old).startswith(key+os.sep)]
        result.append(base)
    return result


def analysis(refs, *, duplicates=False, keep_rule='latest', is_cancelled=None,on_progress=None):
    if type(keep_rule) is not str or keep_rule not in {'latest','manual'}:
        raise ValueError('重复文件保留规则不正确')
    budget=guard.Budget(is_cancelled,on_progress)
    with context() as ctx:
        rows=_selected(refs,ctx['revision'],guard.MAX_ENTRIES)
        groups={}
        with safe_cache.session(ctx['cache_root'],check=budget.check) as cache:
            classified=cache.classified()
            if not duplicates and ctx['settings']['work_dir']:
                for base in _classified_roots(ctx['settings']):
                    observed=guard.observe(base,formats=SUPPORTED_FORMATS,budget=budget)
                    for row in observed['rows']:
                        with guard.opened_file(base,row['rel'],expected_root=observed['identity'],expected=row['snapshot']) as (owner,name,snapshot):
                            classified.add(guard.digest(owner,name,snapshot,budget,'md5'))
            for index,row in enumerate(rows):
                budget.report(index,len(rows),'计算媒体内容 MD5')
                with _opened(row) as (owner,name,snapshot):
                    value=guard.digest(owner,name,snapshot,budget,'md5')
                groups.setdefault(value,[]).append(row)
        if duplicates:
            result=[]
            for group in groups.values():
                if len(group)<2:
                    continue
                if keep_rule=='latest':
                    group.sort(key=lambda row:(row['snapshot']['mtime_ns'],row['rel']),reverse=True)
                result.append([row['ref'] for row in group])
            return {'groups':result,'duplicate_count':sum(map(len,result)),
                    'summary':f'检测到 {len(result)} 组重复文件，共 {sum(map(len,result))} 个'}
        kept=[row['ref'] for value,group in groups.items() if value not in classified for row in group]
        return {'refs':kept,'kept':len(kept),'excluded':len(rows)-len(kept),
                'summary':f'已排除 {len(rows)-len(kept)} 个已分类文件，保留 {len(kept)} 个文件'}
