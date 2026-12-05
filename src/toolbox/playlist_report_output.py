"""Bounded local playlist report/journal writes; raw recovery data is unchanged.

Default ownership lasts for one writer call. It is not a task-wide, historical
directory, cross-process or OS quota. The deadline is cooperative around Python
snapshot/encoding/file calls; it cannot interrupt a blocked native file call.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import secrets
import sys
import threading
import time

from toolbox.export_output import ExportOutputError, ExportOutputs

MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 4
MAX_SECONDS = 120.0
MAX_TEXT_BYTES = 8 * 1024 * 1024
MAX_NODES = 100000
MAX_DEPTH = 32
MAX_INT_BITS = 4096
MAX_PATH_CHARS = 32767
_FAILURE = "报告写入资源保护失败，请减少内容后重试"
_IO_FAILURE = "报告写入失败，请检查导出目录后重试"


class ReportOutputError(OSError):
    """Resource/shape/path refusal; it must not be reported as a saved output.

    Ordinary journals are best-effort; required reports and bound journals stop.
    """


class ReportBudget:
    """One explicit owner may share charges across calls; defaults are per call."""

    def __init__(self, *, max_file_bytes=MAX_FILE_BYTES,
                 max_total_bytes=MAX_TOTAL_BYTES, max_entries=MAX_ENTRIES,
                 max_seconds=MAX_SECONDS, max_text_bytes=MAX_TEXT_BYTES,
                 max_nodes=MAX_NODES, max_depth=MAX_DEPTH,
                 clock=time.monotonic):
        limits = ((max_file_bytes, MAX_FILE_BYTES),
                  (max_total_bytes, MAX_TOTAL_BYTES),
                  (max_entries, MAX_ENTRIES), (max_text_bytes, MAX_TEXT_BYTES),
                  (max_nodes, MAX_NODES), (max_depth, MAX_DEPTH))
        if (any(type(value) is not int or not 0 < value <= maximum
                for value, maximum in limits)
                or type(max_seconds) not in (int, float)
                or not 0 < max_seconds <= MAX_SECONDS or not math.isfinite(max_seconds)
                or not callable(clock)):
            raise ReportOutputError(_FAILURE) from None
        self._lock = threading.RLock()
        self.clock = clock
        self.max_file_bytes, self.max_total_bytes = max_file_bytes, max_total_bytes
        self.max_entries, self.max_text_bytes = max_entries, max_text_bytes
        self.max_nodes, self.max_depth = max_nodes, max_depth
        self.failed = False
        self.total_bytes = self.entries = 0
        self._owners = {}
        self.started = self._now()
        self.deadline = self.started + max_seconds

    def reject(self):
        self.failed = True
        raise ReportOutputError(_FAILURE) from None

    def _now(self):
        try:
            value = self.clock()
        except BaseException:
            self.reject()
        if type(value) not in (int, float):
            self.reject()
        try:
            finite = math.isfinite(value)
        except (TypeError, ValueError, OverflowError):
            self.reject()
        if not finite:
            self.reject()
        return value

    def checkpoint(self):
        if self.failed:
            self.reject()
        now = self._now()
        if now < self.started or now >= self.deadline:
            self.reject()

    def reserve(self, size, entries=0):
        self.checkpoint()
        if (type(size) is not int or size < 0 or type(entries) is not int or entries < 0
                or self.total_bytes + size > self.max_total_bytes
                or self.entries + entries > self.max_entries):
            self.reject()
        self.total_bytes += size
        self.entries += entries

    @contextmanager
    def locked(self):
        self.checkpoint()
        remaining = self.deadline - self._now()
        if not self._lock.acquire(timeout=max(0.0, min(MAX_SECONDS, remaining))):
            self.reject()
        try:
            self.checkpoint()
            yield
        finally:
            self._lock.release()


def _snapshot(data, budget):
    active = set()
    nodes = total_text = 0

    def visit(value, depth):
        nonlocal nodes, total_text
        budget.checkpoint()
        nodes += 1
        if nodes > budget.max_nodes or depth > budget.max_depth:
            budget.reject()
        kind = type(value)
        if kind is str:
            if len(value) > budget.max_text_bytes:
                budget.reject()
            count = len(value.encode("utf-8"))
            total_text += count
            if count > budget.max_text_bytes or total_text > budget.max_file_bytes:
                budget.reject()
            return value
        if kind is int:
            if value.bit_length() > MAX_INT_BITS:
                budget.reject()
            return value
        if value is None or kind is bool:
            return value
        if kind is float:
            if not math.isfinite(value):
                budget.reject()
            return value
        if kind not in (dict, list, tuple) or id(value) in active:
            budget.reject()
        active.add(id(value))
        try:
            if kind is dict:
                copied = {}
                for key, item in value.items():
                    if type(key) not in (str, int, float, bool, type(None)):
                        budget.reject()
                    copied[visit(key, depth + 1)] = visit(item, depth + 1)
                return copied
            copied = [visit(item, depth + 1) for item in value]
            return tuple(copied) if kind is tuple else copied
        finally:
            active.remove(id(value))

    if type(data) is not dict:
        budget.reject()
    return visit(data, 0)


def _encoded_chunks(data, indent, budget):
    if type(indent) is not int or indent not in (1, 2):
        budget.reject()
    snapshot = _snapshot(data, budget)
    chunks, size = [], 0
    newline = os.linesep.encode("ascii")
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, indent=indent)
    for chunk in encoder.iterencode(snapshot):
        budget.checkpoint()
        raw = chunk.encode("utf-8")
        if newline != b"\n":
            raw = raw.replace(b"\n", newline)
        size += len(raw)
        if size > budget.max_file_bytes:
            budget.reject()
        chunks.append(raw)
    budget.checkpoint()
    return chunks, size


def _is_ordinary_io(error):
    pending, seen, ordinary = [error], set(), isinstance(error, OSError)
    while pending:
        error = pending.pop()
        if error is None or id(error) in seen:
            continue
        seen.add(id(error))
        if isinstance(error, (ReportOutputError, ExportOutputError)):
            return False
        pending.extend((error.__context__, error.__cause__))
    return ordinary


def _native_create(path):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        return os.fdopen(fd, "wb", buffering=0)
    except BaseException:
        os.close(fd)
        raise


def write_report_json(path, data, *, indent=2, budget=None):
    """Preflight before disk mutation; publish one complete JSON or refuse.

    Existing files are not read, pruned or rewritten unless this call publishes
    the explicitly selected target. Charges are never refunded after rejection.
    Ordinary I/O remains OSError; resource refusal has a distinct OSError subtype.
    """
    if budget is None:
        budget = ReportBudget()
    if type(budget) is not ReportBudget:
        raise ReportOutputError(_FAILURE) from None
    with budget.locked():
        owner = temporary = None
        try:
            chunks, size = _encoded_chunks(data, indent, budget)
            if type(path) not in (str, type(Path())):
                budget.reject()
            raw_path = path if type(path) is str else str(path)
            if not 0 < len(raw_path) <= MAX_PATH_CHARS:
                budget.reject()
            target = Path(raw_path).absolute()
            parent = target.parent
            owner = budget._owners.get(parent)
            if owner is None:
                owner = ExportOutputs(
                    [parent], workspace=parent, open_output=_native_create,
                    checkpoint=budget.checkpoint,
                    max_total_bytes=budget.max_total_bytes,
                    max_entries=budget.max_entries,
                    max_file_bytes=budget.max_file_bytes)
                budget._owners[parent] = owner
            # Validate destination before any new directory, temporary, or charge.
            owner.path(target, missing=True)
            missing_directories = 0
            current = parent
            while True:
                budget.checkpoint()
                try:
                    current.lstat()
                    break
                except FileNotFoundError:
                    missing_directories += 1
                    if missing_directories >= budget.max_entries:
                        budget.reject()
                    current = current.parent
            budget.reserve(size, entries=1 + missing_directories)
            owner.mkdir(parent)
            temporary = parent / ("." + secrets.token_hex(12) + ".tmp")
            with owner.open(temporary, max_bytes=budget.max_file_bytes) as sink:
                pending = bytearray()
                for raw in chunks:
                    budget.checkpoint()
                    for start in range(0, len(raw), 64 * 1024):
                        part = raw[start:start + 64 * 1024]
                        if len(pending) + len(part) > 64 * 1024:
                            sink.write(pending)
                            pending.clear()
                        pending.extend(part)
                if pending:
                    sink.write(pending)
                sink.flush()
                budget.checkpoint()
                os.fsync(sink.raw.fileno())
                budget.checkpoint()
            budget.checkpoint()
            owner.replace(temporary, target)
            budget.checkpoint()
        except ReportOutputError:
            budget.failed = True
            raise
        except BaseException as exc:
            budget.failed = True
            if _is_ordinary_io(exc):
                raise OSError(_IO_FAILURE) from None
            raise ReportOutputError(_FAILURE) from None
        finally:
            if owner is not None and temporary is not None:
                already_failed = sys.exc_info()[0] is not None
                try:
                    owner.remove_owned(temporary)
                except BaseException:
                    budget.failed = True
                    if not already_failed:
                        raise ReportOutputError(_FAILURE) from None
