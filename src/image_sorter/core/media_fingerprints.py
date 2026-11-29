"""Qt-free media fingerprint helpers shared by desktop and WebUI."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Set, Tuple

from image_sorter.constants import SUPPORTED_FORMATS, SUPPORTED_VIDEO_FORMATS
from image_sorter.core.media_hash_manager import MediaHashManager
from image_sorter.core.media_info_extractor import MediaInfoExtractor


HEAD_TAIL_CHUNK = 64 * 1024
Progress = Callable[[int, int, str], None]
Cancelled = Callable[[], bool]


def _check_cancelled(is_cancelled: Optional[Cancelled]) -> None:
    if is_cancelled is not None and is_cancelled():
        raise InterruptedError("任务已取消")


def _progress(callback: Optional[Progress], done: int, total: int, message: str) -> None:
    if callback is not None:
        callback(done, total, message)


def _path_key(path: Path) -> str:
    try:
        path = path.resolve()
    except (OSError, RuntimeError):
        path = path.absolute()
    return os.path.normcase(os.path.normpath(str(path)))


def _unique_paths(paths: Iterable[Path], is_cancelled: Optional[Cancelled]) -> List[Path]:
    result = []
    seen = set()
    for raw in paths:
        _check_cancelled(is_cancelled)
        path = Path(raw)
        key = _path_key(path)
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _classified_files(folder: Path, is_cancelled: Optional[Cancelled]):
    """遍历分类库，阻止符号链接或 junction 越过该分类目录。"""
    try:
        root = folder.resolve()
    except (OSError, RuntimeError):
        return
    visited = set()
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        _check_cancelled(is_cancelled)
        directory = Path(dirpath)
        key = _path_key(directory)
        if not _is_within(directory, root) or key in visited:
            dirnames[:] = []
            continue
        visited.add(key)
        allowed = []
        for name in dirnames:
            _check_cancelled(is_cancelled)
            child = directory / name
            if _is_within(child, root) and _path_key(child) not in visited:
                allowed.append(name)
        dirnames[:] = allowed
        for name in filenames:
            _check_cancelled(is_cancelled)
            item = directory / name
            if (item.suffix.lower() in SUPPORTED_FORMATS
                    and _is_within(item, root) and item.is_file()):
                yield item


def filter_classified_files(
    scanned_files: Iterable[Path],
    classified_folders: Iterable[Path],
    persistent_hashes: Optional[Set[str]] = None,
    sqlite_store=None,
    progress_callback: Optional[Progress] = None,
    is_cancelled: Optional[Cancelled] = None,
) -> Tuple[List[Path], int]:
    """排除分类目录和持久化 MD5 中已经出现的媒体文件。"""
    _check_cancelled(is_cancelled)
    scanned = _unique_paths(scanned_files, is_cancelled)
    folders: List[Path] = []
    seen = set()
    for folder in classified_folders:
        _check_cancelled(is_cancelled)
        path = Path(folder)
        if not path.is_dir():
            continue
        key = _path_key(path)
        if key not in seen:
            seen.add(key)
            folders.append(path)

    classified_hashes = set(persistent_hashes or set())
    total = 1000
    classified = []
    seen_files = set()
    for folder_index, folder in enumerate(folders, 1):
        _check_cancelled(is_cancelled)
        for item in _classified_files(folder, is_cancelled):
            key = _path_key(item)
            if key not in seen_files:
                seen_files.add(key)
                classified.append(item)
            _progress(progress_callback, int((folder_index - 1) / len(folders) * 250),
                      total, f"扫描分类库 {folder_index}/{len(folders)}")
        _progress(progress_callback, int(folder_index / len(folders) * 250),
                  total, f"扫描分类库 {folder_index}/{len(folders)}")

    manager = MediaHashManager(sqlite_store) if sqlite_store is not None else None
    for index, path in enumerate(classified, 1):
        _check_cancelled(is_cancelled)
        value = (manager.calculate_md5(path, is_cancelled=is_cancelled)
                 if manager is not None else _stream_md5(path, is_cancelled=is_cancelled))
        if value:
            classified_hashes.add(value)
        _progress(progress_callback, 250 + int(index / len(classified) * 450),
                  total, f"计算分类库指纹 {index}/{len(classified)}")

    if not classified_hashes:
        _check_cancelled(is_cancelled)
        _progress(progress_callback, total, total, "已分类媒体比对完成")
        return scanned, 0

    filtered: List[Path] = []
    excluded = 0
    for index, path in enumerate(scanned, 1):
        _check_cancelled(is_cancelled)
        value = (manager.calculate_md5(path, is_cancelled=is_cancelled)
                 if manager is not None else _stream_md5(path, is_cancelled=is_cancelled))
        if value and value in classified_hashes:
            excluded += 1
        else:
            filtered.append(path)
        _progress(progress_callback, 700 + int(index / len(scanned) * 300),
                  total, "比对已分类媒体")
    _check_cancelled(is_cancelled)
    _progress(progress_callback, total, total, "已分类媒体比对完成")
    return filtered, excluded


def detect_duplicate_groups(
    file_paths: Iterable[Path],
    keep_rule: str = "latest",
    sqlite_store=None,
    progress_callback: Optional[Progress] = None,
    is_cancelled: Optional[Cancelled] = None,
) -> List[List[Path]]:
    """按尺寸、头尾抽样和最终指纹分组检测重复媒体。"""
    _check_cancelled(is_cancelled)
    paths = _unique_paths(file_paths, is_cancelled)
    total = len(paths)
    if not paths:
        _progress(progress_callback, 0, 0, "重复检测完成")
        return []

    size_groups = {}
    for index, path in enumerate(paths, 1):
        _check_cancelled(is_cancelled)
        try:
            size_groups.setdefault(int(path.stat().st_size), []).append(path)
        except OSError:
            continue
        _progress(progress_callback, int(index * 0.6), total, "按文件大小筛选")

    suspect_files = [p for group in size_groups.values() if len(group) > 1 for p in group]
    suspects = {}
    for index, path in enumerate(suspect_files, 1):
        _check_cancelled(is_cancelled)
        sample = hash_head_tail(path, is_cancelled=is_cancelled)
        if sample:
            try:
                size = int(path.stat().st_size)
            except OSError:
                continue
            suspects.setdefault((size, sample), []).append(path)
        _progress(progress_callback, int((0.6 + index / len(suspect_files) * 0.2) * total),
                  total, "读取头尾抽样")

    confirmed_total = sum(len(group) for group in suspects.values() if len(group) > 1)
    fingerprints = {}
    index = 0
    for (size, sample), candidates in suspects.items():
        if len(candidates) < 2:
            continue
        for path in candidates:
            index += 1
            _check_cancelled(is_cancelled)
            try:
                if int(path.stat().st_size) != size:
                    continue
            except OSError:
                continue
            value = final_fingerprint(path, sqlite_store=sqlite_store, is_cancelled=is_cancelled)
            if value:
                fingerprints.setdefault((size, sample, value), []).append(path)
            _progress(progress_callback, int((0.8 + index / confirmed_total * 0.2) * total),
                      total, "计算最终指纹")

    groups = []
    for group in fingerprints.values():
        if len(group) > 1:
            groups.append(sorted(group, key=_safe_ctime, reverse=keep_rule == "latest")
                          if keep_rule == "latest" else list(group))
    _check_cancelled(is_cancelled)
    _progress(progress_callback, total, total, "重复检测完成")
    return groups


def hash_head_tail(file_path: Path, *, is_cancelled: Optional[Cancelled] = None) -> str:
    try:
        _check_cancelled(is_cancelled)
        size = file_path.stat().st_size
        digest = hashlib.md5()
        with open(file_path, "rb") as handle:
            digest.update(handle.read(HEAD_TAIL_CHUNK))
            _check_cancelled(is_cancelled)
            if size > HEAD_TAIL_CHUNK:
                handle.seek(max(0, size - HEAD_TAIL_CHUNK))
                digest.update(handle.read(HEAD_TAIL_CHUNK))
                _check_cancelled(is_cancelled)
        return digest.hexdigest()
    except InterruptedError:
        raise
    except OSError:
        return ""


def final_fingerprint(
    file_path: Path, sqlite_store=None, *, is_cancelled: Optional[Cancelled] = None
) -> str:
    _check_cancelled(is_cancelled)
    if file_path.suffix.lower() in SUPPORTED_VIDEO_FORMATS:
        try:
            meta = MediaInfoExtractor._probe_video_meta(file_path)
        except InterruptedError:
            raise
        except Exception:
            meta = None
        _check_cancelled(is_cancelled)
        if not meta:
            return "video:no-probe"
        return f"video:{meta['duration']:.3f}:{meta['width']}x{meta['height']}"
    if sqlite_store is not None:
        return MediaHashManager(sqlite_store).calculate_md5(file_path, is_cancelled=is_cancelled)
    return _stream_md5(file_path, is_cancelled=is_cancelled)


def _stream_md5(file_path: Path, *, is_cancelled: Optional[Cancelled] = None) -> str:
    return MediaHashManager._compute_md5_stream(file_path, is_cancelled=is_cancelled)


def _safe_ctime(file_path: Path) -> float:
    try:
        return file_path.stat().st_ctime
    except OSError:
        return 0.0
