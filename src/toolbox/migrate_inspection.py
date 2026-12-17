"""L3 read-only discovery and bounded comparison for desktop migration.

Only metadata is enumerated here, under pinned native directory handles. File
content is read exclusively by ``migrate_compare`` in its owned worker. Results
are display snapshots; neither names nor comparison outcomes authorize a write.
There is no configuration access, persistent cache, or output-file owner.
"""
from __future__ import annotations

from contextlib import ExitStack
import ntpath
import os
from pathlib import Path
import time

from .date_folders import is_date_folder
from .media_file_guard import Directory, valid_name
from .migrate_compare import (compare_files, protected_component,
                              validate_relative_path, validate_root)
from .native_media_directory import locked_directory

_MAX_ENTRIES = 100000
_MAX_DIRECTORIES = 10000
_MAX_DEPTH = 32
_MAX_FOLDERS = 2048
_MAX_CONFLICTS = 20000
_SCAN_SECONDS = 60.0


class InspectionError(ValueError):
    """A fixed, non-sensitive error suitable for a desktop status message."""


class InspectionCancelled(InspectionError):
    cancelled = True

    def __init__(self):
        super().__init__("文件扫描已取消，文件未修改")


def _callbacks(cancel, progress):
    if ((cancel is not None and not callable(cancel))
            or (progress is not None and not callable(progress))):
        raise InspectionError("文件扫描回调格式无效")


def _root(value):
    try:
        return validate_root(value)
    except (TypeError, ValueError):
        raise InspectionError("目录格式无效或属于受保护区域，请重新选择目录") from None


class _Budget:
    def __init__(self, cancel, progress):
        self.cancel = cancel
        self.progress = progress
        self.deadline = time.monotonic() + _SCAN_SECONDS
        self.entries = self.directories = self.excluded = 0
        self._last_progress = 0.0

    def check(self):
        if self.cancel is not None and self.cancel():
            raise InspectionCancelled()
        if time.monotonic() >= self.deadline:
            raise InspectionError("扫描超过时间预算，请缩小目录范围后重试")

    def report(self, name="", *, force=False):
        now = time.monotonic()
        if self.progress is not None and (force or now - self._last_progress >= 0.1):
            self._last_progress = now
            self.progress({"stage": "scan", "current": self.entries,
                           "total": 0, "name": name})

    def directory(self):
        self.check()
        self.directories += 1
        if self.directories > _MAX_DIRECTORIES:
            raise InspectionError("子目录超过扫描预算，请缩小目录范围后重试")

    def names(self, directory):
        self.directory()
        names = []
        try:
            # Ancestors and this directory remain pinned while the name-only
            # enumeration runs. Type and metadata never come from DirEntry.
            with os.scandir(directory.path) as entries:
                for entry in entries:
                    self.check()
                    self.entries += 1
                    if self.entries > _MAX_ENTRIES:
                        raise InspectionError("文件条目超过扫描预算，请缩小目录范围后重试")
                    name = entry.name
                    if (not valid_name(name) or any(ord(ch) == 127 for ch in name)
                            or protected_component(name)):
                        self.excluded += 1
                        continue
                    names.append(name)
        except InspectionError:
            raise
        except Exception:
            raise InspectionError("无法安全读取目录，请检查访问权限后重试") from None
        self.report()
        return sorted(names, key=lambda value: (value.casefold(), value))


def _metadata(info):
    ticks = (int(info.modified.dwHighDateTime) << 32) | int(info.modified.dwLowDateTime)
    return {"size": (int(info.size_high) << 32) | int(info.size_low),
            "mtime": (ticks - 116444736000000000) / 10000000.0}


def _walk(directory, relative, budget):
    """Yield ordinary-file metadata; links and unverified objects are excluded."""
    budget.check()
    if len(relative.split("/")) > _MAX_DEPTH:
        raise InspectionError("目录层级超过扫描预算，请缩小目录范围后重试")
    for name in budget.names(directory):
        budget.check()
        path = relative + "/" + name
        validate_relative_path(path)
        manager = directory.native.opened(name, directory.handle, directory=True)
        try:
            handle, _info, _native_path = manager.__enter__()
        except Exception:
            # This second native open still rejects reparse points, devices,
            # hard links, wrong types and writers. No fallback path read occurs.
            try:
                with directory.native.opened(name, directory.handle, directory=False) as (_, info, _):
                    yield path, _metadata(info)
            except Exception:
                budget.excluded += 1
            continue
        try:
            child = Directory(directory.native, directory.path / name, handle)
            yield from _walk(child, path, budget)
        finally:
            manager.__exit__(None, None, None)


def _folders(raw):
    if type(raw) not in (list, tuple) or not 0 < len(raw) <= _MAX_FOLDERS:
        raise InspectionError("请选择有效的日期文件夹")
    values, seen = [], set()
    for name in raw:
        if (type(name) is not str or not valid_name(name)
                or not is_date_folder(name) or protected_component(name)):
            raise InspectionError("日期文件夹格式无效")
        value = validate_relative_path(name)
        if "/" in value or value.casefold() in seen:
            raise InspectionError("日期文件夹无效或重复")
        seen.add(value.casefold())
        values.append(value)
    return values


def _roots(source_root, target_root):
    source, target = _root(source_root), _root(target_root)
    a, b = ntpath.normcase(source), ntpath.normcase(target)
    try:
        nested = ntpath.commonpath([a, b]) in (a, b)
    except ValueError:
        nested = False
    if nested:
        raise InspectionError("源与目标目录不能相同或互相包含")
    return source, target


def scan_folders(source_root, *, cancel=None, progress=None):
    """List date folders with recursive metadata, without reading contents.

    Run in a background caller. Cancel and scan budgets are cooperative between
    native calls; only per-file content comparison has a hard worker deadline.
    ``excluded`` on each row reports unsafe/unreadable entries omitted from its
    statistics, so a partial total is never silently presented as complete.
    """
    _callbacks(cancel, progress)
    source = _root(source_root)
    budget, rows = _Budget(cancel, progress), []
    try:
        with locked_directory(source) as root:
            for name in budget.names(root):
                budget.check()
                if not is_date_folder(name):
                    continue
                if len(rows) >= _MAX_FOLDERS:
                    raise InspectionError("日期文件夹超过扫描预算，请缩小目录范围后重试")
                try:
                    manager = root.native.opened(name, root.handle, directory=True)
                    handle, _info, _ = manager.__enter__()
                except Exception:
                    budget.excluded += 1
                    continue
                try:
                    budget.report(name, force=True)
                    count, total, latest, excluded = 0, 0, 0.0, budget.excluded
                    directory = Directory(root.native, root.path / name, handle)
                    for _path, metadata in _walk(directory, name, budget):
                        budget.check()
                        count += 1
                        total += metadata["size"]
                        latest = max(latest, metadata["mtime"])
                    rows.append({"name": name, "count": count, "total": total,
                                 "mtime": latest, "excluded": budget.excluded - excluded})
                finally:
                    manager.__exit__(None, None, None)
        budget.report(force=True)
    except InspectionError:
        raise
    except Exception:
        raise InspectionError("无法安全扫描工作目录，请检查目录和访问权限后重试") from None
    return rows


def _target_kind(root, relative, budget):
    """Return missing/file/directory/unavailable using held native handles."""
    parts = relative.split("/")
    try:
        with ExitStack() as stack:
            handle = root.handle
            for part in parts[:-1]:
                budget.check()
                handle, _info, _ = stack.enter_context(
                    root.native.opened(part, handle, directory=True))
            budget.check()
            try:
                with root.native.opened(parts[-1], handle, directory=False):
                    return "file"
            except FileNotFoundError:
                return "missing"
            except Exception:
                try:
                    with root.native.opened(parts[-1], handle, directory=True):
                        return "directory"
                except FileNotFoundError:
                    return "missing"
                except Exception:
                    return "unavailable"
    except InspectionError:
        raise
    except FileNotFoundError:
        return "missing"
    except Exception:
        return "unavailable"


def compare_folders(source_root, target_root, folders, *, cancel=None, progress=None):
    """Compare only source files whose matching target location exists.

    Date folder names and paths remain the collision key. Content outcomes are
    informative and never cause copying, overwriting or source deletion.
    """
    _callbacks(cancel, progress)
    source, target = _roots(source_root, target_root)
    selected = _folders(folders)
    budget, candidates, items = _Budget(cancel, progress), [], []
    try:
        with locked_directory(source) as source_owner, locked_directory(target) as target_owner:
            for folder in selected:
                budget.check()
                try:
                    manager = source_owner.native.opened(folder, source_owner.handle, directory=True)
                    handle, _info, _ = manager.__enter__()
                except Exception:
                    raise InspectionError("所选日期文件夹不可读取，请重新扫描后重试") from None
                try:
                    directory = Directory(source_owner.native, source_owner.path / folder, handle)
                    for relative, _metadata_row in _walk(directory, folder, budget):
                        budget.check()
                        kind = _target_kind(target_owner, relative, budget)
                        if kind == "missing":
                            continue
                        if len(candidates) >= _MAX_CONFLICTS:
                            raise InspectionError("同名文件超过比对预算，请分批选择日期后重试")
                        candidates.append((relative, kind))
                finally:
                    manager.__exit__(None, None, None)
        # Release all enumeration handles before content comparison. The file
        # worker independently reacquires and validates both current paths.
        for index, (relative, kind) in enumerate(candidates, 1):
            if cancel is not None and cancel():
                return {"items": items, "cancelled": True, "excluded": budget.excluded}
            if progress is not None:
                progress({"stage": "compare", "current": index - 1,
                          "total": len(candidates), "name": relative})
            comparison = (compare_files(source, target, relative, timeout=20.0, cancel=cancel)
                          if kind == "file" else
                          {"status": "unavailable", "reason": "type" if kind == "directory" else "read",
                           "source_size": None, "target_size": None,
                           "sampled_bytes": 0, "elapsed_seconds": 0.0})
            folder, _, name = relative.partition("/")
            items.append({"folder": folder, "name": name,
                          "src": str(Path(source).joinpath(*relative.split("/"))),
                          "dst": str(Path(target).joinpath(*relative.split("/"))),
                          "comparison": comparison})
            if progress is not None:
                progress({"stage": "compare", "current": index,
                          "total": len(candidates), "name": relative})
            if comparison.get("status") == "cancelled":
                return {"items": items, "cancelled": True, "excluded": budget.excluded}
    except InspectionCancelled:
        return {"items": items, "cancelled": True, "excluded": budget.excluded}
    except InspectionError:
        raise
    except Exception:
        raise InspectionError("同名文件比对未能完成，请检查目录和访问权限后重试") from None
    return {"items": items, "cancelled": False, "excluded": budget.excluded}
