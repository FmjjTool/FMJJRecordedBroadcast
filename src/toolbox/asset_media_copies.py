"""资源归档的展示去重。只折叠可以核实的本地副本，不更改原始媒体或采集文件。"""

from __future__ import annotations

from collections import defaultdict
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re

from . import asset_index
from .asset_mp4 import compatible_duration, media_span as _payload, track_digest
from .config_manager import get_export_subdir_path
from .convert_cache_store import ConvertCacheError
from .media_file_guard import valid_name
from .native_media_directory import locked_directory
from .utils import MEDIA_DIR_SUFFIX, _STEM_OWNER_FILE, norm_platform_dir, sanitize_filename

_CACHE_KIND = "archive-tracks:1"
_MAX_VIDEO = 2 * 1024**3
_MAX_FILES = 10000
_MAX_READ = 128 * 1024**3
COVER_SUFFIXES = ("", "_封面", "_cover", ".cover")
IMAGE_TYPES = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP", ".gif": "GIF"}
MAX_COVER = 8 * 1024 * 1024
_PLATFORMS = {"bilibili", "acfun", "douyin"}


def read_owners(folder, cache=None):
    """只读下载器的归属表。旧目录可缺表，损坏、占用或超限时禁止猜测。"""
    def pairs(values):
        owners = {}
        for key, value in values:
            if not key or key in owners or not isinstance(value, str) or not value:
                raise ValueError("归属记录无效")
            owners[key] = value
        return owners

    try:
        with locked_directory(folder) as directory:
            try:
                with directory.file(_STEM_OWNER_FILE) as stream:
                    stat = os.fstat(stream.fileno())
                    size = stat.st_size
                    if not 0 < size <= 4 * 1024 * 1024:
                        return None
                    stamp = stat.st_dev, stat.st_ino, size, stat.st_mtime_ns, stat.st_ctime_ns
                    if cache is not None and folder in cache and cache[folder][0] == stamp:
                        return cache[folder][1]
                    data = stream.read(size + 1)
            except FileNotFoundError:
                return {}
        owners = json.loads(data.decode("utf-8"), object_pairs_hook=pairs)
        if len(data) != size or not isinstance(owners, dict):
            return None
        if cache is not None:
            cache[folder] = stamp, owners
        return owners
    except (OSError, ValueError, RecursionError):
        return None


def _digest(stream, offset, length):
    stream.seek(offset)
    digest = hashlib.sha256()
    while length:
        data = stream.read(min(length, 1024 * 1024))
        if not data:
            raise ValueError("文件未完整读取")
        digest.update(data)
        length -= len(data)
    return digest.hexdigest()


def _cache_key(info, span):
    # Python 3.15 的 NTFS 句柄 fstat 提供 ChangeTime，即使还原 mtime 也会变。
    stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, span)
    return hashlib.sha256(repr(stamp).encode("ascii")).hexdigest()


def _signature(stream):
    info = os.fstat(stream.fileno())
    if not 0 < info.st_size <= _MAX_VIDEO:
        return None
    span = _payload(stream, info.st_size)
    if not span:
        return None
    # 按媒体段长度初筛。音视频交错顺序改变时，任意位置的抽样都可能不同。
    return _cache_key(info, span), span


def _cached_digest(value):
    return (isinstance(value, list) and len(value) == 4 and isinstance(value[0], str)
            and re.fullmatch("[0-9a-f]{64}", value[0])
            and all(type(n) is int and 0 <= n <= 86_400_000 for n in value[1:])
            and value[1] > 0 and value[2] > 0)


class _Fingerprints:
    """一次扫描共用一个读盘限额，只保留本轮见过的文件摘要。"""

    def __init__(self, previous, on_progress=None):
        self.cache = previous
        self.on_progress = on_progress
        self.verified = {}
        self.remaining = _MAX_READ

    def video(self, stream, key, length):
        digest = self.cache.get(key)
        if not _cached_digest(digest):
            if length > self.remaining:
                return None
            self.remaining -= length
            digest = track_digest(stream, os.fstat(stream.fileno()).st_size,
                                  on_progress=self.on_progress)
            if not digest:
                return None
        self.verified[key] = digest
        return digest

    def image(self, stream):
        info = os.fstat(stream.fileno())
        if not 0 < info.st_size <= MAX_COVER:
            return None
        key = _cache_key(info, "image")
        identity = self.cache.get(key)
        if not isinstance(identity, str) or not re.fullmatch("[0-9a-f]{64}", identity):
            if info.st_size > self.remaining:
                return None
            self.remaining -= info.st_size
            identity = _digest(stream, 0, info.st_size)
        self.verified[key] = identity
        return identity


def _group_digests(group, fingerprints):
    equal = defaultdict(dict)
    for path, stream, key, span in group:
        digest = fingerprints.video(stream, key, span[1])
        if not digest:
            return
        equal[digest[0]][path] = digest[1:]
    for matches in equal.values():
        # 比较整组的极值，避免相邻文件误差逐个累加而串成同一组。
        if len(matches) > 1 and all(not max(times) or compatible_duration(min(times), max(times))
                                    for times in zip(*matches.values())):
            yield list(matches)


def _verified_groups(directory, videos, owners, shared, fingerprints):
    candidates = defaultdict(list)
    for path in videos:
        try:
            with directory.file(path.name) as stream:
                sig = _signature(stream)
                if sig:
                    _, (_, length) = sig
                    candidates[length].append((path, sig))
        except (OSError, ValueError):
            continue
    for group in candidates.values():
        if not 2 <= len(group) <= 32:
            continue
        # 载荷长度只作预筛。相同长度的另一作品不能阻止本作品核实副本。
        group = [(p, sig) for p, sig in group if p.with_suffix("") not in shared]
        if len(group) < 2:
            continue
        # 作品 ID 各不相同且无落单文件时，无需读取媒体载荷。
        if all(videos[p] is not None for p, _ in group) and len({
                id(videos[p]) for p, _ in group}) == len(group):
            continue
        try:
            # 包含缓存命中。每组在同一批只读句柄内复核，防止读盘期间文件被替换。
            with ExitStack() as stack:
                opened = []
                for path, sig in group:
                    stream = stack.enter_context(directory.file(path.name))
                    if _signature(stream) != sig:
                        raise ValueError("视频已变化")
                    opened.append((path, stream, *sig))
                for matches in _group_digests(opened, fingerprints):
                    works = defaultdict(list)
                    for path in matches:
                        works[id(videos[path]) if videos[path] is not None else None].append(path)
                    loose = works.pop(None, [])
                    if len(works) == 1:
                        paths = next(iter(works.values()))
                        if loose and _unique_record(directory, paths + loose, videos, owners):
                            paths.extend(loose)
                            loose = []
                    if loose:
                        # 内容相同不能证明是同一投稿。只打标记，保留各自的卡片与附件。
                        yield None, loose
                    for paths in works.values():
                        if len(paths) >= 2 and (entry := _unique_record(directory, paths, videos, owners)):
                            yield entry, paths
        except (OSError, ValueError):
            continue


def _unique_record(directory, paths, videos, owners):
    # 只允许归入唯一的采集记录。同内容的不同投稿、转发及纯媒体记录各自保留。
    records = {id(videos[p]): videos[p] for p in paths if videos[p] is not None}
    if len(records) != 1:
        return None
    entry = next(iter(records.values()))
    vid = str(entry.get("video_id") or "")
    author = entry.get("author")
    if (not vid or vid.startswith("dyn_") or entry.get("is_dynamic") or entry.get("_live_n")
            or entry.get("archive_conflict") or entry.get("archive_metadata_issue")
            or (entry.get("platform") == "douyin" and entry.get("_pic_n"))
            or not isinstance(author, str) or author in ("", "未知")
            or sanitize_filename(author, 255, "") != directory.path.name
            or any(p.stem not in owners and re.search(r"~[0-9a-f]{6}\d*$", p.stem) for p in paths)
            or any(owners.get(p.stem) not in (None, vid) for p in paths)):
        return None
    return entry


def _redundant(directory, entry, paths, videos, images, shared, fingerprints):
    covers = defaultdict(list)
    for path in paths:
        for suffix in COVER_SUFFIXES:
            stem = path.with_name(path.stem + suffix)
            if stem in shared:
                return {}
            for image, record in images.get(stem, ()):
                if record is not videos[path]:
                    return {}
                covers[path].append(image)
    # 优先保留采集记录中已有封面的原日期版本。落单文件不能扩大删除/上传范围。
    primary = min((p for p in paths if videos[p] is entry),
                  key=lambda p: (not covers[p], p.stem[:8] != entry.get("date_part"), len(p.name), p))
    skipped = {}
    seen = {}
    for path in [primary, *(p for p in paths if p != primary)]:
        for image in covers[path]:
            with directory.file(image.name) as stream:
                identity = fingerprints.image(stream)
            if not identity:
                return {}
            if identity in seen:
                skipped[image] = (entry, seen[identity], "image")
            elif videos[path] is None:
                # 另一卡片有独立封面，不将这份素材孤立或悄悄转入采集记录。
                return {}
            seen.setdefault(identity, image)
        if path != primary:
            skipped[path] = (entry, primary, "video")
    return skipped


def _inventory(entries, media_map, root):
    folders = defaultdict(dict)
    images = defaultdict(list)
    shared = set()
    seen = set()

    def add(files, platform, entry):
        for media in files:
            if not isinstance(media.get("path"), str) or not media["path"] or media.get("pkg"):
                continue
            path = Path(media["path"])
            try:
                parts = path.relative_to(root).parts
            except ValueError:
                continue
            if (len(parts) != 3 or not parts[0].endswith(MEDIA_DIR_SUFFIX)
                    or norm_platform_dir(parts[0]) != platform or not all(valid_name(s) for s in parts)
                    or not re.match(r"^\d{8}_", path.stem)
                    or not path.stem[9:].startswith(path.parent.name + "_")):
                continue
            if media.get("archive_issue"):
                shared.add(path.with_suffix(""))
                continue
            if path in seen:
                shared.add(path.with_suffix(""))
                continue
            seen.add(path)
            if media.get("type") == "image" and path.suffix.lower() in IMAGE_TYPES:
                images[path.with_suffix("")].append((path, entry))
            if media.get("type") == "video":
                if path.suffix.lower() == ".mp4" and not re.search(r"_live\d*$", path.stem, re.I):
                    folders[path.parent][path] = entry
                else:
                    # 另有 MOV、M4V 等视频也会引用同名封面，不能随 MP4 一起收起。
                    shared.add(path.with_suffix(""))

    for entry in entries:
        platform = entry.get("platform")
        if platform in _PLATFORMS:
            add(entry.get("media_files") or [], platform, entry)
    for (_, _, platform), media in media_map.items():
        if platform in _PLATFORMS:
            add(media, platform, None)
    return folders, images, shared


def fold_video_copies(entries, media_map, root, *, on_progress=None, partial=False):
    """在后台清单构建时收起已核实的副本。索引仅保存可重建的摘要，不提供路径。"""
    root = Path(root)
    try:
        if get_export_subdir_path("video_data") != root:
            return
    except (ValueError, OSError, ConvertCacheError):
        return
    folders, images, shared = _inventory(entries, media_map, root)
    if not folders or sum(map(len, folders.values())) > _MAX_FILES:
        return
    # 复用 asset_index 的派生视图，按归档根目录只保留本轮候选的文件身份和摘要。
    previous = asset_index.fetch_view(root, _CACHE_KIND)
    cache = previous["metadata"] if previous else {}

    def report_bytes(done, total):
        on_progress("核对视频内容", done, total, "bytes")

    fingerprints = _Fingerprints(cache, report_bytes if on_progress else None)
    skipped, unclaimed = {}, set()
    for index, (folder, videos) in enumerate(folders.items()):
        if on_progress:
            on_progress("核对副本", index, len(folders))
        if len(videos) < 2:
            continue
        owners = read_owners(folder)
        if owners is None:
            continue
        try:
            with locked_directory(folder) as directory:
                rejected, loose = {}, set()
                groups = _verified_groups(directory, videos, owners, shared, fingerprints)
                for entry, paths in groups:
                    if entry is None:
                        loose.update(paths)
                        continue
                    try:
                        rejected.update(_redundant(directory, entry, paths, videos, images, shared,
                                                   fingerprints))
                    except (OSError, ValueError):
                        continue
            if (rejected or loose) and read_owners(folder) == owners:
                skipped.update(rejected)
                unclaimed.update(loose)
        except (OSError, ValueError):
            continue
    try:
        if get_export_subdir_path("video_data") != root:
            return
    except (ValueError, OSError, ConvertCacheError):
        return
    if on_progress:
        on_progress("核对副本", len(folders), len(folders))
    updated = {**cache, **fingerprints.verified} if partial else fingerprints.verified
    if updated != cache:
        asset_index.save_view(root, [], _CACHE_KIND, updated)
    if unclaimed:
        for files in media_map.values():
            for media in files:
                if Path(media["path"]) in unclaimed:
                    media["archive_same_content"] = True
    if not skipped:
        return
    # 仅展示对应关系。回执、删除、上传和补图仍然只消费 media_files。
    for path, (entry, primary, kind) in skipped.items():
        entry.setdefault("archive_copies", []).append(
            {"path": str(path), "primary": str(primary), "type": kind})
    for entry in entries:
        if entry.get("platform") in _PLATFORMS:
            entry["media_files"] = [m for m in entry["media_files"] if Path(m["path"]) not in skipped]
    for key in list(media_map):
        if key[2] in _PLATFORMS:
            media_map[key] = [m for m in media_map[key] if Path(m["path"]) not in skipped]
            if not media_map[key]:
                del media_map[key]
