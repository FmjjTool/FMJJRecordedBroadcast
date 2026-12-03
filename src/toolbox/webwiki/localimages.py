"""本地资料站 · 优先使用腾讯文档监控已下载的本地图片。

工具箱「腾讯文档监控 → 采集图片」会把智能表格图片字段下载到
`download/腾讯文档数据/图片/<文档>/<工作表>/<字段>/`，并在 tables.db 的
images 表里记录 url → local_path。本地站点请求 /api/img 时先查这张表：
命中就直接读本地文件（按 320/960 生成缩略图并缓存），不再走网络；
未命中再回退到本地缩略图缓存 / 远端图床。
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import sqlite3
import stat
import threading
import warnings
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

from toolbox.config_manager import get_export_subdir

from . import imgcache

_URL_CACHE: dict = {"key": None, "by_url": {}, "by_key": {}}
_CACHE_LOCK = threading.Lock()
_ALLOWED_SIZES = (320, 960)
_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_MAX_IMAGE_PIXELS = 40_000_000
_ALLOWED_IMAGE_FORMATS = {"jpeg", "png", "webp", "gif", "bmp"}


def _data_dir() -> Path:
    return get_export_subdir("tcdoc")


def _db_path() -> Path:
    return _data_dir() / "tables.db"


def _db_stamp(db: Path) -> tuple:
    try:
        stat = db.stat()
        wal = Path(str(db) + "-wal")
        wal_stat = wal.stat() if wal.is_file() else None
        return (stat.st_mtime_ns, stat.st_size,
                wal_stat.st_mtime_ns if wal_stat else 0,
                wal_stat.st_size if wal_stat else 0)
    except OSError:
        return (0, 0, 0, 0)


def _load_map() -> dict:
    db = _db_path()
    if not db.is_file():
        return {"by_url": {}, "by_key": {}}
    stamp = _db_stamp(db)
    with _CACHE_LOCK:
        if _URL_CACHE["key"] == stamp:
            return _URL_CACHE
    by_url: dict[str, str] = {}
    by_key: dict[str, str] = {}
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        rows = conn.execute(
            "SELECT url, image_key, local_path FROM images "
            "WHERE local_path IS NOT NULL AND local_path != '' AND status='done'"
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    for url, image_key, local_path in rows:
        url = str(url or "").strip()
        local_path = str(local_path or "").strip()
        if not url or not local_path:
            continue
        by_url.setdefault(url, local_path)
        if image_key:
            by_key.setdefault(str(image_key), local_path)
    data = {"by_url": by_url, "by_key": by_key}
    with _CACHE_LOCK:
        _URL_CACHE.clear()
        _URL_CACHE.update({"key": stamp, **data})
    return data


def _image_key(url: str) -> str:
    try:
        path = urlsplit(url).path or url
    except ValueError:
        path = url
    return hashlib.md5(path.encode("utf-8")).hexdigest()[:12]


def find(url: str) -> Path | None:
    """按图片 URL 找本地已下载文件；没有返回 None。"""
    first = str(url or "").strip().split(" ")[0]
    if not first:
        return None
    mapping = _load_map()
    local_path = mapping["by_url"].get(first) or mapping["by_key"].get(_image_key(first))
    if not local_path:
        return None
    path = Path(local_path)
    root = _data_dir()
    if not path.is_absolute():
        path = root / path
    try:
        if path.is_symlink():
            return None
        resolved = path.resolve(strict=True)
        resolved.relative_to(root.resolve(strict=False))
        info = resolved.lstat()
        if (info.st_size > 0 and info.st_size <= _MAX_IMAGE_BYTES
                and info.st_nlink == 1 and stat.S_ISREG(info.st_mode)):
            return resolved
    except OSError:
        pass
    except ValueError:
        pass
    return None


def available_count() -> int:
    mapping = _load_map()
    return len(mapping["by_url"])


def _content_type(path: Path, data: bytes) -> str:
    ctype = imgcache.sniff_type(data)
    if ctype != "application/octet-stream":
        return ctype
    guessed = mimetypes.guess_type(str(path))[0]
    return guessed or "application/octet-stream"


def _bounded_image_bytes(path: Path) -> bytes | None:
    """Read and validate a local image before any thumbnail or raw response."""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        before = path.lstat()
        if (not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode)
                or before.st_nlink != 1 or before.st_size <= 0
                or before.st_size > _MAX_IMAGE_BYTES):
            return None
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        try:
            opened = os.fstat(descriptor)
            if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                    or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
                    or opened.st_size <= 0 or opened.st_size > _MAX_IMAGE_BYTES):
                return None
            with os.fdopen(descriptor, "rb") as stream:
                descriptor = -1
                data = stream.read(_MAX_IMAGE_BYTES + 1)
            after = path.lstat()
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        if (opened.st_dev, opened.st_ino, opened.st_size) != (
                after.st_dev, after.st_ino, after.st_size):
            return None
        if not 0 < len(data) <= _MAX_IMAGE_BYTES:
            return None
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as image:
                if (str(getattr(image, "format", "") or "").lower()
                        not in _ALLOWED_IMAGE_FORMATS):
                    return None
                if (image.width <= 0 or image.height <= 0
                        or image.width * image.height > _MAX_IMAGE_PIXELS):
                    return None
                image.load()
        if len(data) > _MAX_IMAGE_BYTES:
            return None
        return data
    except (OSError, ValueError, Image.DecompressionBombError,
            Image.DecompressionBombWarning):
        return None


def _thumbnail(path: Path, size: int) -> tuple[bytes, str] | None:
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    data = _bounded_image_bytes(path)
    if data is None:
        return None
    try:
        with Image.open(BytesIO(data)) as source:
            image = ImageOps.exif_transpose(source)
            try:
                image.thumbnail((size, size), Image.Resampling.LANCZOS)
                if image.mode not in ("RGB", "RGBA"):
                    converted = image.convert("RGB")
                else:
                    converted = image.copy()
                try:
                    buffer = BytesIO()
                    try:
                        converted.save(buffer, format="WEBP", quality=82, method=4)
                        return buffer.getvalue(), "image/webp"
                    except (OSError, ValueError):
                        buffer = BytesIO()
                        if converted.mode == "RGBA":
                            fallback = converted.convert("RGB")
                        else:
                            fallback = converted
                        try:
                            fallback.save(buffer, format="JPEG", quality=86)
                            return buffer.getvalue(), "image/jpeg"
                        finally:
                            if fallback is not converted:
                                fallback.close()
                finally:
                    converted.close()
            finally:
                if image is not source:
                    image.close()
    except (OSError, ValueError):
        return None


def serve(cache_root: Path | str, url: str, size: int) -> tuple[bytes, str] | None:
    """读取本地图片；size 为 320/960 时生成并缓存缩略图。

    cache_root 是本地资料站根目录，缩略图复用 imgcache（按原 URL + size 存）。
    """
    first = str(url or "").strip().split(" ")[0]
    if not first:
        return None
    path = find(first)
    if path is None:
        return None
    if size not in (0, *_ALLOWED_SIZES):
        return None
    if size in _ALLOWED_SIZES:
        cached = imgcache.load(cache_root, first, size)
        if cached:
            return cached
        thumb = _thumbnail(path, size)
        if thumb:
            imgcache.save(cache_root, first, size, thumb[0])
            return thumb
    data = _bounded_image_bytes(path)
    if data is None:
        return None
    return data, _content_type(path, data)
