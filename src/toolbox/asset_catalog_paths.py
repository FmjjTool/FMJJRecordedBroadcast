"""归档局部核对共用的词法范围与路径保护，不读取资源内容。"""

import os
from pathlib import Path

from .config_manager import EXPORT_CATEGORIES, LEGACY_EXPORT_CATEGORIES, _check_directory_chain
from .media_file_guard import valid_name


def _key(path):
    return os.path.normcase(os.path.abspath(path))


def _within(path, parent):
    # 逐段比较保留词法范围语义，避免为每次判断构造整条祖先 Path 链。
    parts, base = path.parts, parent.parts
    return (os.path.normcase(path.anchor) == os.path.normcase(parent.anchor)
            and len(parts) >= len(base)
            and all(os.path.normcase(a) == os.path.normcase(b)
                    for a, b in zip(parts, base)))


def _sources(entry):
    return [p for p in (entry.get('file_path'), *entry.get('archive_records', ()))
            if p and str(p).lower().endswith('.json')]


def _bases(root):
    return sorted({root / m[k] for m in (EXPORT_CATEGORIES, LEGACY_EXPORT_CATEGORIES)
                   for k in ('video_data', 'bili_resource')}, key=lambda p: -len(p.parts))


def _target(value, bases):
    path = Path(value)
    if (not path.is_absolute() or len(str(path)) > 16000 or len(path.parts) > 64
            or not all(valid_name(part) for part in path.parts[1:])
            or not any(_within(path, base) for base in bases)):
        raise ValueError('asset_delta_path_invalid')
    return _check_directory_chain(path.parent) / path.name
