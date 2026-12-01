"""Bounded no-link IO for proxy-owned files; never accesses account stores."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import tempfile

from toolbox.component_trust import _checked_path, _identity


class StorageError(RuntimeError):
    pass


def checked(path, *, directory=False) -> Path:
    try:
        path = Path(path)
        if directory:
            # The common verifier checks every ancestor, including this folder.
            _checked_path(path / ".proxy-boundary")
            return path.absolute()
        return _checked_path(path)
    except Exception:
        raise StorageError("代理文件路径不安全，已停止操作") from None


def read(path, limit: int) -> bytes:
    try:
        path = checked(path)
        before = path.lstat()
        if before.st_size > limit:
            raise StorageError("代理配置超过大小上限，已停止操作")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (_identity(opened) != _identity(before) or not stat.S_ISREG(opened.st_mode)
                    or opened.st_nlink != 1):
                raise StorageError("代理文件读取期间发生变化，已停止操作")
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
        checked(path)
        if (len(data) > limit or _identity(before) != _identity(after)
                or _identity(before) != _identity(path.lstat())):
            raise StorageError("代理文件读取期间发生变化，已停止操作")
        return data
    except FileNotFoundError:
        raise
    except StorageError:
        raise
    except Exception:
        raise StorageError("代理文件无法安全读取，已停止操作") from None


def write(path, data: bytes, limit: int) -> Path:
    temporary = None
    try:
        if not isinstance(data, bytes) or len(data) > limit:
            raise StorageError("代理配置超过大小上限，已停止操作")
        path = checked(path)
        checked(path.parent, directory=True).mkdir(parents=True, exist_ok=True)
        checked(path)
        with tempfile.NamedTemporaryFile(prefix=".proxy-", suffix=".tmp",
                                         dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        checked(path)
        os.replace(temporary, path)
        temporary = None
        return path
    except StorageError:
        raise
    except Exception:
        raise StorageError("代理文件无法安全保存，原文件保持不变") from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
