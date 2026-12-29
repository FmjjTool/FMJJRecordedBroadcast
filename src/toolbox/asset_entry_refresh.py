"""单条归档的只读定位。枚举相关目录的名称，只读取候选记录和本作品媒体。"""

from __future__ import annotations

import os
from pathlib import Path
import re
import time

from . import asset_archive as archive
from .asset_catalog_records import build_entry
from .asset_catalog_paths import _bases, _key, _sources, _target
from .asset_query import CollectedRecordReader
from .asset_scan import _pinned_scan_directory
from .config_manager import configured_export_root, export_category_path
from .media_file_guard import valid_name
from .utils import MEDIA_DIR_SUFFIX, sanitize_filename


def entry_paths(export_root, current, file_path, *, progress=None):
    """目标必须存在于已完成清单。身份冲突保留给公共匹配器，不按相似标题认领。"""
    root = configured_export_root()
    if root != Path(export_root) or type(file_path) is not str or not file_path:
        raise ValueError('asset_delta_scope_changed')
    bases = _bases(root)
    target = _target(file_path, bases)
    row = next((it for it in current if it.get('file_path')
                and _key(it['file_path']) == _key(target)), None)
    if row is None:
        raise ValueError('asset_delta_entry_missing')
    started, count = time.monotonic(), 0

    def check():
        nonlocal count
        count += 1
        if count > 100000 or time.monotonic() - started > 60:
            raise ValueError('asset_delta_limit')
        if progress:
            progress('定位当前作品', count)

    def names(folder):
        check()
        folder = _target(folder, bases)
        try:
            with _pinned_scan_directory(folder):
                with os.scandir(folder) as entries:
                    for entry in entries:
                        check()
                        if not valid_name(entry.name):
                            raise ValueError('asset_delta_path_invalid')
                        yield entry.name
        except FileNotFoundError:
            return

    paths = {_target(p, bases) for p in _sources(row)}
    known_media = {_target(m['path'], bases) for field in ('media_files', 'archive_copies')
                   for m in row.get(field, ())}
    paths.update(known_media)
    if row.get('archive_package'):
        # 一个资源包可以有嵌套产物，范围限定到该包，不能上升到整类资源。
        for p in known_media:
            base = next((b for b in bases if b.name == 'B站资源' and p.is_relative_to(b)), None)
            if base is not None and len(p.relative_to(base).parts) > 2:
                paths.add(base.joinpath(*p.relative_to(base).parts[:2]))
        return sorted(paths, key=str)

    seeds = [row]
    seed_names = {}

    def name_keys(seed):
        key = id(seed)
        if key not in seed_names:
            seed_names[key] = archive._name_keys(seed)
        return seed_names[key]

    reader = CollectedRecordReader()

    def read(path):
        check()
        path = _target(path, bases)
        try:
            data = reader.read(str(path))
        except FileNotFoundError:
            return None
        if not isinstance(data, dict):
            return None
        return build_entry(str(path), data, None, has_raw=False)

    for p in sorted(paths, key=str):
        fresh = read(p) if p.suffix.lower() == '.json' else None
        if fresh:
            seeds.append(fresh)
    platform = row.get('platform')
    ids = {archive.work_key(it) for it in seeds} - {None}
    for it in seeds:
        ids.update((platform, str(alias)) for alias in it.get('archive_aliases', ()))
    video_root = export_category_path('video_data', root)
    record_dirs, platform_dirs = {video_root}, set()
    for name in names(video_root):
        if archive.archive_platform(name) == platform:
            folder = video_root / name
            platform_dirs.add(folder)
            if not name.casefold().endswith(MEDIA_DIR_SUFFIX.casefold()):
                record_dirs.add(folder)

    folders = {p.parent for p in known_media}
    for folder in platform_dirs:
        for seed in seeds:
            authors = {str(seed.get('author') or ''),
                       *(sanitize_filename(seed.get('author') or '', limit, '') for limit in (40, 60))}
            if platform == 'bilibili':
                authors.add(sanitize_filename(seed.get('author') or '', 80, ''))
            for author in authors - {'', '未知'}:
                if not valid_name(author):
                    continue
                folders.add(folder / author)
        # 旧平铺媒体及文件区随附封面，不递归进入其它作者。
        folders.add(folder)
    folders.add(video_root)
    owners_by_dir = {}
    for folder in sorted(folders, key=str):
        check()
        # 缺失目录无需打开，但存在的祖先仍走统一路径防护。
        folder = _target(folder, bases)
        if not folder.exists():
            continue
        owners = archive.read_owners(folder)
        owners_by_dir[folder] = owners
        if owners is None:
            continue
        normalized = {name.casefold(): owner for name, owner in owners.items()}
        if len(normalized) != len(owners):
            continue
        for p in known_media:
            if p.parent == folder:
                kind = 'image' if p.suffix.lower() in archive.IMAGE_EXTENSIONS else 'video'
                ids.update((platform, normalized[s.casefold()]) for s in archive._stems(p.stem, kind)
                           if s.casefold() in normalized)
        for stem, owner in owners.items():
            check()
            if (platform, owner) in ids and valid_name(stem):
                day, author, title = archive._split(stem, folder.name)
                if day and author and title:
                    seeds.append(dict(platform=platform, date_part=day, author=author, title=title))

    def possible_record(name):
        if not name.lower().endswith('.json') or name.startswith('.') or name[:-5].endswith('_raw'):
            return False
        # 文件名仅用于缩小读取候选。认领仍核对 JSON 内的 ID 或唯一的确定名称。
        stem = name[:-5]
        for seed in seeds:
            for day, _, title in name_keys(seed):
                prefix = day + '_' + str(platform) + '_'
                if not stem.startswith(prefix):
                    continue
                tail = re.sub(r'^\[[^\]]{1,20}\]_', '', stem[len(prefix):])
                tail = archive._clean(tail)
                titles = [(title, 50)]
                controlled = re.fullmatch(r'(.+)_[0-9a-f]{12}', title)
                if controlled:
                    titles.append((controlled[1], 48))
                for candidate, limit in titles:
                    if (tail == candidate or tail.startswith(candidate + '_')
                            or (len(candidate) >= limit and tail.startswith(candidate))):
                        return True
        return False

    for folder in sorted(record_dirs, key=str):
        for name in names(folder):
            path = folder / name
            if path in paths or not possible_record(name):
                continue
            fresh = read(path)
            if fresh and (archive.work_key(fresh) in ids or any(
                    archive._name_keys(fresh) & name_keys(seed) for seed in seeds)):
                paths.add(path)
                seeds.append(fresh)

    stems = {archive._clean(stem) for p in known_media for stem in archive._stems(
        p.stem, 'image' if p.suffix.lower() in archive.IMAGE_EXTENSIONS else 'video')}
    for seed in seeds:
        stems.update(f'{day}_{author}_{title}' for day, author, title in name_keys(seed))
    for folder in sorted(folders, key=str):
        owners = owners_by_dir.get(folder)
        normalized = {name.casefold(): owner for name, owner in owners.items()} if owners else {}
        for name in names(folder):
            path = folder / name
            if path.suffix.lower() not in archive.MEDIA_EXTENSIONS:
                continue
            kind = 'image' if path.suffix.lower() in archive.IMAGE_EXTENSIONS else 'video'
            variants = archive._stems(path.stem, kind)
            if any(archive._clean(stem) in stems or (platform, normalized.get(stem.casefold())) in ids
                   for stem in variants):
                paths.add(path)
                if len(paths) > 4096:
                    raise ValueError('asset_delta_limit')
        if folder in owners_by_dir and archive.read_owners(folder) != owners:
            raise ValueError('asset_scan_directory_modified')
    check()
    if configured_export_root() != root:
        raise ValueError('asset_delta_scope_changed')
    return sorted(paths, key=str)
