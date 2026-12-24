"""Qt-free music-unlock use case; the existing engine and source stay unchanged.

Candidates are bounded, versioned, short-lived server handles. The engine only
sees a temporary input snapshot and publishes into its own empty directory.
Only a verified output is then published without replacing a user file.
"""

from __future__ import annotations

from toolbox.public_json import checked_public

from contextlib import contextmanager
import hashlib
import os
import stat
import tempfile
import threading
import time
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath


def _is_reserved(name):
    # PureWindowsPath.is_reserved 在 3.15 已移除；3.13+ 使用 os.path.isreserved。
    check = getattr(os.path, "isreserved", None)
    return check(name) if check is not None else PureWindowsPath(name).is_reserved()


_MAX_FILES = 50
_MAX_SCAN = 2000
_MAX_BYTES = 256 * 1024 * 1024
_MAX_TOTAL_BYTES = 512 * 1024 * 1024
_MAX_HANDLES = 200
_TTL = 15 * 60
_OUTPUT_EXTS = {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".ape",
                ".wv", ".aac", ".opus", ".wma"}
_HANDLES: dict[str, dict] = {}
_LOCK = threading.Lock()
_WRITE_LOCK = threading.Lock()


def _root() -> Path:
    from toolbox.config_manager import get_music_download_dir_readonly

    try:
        root = Path(get_music_download_dir_readonly()).resolve(strict=True)
    except (OSError, TypeError, ValueError):
        raise ValueError("音乐下载目录不存在或无效，请先在全局设置检查目录") from None
    if not root.is_dir():
        raise ValueError("音乐下载目录不可用")
    return root


def _linked(path: Path) -> bool:
    info = path.lstat()
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & 0x400))


def _identity(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino


@contextmanager
def _publication_root(root: Path, identity: tuple[int, int]):
    """Pin the Windows path against rename/reparse replacement while publishing.

    The shared publisher resolves paths again. Without non-delete-sharing handles
    for every directory component, a concurrent rename plus junction replacement
    could make that resolution redefine the allowed root. Unsupported hosts or
    paths fail closed instead of pretending an optimistic check is atomic.
    """
    if os.name != "nt":
        raise ValueError("当前系统无法安全固定发布目录，未生成解密输出")
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes, close.restype = [wintypes.HANDLE], wintypes.BOOL
    handles = []
    try:
        # Walk from the volume/share root. Each pinned parent keeps the next
        # component's spelling bound while its own handle is opened and checked.
        for directory in [*reversed(root.parents), root]:
            before = directory.lstat()
            if (not stat.S_ISDIR(before.st_mode) or _linked(directory)):
                raise ValueError("发布目录包含链接或重解析点")
            handle = create(
                str(directory), 0x81, 3, None, 3, 0x02200000, None)
            # FILE_LIST_DIRECTORY|READ_ATTRIBUTES; SHARE_READ|WRITE (no DELETE);
            # The publisher needs write-sharing to rename its new child file.
            # OPEN_EXISTING; BACKUP_SEMANTICS|OPEN_REPARSE_POINT.
            if handle in (None, ctypes.c_void_p(-1).value):
                raise ValueError("发布目录正在变更或无法安全锁定")
            handles.append(handle)
            after = directory.lstat()
            if ((before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
                    or _linked(directory)):
                raise ValueError("发布目录身份已变化")
        if _identity(root) != identity:
            raise ValueError("音乐目录身份已变化，请重新扫描")
        yield root
    finally:
        for handle in reversed(handles):
            close(handle)


def _resolve(root: Path, value: str) -> Path:
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError("只支持音乐目录内的相对路径")
    value = value.replace("\\", "/")
    parts = PurePosixPath(value).parts
    if (not parts or value.startswith("/") or ":" in value
            or any(part in (".", "..") or part.endswith((".", " "))
                   or _is_reserved(part) for part in parts)):
        raise ValueError("只支持音乐目录内的相对路径")
    target = root
    for part in parts:
        target = target / part
        if _linked(target):
            raise ValueError("不处理链接或重解析点中的音乐文件")
    target.resolve(strict=True).relative_to(root)
    return target


def _read(path: Path, root: Path, *, snapshot: bool = False,
          is_cancelled=None) -> tuple[str, int, bytes]:
    path = _resolve(root, path.relative_to(root).as_posix())
    before = path.stat()
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= _MAX_BYTES:
        raise ValueError("文件为空或超过单文件 256 MB 限制")
    digest = hashlib.sha256()
    blocks = []
    size = 0
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ValueError("文件已变化，请重新扫描")
        while block := stream.read(1024 * 1024):
            if is_cancelled and is_cancelled():
                raise InterruptedError("已取消音乐文件读取")
            size += len(block)
            if size > _MAX_BYTES:
                raise ValueError("文件超过单文件 256 MB 限制")
            digest.update(block)
            if snapshot:
                blocks.append(block)
        after = os.fstat(stream.fileno())
    fresh = _resolve(root, path.relative_to(root).as_posix()).stat()
    keys = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns)
    if keys(before) != keys(after) or keys(after) != keys(fresh) or size != before.st_size:
        raise ValueError("文件已变化，请重新扫描")
    return digest.hexdigest(), size, b"".join(blocks)


def _engine():
    try:
        import music_unlock
    except ImportError as exc:
        raise ValueError("音乐解密依赖不可用，请在全局设置检查依赖") from exc
    return music_unlock


def _prune() -> None:
    now = time.monotonic()
    for handle in list(_HANDLES):
        if now - _HANDLES[handle]["created"] > _TTL:
            del _HANDLES[handle]


@checked_public
def candidates(payload: dict | None = None, on_log=None, is_cancelled=None) -> dict:
    """Scan the selected download-relative path without touching audio or credentials."""
    payload = {} if payload is None else payload
    if not isinstance(payload, dict) or set(payload) - {"path", "folder"}:
        raise ValueError("解密扫描参数无效，请重新选择文件或文件夹")
    if ("path" in payload and not isinstance(payload["path"], str)
            or "folder" in payload and type(payload["folder"]) is not bool):
        raise ValueError("解密扫描路径或递归参数无效")
    cancelled = is_cancelled or (lambda: False)
    if cancelled():
        raise InterruptedError("已取消解密扫描")
    root = _root()
    value = payload.get("path") or ""
    try:
        root_identity = _identity(root)
        target = _resolve(root, value) if value else root
    except (OSError, ValueError):
        raise ValueError("所选路径不存在、不在音乐目录内或包含链接，请重新选择") from None
    engine = _engine()
    files = []
    scanned = 0
    total_bytes = 0
    truncated = False
    if target.is_file():
        paths = iter([target])
    elif target.is_dir():
        def walk():
            nonlocal scanned, truncated
            folders = [target]
            while folders:
                directory = folders.pop()
                try:
                    with os.scandir(directory) as entries:
                        for entry in entries:
                            if cancelled():
                                raise InterruptedError("已取消解密扫描")
                            scanned += 1
                            if scanned > _MAX_SCAN:
                                truncated = True
                                return
                            path = Path(entry.path)
                            if _linked(path):
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                if payload.get("folder") is not False and not entry.name.startswith("."):
                                    folders.append(path)
                            elif entry.is_file(follow_symlinks=False):
                                yield path
                except InterruptedError:
                    raise
                except OSError:
                    continue
        paths = walk()
    else:
        raise ValueError("扫描目标不是普通文件或文件夹")
    for path in paths:
        if cancelled():
            raise InterruptedError("已取消解密扫描")
        if len(files) >= _MAX_FILES:
            truncated = True
            break
        if engine.detect_handler(path.suffix) is None:
            continue
        rel = path.relative_to(root).as_posix()
        row = {"rel": rel, "relative_path": rel, "name": path.name,
               "handle": "", "version": "", "size": 0, "supported": False,
               "reason": "文件不可读、为空、过大或路径发生变化"}
        if os.name != "nt":
            row["reason"] = "当前系统无法安全固定发布目录，解密输出暂不可用"
            files.append(row)
            continue
        try:
            version, size, _ = _read(path, root, is_cancelled=cancelled)
            if total_bytes + size > _MAX_TOTAL_BYTES:
                truncated = True
                break
            total_bytes += size
            handle = uuid.uuid4().hex
            record = {"root": str(root), "root_identity": root_identity,
                      "rel": rel, "version": version,
                      "size": size, "created": time.monotonic()}
            with _LOCK:
                _prune()
                while len(_HANDLES) >= _MAX_HANDLES:
                    del _HANDLES[next(iter(_HANDLES))]
                _HANDLES[handle] = record
            row.update(handle=handle, version=version, size=size, supported=True, reason="")
        except InterruptedError:
            raise
        except (OSError, ValueError):
            pass
        files.append(row)
    if on_log:
        on_log(f"解密扫描完成：{len(files)} 个候选")
    return {"ok": True, "files": files, "total": len(files), "truncated": truncated,
            "limits": {"files": _MAX_FILES, "scan_entries": _MAX_SCAN,
                       "file_bytes": _MAX_BYTES, "total_bytes": _MAX_TOTAL_BYTES},
            "summary": f"找到 {len(files)} 个加密文件；确认后解密到音乐下载目录",
            "note": "取消在当前文件引擎返回后生效；输出同名时跳过，源文件保持不变。"}


@checked_public
def decrypt(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """Consume selected handles once, stage input, and publish without overwriting."""
    if not isinstance(payload, dict) or set(payload) - {"handles", "confirmed"}:
        raise ValueError("解密参数无效，请重新扫描")
    if payload.get("confirmed") is not True:
        raise ValueError("请先确认解密所选文件")
    handles = payload.get("handles")
    if (not isinstance(handles, list) or not 0 < len(handles) <= _MAX_FILES
            or any(not isinstance(item, str) for item in handles)
            or len(set(handles)) != len(handles)):
        raise ValueError("请选择有效的解密文件，最多 50 个且不可重复")
    with _LOCK:
        _prune()
        if any(handle not in _HANDLES for handle in handles):
            raise ValueError("解密候选已过期或已使用，请重新扫描")
        records = [_HANDLES[handle] for handle in handles]
        if sum(item["size"] for item in records) > _MAX_TOTAL_BYTES:
            raise ValueError("本次文件总大小超过 512 MB，请分批处理")
        for handle in handles:
            del _HANDLES[handle]
    log = on_log or (lambda _message: None)
    cancelled = is_cancelled or (lambda: False)
    receipts = []
    engine = _engine()
    from toolbox.file_output import create_bytes

    with _WRITE_LOCK:
        for item in records:
            receipt = {"rel": item["rel"], "relative_path": item["rel"],
                       "status": "failed", "output_rel": "", "reason": ""}
            try:
                if cancelled():
                    raise InterruptedError
                root = _root()
                if (str(root) != item["root"] or _identity(root) != item["root_identity"]):
                    raise ValueError("音乐目录已变化，请重新扫描")
                source = _resolve(root, item["rel"])
                version, size, data = _read(source, root, snapshot=True, is_cancelled=cancelled)
                if version != item["version"] or size != item["size"]:
                    raise ValueError("源文件已变化，请重新扫描")
                if cancelled():
                    raise InterruptedError
                with tempfile.TemporaryDirectory(prefix="fmjj-music-unlock-") as temporary:
                    staging = Path(temporary)
                    input_dir = staging / "input"
                    output_dir = staging / "output"
                    input_dir.mkdir()
                    output_dir.mkdir()
                    staged_source = input_dir / source.name
                    staged_source.write_bytes(data)
                    del data
                    output = Path(engine.decrypt_to(staged_source, str(output_dir)))
                    if cancelled():
                        raise InterruptedError
                    if (output.parent.resolve(strict=True) != output_dir.resolve(strict=True)
                            or _linked(output) or output.suffix.lower() not in _OUTPUT_EXTS
                            or not output.is_file() or not 0 < output.stat().st_size <= _MAX_BYTES):
                        raise ValueError("解密输出不可安全发布")
                    with output.open("rb") as stream:
                        audio = stream.read(_MAX_BYTES + 1)
                    output_name = output.name
                fresh, _, _ = _read(source, root, is_cancelled=cancelled)
                if fresh != item["version"] or _root() != root:
                    raise ValueError("源文件或音乐目录已变化，请重新扫描")
                if cancelled():
                    raise InterruptedError
                with _publication_root(root, item["root_identity"]):
                    published = create_bytes(root / output_name, audio, root=root,
                                             max_bytes=_MAX_BYTES)
                receipt.update(status="ok", output_rel=published.relative_to(root).as_posix(),
                               size=len(audio), reason="已解密")
            except InterruptedError:
                receipt.update(status="cancelled", reason="已取消；未发布当前文件")
            except FileExistsError:
                receipt.update(status="skipped", reason="同名输出已存在，未覆盖")
            except (OSError, ValueError):
                receipt["reason"] = "文件或目录已变化、格式不可处理或输出不可写，请重新扫描检查"
            except Exception:  # noqa: BLE001 - engine errors must not expose paths or metadata
                receipt["reason"] = "现有解密引擎无法处理该文件；请检查格式和文件完整性"
            receipts.append(receipt)
            log(f"解密 {len(receipts)}/{len(records)}：{receipt['reason']}")
    counts = {state: sum(row["status"] == state for row in receipts)
              for state in ("ok", "skipped", "failed", "cancelled")}
    return {"ok": counts["failed"] == 0 and counts["cancelled"] == 0,
            "receipts": receipts, "counts": counts,
            "summary": (f"解密完成 {counts['ok']}，跳过 {counts['skipped']}，"
                        f"失败 {counts['failed']}，取消 {counts['cancelled']}")}
