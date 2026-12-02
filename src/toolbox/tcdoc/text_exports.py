"""Qt-free owner for user-selected desktop body-text exports (format v1).

The documents are derived copies; this module alone writes the desktop export
targets. Existing UTF-8 BOM/native newlines are retained. A batch has at most
2000 files (the existing body-page ceiling) and 128 MiB of added payload. All
temporary payloads are staged before publishing files individually. Publication
is atomic per file, not across the batch; a later failure never rolls back or
deletes an earlier target. No automatic retention or historical cleanup occurs.
The resource guard is cooperative payload accounting, not an OS/entry quota.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

from . import storage_guard as guard
from .resource_guard import ResourceLimitError, reserve_output

MAX_EXPORT_BYTES = 128 * 1024 * 1024
MAX_EXPORT_FILES = 2000
_CHUNK_CHARS = 64 * 1024
_PATH_TYPE = type(Path())
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)}


class TextExportError(ValueError):
    """Invalid/bounded export input; messages are safe for desktop feedback."""


def _path(value) -> Path:
    if (type(value) not in (str, _PATH_TYPE) or
            type(value) is str and not 0 < len(value) <= 32767):
        raise TextExportError("导出位置无效，请重新选择文件或文件夹")
    path = Path(value)
    if len(str(path)) > 32767 or ".." in path.parts or str(path).startswith(("\\", "//")):
        raise TextExportError("导出位置无效，请重新选择文件或文件夹")
    path = path.absolute()
    for part in path.parts[1:]:
        if (not part or part[-1:] in (" ", ".") or
                any(ord(ch) < 32 or ord(ch) == 127 or ch in '<>:"|?*' for ch in part) or
                part.split(".", 1)[0].upper() in _RESERVED):
            raise TextExportError("导出位置无效，请重新选择文件或文件夹")
    return guard.checked_path(path)


def default_export_dir() -> Path:
    """Resolve the canonical dialog suggestion without mkdir or fallback."""
    from toolbox.config_manager import EXPORT_CATEGORIES, get_export_dir_readonly
    guard.check_active()
    return _path(Path(get_export_dir_readonly()) / EXPORT_CATEGORIES["tcdoc"])


def _chunks(text):
    yield b"\xef\xbb\xbf"
    for start in range(0, len(text), _CHUNK_CHARS):
        part = text[start:start + _CHUNK_CHARS]
        if os.linesep != "\n":
            part = part.replace("\n", os.linesep)
        yield part.encode("utf-8")


def _progress(exc, completed, total):
    # Keep cancellation/security/IO exception identity and traceback intact.
    try:
        exc.export_completed = completed
        exc.export_total = total
    except Exception:
        pass


def export_texts(entries, *, check=None) -> list[Path]:
    """Write bounded (Path, plain str) entries with one shared-parent budget.

    Inside-root batches reserve their entire added payload before business
    mkdir/temp creation, retaining old targets in the used-byte calculation.
    Explicit external destinations are not charged to the Tencent root. On
    failure, export_completed/export_total describe already replaced targets;
    these targets are retained, while this call's unpublished temps are cleaned.
    """
    if type(entries) not in (list, tuple) or not 1 <= len(entries) <= MAX_EXPORT_FILES:
        raise TextExportError("每次最多导出 2000 篇正文，请缩小范围后重试")
    if check is not None and not callable(check):
        raise TextExportError("导出检查参数无效")
    custom_check = check

    def check():
        guard.check_active()
        if custom_check is not None:
            custom_check()

    total = len(entries)
    prepared = []
    characters = 0
    parent = None
    seen = set()
    for item in entries:
        check()
        if type(item) not in (list, tuple) or len(item) != 2 or type(item[1]) is not str:
            raise TextExportError("导出正文格式无效，请重新读取正文后重试")
        target, text = item
        characters += len(text)
        if characters + 3 * total > MAX_EXPORT_BYTES:
            raise TextExportError("导出正文超出单次 128MiB 限制，请缩小范围后重试")
        target = _path(target)
        if parent is None:
            parent = target.parent
        if target.parent != parent or target in seen or target.exists() and not target.is_file():
            raise TextExportError("导出文件位置无效，请在同一文件夹中使用不同文件名")
        seen.add(target)
        prepared.append((target, text))
    peak = 0
    for _, text in prepared:
        for chunk in _chunks(text):
            check()
            peak += len(chunk)
            if peak > MAX_EXPORT_BYTES:
                raise TextExportError("导出正文超出单次 128MiB 限制，请缩小范围后重试")
    completed = 0
    try:
        with reserve_output(prepared[0][0], peak, check=check):
            stages = []
            primary = None
            try:
                check()
                with guard.effect():
                    parent.mkdir(parents=True, exist_ok=True)
                for target, text in prepared:
                    check()
                    _path(target)
                    with guard.effect():
                        fd, temporary = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=parent)
                        stage = {"fd": fd, "temporary": temporary, "stream": None, "target": target}
                        stages.append(stage)
                    check()
                    stream = os.fdopen(fd, "wb")
                    stage["fd"] = None
                    stage["stream"] = stream
                    for chunk in _chunks(text):
                        check()
                        with guard.effect():
                            written = stream.write(chunk)
                        if written != len(chunk):
                            raise OSError("正文导出未完整写入")
                        check()
                    with guard.effect():
                        stream.flush()
                        os.fsync(stream.fileno())
                        stream.close()
                        stage["stream"] = None
                    check()
                for stage in stages:
                    check()
                    _path(stage["target"])
                    with guard.effect():
                        os.replace(stage["temporary"], stage["target"])
                        completed += 1
                        guard.sync_parent(stage["target"])
                    check()
            except BaseException as exc:
                primary = exc
                raise
            finally:
                cleanup_error = None
                for stage in stages:
                    for value, cleanup in (
                            (stage["stream"], lambda value: value.close()),
                            (stage["fd"], os.close),
                            (stage["temporary"], lambda value: os.unlink(value) if os.path.exists(value) else None)):
                        try:
                            if value is not None:
                                cleanup(value)
                        except BaseException as exc:
                            if cleanup_error is None:
                                cleanup_error = exc
                if primary is None and cleanup_error is not None:
                    raise cleanup_error
        return [target for target, _ in prepared]
    except BaseException as exc:
        _progress(exc, completed, total)
        raise
