"""Qt-free Tencent-document list use cases and shared admin-operation guards.

The list is local configuration only. Removing an entry never removes history,
starts collection, or grants permission to write a cloud document. Configuration
and archive owners remain the existing tcdoc modules; import performs no IO.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import threading
from urllib.parse import urlsplit

_LOCK = threading.Lock()
_KEY = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class AdminBusyError(RuntimeError):
    """Another new document-administration use case owns the writer lock."""


class RevisionConflict(ValueError):
    """The local document list changed after the caller read it."""


class AdminCancelled(RuntimeError):
    """Cancellation at a safe boundary; completed report receipts are retained."""

    def __init__(self, message="任务已取消；已完成的本地结果保留", result=None):
        super().__init__(message)
        self.result = dict(result or {})


@contextmanager
def _operation():
    # Shared by these three L3s. It does not claim to lock the desktop process.
    if not _LOCK.acquire(blocking=False):
        raise AdminBusyError("已有腾讯文档管理任务在运行，请稍后重试")
    try:
        yield
    finally:
        _LOCK.release()


def _confirmed(confirmed) -> None:
    if confirmed is not True:
        raise ValueError("请明确确认本次操作及文档范围")


def _check_cancelled(is_cancelled, result=None) -> None:
    if is_cancelled is not None and is_cancelled():
        if result is not None:
            result = {**result, "complete": False, "cancelled": True}
        raise AdminCancelled(result=result)


def _status(on_status, text: str) -> None:
    if on_status:
        try:
            on_status(text)
        except Exception:  # Status delivery never authorizes or interrupts IO.
            pass


def _key(value) -> str:
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise ValueError("文档标识无效，请重新选择")
    return value


def _document_value(name, url) -> dict:
    from toolbox.tcdoc import config

    if (not isinstance(url, str) or not url or len(url) > 2048
            or _CONTROL.search(url)):
        raise ValueError("请填写有效的腾讯文档链接")
    candidate = url.strip()
    if "://" not in candidate:
        candidate = "https://" + candidate
    try:
        parts = urlsplit(candidate)
        if (parts.scheme.lower() not in ("http", "https")
                or parts.hostname not in ("docs.qq.com", "doc.qq.com")
                or parts.username is not None or parts.password is not None
                or parts.port is not None
                or not re.fullmatch(r"/[A-Za-z]+/[A-Za-z0-9_-]{1,200}/?", parts.path)):
            raise ValueError
        parsed = config.parse_url(candidate)
    except (TypeError, ValueError):
        raise ValueError("请填写有效的腾讯文档链接") from None
    if not parsed:
        raise ValueError("请填写有效的腾讯文档链接")
    key, kind, canonical = parsed
    if not isinstance(name, str) or len(name) > 200 or _CONTROL.search(name):
        raise ValueError("文档名称无效或过长")
    return {"key": _key(key), "name": name.strip() or key,
            "url": canonical, "kind": kind}


def _checked_path(value, *, directory=False) -> Path:
    """Inspect existing components without mkdir, resolving, or following links.

    This is a fail-closed preflight, not a cross-process directory-handle lock.
    The existing owners still open paths themselves after this check.
    """
    try:
        path = Path(os.path.abspath(value))
        current = Path(path.anchor)
        for index, part in enumerate(path.parts[1:]):
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError
            final = index == len(path.parts) - 2
            if not final or directory:
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError
            elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                # A hard-linked regular file can alias data outside this root.
                raise ValueError
        return path
    except (OSError, TypeError, ValueError):
        raise ValueError("本地存储路径包含链接、重解析点或无效文件，请先检查存储目录") from None


def _config_guard() -> Path:
    """Check both owner candidates before its writable-directory probe or IO."""
    from toolbox.config_manager import get_app_root, get_config_dir_readonly

    primary = _checked_path(Path(get_app_root()) / "config", directory=True)
    _checked_path(primary / "config.json")
    selected = _checked_path(get_config_dir_readonly(), directory=True)
    return _checked_path(selected / "config.json")


def _archive_root() -> Path:
    from toolbox.config_manager import EXPORT_CATEGORIES, get_export_dir_readonly

    _config_guard()
    export = _checked_path(get_export_dir_readonly(), directory=True)
    return _checked_path(export / EXPORT_CATEGORIES["tcdoc"], directory=True)


def _archive_guard(kind: str, doc: dict, expected=None) -> dict:
    """Preflight the owner's fixed DB, journal, JSON and Excel destinations."""
    if kind == "reports":
        raise ValueError("指标报告仅由当前账户的完整历史生成，请重新发起报告重建")
    from toolbox.tcdoc import config

    root = _archive_root()
    stem = config.doc_stem(doc)
    database, folder = {"revisions": ("revisions.db", "修订记录"),
                        "members": ("members.db", "成员名单")}[kind]
    output = _checked_path(root / folder, directory=True)
    paths = {"database": root / database, "excel": output / (stem + ".xlsx")}
    if kind != "reports":
        paths["json"] = output / (stem + ".json")
    for suffix in ("-wal", "-shm", "-journal"):
        paths[suffix] = root / (database + suffix)
    checked = {key: _checked_path(path) for key, path in paths.items()}
    if expected is not None and checked != expected:
        raise RevisionConflict("本地存储目录已变化，请刷新后重新确认")
    return checked


def _documents() -> list[dict]:
    from toolbox.tcdoc import config

    try:
        _config_guard()
        loaded = config.load_docs()
        docs, keys, urls = [], set(), set()
        for item in loaded:
            doc = _document_value(item.get("name", ""), item.get("url"))
            if item.get("key") != doc["key"] or doc["key"] in keys or doc["url"] in urls:
                raise ValueError
            keys.add(doc["key"])
            urls.add(doc["url"])
            docs.append(doc)
        return docs
    except Exception:
        raise ValueError("本地文档清单不可用或存在冲突，请检查后重试") from None


def _revision(docs: list[dict]) -> str:
    payload = json.dumps(docs, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _snapshot(docs: list[dict], selected: str = "", *, changed=False) -> dict:
    return {"docs": docs, "revision": _revision(docs),
            "selected": selected if selected in {d["key"] for d in docs}
            else (docs[0]["key"] if docs else ""), "changed": bool(changed)}


def _expect(docs: list[dict], expected_revision) -> None:
    if (not isinstance(expected_revision, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_revision)):
        raise RevisionConflict("缺少清单版本，请刷新文档清单后重试")
    if not hmac.compare_digest(_revision(docs), expected_revision):
        raise RevisionConflict("文档清单已变化，请刷新后重新确认")


def _save(before: list[dict], after: list[dict], selected: str) -> dict:
    from toolbox.tcdoc import config

    # Recheck just before the existing owner writes. No retry/rollback may erase
    # an externally changed list. The owner has no cross-process CAS primitive.
    if _documents() != before:
        raise RevisionConflict("文档清单已变化，请刷新后重新确认")
    changed = before != after
    if changed:
        try:
            _config_guard()
            config.save_docs(after)
        except Exception:
            raise ValueError("文档清单保存未完成，请刷新核对后重试") from None
    actual = _documents()
    if actual != after:
        raise RevisionConflict("保存后文档清单核对不一致，请刷新核对；未自动重写")
    return _snapshot(actual, selected, changed=changed)


def list_documents() -> dict:
    """Read the effective local list and an opaque optimistic-concurrency token."""
    with _operation():
        return _snapshot(_documents())


def validate_document(doc_key: str) -> dict:
    """Resolve one explicit current target without starting any business IO."""
    key = _key(doc_key)
    doc = next((d for d in _documents() if d["key"] == key), None)
    if doc is None:
        raise ValueError("文档不在当前清单中，请刷新后重新选择")
    return doc


def _same_document(doc: dict) -> None:
    if validate_document(doc["key"]) != doc:
        raise RevisionConflict("目标文档已变化，请刷新后重新确认")


def add_document(name: str, url: str, *, expected_revision: str,
                 confirmed: bool = False) -> dict:
    _confirmed(confirmed)
    doc = _document_value(name, url)
    with _operation():
        docs = _documents()
        _expect(docs, expected_revision)
        if any(d["key"] == doc["key"] or d["url"] == doc["url"] for d in docs):
            raise ValueError("该文档已在清单中，请勿重复添加")
        return _save(docs, docs + [doc], doc["key"])


def update_document(doc_key: str, name: str, url: str, *,
                    expected_revision: str, confirmed: bool = False) -> dict:
    _confirmed(confirmed)
    key, doc = _key(doc_key), _document_value(name, url)
    with _operation():
        docs = _documents()
        _expect(docs, expected_revision)
        if key not in {d["key"] for d in docs}:
            raise ValueError("文档不在当前清单中，请刷新后重新选择")
        if any(d["key"] != key and (d["key"] == doc["key"] or d["url"] == doc["url"])
               for d in docs):
            raise ValueError("该链接已属于另一清单文档")
        return _save(docs, [doc if d["key"] == key else d for d in docs], doc["key"])


def remove_document(doc_key: str, *, expected_revision: str,
                    confirmed: bool = False) -> dict:
    """Remove only the local list entry, preserving every archive and export."""
    _confirmed(confirmed)
    key = _key(doc_key)
    with _operation():
        docs = _documents()
        _expect(docs, expected_revision)
        if key not in {d["key"] for d in docs}:
            raise ValueError("文档不在当前清单中，请刷新后重新选择")
        return _save(docs, [d for d in docs if d["key"] != key], "")


def _artifact(path, *, error=False, skipped=False, label="文件") -> dict:
    """Return only owner-produced paths relative to the configured data root."""
    relative = ""
    if path is not None:
        try:
            target = _checked_path(path).resolve(strict=True)
            relative = target.relative_to(_archive_root()).as_posix()
            if not target.is_file():
                relative = ""
        except (OSError, TypeError, ValueError):
            relative = ""
    saved = bool(relative) and not bool(error)
    message = f"{label}未生成或写入失败，请检查可用空间及文件占用" if error or (path is not None and not saved) else ""
    return {"saved": saved, "path": relative if saved else "",
            "error": message, "skipped": bool(skipped)}
