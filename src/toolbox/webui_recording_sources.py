"""Bounded, metadata-only recording source discovery for WebUI L3 callers.

Names are enumerated only while the existing native recording owner pins the
directory. Type, links, containment and file metadata come from that same owner;
this module does not stat source files, follow links, hash or read their content.
Returned metadata is a discovery snapshot, never an execution authorization.
"""
from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
import time

from .media_file_guard import valid_name
from .recording_file_store import recording_directory
from .webui_subtitle_delete import _protected, validate_recording_targets

_MAX_ENTRIES, _MAX_DIRECTORIES, _MAX_DEPTH = 20000, 200, 16
_MAX_FILES, _SECONDS = 2000, 3.0


def scan(root, extensions, max_files=2000):
    """Return safe relative DTOs and explicit partial-discovery indicators.

    The total is the number of safely discovered matching files, a lower bound
    when truncated. Excluded counts known filtered or unverified entries. Time
    checks are cooperative between filesystem calls, not a hard OS I/O timeout.
    """
    if (not isinstance(root, (str, Path)) or type(max_files) is not int
            or not 1 <= max_files <= _MAX_FILES):
        raise ValueError("来源扫描目录或文件预算无效")
    root = str(root)
    if type(extensions) not in (set, frozenset, tuple, list) or not extensions:
        raise ValueError("来源扫描格式白名单无效")
    # Reuse the existing root, component and format business policy before I/O.
    probe = next(iter(extensions))
    validate_recording_targets(["__recording_scan__" + probe] if type(probe) is str else [],
                               root, extensions)
    formats = set(extensions)
    deadline = time.monotonic() + _SECONDS
    state = {"truncated": False, "excluded": 0, "scanned": 0,
             "directories": 0, "stopped": False}
    items, root_identity = [], None

    def available():
        if state["stopped"]:
            return False
        if time.monotonic() >= deadline:
            state.update(truncated=True, stopped=True)
            return False
        return True

    def visit(relative="", expected=None):
        nonlocal root_identity
        if not available():
            return
        if state["directories"] >= _MAX_DIRECTORIES:
            state.update(truncated=True, stopped=True)
            return
        if relative and state["scanned"] >= _MAX_ENTRIES:
            state["truncated"] = True
            return
        try:
            with recording_directory(root, relative) as owner:
                identity = tuple(owner.root_identity)
                if root_identity is None:
                    root_identity = identity
                if (identity != root_identity
                        or expected is not None and tuple(owner.identity) != expected):
                    raise ValueError("来源目录身份已变化")
                state["directories"] += 1
                names = []
                # DirEntry.name is name enumeration only. Never call its stat,
                # is_file or is_dir helpers, including for unsupported formats.
                with os.scandir(owner.path) as entries:
                    iterator = iter(entries)
                    while available():
                        if state["scanned"] >= _MAX_ENTRIES:
                            state["truncated"] = True
                            break
                        try:
                            entry = next(iterator)
                        except StopIteration:
                            break
                        state["scanned"] += 1
                        names.append(entry.name)
                for name in sorted(names, key=lambda value: (value.casefold(), value)):
                    if not available():
                        break
                    if (not valid_name(name) or any(ord(char) == 127 for char in name)
                            or name.startswith(".") or _protected(name)
                            or ".fmjj-" in name.casefold()):
                        state["excluded"] += 1
                        continue
                    path = relative + "/" + name if relative else name
                    manager = owner.native.opened(name, owner.handle, directory=True)
                    try:
                        _, info, _ = manager.__enter__()
                    except Exception:
                        try:
                            snapshot = owner.snapshot(name)
                            if PureWindowsPath(name).suffix.casefold() not in formats:
                                state["excluded"] += 1
                                continue
                            validate_recording_targets([path], root, formats)
                            snapshot = owner.snapshot(name, expected=snapshot)
                            if not available():
                                break
                            items.append({"path": path, "name": name,
                                          "dir": PureWindowsPath(relative).name if relative else PureWindowsPath(root).name,
                                          "size": snapshot["size"],
                                          "mtime": time.strftime("%Y-%m-%d %H:%M",
                                                                 time.localtime(snapshot["mtime_ns"] / 1e9))})
                            if len(items) >= max_files:
                                state.update(truncated=True, stopped=True)
                        except Exception:
                            state["excluded"] += 1
                            state["truncated"] = True
                        finally:
                            owner.release_files()
                        continue
                    try:
                        depth = path.count("/") + 1
                        if depth > _MAX_DEPTH:
                            state["excluded"] += 1
                            state["truncated"] = True
                        else:
                            expected_child = (int(info.volume), int(info.index_high), int(info.index_low))
                            visit(path, expected_child)
                    finally:
                        manager.__exit__(None, None, None)
        except Exception:
            if not relative:
                raise ValueError("无法安全扫描工作目录，请核对目录与访问权限") from None
            state["excluded"] += 1
            state["truncated"] = True

    visit()
    return {"items": sorted(items, key=lambda item: (item["path"].casefold(), item["path"])),
            "total": len(items), "truncated": state["truncated"], "excluded": state["excluded"],
            "scanned": state["scanned"], "directories": state["directories"]}
