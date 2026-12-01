"""Shopping-only archive paths and per-item write ownership (schema 1).

The four platform owners write their existing DTOs; this module owns directory
identity and layout. New archives use Beijing creation time, title and stable ID.
Legacy folders are reused in place, never renamed or migrated. Nothing is pruned.
Readers may call find_archive/metadata_path without creating directories.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re

from toolbox.durable_io import atomic_write_json, exclusive_file_lock

_BEIJING = timezone(timedelta(hours=8))
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
_MANIFEST = "归档信息.json"


def item_key(item_id):
    """Storage dedup key, scoped to the supplied platform root."""
    value = str(item_id or "").strip()
    if not _ID.fullmatch(value):
        raise ValueError("商品 ID 无效，无法建立归档")
    return value


def _link(path):
    try:
        # st_file_attributes also covers junctions on Python versions without
        # Path.is_junction(), and refuses other Windows reparse points.
        info = path.lstat()
        return (path.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & 0x400)
                or bool(getattr(path, "is_junction", lambda: False)()))
    except FileNotFoundError:
        return False


def inside(path, root):
    """Reject escape and linked path components before any archive I/O."""
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise ValueError("商品归档位置不在允许的目录内") from exc
    current = root
    for part in ("", *relative.parts):
        current = current / part
        if _link(current):
            raise ValueError("商品归档目录不能使用链接或目录联接")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("商品归档位置不在允许的目录内")
    return path


def layout(folder):
    folder = Path(folder)
    return {"info": inside(folder / "资料", folder),
            "main": inside(folder / "图片" / "主图", folder),
            "sku": inside(folder / "图片" / "规格图", folder),
            "desc": inside(folder / "图片" / "详情图", folder),
            "exports": inside(folder / "导出", folder)}


def metadata_path(folder, filename):
    """Resolve one owner's sidecar, preferring the new location."""
    if Path(filename).name != filename or filename in ("", ".", ".."):
        raise ValueError("商品资料文件名无效")
    current = inside(Path(folder) / "资料" / filename, folder)
    legacy = inside(Path(folder) / filename, folder)
    return current if current.is_file() or not legacy.is_file() else legacy


def _read_manifest(folder, *, output=None):
    path = inside(Path(folder) / "资料" / _MANIFEST, folder)
    if output is not None:
        output.path(path, missing=True)
    if not path.is_file() or path.stat().st_size > 65536:
        return None
    try:
        if output is None:
            data = json.loads(path.read_text(encoding="utf-8"))
        else:
            output.checkpoint()
            with path.open("rb") as stream:
                raw = stream.read(65537)
            output.checkpoint()
            if len(raw) > 65536:
                return None
            data = json.loads(raw.decode("utf-8"))
        if (isinstance(data, dict) and data.get("schema_version") == 1
                and data.get("kind") == "shopping_archive"):
            return data
    except (OSError, ValueError):
        if output is not None:
            output.checkpoint()
        pass
    return None


def find_archive(root, item_id, *, legacy_names=(), output=None):
    """Read-only lookup by stable ID, including previous platform layouts."""
    key = item_key(item_id)
    root = inside(root, root)
    if output is not None:
        output.path(root, missing=True)
    if not root.is_dir():
        return None
    explicit = {str(name) for name in legacy_names}
    # Taobao previously created named batch containers in the platform root.
    folders = sorted(output.children(root) if output is not None else root.iterdir(),
                     key=lambda p: p.name)
    candidates = []
    for folder in folders:
        if output is not None:
            output.checkpoint()
        if folder.name.startswith(".") or _link(folder) or not folder.is_dir():
            continue
        candidates.append(folder)
        if folder.name.startswith("网页批次_"):
            children = output.children(folder) if output is not None else folder.iterdir()
            candidates.extend(sorted((p for p in children
                                      if not _link(p) and p.is_dir()), key=lambda p: p.name))
    suffix = re.compile(r"_" + re.escape(key) + r"(?:_\d{8}_\d{6})?\Z")
    matches = []
    for folder in candidates:
        if output is not None:
            output.checkpoint()
        named = (folder.name == key or folder.name in explicit or suffix.search(folder.name))
        inside(folder, root)
        manifest = _read_manifest(folder, output=output)
        if manifest is not None:
            if str(manifest.get("item_id") or "") == key:
                matches.append(folder)
        elif named:
            # Restrict old title_ID folders to actual product artifacts. Store
            # folders can also end in an ID and must not be mistaken for items.
            if (folder.name == key or (folder / "item.json").is_file()
                    or (folder / f"商品信息_{key}.json").is_file()
                    or re.match(r"^\d{8}_\d{6}_", folder.name)
                    or folder.name in explicit):
                matches.append(folder)
    return matches[0] if matches else None


def archive_dir(root, item_id, title="", *, create=True, legacy_names=(), preferred=None,
                output=None):
    """Resolve a directory. Writers should hold item_archive for all writes."""
    from toolbox.utils import sanitize_filename
    key = item_key(item_id)
    root = inside(root, root)
    folder = find_archive(root, key, legacy_names=legacy_names, output=output)
    if folder is None and preferred:
        candidate = inside(preferred, root)
        # A model's old local_dir is only a hint, never authority to escape or
        # overwrite another product's folder.
        if candidate.is_dir():
            manifest = _read_manifest(candidate, output=output)
            if manifest and str(manifest.get("item_id") or "") == key:
                folder = candidate
    if folder is None:
        stamp = datetime.now(_BEIJING).strftime("%Y%m%d_%H%M%S")
        name = sanitize_filename(str(title or ""), 50, "未命名", collapse_ws=True)
        folder = inside(root / f"{stamp}_{name}_{key}", root)
    if create:
        if output is None:
            folder.mkdir(parents=True, exist_ok=True)
        else:
            output.mkdir(folder)
        paths = layout(folder)
        for directory in paths.values():
            if output is None:
                directory.mkdir(parents=True, exist_ok=True)
            else:
                output.mkdir(directory)
        manifest = inside(paths["info"] / _MANIFEST, folder)
        if not manifest.exists():
            data = {"schema_version": 1, "kind": "shopping_archive", "item_id": key,
                    "created_at": datetime.now(_BEIJING).isoformat()}
            if output is None:
                atomic_write_json(manifest, data)
            else:
                output.atomic_json(manifest, data, max_bytes=65536)
    return folder


@contextmanager
def archive_lock(root, item_id, *, output=None):
    """Lock the identity before fetching a title or choosing a directory."""
    key = item_key(item_id)
    root = inside(root, root)
    locks = inside(root / ".archive-locks", root)
    if output is None:
        locks.mkdir(parents=True, exist_ok=True)
    else:
        output.mkdir(locks)
    path = inside(locks / (hashlib.sha256(key.encode("utf-8")).hexdigest() + ".lock"), root)
    try:
        identity = output.prepare_lock(path) if output is not None else None
        with exclusive_file_lock(path, timeout=0):
            if output is not None:
                output.verify_lock(path, identity)
            yield
            if output is not None:
                output.verify_lock(path, identity)
    except TimeoutError as exc:
        raise ValueError("该商品正在保存，请稍后重试") from exc


@contextmanager
def item_archive(root, item_id, title="", *, legacy_names=(), preferred=None, output=None):
    """One cross-process writer per platform/ID, before directory lookup."""
    with archive_lock(root, item_id, output=output):
        yield archive_dir(root, item_id, title, legacy_names=legacy_names, preferred=preferred,
                          output=output)
