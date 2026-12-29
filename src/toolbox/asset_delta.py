"""资源归档增量核对，手动发现文件戳差异，通知路径和关联范围局部更新。"""

from __future__ import annotations

import json
import os
import stat
import time
from dataclasses import dataclass
from contextlib import nullcontext
from functools import lru_cache
from concurrent.futures import CancelledError
from pathlib import Path

from . import asset_archive, asset_index, asset_review
from .asset_catalog_paths import _bases, _key, _sources, _target, _within
from .asset_catalog_records import build_entry
from .asset_related import comment_source_stem
from .asset_scan import SCAN_SKIP_DIRS, _pinned_scan_directory, _scan_file_info
from .config_manager import configured_export_root, export_category_path
from .media_file_guard import valid_name
from .utils import _STEM_OWNER_FILE

IMAGE_EXTS = asset_archive.IMAGE_EXTENSIONS
VIDEO_EXTS = asset_archive.MEDIA_EXTENSIONS - IMAGE_EXTS
_MEDIA = asset_archive.MEDIA_EXTENSIONS
_DERIVED = {'media_files', 'archive_records', 'archive_aliases', 'archive_copies',
            'archive_conflict', 'src_dir', 'raw_data'}


def _compact_scopes(paths):
    """合并已包含的子路径，按祖先集合查询，避免逐对比较数千个变动。"""
    selected, result = set(), []
    for path in sorted(set(paths), key=lambda p: (len(p.parts), str(p))):
        if not any(parent in selected for parent in path.parents):
            selected.add(path)
            result.append(path)
    return result


def _identity(entry):
    return asset_archive.work_key(entry) or ('path', _key(entry['file_path']))


def _record(path, root):
    parts = path.relative_to(root).parts
    stem = path.stem[:-4] if path.stem.endswith('_raw') else path.stem
    return (path.suffix.lower() == '.json' and len(parts) in (1, 2)
            and (len(parts) == 1 or asset_archive.archive_platform(parts[0]))
            and not path.name.startswith('.') and not comment_source_stem(stem)
            and not stem.endswith('_raw'))


@dataclass
class Delta:
    items: list
    records: list
    removed_records: set
    changed_images: set
    removed_images: set
    image_signatures: dict
    force_images: set
    file_signatures: dict | None = None


def refresh_image_paths(changed, removed, model_path='', *, progress=None, cancel=None,
                         signatures=None, force=()):
    """精确失效/补齐图片特征；未配置模型时不加载推理依赖、不收集其它图片。"""
    bases = _bases(configured_export_root())
    inputs = set(changed) | set(removed) | set(force) | set(signatures or ())
    if len(inputs) > 100000:
        raise ValueError('asset_delta_limit')
    for p in inputs:
        if _target(p, bases).suffix.lower() not in IMAGE_EXTS:
            raise ValueError('asset_delta_path_invalid')
    from . import asset_image_vectors as vectors
    if signatures is not None:
        stale = vectors.changed_paths((p, *sig) for p, sig in signatures.items())
        changed = {p for p in changed if _key(p) in stale} | set(force)
    if not vectors.discard_paths(set(changed) | set(removed)):
        raise RuntimeError('asset_image_cache_update_failed')
    if not changed or not model_path:
        return None
    try:
        from .asset_image_search import prepare_index
        from .image_embedding import model_status
    except ImportError:
        return None
    if not model_status(model_path)['ready']:
        return None
    entries = [{'media_files': [{'path': p, 'type': 'image'} for p in sorted(changed)]}]
    return prepare_index(entries, model_path, progress=progress, cancel=cancel)


def update_catalog(export_root, kind, current, paths, metadata, *, progress=None,
                   cancel=None, saving=None, discover=False, entry_path=None):
    """桌面局部更新用例：核对、精确特征更新、事务保存；L2 只接收结果。"""
    if kind != f'entries:{asset_index.VER}' or not isinstance(metadata, dict):
        raise ValueError('asset_delta_scope_changed')
    def report(*args):
        if cancel and cancel():
            raise CancelledError
        if progress:
            progress(*args)
    if entry_path is not None:
        if discover or paths:
            raise ValueError('asset_delta_scope_changed')
        from .asset_entry_refresh import entry_paths
        paths = entry_paths(export_root, current, entry_path, progress=report)
    rematch = discover and metadata.get('archive_match_schema') != asset_archive.MATCH_SCHEMA
    result = reconcile(export_root, current, paths, progress=report, discover=discover,
                       file_signatures=metadata.get('file_signatures'),
                       single=entry_path is not None, rematch=rematch)
    if result.changed_images or result.removed_images:
        from .config_manager import load_convert_config_readonly
        refresh_image_paths(result.changed_images, result.removed_images,
                            str(load_convert_config_readonly().get('image_search_model') or ''),
                            progress=lambda p: report('更新变动图片特征', p['done'], p['total']),
                            cancel=cancel, signatures=result.image_signatures,
                            force=result.force_images)
    report('保存局部索引')
    if configured_export_root() != Path(export_root):
        raise ValueError('asset_delta_scope_changed')
    if saving:
        saving()
    metadata = dict(metadata)
    if (result.items != current or result.records or result.removed_records
            or result.changed_images or result.removed_images):
        metadata['change_revision'] = time.time_ns()
    if rematch:
        metadata['archive_match_schema'] = asset_archive.MATCH_SCHEMA
    if result.file_signatures is not None:
        metadata['file_signatures'] = result.file_signatures
    if not asset_index.save_view(export_root, result.items, kind, metadata,
                                 records=result.records, removed_records=result.removed_records):
        raise RuntimeError('asset_index_save_failed')
    return result, metadata


def reconcile(export_root, current, paths, *, progress=None, discover=False, file_signatures=None,
              single=False, rematch=False, _round=0, _started=None):
    """只读源文件；返回可事务保存的变更。失败/取消不发布部分清单，不全库兜底。"""
    root = configured_export_root()
    if _round > 8:
        raise ValueError('asset_delta_limit')
    if root != Path(export_root):
        raise ValueError('asset_delta_scope_changed')
    bases = _bases(root)
    video_root = export_category_path('video_data', root)
    started = time.monotonic() if _started is None else _started
    report = progress or (lambda *args: None)
    count = 0

    def check(stage='核对变动文件'):
        nonlocal count
        count += 1
        report(stage, count)
        if count > 100000 or time.monotonic() - started > 60:
            raise ValueError('asset_delta_limit')

    def forward(*args):
        if time.monotonic() - started > 60:
            raise ValueError('asset_delta_limit')
        report(*args)

    def target(value):
        return _target(value, bases)

    scopes = set()
    for p in paths:
        check()
        if len(scopes) >= 4096:
            raise ValueError('asset_delta_limit')
        scopes.add(target(p))
    scopes = _compact_scopes(scopes)
    if len(scopes) > 4096:
        raise ValueError('asset_delta_limit')
    requested = set(scopes)
    previous = None
    if file_signatures is not None:
        if type(file_signatures) is not dict or len(file_signatures) > 100000:
            raise ValueError('asset_delta_snapshot_invalid')
        previous = {}
        for index, (name, stamp) in enumerate(file_signatures.items()):
            if index % 128 == 0:
                forward('读取变动基线', index, len(file_signatures))
            if type(name) is not str:
                raise ValueError('asset_delta_snapshot_invalid')
            rel = Path(name)
            if (rel.anchor or not rel.parts or len(rel.parts) > 64
                    or len(name) > 16000 or not all(valid_name(p) for p in rel.parts)
                    or not any(_within(root / rel, base) for base in bases)
                    or type(stamp) not in (list, tuple) or len(stamp) != 5
                    or any(type(v) is not int for v in stamp)):
                raise ValueError('asset_delta_snapshot_invalid')
            previous[root / rel] = tuple(stamp)
    found, inventory = {}, {}

    def parent_directory(path, parent):
        if parent is not None:
            if parent.path != path:
                raise ValueError('asset_scan_directory_changed')
            # 递归扫描仍持有完整祖先链及父目录句柄，文件继续相对句柄打开。
            return nullcontext((None, parent))
        return _pinned_scan_directory(path)

    def inspect(path, depth=0, parent=None):
        check()
        if depth > 64:
            raise ValueError('asset_delta_limit')
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            # 缺失同样要锁定仍存在的祖先，不把不安全/不可访问当成已删除。
            ancestor = path.parent
            while not ancestor.exists() and ancestor != root:
                ancestor = ancestor.parent
            with parent_directory(ancestor, parent if ancestor == path.parent else None):
                if path.exists():
                    raise ValueError('asset_scan_directory_modified')
            return
        if stat.S_ISDIR(info.st_mode):
            if path.name.lower() in SCAN_SKIP_DIRS:
                return
            with _pinned_scan_directory(path, parent=parent) as (_, pinned):
                with os.scandir(path) as entries:
                    for entry in entries:
                        if not valid_name(entry.name):
                            raise ValueError('asset_delta_path_invalid')
                        inspect(path / entry.name, depth + 1, pinned)
        else:
            with parent_directory(path.parent, parent) as (_, directory):
                info = _scan_file_info(path)
                if info is None:
                    raise ValueError('asset_delta_file_unsafe')
                record = path.is_relative_to(video_root) and _record(path, video_root)
                if path.suffix.lower() in _MEDIA or record or path.name == _STEM_OWNER_FILE:
                    # NTFS 的路径 stat 仍可能给出创建时间，句柄 fstat 提供 ChangeTime。
                    # 只取元数据，不读取文件正文，并沿用普通单链接文件保护。
                    with directory.file(path.name) as stream:
                        pinned = os.fstat(stream.fileno())
                        if ((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) !=
                                (pinned.st_dev, pinned.st_ino, pinned.st_size, pinned.st_mtime_ns)):
                            raise ValueError('asset_scan_directory_modified')
                        info = pinned
                    inventory[path] = (info.st_mtime_ns, info.st_ctime_ns, info.st_size,
                                       info.st_dev, info.st_ino)
                    if path.suffix.lower() in _MEDIA or record:
                        found[path] = (info.st_mtime, info.st_size)

    # 手动刷新主动发现漏报及软件关闭期间的变化。仅枚举受控分类的文件元数据，
    # 随后的源记录读取、媒体归属和图片特征更新仍限定在差异闭包内。
    for path in (bases if discover else scopes):
        inspect(path)
    if discover:
        changed = {p for p in inventory if previous is None or previous.get(p) != inventory[p]}
        if previous is not None:
            changed.update(previous.keys() - inventory.keys())
        else:
            # 兼容没有文件戳的旧清单，未变采集记录继续复用原来的 SQL 解析缓存。
            sources = {Path(p) for it in current for p in _sources(it)}
            cache = asset_index.fetch_paths(sources)
            for p in sources:
                hit = cache.get(_key(p))
                raw = p.with_name(p.stem + '_raw.json')
                if hit and p in found and (*found[p], *found.get(raw, (None, None))) == tuple(hit[:4]):
                    changed.difference_update((p, raw))
            known = sources | {Path(m['path']) for it in current
                               for m in [*it.get('media_files', ()), *it.get('archive_copies', ())]}
            changed.update(p for p in known if p not in inventory)
        changed.update(requested)
        if len(changed) > 4096:
            changed = {p.parent for p in changed}
        if len(changed) > 4096:
            raise ValueError('asset_delta_limit')
        scopes = _compact_scopes(changed)
        scopes = [target(p) for p in scopes]

    scope_set = set(scopes)

    @lru_cache(maxsize=100000)
    def touched(path):
        path = Path(path)
        return path in scope_set or any(parent in scope_set for parent in path.parents)

    discovered = found
    if discover:
        found = {p: stamp for p, stamp in found.items() if touched(p)}
    if not scopes and not rematch:
        # 元数据核对无差异时不再重分全部媒体、不建立匹配索引、不核对视频副本。
        forward('完成局部核对')
        if configured_export_root() != root:
            raise ValueError('asset_delta_scope_changed')
        snapshot = inventory if discover else previous
        return Delta(asset_review.date_order(current, True), [], set(), set(), set(), {}, set(),
                     None if snapshot is None else {p.relative_to(root).as_posix(): list(stamp)
                                                     for p, stamp in sorted(snapshot.items())})

    old_by_id = {_identity(it): it for it in current}
    source_owner, media_owner, media_paths, old_media = {}, {}, set(), {}
    for item in current:
        check('定位关联作品')
        for path in _sources(item):
            source_owner[Path(path)] = item
        for media in [*item.get('media_files', ()), *item.get('archive_copies', ())]:
            path = Path(media['path'])
            # 缓存路径也要过同一词法边界，只有参与本轮读取时才校验磁盘链。
            if any(_within(path, base) for base in bases) and path.suffix.lower() in _MEDIA:
                media_paths.add(path)
                media_owner[path] = _identity(item)
                old_media[path] = media
    old_images = {p for p in media_paths if p.suffix.lower() in IMAGE_EXTS}
    old_paths = set(media_paths)
    media_paths = {p for p in media_paths if not touched(p)}
    media_paths.update(p for p in found if p.suffix.lower() in _MEDIA)
    changed_records = {p for p in source_owner if touched(p) or touched(p.with_name(p.stem + '_raw.json'))}
    for p in found:
        if p.suffix.lower() == '.json':
            main = p.with_name(p.stem[:-4] + '.json') if p.stem.endswith('_raw') else p
            changed_records.add(main)
    # 主文件以外的通知（原文、归属表）也能准确定位，不要求先枚举整个目录。
    for p in scopes:
        if p.is_relative_to(video_root) and _record(p, video_root):
            changed_records.add(p.with_name(p.stem[:-4] + '.json') if p.stem.endswith('_raw') else p)
    source_paths = set(source_owner) | changed_records
    # 主记录字段直接来自已完成清单；只有折叠的其它来源需要定向查询 SQL。
    cache = asset_index.fetch_paths(p for p, it in source_owner.items() if Path(it['file_path']) != p)
    records, fresh, removed, missing = [], [], {str(p) for p in changed_records}, {}
    signatures = {}
    for path in sorted(source_paths, key=lambda p: (p.name, str(p)), reverse=True):
        if path in changed_records:
            target(path)
            # 没有主记录但收到原文变化时，也只复核这个确定路径。
            if discover and path in discovered:
                found[path] = discovered[path]
            if path not in found and not touched(path):
                inspect(path)
            if path not in found:
                removed.add(str(path))
                continue
            raw = path.with_name(path.stem + '_raw.json')
            if raw not in found:
                if discover:
                    if raw in discovered:
                        found[raw] = discovered[raw]
                else:
                    inspect(raw)
            signatures[str(path)] = (*found[path], *found.get(raw, (None, None)))
            continue
        hit = cache.get(_key(path))
        try:
            entry = json.loads(hit[4]) if hit else None
        except (ValueError, TypeError):
            entry = None
        if not isinstance(entry, dict):
            old = source_owner[path]
            if Path(old['file_path']) != path:
                missing[path] = _identity(old)
                continue
            entry = {k: v for k, v in old.items() if k not in _DERIVED}
        records.append({**entry, 'file_path': str(path), 'media_files': [], 'raw_data': {}})
    from .asset_query import CollectedRecordReader
    for path, data, raw in CollectedRecordReader().archive_records(signatures):
        check('读取变动记录')
        sig = signatures[path]
        entry = build_entry(path, data, raw, has_raw=sig[2] is not None) if data is not None else None
        if entry is None:
            entry = asset_archive.unreadable_entry(path)
        elif not entry.get('archive_metadata_issue'):
            fresh.append((path, *sig, json.dumps(entry, ensure_ascii=False)))
        records.append(entry)
    records = asset_archive.dedupe_entries(records)
    # 所有文件名重新分组只在内存中进行，磁盘归属核对只接收闭包内的媒体。
    groups = {}
    for base in bases:
        asset_archive.group_media(base, sorted(p for p in media_paths if _within(p, base)), IMAGE_EXTS, groups)
    path_group = {Path(m['path']): key for key, batch in groups.items() for m in batch}
    selected = {key for p, key in path_group.items() if touched(p)}
    if rematch:
        selected.update(groups)
    old_groups = {}
    for base in bases:
        asset_archive.group_media(base, sorted(p for p in old_paths if _within(p, base)), IMAGE_EXTS, old_groups)
    selected.update(key for key, batch in old_groups.items() if key in groups
                    and any(touched(m['path']) for m in batch))
    selected.update(key for p, key in path_group.items()
                    if any(scope.name == _STEM_OWNER_FILE and scope.parent == p.parent for scope in scopes))
    changed_ids = {_identity(source_owner[p]) for p in changed_records if p in source_owner}
    changed_ids.update(media_owner[p] for p in old_paths if touched(p))
    changed_ids.update(_identity(it) for it in records if any(Path(p) in changed_records for p in _sources(it)))
    if rematch:
        changed_ids.update(old_by_id)
    names = {name for it in [*current, *records] if _identity(it) in changed_ids
             for name in asset_archive._name_keys(it)}
    from .asset_bili_archive import _attach_bili_videos, _entry_key
    bili_names = {_entry_key(it) for it in [*current, *records]
                  if it.get('platform') == 'bilibili' and _identity(it) in changed_ids}
    authors = {(it.get('platform'), asset_archive._clean(it.get('author')))
               for it in [*current, *records] if _identity(it) in changed_ids}
    for key, batch in groups.items():
        for media in batch:
            name = (media['date_part'], asset_archive._clean(media['author']),
                    asset_archive._clean(media.get('archive_title')))
            orphan_claim = old_media.get(Path(media['path']), {}).get('archive_issue')
            if (name in names or (key[2] == 'bilibili' and name[1:] in bili_names)
                    or (not single and orphan_claim == '归属表中的作品 ID 缺少采集记录'
                        and (key[2], name[1]) in authors)):
                selected.add(key)
    affected = set(changed_ids)
    copy_folders = {p.parent for p in old_paths | set(found)
                    if not single and p.suffix.lower() in VIDEO_EXTS and touched(p)}
    for _ in range(64):
        check('核对关联范围')
        selected.update(key for p, key in path_group.items() if p.parent in copy_folders
                        or media_owner.get(p) in affected)
        affected.update(media_owner[p] for p, key in path_group.items() if key in selected and p in media_owner)
        for it in current:
            if not single and _identity(it) in affected:
                copy_folders.update(Path(m['path']).parent for m in it.get('archive_copies', ()))
        trial = [{**it, 'media_files': []} for it in records]
        pending = {k: [dict(m) for m in groups[k]] for k in selected}
        asset_archive.match_media(trial, pending, on_progress=lambda n, total: forward('核对媒体归属', n, total))
        _attach_bili_videos(trial, pending, video_root, on_progress=forward)
        expanded = affected | {_identity(it) for it in trial if it['media_files'] or it.get('archive_conflict')}
        more = {key for p, key in path_group.items() if media_owner.get(p) in expanded or p.parent in copy_folders}
        if expanded == affected and more <= selected:
            break
        affected = expanded
        selected.update(more)
    else:
        raise ValueError('asset_delta_limit')
    needed = {p for p, owner in missing.items() if owner in affected}
    if needed:
        # 极旧缓存可能缺少折叠来源的解析行。只重读关联作品的这些确定文件。
        return reconcile(root, current, [*requested, *scopes, *needed], progress=progress,
                         discover=discover, file_signatures=file_signatures,
                         single=single, rematch=rematch, _round=_round + 1, _started=started)
    from .asset_media_copies import fold_video_copies
    fold_video_copies(trial, pending, video_root, on_progress=forward, partial=True)
    result = [it if _identity(it) in affected or _identity(it) not in old_by_id else old_by_id[_identity(it)]
              for it in trial]
    result.extend(it for it in current if not _sources(it) and not any(
        Path(m['path']) in path_group and path_group[Path(m['path'])] in selected
        or touched(m['path']) for m in it.get('media_files', ())))
    result.extend(asset_archive.unassigned_entry(batch) for batch in pending.values() if batch)
    for it in result:
        if it is old_by_id.get(_identity(it)):
            continue
        paths_for_source = [it.get('file_path'), *(m['path'] for m in it.get('media_files', ()))]
        it['src_dir'] = ''
        for value in paths_for_source:
            if not value:
                continue
            for base in (video_root, root):
                try:
                    rel = Path(value).parent.relative_to(base).as_posix()
                except ValueError:
                    continue
                it['src_dir'] = '' if rel == '.' else rel
                break
            if it['src_dir']:
                break
    check('完成局部核对')
    if configured_export_root() != root:
        raise ValueError('asset_delta_scope_changed')
    images = {p for p in media_paths if p.suffix.lower() in IMAGE_EXTS}
    snapshot = inventory if discover else (None if previous is None else {
        **{p: stamp for p, stamp in previous.items() if not touched(p)}, **inventory})
    return Delta(asset_review.date_order(result, True), fresh, removed,
                 {str(p) for p in images if touched(p)},
                 {str(p) for p in old_images - images} | {str(p) for p in scopes
                    if p.suffix.lower() in IMAGE_EXTS and p not in found},
                 {str(p): sig for p, sig in found.items() if p in images and touched(p)},
                 {str(p) for p in images if p in requested or (previous is not None
                     and p in previous and p in inventory and previous[p] != inventory[p])},
                 None if snapshot is None else {p.relative_to(root).as_posix(): list(stamp)
                                                 for p, stamp in sorted(snapshot.items())})
