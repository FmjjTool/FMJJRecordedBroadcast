"""Qt-free media fingerprint helpers shared by desktop and WebUI."""

from __future__ import annotations

import hashlib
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


def filter_classified_files(
    scanned_files: Iterable[Path],
    classified_folders: Iterable[Path],
    persistent_hashes: Optional[Set[str]] = None,
    sqlite_store=None,
    progress_callback: Optional[Progress] = None,
    is_cancelled: Optional[Cancelled] = None,
) -> Tuple[List[Path], int]:
    """排除分类目录和持久化 MD5 中已经出现的媒体文件。"""
    scanned = list(scanned_files)
    folders: List[Path] = []
    seen = set()
    for folder in classified_folders:
        path = Path(folder)
        if not path.is_dir():
            continue
        try:
            key = str(path.resolve()).casefold()
        except OSError:
            key = str(path.absolute()).casefold()
        if key not in seen:
            seen.add(key)
            folders.append(path)

    classified_hashes = set(persistent_hashes or set())
    total = max(len(folders) + len(scanned) * 2, 1)
    done = 0
    for folder_index, folder in enumerate(folders, 1):
        _check_cancelled(is_cancelled)
        for item in folder.rglob("*"):
            if item.is_file() and item.suffix.lower() in SUPPORTED_FORMATS:
                if sqlite_store is not None:
                    value = MediaHashManager(sqlite_store).calculate_md5(item)
                else:
                    value = _stream_md5(item)
                if value:
                    classified_hashes.add(value)
        done += 1
        _progress(progress_callback, done, total, f"扫描分类库 {folder_index}/{len(folders)}")

    if not classified_hashes:
        for index, _ in enumerate(scanned, 1):
            _check_cancelled(is_cancelled)
            _progress(progress_callback, len(folders) + index, total, "比对已分类媒体")
        return scanned, 0

    filtered: List[Path] = []
    excluded = 0
    manager = MediaHashManager(sqlite_store) if sqlite_store is not None else None
    for index, path in enumerate(scanned, 1):
        _check_cancelled(is_cancelled)
        value = manager.calculate_md5(path) if manager is not None else _stream_md5(path)
        if value and value in classified_hashes:
            excluded += 1
        else:
            filtered.append(path)
        _progress(progress_callback, len(folders) + len(scanned) + index, total, "比对已分类媒体")
    return filtered, excluded


def detect_duplicate_groups(
    file_paths: Iterable[Path],
    keep_rule: str = "latest",
    sqlite_store=None,
    progress_callback: Optional[Progress] = None,
    is_cancelled: Optional[Cancelled] = None,
) -> List[List[Path]]:
    """按尺寸、头尾抽样和最终指纹分组检测重复媒体。"""
    paths = list(file_paths)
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
        _progress(progress_callback, index, total, "按文件大小筛选")

    suspect_files = [p for group in size_groups.values() if len(group) > 1 for p in group]
    suspects = {}
    for index, path in enumerate(suspect_files, 1):
        _check_cancelled(is_cancelled)
        sample = hash_head_tail(path)
        if sample:
            try:
                size = int(path.stat().st_size)
            except OSError:
                continue
            suspects.setdefault((size, sample), []).append(path)
        _progress(progress_callback, total + index, max(total * 2, 1), "读取头尾抽样")

    confirmed = [p for group in suspects.values() if len(group) > 1 for p in group]
    fingerprints = {}
    for index, path in enumerate(confirmed, 1):
        _check_cancelled(is_cancelled)
        try:
            size = int(path.stat().st_size)
        except OSError:
            continue
        value = final_fingerprint(path, sqlite_store=sqlite_store)
        if value:
            fingerprints.setdefault(f"{size}|{value}", []).append(path)
        _progress(progress_callback, total * 2 + index, max(total * 3, 1), "计算最终指纹")

    groups = []
    for group in fingerprints.values():
        if len(group) > 1:
            groups.append(sorted(group, key=_safe_ctime, reverse=keep_rule == "latest")
                          if keep_rule == "latest" else list(group))
    _progress(progress_callback, total, total, "重复检测完成")
    return groups


def hash_head_tail(file_path: Path) -> str:
    try:
        size = file_path.stat().st_size
        digest = hashlib.md5()
        with open(file_path, "rb") as handle:
            digest.update(handle.read(HEAD_TAIL_CHUNK))
            if size > HEAD_TAIL_CHUNK:
                handle.seek(max(0, size - HEAD_TAIL_CHUNK))
                digest.update(handle.read(HEAD_TAIL_CHUNK))
        return digest.hexdigest()
    except OSError:
        return ""


def final_fingerprint(file_path: Path, sqlite_store=None) -> str:
    if file_path.suffix.lower() in SUPPORTED_VIDEO_FORMATS:
        try:
            meta = MediaInfoExtractor._probe_video_meta(file_path)
        except Exception:
            meta = None
        if not meta:
            return "video:no-probe"
        return f"video:{meta['duration']:.3f}:{meta['width']}x{meta['height']}"
    if sqlite_store is not None:
        return MediaHashManager(sqlite_store).calculate_md5(file_path)
    return _stream_md5(file_path)


def _stream_md5(file_path: Path) -> str:
    try:
        digest = hashlib.md5()
        with open(file_path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return ""


def _safe_ctime(file_path: Path) -> float:
    try:
        return file_path.stat().st_ctime
    except OSError:
        return 0.0
