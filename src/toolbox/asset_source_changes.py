"""采集源发布回执。只记路径，最新刷新读取日志，不枚举历史源目录。

日志位于派生 asset_index.db，由 asset_index 唯一写入；可由刷新变动重建位置。
软件外复制或原地修改不冒充采集回执，交给目录通知及刷新变动补查。
"""
from __future__ import annotations

import os
from pathlib import Path
import stat
import time

from . import asset_archive, asset_index
from .asset_catalog_paths import _bases, _target
from .asset_related import comment_source_stem
from .config_manager import configured_export_root, export_category_path
from .media_file_guard import valid_name
from .native_media_directory import locked_directory


class SourceReceiptError(RuntimeError):
    """源文件可能已发布；不能将登记失败误报成资产已可见。"""


def source_record(path, video_root):
    path, video_root = Path(path), Path(video_root)
    if not path.is_relative_to(video_root):
        return False
    parts = path.relative_to(video_root).parts
    stem = path.stem[:-4] if path.stem.endswith('_raw') else path.stem
    return (path.suffix.lower() == '.json' and len(parts) in (1, 2)
            and (len(parts) == 1 or asset_archive.archive_platform(parts[0]))
            and not path.name.startswith('.') and not comment_source_stem(stem)
            and not stem.endswith('_raw'))


def _root(export_root):
    root = configured_export_root()
    if root != Path(export_root):
        raise ValueError('asset_delta_scope_changed')
    return root


def record_published(path):
    """发布后登记主／原文JSON；只读核对普通文件身份，不读取正文。"""
    path = Path(path).absolute()
    if path.suffix.lower() != '.json':
        return False
    try:
        root = configured_export_root()
        video_root = export_category_path('video_data', root)
        if not source_record(path, video_root):
            return False
        path = _target(path, _bases(root))
        with locked_directory(path.parent) as directory:
            with directory.file(path.name) as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or getattr(info, 'st_file_attributes', 0) & 0x400):
                    raise ValueError('asset_delta_file_unsafe')
                if configured_export_root() != root:
                    raise ValueError('asset_delta_scope_changed')
                asset_index.append_source_event(root, path.relative_to(root).as_posix(), time.time_ns())
        return True
    except Exception as exc:
        raise SourceReceiptError('文件已导出，但资产增量登记失败；请使用刷新变动核对') from exc


def current_cursor(export_root):
    root = _root(export_root)
    # 只取同一快照的位置，不查询源路径。全量核对开始前取位置，保留期间的新发布。
    marker = asset_index.source_cursor(root)
    if configured_export_root() != root:
        raise ValueError('asset_delta_scope_changed')
    return marker


def latest_paths(export_root, marker=None, *, progress=None):
    root = _root(export_root)
    if progress:
        progress('读取采集增量记录')
    rows, cursor = asset_index.read_source_events(
        root, marker, since_ns=max(0, time.time_ns() - 24 * 60 * 60 * 1000000000))
    if len(rows) > 4096:
        raise ValueError('asset_delta_recent_limit')
    video_root, bases = export_category_path('video_data', root), _bases(root)
    paths = []
    for index, (name, seq) in enumerate(rows):
        if progress and index % 128 == 0:
            progress('核对采集增量路径', index, len(rows))
        if type(name) is not str or type(seq) is not int:
            raise ValueError('asset_delta_recent_gap')
        rel = Path(name)
        if (rel.anchor or not rel.parts or len(rel.parts) > 64 or len(name) > 16000
                or not all(valid_name(p) for p in rel.parts)):
            raise ValueError('asset_delta_recent_gap')
        path = _target(root / rel, bases)
        if not source_record(path, video_root):
            raise ValueError('asset_delta_recent_gap')
        paths.append(path)
    if configured_export_root() != root:
        raise ValueError('asset_delta_scope_changed')
    return paths, cursor
