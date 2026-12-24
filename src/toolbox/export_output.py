"""Qt-free write-before budgets for caller-owned derived exports (L5).

No business layout or storage schema is owned here. A single invocation shares
one cumulative growth/entry budget across its workspace and approved archive
roots. Deleted/replaced temporary bytes are not refunded. Existing archive trees
are not scanned or pruned: this is not an OS quota or a historical-store quota.
"""

from __future__ import annotations

import json
import os
from pathlib import Path, PureWindowsPath
import secrets
import stat
import threading


def _is_reserved(name):
    # PureWindowsPath.is_reserved 在 3.15 已移除；3.13+ 使用 os.path.isreserved。
    check = getattr(os.path, "isreserved", None)
    return check(name) if check is not None else PureWindowsPath(name).is_reserved()


MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_ENTRIES = 4096
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_SCAN_ENTRIES = 16384
MAX_WORKBOOK_EXPANDED_BYTES = 64 * 1024 * 1024
MAX_WORKBOOK_ENTRY_BYTES = 32 * 1024 * 1024
MAX_WORKBOOK_ENTRIES = 4096


class ExportOutputError(ValueError):
    """Fixed safe failure; raw paths and platform errors never escape."""


class ExportOutputs:
    def __init__(self, roots, *, workspace, open_output, checkpoint,
                 is_cancelled=None, max_total_bytes=MAX_TOTAL_BYTES,
                 max_entries=MAX_ENTRIES, max_file_bytes=MAX_FILE_BYTES,
                 max_scan_entries=MAX_SCAN_ENTRIES):
        if (not callable(open_output) or not callable(checkpoint)
                or type(max_total_bytes) is not int or not 0 < max_total_bytes <= MAX_TOTAL_BYTES
                or type(max_entries) is not int or not 0 < max_entries <= MAX_ENTRIES
                or type(max_file_bytes) is not int or not 0 < max_file_bytes <= MAX_TOTAL_BYTES
                or type(max_scan_entries) is not int or not 0 < max_scan_entries <= MAX_SCAN_ENTRIES):
            raise ExportOutputError("导出资源保护不可用，请重新创建任务")
        self._lock = threading.RLock()
        self._checkpoint = checkpoint
        self._cancel = is_cancelled
        self._open_output = open_output
        self.workspace = Path(workspace).absolute()
        self.roots = tuple(Path(root).absolute() for root in roots)
        self.max_total_bytes, self.max_entries = max_total_bytes, max_entries
        self.max_file_bytes = max_file_bytes
        self.max_scan_entries, self.scan_entries = max_scan_entries, 0
        self.total_bytes = self.entries = 0
        self.failed = self.finished = False
        self._active, self._existing, self._owned, self._directories = set(), set(), {}, {}
        if not self.roots or self.workspace not in self.roots:
            self.reject()
        for root in self.roots:
            self.path(root, missing=True)

    def reject(self):
        self.failed = True
        raise ExportOutputError("导出写入或资源限制校验失败，请减少数量后重试") from None

    def checkpoint(self):
        with self._lock:
            if self.failed or self.finished:
                self.reject()
            try:
                self._checkpoint()
                if self._cancel and self._cancel():
                    raise InterruptedError("已取消导出")
            except BaseException:
                self.failed = True
                raise

    def _reserve(self, *, size=0, entries=0):
        if (size < 0 or self.total_bytes + size > self.max_total_bytes
                or self.entries + entries > self.max_entries):
            self.reject()
        self.total_bytes += size
        self.entries += entries

    def path(self, value, *, missing=False):
        """Validate spelling and every existing ancestor without following links."""
        with self._lock:
            self.checkpoint()
            try:
                raw = Path(value)
                parts = raw.parts[1:] if raw.anchor else raw.parts
                if (not raw.is_absolute() or any(
                        part in (".", "..") or part.endswith((".", " "))
                        or _is_reserved(part)
                        or any(c in '<>:"|?*' or ord(c) < 32 or ord(c) == 127 for c in part)
                        for part in parts)):
                    self.reject()
                path = raw.absolute()
                if not any(path.is_relative_to(root) for root in self.roots):
                    self.reject()
                for current in (*reversed(path.parents), path):
                    try:
                        info = current.lstat()
                    except FileNotFoundError:
                        if missing:
                            continue
                        raise
                    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                            or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
                        self.reject()
                    if current != path and not stat.S_ISDIR(info.st_mode):
                        self.reject()
                self.checkpoint()
                return path
            except (OSError, TypeError, ValueError):
                self.reject()

    def mkdir(self, value):
        with self._lock:
            path = self.path(value, missing=True)
            pending = []
            current = path
            while not current.exists():
                if not any(current.is_relative_to(root) for root in self.roots):
                    self.reject()
                pending.append(current)
                current = current.parent
            for current in reversed(pending):
                self.path(current, missing=True)
                self._reserve(entries=1)
                try:
                    current.mkdir()
                    info = current.lstat()
                    self._directories[current] = info.st_dev, info.st_ino
                except FileExistsError:
                    pass
                except OSError:
                    self.reject()
                self.path(current)
            if not path.is_dir():
                self.reject()
            return path

    def mkdir_exclusive(self, value):
        """Claim a fresh staging directory; an existing candidate is never owned."""
        with self._lock:
            path = self.path(value, missing=True)
            self.path(path.parent)
            self._reserve(entries=1)
            try:
                path.mkdir()
            except OSError:
                self.reject()
            info = self.path(path).lstat()
            if not stat.S_ISDIR(info.st_mode):
                self.reject()
            self._directories[path] = info.st_dev, info.st_ino
            return path

    def account_existing(self, value, *, max_bytes):
        with self._lock:
            path = self.path(value)
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= max_bytes:
                self.reject()
            if path not in self._existing:
                self._reserve(size=info.st_size, entries=1)
                self._existing.add(path)
            return info

    def children(self, value):
        """Bound legacy archive lookup expansion across this whole invocation."""
        path = self.path(value)
        with os.scandir(path) as entries:
            for entry in entries:
                with self._lock:
                    self.checkpoint()
                    if self.scan_entries >= self.max_scan_entries:
                        self.reject()
                    self.scan_entries += 1
                yield Path(entry.path)

    def prepare_lock(self, value):
        """Precreate the existing lock owner's single byte through this budget.

        The durable lock opens a+b but writes only for an empty file. Refuse an
        existing empty/large lock, so its subsequent acquisition cannot grow it.
        """
        with self._lock:
            path = self.path(value, missing=True)
            self.mkdir(path.parent)
            if path.exists():
                info = self.account_existing(path, max_bytes=1)
            else:
                with self.open(path, max_bytes=1) as sink:
                    sink.write(b"0")
                info = path.lstat()
            return info.st_dev, info.st_ino, info.st_size

    def verify_lock(self, value, identity):
        path = self.path(value)
        info = path.lstat()
        if (info.st_dev, info.st_ino, info.st_size) != identity or info.st_size != 1:
            self.reject()

    def open(self, value, *, max_bytes=None):
        with self._lock:
            if max_bytes is None:
                max_bytes = self.max_file_bytes
            if type(max_bytes) is not int or not 0 < max_bytes <= MAX_TOTAL_BYTES:
                self.reject()
            path = self.path(value, missing=True)
            self.path(path.parent)
            self._reserve(entries=1)
            raw = None
            try:
                if path.is_relative_to(self.workspace):
                    raw = self._open_output(path)
                else:
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                    raw = os.fdopen(os.open(path, flags), "wb", buffering=0)
                info = self.path(path).lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size != 0:
                    self.reject()
                sink = _ExportFile(self, raw, path, max_bytes, info)
                self._owned[path] = info.st_dev, info.st_ino
                self._active.add(sink)
                self.checkpoint()
                return sink
            except BaseException:
                self.failed = True
                if raw is not None:
                    raw.close()
                raise

    def replace(self, source, target, *, overwrite=True):
        with self._lock:
            if type(overwrite) is not bool or (not overwrite and os.name != "nt"):
                self.reject()
            source = self.path(source)
            target = self.path(target, missing=True)
            self.path(target.parent)
            identity = self._owned.get(source)
            try:
                info = source.lstat()
                if (identity is None or (info.st_dev, info.st_ino) != identity
                        or any(stream.path in (source, target) for stream in self._active)):
                    self.reject()
                if overwrite:
                    os.replace(source, target)
                else:
                    # Windows rename atomically refuses an existing destination.
                    os.rename(source, target)
            except OSError:
                self.reject()
            self.path(target)
            self._owned.pop(source, None)
            self._owned[target] = identity

    def _cleanup_path(self, value):
        """Check cleanup ancestry without a checkpoint, including after failure."""
        path = Path(value).absolute()
        if not any(path.is_relative_to(root) for root in self.roots):
            self.failed = True
            return None
        try:
            for current in (*reversed(path.parents), path):
                info = current.lstat()
                if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400
                        or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                        or (current != path and not stat.S_ISDIR(info.st_mode))
                        or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
                    self.failed = True
                    return None
            return info
        except FileNotFoundError:
            return None
        except OSError:
            self.failed = True
            return None

    def remove_owned(self, value):
        """Failure cleanup never removes a preexisting or replaced path."""
        with self._lock:
            path = Path(value).absolute()
            identity = self._owned.get(path)
            if identity is None:
                return
            info = self._cleanup_path(path)
            if info is None:
                return
            if (not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & 0x400
                    or info.st_nlink != 1 or (info.st_dev, info.st_ino) != identity):
                self.failed = True
                return
            path.unlink()
            self._owned.pop(path, None)

    def remove_tree_owned(self, value):
        """Remove only recorded staging files and empty owned directories."""
        with self._lock:
            root = Path(value).absolute()
            identity = self._directories.get(root)
            info = self._cleanup_path(root)
            if (identity is None or info is None or not stat.S_ISDIR(info.st_mode)
                    or (info.st_dev, info.st_ino) != identity):
                return
            for path in list(self._owned):
                if path.is_relative_to(root):
                    try:
                        self.remove_owned(path)
                    except OSError:
                        self.failed = True
            directories = sorted((p for p in self._directories if p.is_relative_to(root)),
                                 key=lambda p: len(p.parts), reverse=True)
            for path in directories:
                info = self._cleanup_path(path)
                if (info is None or not stat.S_ISDIR(info.st_mode)
                        or (info.st_dev, info.st_ino) != self._directories[path]):
                    continue
                try:
                    path.rmdir()
                except OSError:
                    # Unknown contents are deliberately retained, never traversed.
                    continue
                self._directories.pop(path, None)

    def cleanup_owned(self):
        """Best-effort failure cleanup of only files/directories claimed here."""
        with self._lock:
            for path in list(self._owned):
                self.remove_owned(path)
            for path in sorted(self._directories, key=lambda p: len(p.parts), reverse=True):
                info = self._cleanup_path(path)
                if info is None or not stat.S_ISDIR(info.st_mode):
                    continue
                try:
                    path.rmdir()
                except OSError:
                    continue
                self._directories.pop(path, None)

    def atomic_json(self, value, data, *, max_bytes=2 * 1024 * 1024):
        path = self.path(value, missing=True)
        temporary = path.with_name("." + secrets.token_hex(12) + ".tmp")
        try:
            with self.open(temporary, max_bytes=max_bytes) as sink:
                pending = bytearray()
                for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False, indent=1).iterencode(data):
                    self.checkpoint()
                    pending.extend(chunk.encode("utf-8"))
                    if len(pending) >= 64 * 1024:
                        sink.write(pending)
                        pending.clear()
                if pending:
                    sink.write(pending)
            self.replace(temporary, path)
        finally:
            self.remove_owned(temporary)

    def finish(self):
        with self._lock:
            self.checkpoint()
            if self._active:
                self.reject()
            self.finished = True


class _ExportFile:
    def __init__(self, owner, raw, path, maximum, info):
        self.owner, self.raw, self.path, self.maximum = owner, raw, path, maximum
        self.identity = info.st_dev, info.st_ino
        self.size = 0
        self.closed = False

    def _check(self):
        self.owner.checkpoint()
        if self.closed:
            self.owner.reject()
        info = self.owner.path(self.path).lstat()
        if ((info.st_dev, info.st_ino) != self.identity or info.st_size != self.size):
            self.owner.reject()
        fileno = getattr(self.raw, "fileno", None)
        if callable(fileno):
            opened = os.fstat(fileno())
            if not os.path.samestat(info, opened):
                self.owner.reject()

    def write(self, data):
        with self.owner._lock:
            try:
                self._check()
                if type(data) not in (bytes, bytearray, memoryview):
                    self.owner.reject()
                view = memoryview(data).cast("B")
                end = self.raw.tell() + view.nbytes
                growth = max(0, end - self.size)
                if end > self.maximum:
                    self.owner.reject()
                self.owner._reserve(size=growth)
                written = 0
                while written < view.nbytes:
                    self.owner.checkpoint()
                    chunk = view[written:written + 64 * 1024]
                    count = self.raw.write(chunk)
                    if type(count) is not int or not 0 < count <= chunk.nbytes:
                        self.owner.reject()
                    written += count
                self.raw.flush()
                self.size = max(self.size, end)
                self._check()
                return written
            except BaseException:
                self.owner.failed = True
                raise

    def _call(self, method, *args):
        with self.owner._lock:
            try:
                self._check()
                result = getattr(self.raw, method)(*args)
                self.owner.checkpoint()
                return result
            except BaseException:
                self.owner.failed = True
                raise

    def seek(self, *args):
        return self._call("seek", *args)

    def tell(self):
        return self._call("tell")

    def flush(self):
        return self._call("flush")

    def close(self):
        with self.owner._lock:
            if self.closed:
                return
            self.closed = True
            try:
                self.raw.close()
            except BaseException:
                self.owner.failed = True
                raise
            finally:
                self.owner._active.discard(self)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def save_workbook(workbook, stream, checkpoint, *,
                  max_expanded_bytes=MAX_WORKBOOK_EXPANDED_BYTES,
                  max_entry_bytes=MAX_WORKBOOK_ENTRY_BYTES,
                  max_entries=MAX_WORKBOOK_ENTRIES):
    """Bound every XLSX part before compression, without disk XML temporaries.

    The caller still owns input-model validation and the compressed output sink.
    Limits include images, styles, relationships, and empty/duplicate entries;
    failed writes are never refunded. Native compression itself is cooperative.
    """
    from zipfile import ZipFile, ZIP_DEFLATED
    from openpyxl.writer.excel import ExcelWriter
    from openpyxl.worksheet._writer import WorksheetWriter
    from openpyxl.drawing.spreadsheet_drawing import SpreadsheetDrawing

    class Budget:
        def __init__(self):
            self.failed = False
            self.size = self.entries = 0

        def mark_failed(self):
            self.failed = True
            if type(stream) is _ExportFile:
                stream.owner.failed = True

        def reject(self):
            self.mark_failed()
            raise ExportOutputError("工作簿展开或资源限制校验失败，请减少内容后重试") from None

        def check(self):
            if self.failed:
                self.reject()
            try:
                checkpoint()
            except BaseException:
                self.mark_failed()
                raise

        def preflight(self, size, used=0):
            self.check()
            if size > max_entry_bytes - used or size > max_expanded_bytes - self.size:
                self.reject()

    budget = Budget()

    class Entry:
        def __init__(self, raw):
            self.raw, self.size = raw, 0

        def write(self, data):
            try:
                if type(data) not in (bytes, bytearray, memoryview):
                    budget.reject()
                view = memoryview(data).cast("B")
                budget.preflight(view.nbytes, self.size)
                budget.size += view.nbytes
                self.size += view.nbytes
                written = 0
                while written < view.nbytes:
                    budget.check()
                    chunk = view[written:written + 64 * 1024]
                    count = self.raw.write(chunk)
                    if type(count) is not int or not 0 < count <= chunk.nbytes:
                        budget.reject()
                    written += count
                    budget.check()
                return written
            except BaseException:
                budget.mark_failed()
                raise

        def close(self):
            try:
                self.raw.close()
            except BaseException:
                budget.mark_failed()
                raise

        def __getattr__(self, name):
            return getattr(self.raw, name)

        def __enter__(self):
            return self

        def __exit__(self, kind, value, trace):
            try:
                self.close()
            except BaseException:
                if kind is None:
                    raise

    class Archive(ZipFile):
        def open(self, name, mode="r", pwd=None, *, force_zip64=False):
            budget.check()
            if mode != "w" or budget.entries >= max_entries:
                budget.reject()
            budget.entries += 1
            result = None
            try:
                result = Entry(super().open(name, mode, pwd, force_zip64=force_zip64))
                budget.check()
                return result
            except BaseException:
                budget.mark_failed()
                if result is not None:
                    try:
                        result.close()
                    except BaseException:
                        pass
                raise

        def writestr(self, zinfo_or_arcname, data, compress_type=None, compresslevel=None):
            try:
                budget.check()
                if type(data) is str:
                    # Check before ZipFile encodes the whole metadata string.
                    if len(data) > max_entry_bytes or len(data) > max_expanded_bytes - budget.size:
                        budget.reject()
                    size = 0
                    for offset in range(0, len(data), 64 * 1024):
                        size += len(data[offset:offset + 64 * 1024].encode("utf-8"))
                        budget.preflight(size)
                elif type(data) in (bytes, bytearray, memoryview):
                    budget.preflight(memoryview(data).nbytes)
                else:
                    budget.reject()
                return super().writestr(zinfo_or_arcname, data, compress_type, compresslevel)
            except BaseException:
                budget.mark_failed()
                raise

        def write(self, *_args, **_kwargs):
            # Every admitted part is already in memory or streamed XML.
            budget.reject()

    class StreamWriter(ExcelWriter):
        def write_worksheet(self, sheet):
            budget.check()
            sheet._drawing = SpreadsheetDrawing()
            sheet._drawing.charts = sheet._charts
            sheet._drawing.images = sheet._images
            with self._archive.open(sheet.path[1:], "w") as entry:
                writer = WorksheetWriter(sheet, out=entry)
                try:
                    writer.write()
                finally:
                    writer.close()
            sheet._rels = writer._rels
            self.manifest.append(sheet)
            budget.check()

    archive = None
    failed = False
    try:
        for value, maximum in ((max_expanded_bytes, MAX_WORKBOOK_EXPANDED_BYTES),
                               (max_entry_bytes, MAX_WORKBOOK_ENTRY_BYTES),
                               (max_entries, MAX_WORKBOOK_ENTRIES)):
            if type(value) is not int or not 0 < value <= maximum:
                budget.reject()
        if not callable(checkpoint) or workbook.write_only:
            budget.reject()
        budget.check()
        archive = Archive(stream, "w", compression=ZIP_DEFLATED, allowZip64=True)
        StreamWriter(workbook, archive).write_data()
        budget.check()
    except BaseException:
        failed = True
        budget.mark_failed()
        raise
    finally:
        try:
            if archive is not None:
                archive.close()
        except BaseException:
            budget.mark_failed()
            if not failed:
                failed = True
                raise
        finally:
            try:
                workbook.close()
            except BaseException:
                budget.mark_failed()
                if not failed:
                    raise
