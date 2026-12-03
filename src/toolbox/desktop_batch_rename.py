"""L3: bounded, same-parent file renames for the desktop selection UI.

The plan binds files when the task starts. Every execution/undo reopens the
native no-follow owners, verifies that binding, and uses no-replacement moves.
Directory moves are refused until a complete subtree protection is available.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import os
from pathlib import PureWindowsPath
import re
import stat
import threading
import time

from .media_file_guard import valid_name
from .native_media_directory import locked_directory
from .recording_file_store import (
    RecordingPartialError, RecordingStoreError, recording_directory,
)

MAX_ITEMS = 2000
MAX_FILE_BYTES = 8 * 1024**3
MAX_TOTAL_BYTES = 32 * 1024**3
MAX_SECONDS = 120
PLAN_SECONDS = 300
_BUSY = threading.Lock()
_PROTECTED = frozenset({
    "config", "configs", "settings", "auth", "credentials", "profile",
    "profiles", "login", "session", "sessions", "cookie", "cookies",
    "token", "tokens", "account", "accounts", ".git", ".codex", ".ssh",
    "logs", "cookie.txt", "cookies.txt", "cookies.json", "cookie.json",
    "config.json", "storage_state.json", "tcdoc_state.json", "accounts.json",
    "accounts.txt", "credentials.json", "token.json",
})


@dataclass(frozen=True)
class RenameRequest:
    source: str
    new_name: str


@dataclass(frozen=True)
class FileSnapshot:
    identity: tuple[int, int, int]
    size: int
    mtime_ns: int
    sha256: str

    def expected(self):
        return {"identity": list(self.identity), "size": self.size,
                "mtime_ns": self.mtime_ns, "sha256": self.sha256}


@dataclass(frozen=True)
class BoundRename:
    source: str
    new_name: str
    parent_identity: tuple[int, int, int]
    snapshot: FileSnapshot


@dataclass(frozen=True)
class RenamePlan:
    entries: tuple[BoundRename, ...]
    created_at: float


@dataclass(frozen=True)
class RenameReceipt:
    origin: str
    current: str
    parent_identity: tuple[int, int, int]
    snapshot: FileSnapshot
    verified: bool = True


@dataclass(frozen=True)
class RenameOutcome:
    source: str
    destination: str
    moved: bool
    success: bool
    message: str
    receipt: RenameReceipt | None = None


@dataclass(frozen=True)
class BatchResult:
    outcomes: tuple[RenameOutcome, ...]
    remaining: tuple[RenameReceipt, ...] = ()
    cancelled: bool = False


class _Budget:
    def __init__(self, cancel=None):
        if cancel is not None and not callable(cancel):
            raise ValueError("取消信号无效")
        self.cancel = cancel
        self.cancelled = False
        self.deadline = time.monotonic() + MAX_SECONDS
        self.total = 0

    def check(self):
        if self.cancel is not None:
            try:
                self.cancelled = bool(self.cancel())
            except Exception:
                self.cancelled = True
            if self.cancelled:
                raise ValueError("已取消，未执行的文件保持原样")
        if time.monotonic() >= self.deadline:
            raise ValueError("改名校验超过时间预算，请缩小处理范围")

    def add(self, size):
        self.check()
        self.total += size
        if size > MAX_FILE_BYTES or self.total > MAX_TOTAL_BYTES:
            raise ValueError("改名校验超过大小预算，请缩小处理范围")


def _leaf(value):
    if (type(value) is not str or not valid_name(value)
            or any(ord(char) == 127 for char in value)):
        raise ValueError("新旧文件名必须是有效的单个文件名，不能包含路径")
    if value.casefold() in _PROTECTED or value.casefold().startswith(".fmjj-"):
        raise ValueError("受保护的配置、账户状态或内部文件不能用于批量改名")
    return value


def _source(value):
    if (type(value) is not str or not 1 <= len(value) <= 16000
            or value != value.strip() or not re.match(r"^[A-Za-z]:[\\/]", value)):
        raise ValueError("请选择本地 NTFS 文件的完整路径")
    parsed = PureWindowsPath(value)
    if not 1 <= len(parsed.parts[1:]) <= 32:
        raise ValueError("文件路径超过处理范围")
    for part in parsed.parts[1:]:
        _leaf(part)
    return os.path.normpath(value)


def _identity(value):
    return (type(value) is tuple and len(value) == 3
            and all(type(part) is int and part >= 0 for part in value))


def _binding(entry):
    if type(entry) is not BoundRename:
        raise ValueError("改名计划格式无效，请重新执行")
    source = _source(entry.source)
    _leaf(entry.new_name)
    snap = entry.snapshot
    if (not _identity(entry.parent_identity) or type(snap) is not FileSnapshot
            or not _identity(snap.identity) or type(snap.size) is not int
            or not 0 <= snap.size <= MAX_FILE_BYTES or type(snap.mtime_ns) is not int
            or type(snap.sha256) is not str
            or re.fullmatch(r"[0-9a-f]{64}", snap.sha256) is None):
        raise ValueError("改名文件快照无效，请重新执行")
    return source


def _snapshot(value, digest):
    return FileSnapshot(tuple(value["identity"]), value["size"],
                        value["mtime_ns"], digest)


def _canonical_leaf(owner, name):
    # The shared store exposes no canonical-name method. Inspect its existing
    # pin without reopening it (a second handle would weaken/delete-share
    # conflict with the mutation pin). Fail closed if that contract changes.
    pin = owner._pins[name]
    _info, actual = owner.native.info(pin.handle)
    _info, parent = owner.native.info(owner.handle)
    if actual != os.path.normcase(os.path.normpath(parent + "\\" + name)):
        raise RecordingStoreError("文件名不是实际目录条目，请重新选择文件")


def prepare(requests: tuple[RenameRequest, ...], *, cancel=None) -> RenamePlan:
    """Capture immutable identities and content before any business move."""
    if type(requests) is not tuple or not 1 <= len(requests) <= MAX_ITEMS:
        raise ValueError("每次请选择 1 至 2000 个文件")
    validated, sources, targets = [], set(), set()
    for request in requests:
        if type(request) is not RenameRequest:
            raise ValueError("改名请求格式无效")
        source, name = _source(request.source), _leaf(request.new_name)
        target = os.path.join(os.path.dirname(source), name)
        source_key, target_key = os.path.normcase(source), os.path.normcase(target)
        if source_key in sources or target_key in targets:
            raise ValueError("改名请求包含重复来源或同名目标")
        sources.add(source_key)
        targets.add(target_key)
        validated.append((source, name))
    budget, entries = _Budget(cancel), []
    for source, name in validated:
        budget.check()
        parent, old = os.path.dirname(source), os.path.basename(source)
        try:
            with locked_directory(parent):
                with recording_directory(parent) as owner:
                    info = os.stat(source, follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        raise ValueError("文件夹改名暂不可用，请只选择文件")
                    snapshot = owner.snapshot(old)
                    _canonical_leaf(owner, old)
                    budget.add(snapshot["size"])
                    digest = owner.hash(old, max_bytes=MAX_FILE_BYTES,
                                        expected=snapshot, check=budget.check)
                    entries.append(BoundRename(source, name, tuple(owner.identity),
                                               _snapshot(snapshot, digest)))
        except (ValueError, RecordingStoreError):
            raise
        except Exception:
            raise ValueError("无法安全读取所选文件，改名未执行") from None
    return RenamePlan(tuple(entries), time.monotonic())


def _move(entry, budget):
    source = _binding(entry)
    parent, old = os.path.dirname(source), os.path.basename(source)
    target = os.path.join(parent, entry.new_name)
    moved, receipt = False, None
    try:
        budget.add(entry.snapshot.size)
        # Pin every ancestor with effective deny-delete sharing; the inner
        # owner provides the pinned file and native no-replacement operation.
        with locked_directory(parent):
            with recording_directory(parent, write=True) as owner:
                if tuple(owner.identity) != entry.parent_identity:
                    raise RecordingStoreError("文件所在目录已变化，请重新执行")
                expected = entry.snapshot.expected()
                expected.pop("sha256")
                owner.snapshot(old, expected=expected)
                _canonical_leaf(owner, old)
                owner.hash(old, max_bytes=MAX_FILE_BYTES,
                           expected=entry.snapshot.expected(), check=budget.check)
                budget.check()
                try:
                    snapshot = owner.rename(old, entry.new_name, expected)
                except RecordingPartialError:
                    moved = True
                    receipt = RenameReceipt(source, target, entry.parent_identity,
                                            entry.snapshot, False)
                    raise
                moved = True
                receipt = RenameReceipt(source, target, entry.parent_identity,
                                        entry.snapshot, False)
                _canonical_leaf(owner, entry.new_name)
                receipt = RenameReceipt(source, target, entry.parent_identity,
                                        _snapshot(snapshot, entry.snapshot.sha256))
        return RenameOutcome(source, target, True, True, "成功", receipt)
    except Exception:
        if moved:
            receipt = replace(receipt, verified=False)
            return RenameOutcome(source, target, True, False,
                                 "已改名但后续核验未完成，请核对文件；记录已保留", receipt)
        return RenameOutcome(source, source, False, False,
                             "已取消，本项未改名" if budget.cancelled else
                             "文件变化、目标冲突或安全校验失败，未改名")


def execute(plan: RenamePlan, *, cancel=None) -> BatchResult:
    """Execute an immutable plan, without overwriting any destination."""
    if (type(plan) is not RenamePlan or type(plan.entries) is not tuple
            or not 1 <= len(plan.entries) <= MAX_ITEMS
            or type(plan.created_at) is not float
            or not 0 <= time.monotonic() - plan.created_at <= PLAN_SECONDS):
        raise ValueError("改名计划无效或已过期，请重新执行")
    for entry in plan.entries:
        _binding(entry)
    if not _BUSY.acquire(blocking=False):
        raise ValueError("批量改名正在处理，请稍后重试")
    try:
        budget, outcomes = _Budget(cancel), []
        for entry in plan.entries:
            outcome = _move(entry, budget)
            outcomes.append(outcome)
            if budget.cancelled or outcome.moved and not outcome.success:
                break
        completed = len(outcomes)
        outcomes.extend(RenameOutcome(entry.source, entry.source, False, False,
                                     "已取消，本项未执行" if budget.cancelled else
                                     "前项核验未完成，本项未执行")
                        for entry in plan.entries[completed:])
        return BatchResult(tuple(outcomes), cancelled=budget.cancelled)
    finally:
        _BUSY.release()


def undo(receipts: tuple[RenameReceipt, ...], *, cancel=None) -> BatchResult:
    """Undo verified moves; retain conflicts/uncertain records for inspection."""
    if type(receipts) is not tuple or not 1 <= len(receipts) <= MAX_ITEMS:
        raise ValueError("撤销记录无效或超过处理范围")
    for receipt in receipts:
        if type(receipt) is not RenameReceipt or type(receipt.verified) is not bool:
            raise ValueError("旧撤销记录缺少安全快照，请手动核对文件")
        origin, current = _source(receipt.origin), _source(receipt.current)
        if os.path.normcase(os.path.dirname(origin)) != os.path.normcase(os.path.dirname(current)):
            raise ValueError("撤销记录超出原目录，已拒绝")
        _binding(BoundRename(current, os.path.basename(origin),
                             receipt.parent_identity, receipt.snapshot))
    if not _BUSY.acquire(blocking=False):
        raise ValueError("批量改名正在处理，请稍后重试")
    try:
        budget, outcomes, remaining = _Budget(cancel), [], list(receipts)
        for index in range(len(receipts) - 1, -1, -1):
            receipt = receipts[index]
            if not receipt.verified:
                outcome = RenameOutcome(receipt.current, receipt.current, False,
                                        False, "记录尚未完成核验，请先手动核对文件")
            else:
                outcome = _move(BoundRename(receipt.current, os.path.basename(receipt.origin),
                                           receipt.parent_identity, receipt.snapshot), budget)
            outcomes.append(outcome)
            if outcome.success:
                remaining.pop(index)
            elif outcome.moved:
                remaining[index] = replace(receipt, current=outcome.destination, verified=False)
                break
            if budget.cancelled:
                break
        return BatchResult(tuple(outcomes), tuple(remaining), budget.cancelled)
    finally:
        _BUSY.release()
