"""Bounded read-only access to the existing Douyin index snapshot files (L5).

The platform snapshot writer remains the only writer. This module does not
create, migrate, or modify the export directory or any snapshot.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
from pathlib import Path

from toolbox.media_file_guard import valid_name

_HISTORY_NAME = re.compile(r"抖音指数_([0-9]{8}_[0-9]{6})(?:_([1-9][0-9]{0,2}|1000))?\.json\Z")
_MAX_NAME_LENGTH = 80
_MAX_ACCOUNT_ENTRIES = 1000


def _valid_name(value: str) -> str:
    if (not valid_name(value) or len(value) > _MAX_NAME_LENGTH
            or not value.strip() or "\x7f" in value):
        raise ValueError("抖音指数历史查询参数无效")
    return value


def _reparse(info) -> bool:
    attributes = getattr(info, "st_file_attributes", 0)
    marker = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return (stat.S_ISLNK(info.st_mode)
            or (marker and attributes & marker))


def _check_path(path: Path) -> Path:
    path = Path(path).absolute()
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if _reparse(info):
            raise OSError("抖音指数历史路径不安全")
    return path


def _folder(root: Path, name: str) -> Path:
    name = _valid_name(name)
    root = _check_path(root)
    folder = _check_path(root / name)
    if (not folder.is_dir()
            or folder.resolve(strict=True).parent != root.resolve(strict=True)):
        raise ValueError("未找到该达人的本地历史")
    return folder


def list_accounts(root: Path, *, scan_limit: int) -> list[str]:
    """List account folders with matching local snapshot names, without reads."""
    try:
        if type(scan_limit) is not int or scan_limit < 1:
            raise ValueError("invalid scan limit")
        root = _check_path(root)
        if not root.is_dir():
            return []
        names = []
        scanned = 0
        with os.scandir(root) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_ACCOUNT_ENTRIES or scanned >= scan_limit:
                    break
                scanned += 1
                name = entry.name
                try:
                    _valid_name(name)
                    folder = _check_path(Path(entry.path))
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    with os.scandir(folder) as files:
                        for item in files:
                            if scanned >= scan_limit:
                                break
                            scanned += 1
                            if (item.name != "latest.json"
                                    and not _HISTORY_NAME.fullmatch(item.name)):
                                continue
                            try:
                                # Windows 的 DirEntry.stat() 不提供可靠的链接数。
                                info = _check_path(Path(item.path)).lstat()
                                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                                    names.append(name)
                                    break
                            except OSError:
                                continue
                    if scanned >= scan_limit:
                        break
                except (OSError, ValueError):
                    continue
        return sorted(set(names), key=str.casefold)
    except Exception:
        raise ValueError("无法安全读取抖音指数历史目录") from None


def _read_json(path: Path, remaining: list[int], file_limit: int):
    """Read one bounded regular file and reject link/path changes around open."""
    try:
        path = _check_path(path)
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or _reparse(before) or before.st_nlink != 1:
            return None, "invalid"
        if before.st_size > file_limit or before.st_size > remaining[0]:
            return None, "limit"
        remaining[0] -= before.st_size
        flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0)
                 | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        descriptor = os.open(str(path), flags)
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(stream.fileno())
            identity = (before.st_dev, before.st_ino, before.st_size,
                        getattr(before, "st_mtime_ns", 0))
            opened_identity = (opened.st_dev, opened.st_ino, opened.st_size,
                               getattr(opened, "st_mtime_ns", 0))
            if (not stat.S_ISREG(opened.st_mode) or _reparse(opened)
                    or opened.st_nlink != 1 or opened_identity != identity):
                return None, "invalid"
            raw = stream.read(opened.st_size)
            after = os.fstat(stream.fileno())
        current = _check_path(path).lstat()
        if (_reparse(current) or not stat.S_ISREG(current.st_mode)
                or current.st_nlink != 1
                or (current.st_dev, current.st_ino, current.st_size,
                    getattr(current, "st_mtime_ns", 0)) != identity
                or len(raw) != opened.st_size
                or (after.st_dev, after.st_ino, after.st_size,
                    getattr(after, "st_mtime_ns", 0)) != identity):
            return None, "invalid"
        data = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_constant,
                          parse_float=_finite_float)
        return (data, "ok") if type(data) is dict else (None, "invalid")
    except FileNotFoundError:
        return None, "missing"
    except (OSError, UnicodeError, ValueError, RecursionError):
        return None, "invalid"


def _reject_constant(_value):
    raise ValueError("invalid JSON constant")


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("invalid JSON number")
    return value


def read_latest(root: Path, name: str, *, file_limit: int):
    folder = _folder(root, name)
    data, _status = _read_json(folder / "latest.json", [file_limit], file_limit)
    return data


def iter_latest(root: Path, *, file_limit: int, total_limit: int, scan_limit: int):
    """Yield candidates for the account selector, including history-only folders."""
    remaining = [total_limit]
    for name in list_accounts(root, scan_limit=scan_limit):
        try:
            folder = _folder(root, name)
        except (OSError, ValueError):
            continue
        data, status = _read_json(folder / "latest.json", remaining, file_limit)
        yield name, data, status


def read_history(root: Path, name: str, *, project, file_limit: int,
                 total_limit: int, scan_limit: int) -> dict:
    """Keep only the small caller projections and one latest snapshot for deduplication."""
    folder = _folder(root, name)
    candidates = []
    scan_truncated = False
    _check_path(folder)
    with os.scandir(folder) as entries:
        for index, entry in enumerate(entries):
            if index >= scan_limit:
                scan_truncated = True
                break
            match = _HISTORY_NAME.fullmatch(entry.name)
            if match:
                candidates.append((match.group(1), int(match.group(2) or 0),
                                   Path(entry.path)))
    _check_path(folder)
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)

    remaining = [total_limit]
    latest, latest_status = _read_json(folder / "latest.json", remaining, file_limit)
    latest_row = project(latest) if latest is not None else None
    skipped = int(latest_status != "missing" and latest_row is None)
    truncated = scan_truncated or latest_status == "limit"
    snapshots = []
    latest_seen = False
    for _stamp, _sequence, path in candidates:
        data, status = _read_json(path, remaining, file_limit)
        row = project(data) if data is not None else None
        if row is None:
            skipped += 1
            truncated = truncated or status == "limit"
            continue
        if not latest_seen and latest_row is not None and row == latest_row:
            try:
                latest_seen = data == latest
            except RecursionError:
                skipped += 1
                continue
        snapshots.append(row)
    return {"snapshots": snapshots, "latest": latest_row, "latest_seen": latest_seen,
            "truncated": truncated, "skipped": skipped}
