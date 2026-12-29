"""资产目录扫描与文件类型分类（L3，只读，不依赖 Qt）。"""

from __future__ import annotations

import json
import os
import stat
import time
from contextlib import contextmanager
from datetime import datetime

from toolbox.config_manager import _check_directory_chain, get_export_subdir
from toolbox.media_file_guard import valid_name

_MAX_DIRECTORY_ENTRIES = 100000
_MAX_DIRECTORY_DEPTH = 64
_REPARSE_POINT = 0x400

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".flv", ".avi", ".ts", ".m4v", ".wmv"}
AUDIO_EXTS = {".mp3", ".flac", ".wav", ".m4a", ".ogg", ".aac", ".opus"}

SCAN_SKIP_DIRS = {"__pycache__", ".git", ".svn", ".idea", ".vscode",
                  "node_modules", "$recycle.bin", "system volume information",
                  "_backups"}


def classify(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    return ""


def scan_cache_path():
    """本地扫描增量缓存路径（非「已获取资源」索引）。"""
    return get_export_subdir("video_data") / "_assets_index.json"


def append_scan_cache(files: list) -> int:
    """追加本地扫描结果到 JSON 缓存，按 (path, name) 去重。"""
    path = scan_cache_path()
    existing = []
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            existing = data if isinstance(data, list) else []
        except Exception:
            existing = []
    seen = {(e.get("path"), e.get("name")) for e in existing if isinstance(e, dict)}
    for item in files:
        if not isinstance(item, dict):
            continue
        key = (item.get("path"), item.get("name"))
        if key not in seen:
            seen.add(key)
            existing.append(item)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(existing)


def scan_assets(folder: str, limit: int = 0, depth: int = 0) -> list:
    """扫描文件夹里的图片/视频/音频，返回文件信息列表。limit=0 表示无上限。

    depth: 0=只扫当前层；N>0=向下递归 N 层；负数=不限深度。
    输出顺序：先本层文件，再逐个进入子目录递归。
    """
    results = []

    def walk(path, level, rel):
        try:
            with os.scandir(path) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError:
            return False
        subdirs = []
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name.lower() not in SCAN_SKIP_DIRS and (depth < 0 or level < depth):
                        subdirs.append(e)
                    continue
                if not e.is_file(follow_symlinks=False):
                    continue
                kind = classify(e.name)
                if not kind:
                    continue
                st = e.stat()
            except OSError:
                continue
            results.append({
                "path": e.path, "name": e.name, "size": st.st_size,
                "type": kind, "rel_dir": rel,
                "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
            })
            if limit and len(results) >= limit:
                return True
        for e in subdirs:
            if walk(e.path, level + 1, f"{rel}/{e.name}" if rel else e.name):
                return True
        return False

    try:
        walk(folder, 0, "")
    except Exception:
        pass
    return results


def _directory_identity(info):
    return info.st_dev, info.st_ino


def _file_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@contextmanager
def _pin_directory(path, parent):
    """根目录锁定整条 NTFS 路径；子目录只允许相对仍持有的父句柄打开一层。"""
    from toolbox.media_file_guard import Directory
    from toolbox.native_media_directory import locked_directory
    if parent is None:
        with locked_directory(path) as directory:
            yield directory
        return
    if (path.parent != parent.path or not valid_name(path.name)
            or len(path.parts) > 64 or len(str(path)) > 16000):
        raise ValueError("asset_scan_directory_changed")
    api = parent.native
    device = api.device(path.drive)
    expected = os.path.normcase(os.path.normpath(device + str(path)[2:]))
    with api.opened(path.name, parent.handle) as (handle, _, native):
        if native != expected or api.device(path.drive) != device:
            raise ValueError("asset_scan_directory_changed")
        yield Directory(api, path, handle)
        if api.device(path.drive) != device:
            raise ValueError("asset_scan_directory_changed")


@contextmanager
def _pinned_scan_directory(path, expected=None, parent=None):
    path = _check_directory_chain(path)
    with _pin_directory(path, parent) as directory:
        before = os.lstat(path)
        if (not stat.S_ISDIR(before.st_mode)
                or getattr(before, "st_file_attributes", 0) & _REPARSE_POINT
                or (expected is not None and _directory_identity(before) != expected)):
            raise ValueError("asset_scan_directory_changed")
        yield before, directory
        after = os.lstat(path)
        if (not stat.S_ISDIR(after.st_mode)
                or getattr(after, "st_file_attributes", 0) & _REPARSE_POINT
                or _directory_identity(before) != _directory_identity(after)):
            raise ValueError("asset_scan_directory_changed")
        # 下载/采集会持续往目录里写文件，mtime 变化是正常并发写入，不等于目录被替换。
        # 调用方重试本轮扫描即可；目录身份（dev/inode）变化仍按 changed 拒绝。
        if before.st_mtime_ns != after.st_mtime_ns:
            raise ValueError("asset_scan_directory_modified")


@contextmanager
def _scan_directory(path, expected=None):
    """Pin local NTFS ancestry during enumeration; never create or follow links."""
    with _pinned_scan_directory(path, expected) as (info, _):
        yield info


def _scan_file_info(path):
    """Use lstat, not Windows DirEntry's zero inode/link-count placeholders."""
    info = os.lstat(path)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT):
        return None
    current = os.lstat(path)
    if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
            or getattr(current, "st_file_attributes", 0) & _REPARSE_POINT
            or _file_identity(info) != _file_identity(current)):
        return None
    return info


def _scan_component(name):
    if not valid_name(name):
        raise ValueError("asset_scan_name_invalid")
    return name


_SCAN_MODIFIED_RETRY_DELAYS = (0.05, 0.15, 0.35)


def _scan_with_modified_retry(operation):
    """目录仅因并发写入改变 mtime 时重试整轮扫描；身份变化仍立即拒绝。"""
    for attempt, delay in enumerate(_SCAN_MODIFIED_RETRY_DELAYS, start=1):
        try:
            return operation()
        except ValueError as exc:
            if str(exc) != "asset_scan_directory_modified":
                raise
            if attempt == len(_SCAN_MODIFIED_RETRY_DELAYS):
                raise
            time.sleep(delay)



def iter_media_paths(root, extensions, *, use_index=True):
    """带并发写入重试的媒体清单入口。"""
    return _scan_with_modified_retry(
        lambda: _iter_media_paths_once(root, extensions, use_index=use_index))


def collected_media_paths(roots, extensions):
    return [path for _, paths in iter_collected_media(roots, extensions) for path in paths]


def iter_collected_media(roots, extensions, *, on_progress=None):
    """多个分类共享本轮只读目录快照，各根单独校验、重试和清理。"""
    from toolbox import asset_index
    cache = asset_index.fetch_media_dirs() if roots else {}
    scanned = 0
    for root in roots:
        paths = _scan_with_modified_retry(
            lambda: _iter_media_paths_once(root, extensions, cache=cache,
                                          on_progress=on_progress, offset=scanned))
        scanned += len(paths)
        yield root, paths


def _iter_media_paths_once(root, extensions, *, use_index=True, cache=None,
                           on_progress=None, offset=0):
    """Cached breadth-first media inventory with bounded, revalidated cache names.

    Metadata only: downstream readers must still pin/revalidate files when opened.
    Cache writes happen only after a complete scan. Directory pins fail closed on
    unsupported filesystems rather than falling back to an unprotected walk.
    """
    from toolbox import asset_index
    root = str(_check_directory_chain(root))
    if cache is None:
        cache = asset_index.fetch_media_dirs() if use_index else {}
    if type(cache) is not dict:
        raise ValueError("asset_media_cache_invalid")
    fresh, visited, levels = [], set(), []
    entries_seen = 0
    media_seen = offset

    def add_media(names, name):
        nonlocal media_seen
        names.append(name)
        media_seen += 1
        if on_progress and media_seen % 128 == 0:
            on_progress(media_seen)

    def count_entry():
        nonlocal entries_seen
        entries_seen += 1
        if on_progress and entries_seen % 128 == 0:
            on_progress(media_seen)
        if entries_seen > _MAX_DIRECTORY_ENTRIES:
            raise ValueError("asset_media_scan_limit")

    def walk(directory, depth, expected, parent):
        if on_progress:
            on_progress(media_seen)
        try:
            with _pinned_scan_directory(directory, expected, parent) as (before, pinned):
                visited.add(directory)
                hit = cache.get(os.path.normcase(directory))
                names, subs = [], []
                if hit is not None:
                    if (type(hit) not in (tuple, list) or len(hit) != 3
                            or type(hit[1]) is not list or type(hit[2]) is not list):
                        raise ValueError("asset_media_cache_invalid")
                if hit is not None and hit[0] == before.st_mtime:
                    seen = set()
                    for name in hit[1]:
                        count_entry()
                        _scan_component(name)
                        if name in seen:
                            raise ValueError("asset_media_cache_invalid")
                        seen.add(name)
                        if os.path.splitext(name)[1].lower() not in extensions:
                            continue
                        try:
                            if _scan_file_info(os.path.join(directory, name)) is not None:
                                add_media(names, name)
                        except FileNotFoundError:
                            continue
                    for item in hit[2]:
                        count_entry()
                        if type(item) not in (tuple, list) or len(item) != 2:
                            raise ValueError("asset_media_cache_invalid")
                        name = _scan_component(item[0])
                        if name in seen:
                            raise ValueError("asset_media_cache_invalid")
                        seen.add(name)
                        try:
                            info = os.lstat(os.path.join(directory, name))
                        except FileNotFoundError:
                            continue
                        if (stat.S_ISDIR(info.st_mode)
                                and not getattr(info, "st_file_attributes", 0) & _REPARSE_POINT):
                            subs.append((name, info))
                else:
                    entries = []
                    with os.scandir(directory) as iterator:
                        for entry in iterator:
                            count_entry()
                            entries.append(entry)
                    for entry in sorted(entries, key=lambda item: item.name):
                        name = _scan_component(entry.name)
                        path = os.path.join(directory, name)
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                info = os.lstat(path)
                                if (stat.S_ISDIR(info.st_mode)
                                        and not getattr(info, "st_file_attributes", 0) & _REPARSE_POINT):
                                    subs.append((name, info))
                            elif os.path.splitext(name)[1].lower() in extensions:
                                if _scan_file_info(path) is not None:
                                    add_media(names, name)
                        except FileNotFoundError:
                            continue
                    if use_index:
                        fresh.append((directory, before.st_mtime, names,
                                      [(name, info.st_mtime) for name, info in subs]))
                if depth >= _MAX_DIRECTORY_DEPTH and subs:
                    raise ValueError("asset_media_scan_depth")
                # 在父目录仍锁定时递归；按深度收集，保持原先广度优先的匹配顺序。
                if depth == len(levels):
                    levels.append([])
                levels[depth].extend(os.path.join(directory, name) for name in names)
                for name, info in subs:
                    walk(os.path.join(directory, name), depth + 1, _directory_identity(info), pinned)
        except FileNotFoundError:
            return
        except OSError:
            raise ValueError("asset_media_scan_unavailable") from None

    walk(root, 0, None, None)
    if on_progress:
        on_progress(media_seen)
    if use_index and visited:
        asset_index.upsert_media_dirs(fresh)
        asset_index.prune_media_dirs(visited, root=root, cached=cache)
    return [path for level in levels for path in level]


def list_collected_json_files(root, *, on_progress=None):
    """带并发写入重试的已采集 JSON 清单入口。"""
    return _scan_with_modified_retry(lambda: _list_collected_json_files_once(root, on_progress))


def _list_collected_json_files_once(root, on_progress=None):
    """Root + one platform level, including raw JSON; no creation or link reads."""
    from toolbox.asset_archive import archive_platform
    root = str(_check_directory_chain(root))
    out, entries_seen = {}, 0

    def read_entries(directory):
        nonlocal entries_seen
        entries = []
        with os.scandir(directory) as iterator:
            for entry in iterator:
                entries_seen += 1
                if on_progress and entries_seen % 128 == 0:
                    on_progress(len(out))
                if entries_seen > _MAX_DIRECTORY_ENTRIES:
                    raise ValueError("asset_json_scan_limit")
                entries.append(entry)
        return entries

    def add_json(directory, entry):
        name = _scan_component(entry.name)
        if name.lower().endswith(".json"):
            path = os.path.join(directory, name)
            info = _scan_file_info(path)
            if info is not None:
                out[path] = (info.st_mtime, info.st_size)
                if on_progress and len(out) % 128 == 0:
                    on_progress(len(out))

    try:
        with _scan_directory(root):
            for entry in read_entries(root):
                name = _scan_component(entry.name)
                path = os.path.join(root, name)
                try:
                    info = os.lstat(path)
                    if getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
                        continue
                    if stat.S_ISREG(info.st_mode):
                        add_json(root, entry)
                    elif stat.S_ISDIR(info.st_mode) and archive_platform(name):
                        with _scan_directory(path, _directory_identity(info)):
                            for child in read_entries(path):
                                try:
                                    add_json(path, child)
                                except FileNotFoundError:
                                    continue
                except FileNotFoundError:
                    continue
    except FileNotFoundError:
        return {}
    except OSError:
        raise ValueError("asset_json_scan_unavailable") from None
    if on_progress:
        on_progress(len(out))
    return out
