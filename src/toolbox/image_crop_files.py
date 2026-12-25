"""图片裁切的本地输入。文件与目录合为一批，递归与读取都在后台进行。"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
from itertools import groupby
import os
from pathlib import Path
import stat

from .media_file_guard import valid_name
from .native_media_directory import locked_directory

NETWORK_EXTS = (".png", ".jpg", ".jpeg", ".webp")
PRODUCT_EXTS = NETWORK_EXTS + (".bmp",)
MAX_ENTRIES = 100_000
MAX_IMAGES = 2_000  # 每张保留最大 160 × 160 的缩略图，限制单次导入的内存峰值。
MAX_IMAGE_BYTES = 256 * 1024 * 1024


@dataclass
class CropInputs:
    paths: list[str] = field(default_factory=list)
    skipped: int = 0
    duplicates: int = 0
    limited: bool = False


def path_key(path):
    return os.path.normcase(os.path.abspath(path))


def _local_path(value):
    path = Path(value)
    if (not path.is_absolute() or len(path.drive) != 2 or len(str(path)) > 16_000
            or len(path.parts) > 65
            or any(not valid_name(name) for name in path.parts[1:])):
        raise ValueError("图片路径无效")
    return path


def _is_link(info):
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def discover_images(paths, *, product, existing, cancel):
    """按拖入顺序和目录内名称顺序收集候选。重叠的目录只访问一次。"""
    result = CropInputs()
    exts = PRODUCT_EXTS if product else NETWORK_EXTS
    seen = set(existing)
    visited = set()
    checked = 0

    def add(path):
        if path.suffix.lower() not in exts:
            return
        key = path_key(path)
        if key in seen:
            result.duplicates += 1
        elif len(result.paths) >= MAX_IMAGES:
            result.limited = True
        else:
            seen.add(key)
            result.paths.append(str(path))

    def scan(directory):
        nonlocal checked
        key = path_key(directory)
        if key in visited:
            return
        visited.add(key)
        entries = []
        try:
            with locked_directory(directory), os.scandir(directory) as items:
                for entry in items:
                    if cancel.is_set():
                        return
                    if checked >= MAX_ENTRIES:
                        result.limited = True
                        break
                    checked += 1
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if _is_link(info) or not valid_name(entry.name):
                            result.skipped += 1
                        elif stat.S_ISDIR(info.st_mode):
                            entries.append((entry.name, True))
                        elif stat.S_ISREG(info.st_mode) and entry.name.lower().endswith(exts):
                            entries.append((entry.name, False))
                    except OSError:
                        result.skipped += 1
        except (OSError, ValueError):
            result.skipped += 1
            return
        for name, is_dir in sorted(entries, key=lambda item: (item[0].casefold(), item[0])):
            if cancel.is_set() or (result.limited and len(result.paths) >= MAX_IMAGES):
                return
            if is_dir:
                if not result.limited:
                    scan(directory / name)
            else:
                add(directory / name)

    for index, value in enumerate(paths):
        if cancel.is_set() or result.limited:
            break
        if index >= MAX_ENTRIES:
            result.limited = True
            break
        try:
            path = _local_path(value)
            with locked_directory(path.parent):
                info = path.lstat()
            if _is_link(info):
                result.skipped += 1
            elif stat.S_ISDIR(info.st_mode):
                scan(path)
            elif stat.S_ISREG(info.st_mode):
                add(path)
        except (OSError, TypeError, ValueError):
            result.skipped += 1
    return result


def import_images(paths, *, product, existing, cancel, read_slot, progress):
    """连续同目录的图片共用已验证的目录句柄，原文件仍逐张锁定、限量读取。"""
    inputs = discover_images(paths, product=product, existing=existing, cancel=cancel)
    loaded = []
    total = len(inputs.paths)
    done = 0
    for parent, group in groupby(inputs.paths, os.path.dirname):
        if cancel.is_set():
            break
        batch = list(group)
        decoded = []
        try:
            with locked_directory(parent) as directory:
                for index, path in enumerate(batch, done):
                    if cancel.is_set():
                        break
                    if index % max(1, total // 100) == 0:
                        progress(index, total)
                    try:
                        decoded.append(read_slot(path, product=product, directory=directory))
                    except (OSError, RuntimeError, ValueError):
                        continue
        except (OSError, ValueError):
            # 目录在扫描后被移走或换成链接，不尝试用其它路径补读。
            decoded.clear()
        loaded.extend(decoded)
        done += len(batch)
        if not cancel.is_set():
            inputs.skipped += len(batch) - len(decoded)
    return inputs, loaded


def _source_parent(source, directory):
    if source.suffix.lower() not in PRODUCT_EXTS:
        raise ValueError
    if directory is None:
        return locked_directory(source.parent)
    if directory.path != source.parent:
        raise ValueError
    return nullcontext(directory)


def image_stamp(path, *, directory=None):
    """沿用旧会话的两项标记，检查预览缓存时也不跟随链接。"""
    try:
        source = _local_path(path)
        with _source_parent(source, directory):
            info = source.lstat()
            if not stat.S_ISREG(info.st_mode) or _is_link(info) or info.st_nlink != 1:
                raise ValueError
            return info.st_mtime_ns, info.st_size
    except (OSError, ValueError, TypeError):
        raise RuntimeError("原图不可用，请检查文件或重新导入") from None


def read_image_bytes(path, max_bytes, *, directory=None):
    """枚举后再次逐级固定目录和原文件，防止改成联接点或替换文件。"""
    try:
        source = _local_path(path)
        if type(max_bytes) is not int or not 0 < max_bytes <= MAX_IMAGE_BYTES:
            raise ValueError
        with _source_parent(source, directory) as folder, folder.file(source.name) as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                    or not 0 < before.st_size <= max_bytes):
                raise RuntimeError("图片文件超过安全限制")
            data = stream.read(before.st_size + 1)
            after = os.fstat(stream.fileno())
            if (len(data) != before.st_size or not os.path.samestat(before, after)
                    or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)):
                raise RuntimeError("图片文件在读取期间发生变化")
            return data
    except (OSError, ValueError, TypeError):
        raise RuntimeError("图片不可用，请检查文件、目录权限和链接") from None
