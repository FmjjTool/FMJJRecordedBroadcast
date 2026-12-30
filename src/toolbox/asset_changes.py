"""桌面资源归档变更通知。只报告变化，文件读取仍由原有的受控扫描器执行。"""

from __future__ import annotations

import time
from contextlib import ExitStack
from pathlib import Path

from .asset_archive import archive_platform
from .asset_related import comment_source_stem
from .config_manager import (EXPORT_CATEGORIES, LEGACY_EXPORT_CATEGORIES,
                             configured_export_root, export_named_category_path)
from .media_file_guard import valid_name
from .native_media_directory import locked_directory
from .utils import _STEM_OWNER_FILE


class _DirectoryEvents:
    """单个异步目录通知，不遍历文件，不阻止用户移动目录。同一线程创建、收取和关闭。"""

    def __init__(self, path, recursive):
        import pywintypes
        import win32con
        import win32event
        import win32file

        self.path = path
        self._recursive = recursive
        self._mask = win32con.FILE_NOTIFY_CHANGE_DIR_NAME
        if recursive:
            self._mask |= win32con.FILE_NOTIFY_CHANGE_FILE_NAME | win32con.FILE_NOTIFY_CHANGE_LAST_WRITE
        self._buffer = win32file.AllocateReadBuffer(65536)
        self._io = pywintypes.OVERLAPPED()
        with ExitStack() as stack:
            self._event = win32event.CreateEvent(None, True, False, None)
            stack.callback(self._event.Close)
            self._io.hEvent = self._event
            # 仅在已锁定的本地 NTFS 目录上申请 FILE_LIST_DIRECTORY。核对两个句柄
            # 的最终位置后才订阅。通知中的名称从不作为打开或写入文件的依据。
            with locked_directory(path) as pinned:
                flags = (win32file.FILE_FLAG_BACKUP_SEMANTICS | win32file.FILE_FLAG_OVERLAPPED
                         | win32file.FILE_FLAG_OPEN_REPARSE_POINT)
                share = win32file.FILE_SHARE_READ | win32file.FILE_SHARE_WRITE | win32file.FILE_SHARE_DELETE
                self._handle = win32file.CreateFile(str(path), 1, share, None, win32file.OPEN_EXISTING, flags, None)
                stack.callback(self._handle.Close)
                if pinned.native.info(int(self._handle))[1] != pinned.native.info(pinned.handle)[1]:
                    raise ValueError("asset_watch_directory_changed")
                self._listen()
                stack.callback(self._cancel)
            self._resources = stack.pop_all()

    def _listen(self):
        import win32event
        import win32file
        win32event.ResetEvent(self._event)
        win32file.ReadDirectoryChangesW(self._handle, self._buffer, self._recursive, self._mask, self._io)

    def read(self):
        import pywintypes
        import win32event
        import win32file
        # 空闲时只查看内核事件，不轮询目录。满缓冲区报告通知缺口，由用户选目录补查。
        if win32event.WaitForSingleObject(self._event, 0) == win32event.WAIT_TIMEOUT:
            return []
        try:
            size = win32file.GetOverlappedResult(self._handle, self._io, False)
        except pywintypes.error as exc:
            if exc.winerror in (5, 1022):  # 目录已移除或通知溢出，丢弃旧句柄并重新核验。
                return None
            raise
        events = win32file.FILE_NOTIFY_INFORMATION(self._buffer, size) if size else None
        self._listen()
        return events

    def _cancel(self):
        import pywintypes
        import win32file
        win32file.CancelIo(self._handle)
        try:
            # 释放缓冲区前等取消完成。已经到达的通知也可以正常完成。
            win32file.GetOverlappedResult(self._handle, self._io, True)
        except pywintypes.error as exc:
            # 取消、已移除或事件溢出时，请求均已结束，不可再使用此句柄。
            if exc.winerror not in (995, 5, 1022):
                raise

    def close(self):
        self._resources.close()


class ArchiveChanges:
    """只订阅已获取数据和 B 站资源。上级目录仅接收直接子目录改名或增减。"""

    def __init__(self, export_root, media_extensions):
        self.root = configured_export_root()
        if self.root != Path(export_root):
            raise ValueError("asset_watch_scope_changed")
        self._extensions = frozenset(media_extensions)
        self._parents = {}
        self._sources = []
        self.reopen = False
        self.uncertain = set()
        self._blocked_paths = set()
        self._changes = set()
        self._stamps = {}
        self._first = self._last = self._root_check = 0.0
        leaves = {mapping[key] for mapping in (LEGACY_EXPORT_CATEGORIES, EXPORT_CATEGORIES)
                  for key in ("video_data", "bili_resource")}
        folders = [export_named_category_path(name, self.root) for name in sorted(leaves)]
        self._folders = folders
        for folder in folders:
            parent = self.root
            for part in folder.relative_to(self.root).parts:
                self._parents.setdefault(parent, set()).add(part.casefold())
                parent = parent / part
        # 先订阅父目录，再判断子目录是否存在，覆盖第一次导出恰好创建目录的情况。
        with ExitStack() as stack:
            for folder in [*sorted(self._parents, key=lambda p: len(p.parts)), *folders]:
                if folder.is_dir():
                    source = _DirectoryEvents(folder, folder not in self._parents)
                    stack.callback(source.close)
                    self._sources.append(source)
            self._resources = stack.pop_all()

    def _poll(self, now):
        """返回是否有通知。临时文件事件之后可能紧跟正式名称，仍须继续收取。"""
        received = False
        for source in self._sources:
            events = source.read()
            if events is None:
                self.reopen = True
                self.uncertain.add(source.path)
                return True
            for action, name in events:
                received = True
                if source.path in self._parents:
                    if name.casefold() in self._parents[source.path]:
                        self.reopen = True
                        child = source.path / name
                        self._changes.update(folder for folder in self._folders if folder == child
                                             or folder.is_relative_to(child))
                        return True
                    continue
                rel = Path(name)
                if rel.anchor or len(rel.parts) > 64 or not all(map(valid_name, rel.parts)):
                    continue
                suffix = rel.suffix.lower()
                if rel.name == _STEM_OWNER_FILE:
                    pass
                elif suffix == ".json":
                    stem = rel.stem[:-4] if rel.stem.endswith('_raw') else rel.stem
                    if (rel.name.startswith(".") or comment_source_stem(stem)
                            or len(rel.parts) > 2 or (len(rel.parts) == 2 and not archive_platform(rel.parts[0]))):
                        continue
                elif suffix not in self._extensions:
                    # 改名移入整目录时 Windows 不会逐个报告里面的文件。
                    if action == 3 or rel.name.startswith("."):
                        continue
                path = source.path / rel
                path = next((parent for parent in path.parents if parent in self._changes), path)
                first = self._stamps.get(path, (now, now))[0]
                self._stamps[path] = (first, now)
                self._changes.add(path)
                self._blocked_paths.discard(path)
                if len(self._changes) > 4096:
                    # 隐藏页长批次只合并实际变化的父目录，不丢弃其它账号的通知。
                    parents = {p.parent for p in self._changes}
                    compact = {p for p in parents if not any(a in parents for a in p.parents)}
                    if len(compact) > 4096:
                        self.reopen = True
                        self.uncertain.add(source.path)
                        self._changes.clear()
                        self._stamps.clear()
                        self._blocked_paths.clear()
                        return True
                    self._changes = compact
                    self._stamps = {p: (now, now) for p in compact}
                    self._blocked_paths.intersection_update(compact)
        return received

    def ready(self, *, immediate=False):
        """短时多次落盘合为一次，长批次也定期展示已落盘部分。"""
        now = time.monotonic()
        if not self._sources:
            # 全新安装可能还没有导出目录。只读检查配置指定的位置，不监听其上级。
            if immediate or now >= self._root_check:
                self._root_check = now + 1.0
                current = configured_export_root()
                self.reopen = current != self.root or current.is_dir()
            return self.reopen
        for _ in range(4):
            if self.reopen or not self._poll(now):
                break
        return self.reopen or any(immediate or (path not in self._blocked_paths
                                 and self._settled(path, now)) for path in self._changes)

    def _settled(self, path, now):
        first, last = self._stamps.get(path, (0.0, 0.0))
        return now - last >= 0.2 or now - first >= 1.0

    def acknowledge(self, paths):
        """本页刚完成的回执已经局部更新。同批其它来源的变化仍须保留。"""
        self.ready()
        for path in paths:
            if path:
                file = Path(path)
                self._changes.discard(file)
                self._stamps.pop(file, None)
                self._blocked_paths.discard(file)

    def begin_scan(self, *, settled=False, limit=None):
        """取走本轮要复核的路径标识。扫描期间收到的通知留给下一轮。"""
        self.ready()
        now = time.monotonic()
        paths = (p for p in self._changes if not settled or (p not in self._blocked_paths
                                                           and self._settled(p, now)))
        changed = set(sorted(paths, key=lambda p: (self._stamps.get(p, (0, 0))[0], str(p)))[
            :limit])
        self._changes.difference_update(changed)
        for path in changed:
            self._stamps.pop(path, None)
            self._blocked_paths.discard(path)
        return changed

    def hold(self, paths):
        """仅等待相关下载收尾；不阻挡队列中其它已经稳定的路径。"""
        now = time.monotonic()
        for path in map(Path, paths):
            self._changes.add(path)
            self._stamps.setdefault(path, (now, now))

    def defer(self, paths):
        """失败/取消不吞通知；等待新事件或手动刷新，避免持续失败的忙重试。"""
        paths = set(map(Path, paths))
        self.hold(paths)
        self._blocked_paths.update(paths)

    def enqueue(self, paths):
        now = time.monotonic()
        for path in map(Path, paths):
            self._changes.add(path)
            self._stamps[path] = (self._stamps.get(path, (now, now))[0], now)
            self._blocked_paths.discard(path)

    def close(self):
        self._resources.close()
