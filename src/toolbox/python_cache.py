"""L3 Python 字节码清理用例；不读取配置内容，不接收外部清理路径。

字节码由 Python 生成，是可再生派生数据；本用例只清理程序根直属缓存
及 src 源码树，缓存目录中非 .pyc 内容保留。无持久化 schema。
"""

from dataclasses import dataclass, replace
import ctypes
import os
from pathlib import Path
import stat
import threading
import time

from toolbox.config_manager import get_app_root
from toolbox.native_media_directory import locked_directory


_LOCK = threading.Lock()
_MAX_ENTRIES = 100_000
_MAX_SECONDS = 60
_SKIP_DIRS = frozenset({
    '.git', '.venv', 'venv', 'env', 'node_modules', 'site-packages',
    '_smoking', 'tests', 'dist', 'build', 'build_full_vendor',
    'config', 'download', 'logs', 'models', 'profiles', 'profile',
})


class CacheCleanupError(RuntimeError):
    """可直接显示且不含文件路径的清理错误。"""


@dataclass
class CacheCleanupResult:
    phase: str = 'scan'
    scan_complete: bool = False
    scanned_dirs: int = 0
    total_files: int = 0
    processed_files: int = 0
    deleted_dirs: int = 0
    deleted_files: int = 0
    deleted_bytes: int = 0
    failed_items: int = 0
    retained_items: int = 0
    cancelled: bool = False
    limited: bool = False
    elapsed_seconds: float = 0.0


class _UnsafePath(ValueError):
    pass


def _checked_stat(path, root):
    """进入目录前预检范围与祖先链；执行期间另由原生目录句柄固定。"""
    path.relative_to(root)
    info = path.lstat()
    for candidate in (path, *path.parents):
        current = info if candidate == path else candidate.lstat()
        if (stat.S_ISLNK(current.st_mode)
                or getattr(current, 'st_file_attributes', 0) & 0x400):
            raise _UnsafePath
        if candidate != path and not stat.S_ISDIR(current.st_mode):
            raise _UnsafePath
    return info


def _delete_bytecode(directory, name):
    # 固定祖先目录后，相对原生句柄打开最终文件；拒绝重解析点、多硬链接
    # 和正被写入/替换的文件，再以同一文件句柄删除，不按路径重开。
    if not name.lower().endswith('.pyc'):
        raise _UnsafePath
    native = directory.native
    with native.opened(name, directory.handle, directory=False, delete=True) as (handle, info, _):
        size = (info.size_high << 32) | info.size_low
        delete = ctypes.c_ubyte(1)
        if not native.k.SetFileInformationByHandle(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
            raise OSError('缓存文件无法删除')
        return size


def _delete_empty_cache(path, identity):
    if path.name.lower() != '__pycache__':
        raise _UnsafePath
    with locked_directory(path.parent) as parent:
        native = parent.native
        with native.opened(path.name, parent.handle, delete=True) as (handle, info, _):
            if (info.volume, info.index_high, info.index_low) != identity:
                raise _UnsafePath
            delete = ctypes.c_ubyte(1)
            if not native.k.SetFileInformationByHandle(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
                if ctypes.get_last_error() == 145:  # 非空：保留未知文件或新生缓存。
                    return False
                raise OSError('空缓存目录无法删除')
            return True


def clean_python_cache(*, cancel=None, progress=None):
    """单遍扫描生成计划，再逐项删除；阶段切换与最终进度始终发送。

    不扫描工作目录、测试副本、依赖或打包目录。只删除普通单链接 .pyc，
    __pycache__ 仅在为空时删除；不会递归删除混有其它内容的缓存目录。
    扫描中断不删除；删除中断保留已完成部分。阶段内进度最多每 100ms 一次。
    """
    if not _LOCK.acquire(blocking=False):
        raise CacheCleanupError('已有 Python 缓存清理任务，请等待完成。')
    started = time.monotonic()
    result = CacheCleanupResult()
    last_progress = started
    entries = 0
    plans = []

    def stopped(*, scanning=False):
        result.cancelled = bool(cancel is not None and cancel.is_set())
        result.limited = result.limited or (scanning and entries >= _MAX_ENTRIES) or (
            time.monotonic() - started >= _MAX_SECONDS)
        return result.cancelled or result.limited

    def report(force=False):
        nonlocal last_progress
        now = time.monotonic()
        if progress is not None and (force or now - last_progress >= 0.1):
            last_progress = now
            progress(replace(result, elapsed_seconds=now - started))

    try:
        root = Path(os.path.abspath(get_app_root()))
        try:
            if root == root.parent or not stat.S_ISDIR(_checked_stat(root, root).st_mode):
                raise _UnsafePath
        except (OSError, ValueError):
            raise CacheCleanupError('程序目录无法安全访问，请检查目录后重试。') from None
        # mode=root 只检查直属缓存和 src；mode=cache 不进入未知子目录。
        pending = [(root, 'root')]
        report(force=True)
        while pending and not stopped(scanning=True):
            directory, mode = pending.pop()
            try:
                if not stat.S_ISDIR(_checked_stat(directory, root).st_mode):
                    raise _UnsafePath
                with locked_directory(directory) as pinned, os.scandir(directory) as children:
                    directory_info = pinned.native.info(pinned.handle)[0]
                    identity = (directory_info.volume, directory_info.index_high, directory_info.index_low)
                    names = []
                    result.scanned_dirs += 1
                    for entry in children:
                        if stopped(scanning=True):
                            break
                        entries += 1
                        name = entry.name.lower()
                        # 根目录的其它子树在检查元数据前排除。
                        if mode == 'root' and name not in {'src', '__pycache__'} and not name.endswith('.pyc'):
                            continue
                        if name in _SKIP_DIRS:
                            continue
                        path = directory / entry.name
                        try:
                            if not name.endswith('.pyc') and not entry.is_dir(follow_symlinks=False):
                                if mode == 'cache':
                                    result.retained_items += 1
                                continue
                            # 祖先已由 pinned 固定；条目无需重复逐级 stat。
                            # 删除阶段仍由原生相对句柄复验类型与链接。
                            info = path.lstat()  # Windows DirEntry.stat 的链接数可能为 0。
                            if (stat.S_ISLNK(info.st_mode)
                                    or getattr(info, 'st_file_attributes', 0) & 0x400):
                                raise _UnsafePath
                            if stat.S_ISDIR(info.st_mode):
                                if mode == 'root' and name not in {'src', '__pycache__'}:
                                    result.retained_items += 1
                                elif mode == 'cache':
                                    result.retained_items += 1
                                elif name == '__pycache__':
                                    pending.append((path, 'cache'))
                                else:
                                    pending.append((path, 'source'))
                            elif (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                                  and name.endswith('.pyc')):
                                names.append(entry.name)
                            elif mode == 'cache' or name.endswith('.pyc'):
                                result.retained_items += 1
                        except FileNotFoundError:
                            pass  # 并发导入/清理已移走，未计为本次删除。
                        except _UnsafePath:
                            result.retained_items += 1
                        except (OSError, ValueError):
                            result.failed_items += 1
                        report()
                if names or mode == 'cache':
                    plans.append((directory, identity, names, mode == 'cache'))
                    result.total_files += len(names)
            except FileNotFoundError:
                pass
            except _UnsafePath:
                result.retained_items += 1
            except (OSError, ValueError):
                result.failed_items += 1
        result.scan_complete = not pending and not stopped(scanning=True)
        if result.scan_complete:
            result.phase = 'delete'
            report(force=True)
            for directory, identity, names, is_cache in plans:
                if stopped():
                    break
                remaining = len(names)
                valid_directory = False
                try:
                    with locked_directory(directory) as pinned:
                        info = pinned.native.info(pinned.handle)[0]
                        if (info.volume, info.index_high, info.index_low) != identity:
                            raise _UnsafePath
                        valid_directory = True
                        for name in names:
                            if stopped():
                                break
                            try:
                                size = _delete_bytecode(pinned, name)
                                result.deleted_files += 1
                                result.deleted_bytes += size
                            except FileNotFoundError:
                                pass  # 已消失也算已处理，不算本次删除。
                            except (OSError, ValueError):
                                result.failed_items += 1
                            result.processed_files += 1
                            remaining -= 1
                            report()
                except FileNotFoundError:
                    result.processed_files += remaining
                except (OSError, ValueError):
                    # 同一目录验证失败，拒绝其全部候选，仍推进已处理计数。
                    result.failed_items += max(1, remaining)
                    result.processed_files += remaining
                if is_cache and valid_directory and not stopped():
                    try:
                        # 只删除扫描时同一身份的空目录，新生文件保留。
                        if _delete_empty_cache(directory, identity):
                            result.deleted_dirs += 1
                    except FileNotFoundError:
                        pass
                    except (OSError, ValueError):
                        result.failed_items += 1
                report()
        result.phase = 'done'
        result.elapsed_seconds = time.monotonic() - started
        report(force=True)
        return result
    finally:
        _LOCK.release()
