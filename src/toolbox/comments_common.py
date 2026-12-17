"""三大视频平台评论区共用层：筛选 / 保存 / 长图导出。

被 toolbox/{douyin,bili,kuaishou}_comments 复用（duck-typing 后端），
后端需提供字段提取器与常量：
  image_urls / avatar_url / comment_text / comment_user / comment_likes /
  comment_time / comment_ts / comment_extra / IMG_HEADERS
"""

from __future__ import annotations

import io
import json
import os
import re
import secrets
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath
from time import monotonic
from urllib.parse import urlsplit

from toolbox.output_privacy import (
    MAX_TEXT_BYTES, PrivacyError, clean_text, public_payload,
)

_MAX_COMMENT_IMAGE_BYTES = 8 * 1024 * 1024
_MAX_COMMENT_TOTAL_IMAGE_BYTES = 64 * 1024 * 1024
_MAX_COMMENT_IMAGE_PIXELS = 16_777_216
_MAX_COMMENT_TOTAL_IMAGE_PIXELS = 40_000_000
_MAX_COMMENT_IMAGES = 256
_MAX_COMMENT_ITEMS = 1000
_COMMENT_EXPORT_SECONDS = 120.0
_MIN_COMMENT_IMAGE_BYTES = 500
_COMMENT_IMAGE_FORMATS = {"jpeg", "png", "webp"}
_SAFE_COMPONENT = re.compile(r'^[^\x00-\x1f\x7f/\\:<>"|?*]{1,180}$')
_PLATFORM_BY_MODULE = {
    "douyin_comments": "douyin",
    "bili_comments": "bili",
    "weibo_comments": "weibo",
}


def _reject() -> None:
    raise PrivacyError("评论导出格式或资源限制校验失败") from None


def _platform(be) -> str:
    return _PLATFORM_BY_MODULE.get(
        str(getattr(be, "__name__", "")).rsplit(".", 1)[-1], "")


def _safe_component(value: object) -> str:
    text = str(value or "")
    if (not _SAFE_COMPONENT.fullmatch(text) or text in {".", ".."}
            or text.endswith((".", " "))):
        _reject()
    return text


class _ImageBudget:
    """One invocation-wide image count/bytes/pixels budget."""

    def __init__(self, expected: int):
        if type(expected) is not int or expected < 0 or expected > _MAX_COMMENT_IMAGES:
            _reject()
        self.expected = expected
        self.seen = 0
        self.reserved_bytes = 0
        self.bytes = 0
        self.pixels = 0
        self.failed = False
        self._lock = threading.Lock()

    def reject(self):
        self.failed = True
        _reject()

    def reserve(self):
        with self._lock:
            if self.failed or self.seen >= self.expected:
                self.reject()
            if (self.bytes + self.reserved_bytes + _MAX_COMMENT_IMAGE_BYTES
                    > _MAX_COMMENT_TOTAL_IMAGE_BYTES):
                self.reject()
            self.seen += 1
            self.reserved_bytes += _MAX_COMMENT_IMAGE_BYTES
            return _MAX_COMMENT_IMAGE_BYTES

    def release(self, reservation: int):
        with self._lock:
            self.reserved_bytes = max(0, self.reserved_bytes - reservation)

    def settle(self, reservation: int, actual: int):
        with self._lock:
            if (self.failed or type(actual) is not int or actual < 0
                    or actual > reservation
                    or self.bytes + actual > _MAX_COMMENT_TOTAL_IMAGE_BYTES):
                self.reject()
            self.reserved_bytes = max(0, self.reserved_bytes - reservation)
            self.bytes += actual

    def add_pixels(self, pixels: int):
        with self._lock:
            if (self.failed or type(pixels) is not int or pixels <= 0
                    or pixels > _MAX_COMMENT_IMAGE_PIXELS
                    or self.pixels + pixels > _MAX_COMMENT_TOTAL_IMAGE_PIXELS):
                self.reject()
            self.pixels += pixels


class _LegacyCapability:
    """Bounded desktop compatibility sink when no Web task capability exists."""

    def __init__(self, root: Path):
        self.root = Path(root).absolute()
        self.total = 0
        self.entries = 0
        self.failed = False
        self._owned = {}
        self._dirs = {}
        self._deadline = monotonic() + _COMMENT_EXPORT_SECONDS
        self._path(self.root, missing=True)

    def checkpoint(self):
        if self.failed or monotonic() >= self._deadline:
            self.failed = True
            _reject()

    def _entry(self):
        self.checkpoint()
        if self.entries >= 4096:
            self.failed = True
            _reject()
        self.entries += 1

    def _path(self, value, *, missing=False):
        self.checkpoint()
        try:
            raw = Path(value)
            parts = raw.parts[1:] if raw.anchor else raw.parts
            if (not raw.is_absolute() or any(
                    part in (".", "..") or part.endswith((".", " "))
                    or PureWindowsPath(part).is_reserved()
                    or any(c in '<>:"|?*' or ord(c) < 32 or ord(c) == 127
                           for c in part) for part in parts)):
                raise ValueError
            path = raw.absolute()
            path.relative_to(self.root)
        except (OSError, TypeError, ValueError):
            self.failed = True
            _reject()
        for current in (*reversed(path.parents), path):
            try:
                info = current.lstat()
            except FileNotFoundError:
                if missing:
                    continue
                self.failed = True
                _reject()
            except OSError:
                self.failed = True
                _reject()
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & 0x400
                    or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                    or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)
                    or (current != path and not stat.S_ISDIR(info.st_mode))):
                self.failed = True
                _reject()
        self.checkpoint()
        return path

    def mkdir(self, value):
        path = self._path(value, missing=True)
        pending = []
        current = path
        while not current.exists():
            pending.append(current)
            current = current.parent
        for item in reversed(pending):
            self._path(item, missing=True)
            self._entry()
            try:
                item.mkdir()
                info = item.lstat()
                self._dirs[item] = (info.st_dev, info.st_ino)
            except FileExistsError:
                pass
            except OSError:
                self.failed = True
                _reject()
        return self._path(path)

    def mkdir_exclusive(self, value):
        path = self._path(value, missing=True)
        self.mkdir(path.parent)
        self._entry()
        try:
            path.mkdir()
            info = self._path(path).lstat()
            self._dirs[path] = (info.st_dev, info.st_ino)
            return path
        except OSError:
            self.failed = True
            _reject()

    def open(self, value, *, max_bytes=32 * 1024 * 1024):
        if type(max_bytes) is not int or not 0 < max_bytes <= 512 * 1024 * 1024:
            self.failed = True
            _reject()
        path = self._path(value, missing=True)
        self.mkdir(path.parent)
        self._entry()
        raw = None
        try:
            raw = open(path, "xb", buffering=0)
            opened = os.fstat(raw.fileno())
            if (not stat.S_ISREG(opened.st_mode) or opened.st_size != 0
                    or opened.st_nlink != 1):
                self.failed = True
                _reject()
            self._owned[path] = (opened.st_dev, opened.st_ino)
            info = self._path(path).lstat()
            if not os.path.samestat(info, opened):
                self.failed = True
                _reject()
            return _LegacySink(self, raw, path, max_bytes, info)
        except BaseException:
            self.failed = True
            if raw is not None:
                try:
                    raw.close()
                except Exception:
                    pass
            self.remove_owned(path)
            _reject()

    def replace(self, source, target, *, overwrite=True):
        if type(overwrite) is not bool:
            self.failed = True
            _reject()
        source = self._path(source)
        target = self._path(target, missing=True)
        if target.exists():
            self.failed = True
            _reject()
        identity = self._owned.get(source)
        published_owned = False
        try:
            info = source.lstat()
            if identity != (info.st_dev, info.st_ino):
                raise OSError
            self.checkpoint()
            if overwrite:
                os.replace(source, target)
            elif os.name == "nt":
                # Windows rename is atomic and refuses a raced existing target.
                os.rename(source, target)
            else:
                # POSIX has no portable rename-no-replace primitive here.
                os.link(source, target)
                os.unlink(source)
            self._owned.pop(source, None)
            self._owned[target] = identity
            published_owned = True
            published = self._path(target).lstat()
            if identity != (published.st_dev, published.st_ino):
                raise OSError
        except BaseException:
            self.failed = True
            if published_owned:
                self.remove_owned(target)
            _reject()

    def _cleanup_path(self, value):
        """Validate cleanup ancestry without reviving a failed invocation."""
        path = Path(value).absolute()
        if not path.is_relative_to(self.root):
            self.failed = True
            return None
        try:
            for current in (*reversed(path.parents), path):
                info = current.lstat()
                if (stat.S_ISLNK(info.st_mode)
                        or getattr(info, "st_file_attributes", 0) & 0x400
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
        path = Path(value).absolute()
        identity = self._owned.get(path)
        if identity is None:
            return
        try:
            info = self._cleanup_path(path)
            if info is not None and (info.st_dev, info.st_ino) == identity:
                path.unlink()
                self._owned.pop(path, None)
        except OSError:
            self.failed = True

    def remove_tree_owned(self, value):
        root = Path(value).absolute()
        for path in list(self._owned):
            if path.is_relative_to(root):
                self.remove_owned(path)
        for path in sorted((p for p in self._dirs if p.is_relative_to(root)),
                           key=lambda p: len(p.parts), reverse=True):
            try:
                info = self._cleanup_path(path)
                if info is None or (info.st_dev, info.st_ino) != self._dirs[path]:
                    continue
                path.rmdir()
                self._dirs.pop(path, None)
            except OSError:
                pass


class _LegacySink:
    def __init__(self, owner, raw, path, maximum, info):
        self.owner, self.raw, self.path, self.maximum = owner, raw, path, maximum
        self.identity = info.st_dev, info.st_ino
        self.size = 0
        self.closed = False

    def _check(self):
        self.owner.checkpoint()
        if self.closed:
            self.owner.failed = True
            _reject()
        info = self.owner._path(self.path).lstat()
        if ((info.st_dev, info.st_ino) != self.identity or info.st_size != self.size):
            self.owner.failed = True
            _reject()
        fileno = getattr(self.raw, "fileno", None)
        if callable(fileno):
            opened = os.fstat(fileno())
            if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                self.owner.failed = True
                _reject()
        self.owner.checkpoint()

    def write(self, data):
        try:
            self._check()
            if self.closed or type(data) not in (bytes, bytearray, memoryview):
                self.owner.failed = True
                _reject()
            view = memoryview(data).cast("B")
            end = self.size + view.nbytes
            if (end > self.maximum
                    or self.owner.total + view.nbytes > 512 * 1024 * 1024):
                self.owner.failed = True
                _reject()
            # Charge before the first write; partial/failed writes never refund.
            self.owner.total += view.nbytes
            offset = 0
            while offset < view.nbytes:
                self._check()
                chunk = view[offset:offset + 64 * 1024]
                count = self.raw.write(chunk)
                if type(count) is not int or not 0 < count <= chunk.nbytes:
                    self.owner.failed = True
                    _reject()
                offset += count
                self.size += count
                self._check()
            self.raw.flush()
            self._check()
            self.size = end
            return offset
        except PrivacyError:
            self.owner.failed = True
            raise
        except BaseException:
            self.owner.failed = True
            _reject()

    def close(self):
        if not self.closed:
            try:
                self.raw.close()
            except Exception:
                self.owner.failed = True
                self.closed = True
                _reject()
            self.closed = True

    def flush(self):
        try:
            self._check()
            self.raw.flush()
            self._check()
        except Exception:
            self.owner.failed = True
            _reject()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def _safe_image_url(url: str) -> bool:
    """Only allow anonymous HTTPS URLs; host policy is enforced by transport."""
    if type(url) is not str or not 1 <= len(url) <= 8192:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    if (parsed.username is not None or parsed.password is not None
            or parsed.fragment or any(ord(c) <= 32 for c in url)):
        return False
    return True


def _read_comment_image(url: str, *, platform: str, output=None,
                        budget: _ImageBudget | None = None,
                        raster: bool = False) -> bytes | tuple[bytes, dict] | None:
    if type(raster) is not bool or not _safe_image_url(url):
        return None
    reservation = budget.reserve() if budget is not None else None
    try:
        from toolbox.recording_cover_http import fetch_cover
        payload = fetch_cover(
            url, platform=platform, deadline=monotonic() + 12.0,
            cancelled=(output.checkpoint if output is not None else None))
        if not payload or len(payload) < _MIN_COMMENT_IMAGE_BYTES \
                or len(payload) > _MAX_COMMENT_IMAGE_BYTES:
            if budget is not None:
                budget.release(reservation)
            return None
        from toolbox.tcdoc.image_probe import raster_image, validate_image
        check = output.checkpoint if output is not None else None
        if raster:
            decoded = raster_image(
                payload, max_bytes=_MAX_COMMENT_IMAGE_BYTES,
                max_pixels=_MAX_COMMENT_IMAGE_PIXELS,
                max_side=_MAX_COMMENT_IMAGE_PIXELS, max_frames=1,
                max_total_pixels=_MAX_COMMENT_IMAGE_PIXELS,
                raster_side=_MAX_COMMENT_IMAGE_PIXELS,
                raster_pixels=_MAX_COMMENT_IMAGE_PIXELS,
                raster_bytes=_MAX_COMMENT_IMAGE_PIXELS * 3,
                extended_formats=True,
                allowed_formats=("JPEG", "PNG", "WEBP"),
                auto_orient=True, timeout=10.0, check=check,
                first_frame_only=True)
            width, height = decoded["width"], decoded["height"]
        else:
            decoded = validate_image(
                payload, max_bytes=_MAX_COMMENT_IMAGE_BYTES,
                max_pixels=_MAX_COMMENT_IMAGE_PIXELS,
                max_side=_MAX_COMMENT_IMAGE_PIXELS, max_frames=1,
                max_total_pixels=_MAX_COMMENT_IMAGE_PIXELS,
                allowed_formats=("JPEG", "PNG", "WEBP"),
                timeout=10.0, check=check, first_frame_only=True)
            if decoded["format"].lower() not in _COMMENT_IMAGE_FORMATS:
                if budget is not None:
                    budget.release(reservation)
                return None
            width, height = decoded["width"], decoded["height"]
        if width <= 0 or height <= 0 \
                or width * height > _MAX_COMMENT_IMAGE_PIXELS:
            if budget is not None:
                budget.release(reservation)
            return None
        if budget is not None:
            budget.settle(reservation, len(payload))
            # This reservation has been converted to retained bytes. An
            # ensuing decode failure must not release another worker's.
            reservation = None
            budget.add_pixels(width * height)
        return (payload, decoded) if raster else payload
    except Exception:
        if budget is not None and budget.failed:
            raise
        if output is not None and getattr(output, "failed", False):
            raise
        if budget is not None and reservation is not None:
            budget.release(reservation)
        return None


def _http_img(be, url: str, output=None, budget: _ImageBudget | None = None):
    """下载并打开图片；失败返回 None。"""
    try:
        result = _read_comment_image(
            url, platform=_platform(be), output=output, budget=budget,
            raster=True)
        if result is None:
            return None
        _, raster = result
        from PIL import Image
        return Image.frombytes(
            "RGB", (raster["width"], raster["height"]), raster["data"],
            "raw", "RGB", raster["stride"], 1)
    except Exception:
        if ((output is not None and getattr(output, "failed", False))
                or (budget is not None and budget.failed)):
            raise
        pass
    return None


# ==================== 搜索 / 筛选 ====================

def filter_comments(be, comments: list, keyword: str = "", user: str = "",
                    image_mode: str = "all", min_likes: int = 0,
                    sort_by: str = "default") -> list:
    """搜索筛选评论。

    keyword：评论文本包含（不区分大小写）；user：昵称包含；
    image_mode：all 全部 / has 带图 / text 纯文字；
    min_likes：最低点赞；sort_by：default 原序 / likes 点赞 / time 时间。
    """
    kw = (keyword or "").strip().lower()
    us = (user or "").strip().lower()
    out = []
    for c in comments:
        if kw and kw not in be.comment_text(c).lower():
            continue
        if us and us not in be.comment_user(c).lower():
            continue
        n_img = len(be.image_urls(c))
        if image_mode == "has" and n_img == 0:
            continue
        if image_mode == "text" and n_img > 0:
            continue
        if min_likes and be.comment_likes(c) < min_likes:
            continue
        out.append(c)
    if sort_by == "likes":
        out.sort(key=be.comment_likes, reverse=True)
    elif sort_by == "time":
        out.sort(key=be.comment_ts, reverse=True)
    return out


# ==================== 保存原始数据 ====================

def _raw_text_data(be, comments):
    """Validate both text products before any directory, request or file write.

    Images keep the original in-memory URLs: filtering a downloadable JSON copy
    must not silently remove parameters required by the existing downloader.
    This text preflight is not an image, network or historical-disk budget.
    """
    try:
        if not isinstance(comments, (list, tuple)):
            raise PrivacyError("评论文本导出格式或资源限制校验失败")
        comments = list(comments)
        safe = public_payload(comments)
        encoded = bytearray()
        for fragment in json.JSONEncoder(ensure_ascii=False, allow_nan=False,
                                         indent=2).iterencode(safe):
            if len(fragment) > MAX_TEXT_BYTES - len(encoded):
                raise PrivacyError("评论文本导出格式或资源限制校验失败")
            chunk = fragment.encode("utf-8")
            if len(chunk) > MAX_TEXT_BYTES - len(encoded):
                raise PrivacyError("评论文本导出格式或资源限制校验失败")
            encoded.extend(chunk)
        raw_json = encoded.decode("utf-8")
        # A registered secret may span JSON punctuation rather than one value.
        # Reject instead of replacing the document with invalid JSON.
        if clean_text(raw_json) != raw_json:
            raise PrivacyError("评论文本导出格式或资源限制校验失败")
        lines, jobs = [], []
        text_bytes = 0
        for comment in comments:
            user = clean_text(be.comment_user(comment))
            text = clean_text(be.comment_text(comment)).replace("\n", " ")
            line = clean_text(f"[{user}] {text}")
            text_bytes += len(line.encode("utf-8")) + 1
            if text_bytes > MAX_TEXT_BYTES:
                raise PrivacyError("评论文本导出格式或资源限制校验失败")
            lines.append(line)
            for url in be.image_urls(comment):
                if type(url) is not str or len(url) > MAX_TEXT_BYTES:
                    raise PrivacyError("评论文本导出格式或资源限制校验失败")
                if len(jobs) >= _MAX_COMMENT_IMAGES:
                    raise PrivacyError("评论导出图片数量超过上限")
                ext = ".jpg"
                match = re.search(r"\.(jpe?g|png|webp|gif)(?:[?~]|$)", url, re.I)
                if match:
                    ext = "." + match.group(1).lower()
                jobs.append((url, f"img_{len(jobs) + 1:03d}{ext}"))
        # Success count cannot need more digits than the planned image count.
        _raw_text_summary(lines, len(comments), len(jobs), len(jobs))
        return raw_json, lines, jobs
    except Exception:
        raise PrivacyError("评论文本导出格式或资源限制校验失败") from None


def _raw_text_summary(lines, comments, images, downloaded):
    return clean_text("\n".join(lines) +
                      f"\n\n共 {comments} 条评论，{images} 张图片，成功下载 {downloaded} 张")


def _png_preflight(be, comments, meta):
    """Freeze a bounded render DTO before the first image request."""
    if (not isinstance(comments, (list, tuple))
            or len(comments) > _MAX_COMMENT_ITEMS or type(meta) is not dict):
        _reject()
    comments, meta = tuple(comments), dict(meta)
    text_bytes = 0
    image_count = 0

    def prepared_text(value, limit):
        if value is None:
            value = ""
        if type(value) is not str or len(value) > limit:
            _reject()
        size = len(value.encode("utf-8"))
        if size > limit:
            _reject()
        cleaned = clean_text(value.replace("\r", ""))
        if len(cleaned.encode("utf-8")) > limit:
            _reject()
        return cleaned, size

    def text(value, limit):
        nonlocal text_bytes
        cleaned, size = prepared_text(value, limit)
        text_bytes += max(size, len(cleaned.encode("utf-8")))
        if text_bytes > MAX_TEXT_BYTES:
            _reject()
        return cleaned

    # Validate complete source values before truncation. Only the exact final
    # title/subtitle/source are charged, as in the renderer's input contract.
    platform, _ = prepared_text(meta.get("platform"), 4096)
    desc, _ = prepared_text(meta.get("video_desc"), MAX_TEXT_BYTES)
    desc = desc or "未知"
    desc = desc[:60]
    filter_desc, _ = prepared_text(meta.get("filter_desc"), 4096)
    title = f"{platform}评论区" if platform else "评论区"
    subtitle = f"视频：{desc} · 共导出 {len(comments)} 条评论"
    if filter_desc:
        subtitle += f" · 筛选：{filter_desc}"
    title = text(title, 4096)
    subtitle = text(subtitle, 16384)
    source = text(title, 4096)

    items = []
    for comment in comments:
        user = text(be.comment_user(comment), 1024)
        body = text(be.comment_text(comment), 16384)
        extra = text(be.comment_extra(comment), 4096)
        likes = be.comment_likes(comment)
        if likes is not None and type(likes) not in (str, int, float):
            _reject()
        if type(likes) is int and likes.bit_length() > 64:
            _reject()
        if type(likes) is float and not -1e18 <= likes <= 1e18:
            _reject()
        if type(likes) is str:
            likes = text(likes, 64)
        try:
            urls = be.image_urls(comment)
            if urls is None:
                urls = []
            if type(urls) not in (list, tuple):
                _reject()
            urls = tuple(urls)
        except Exception:
            _reject()
        image_count += len(urls)
        avatar = be.avatar_url(comment)
        if avatar is None:
            avatar = ""
        if type(avatar) is not str:
            _reject()
        if avatar:
            image_count += 1
        if image_count > _MAX_COMMENT_IMAGES:
            _reject()
        for url in [*urls, avatar] if avatar else urls:
            if type(url) is not str or len(url) > MAX_TEXT_BYTES:
                _reject()
        items.append({"user": user, "text": body, "extra": extra,
                      "likes": likes, "urls": urls[:9], "avatar_url": avatar})
    return title, subtitle, source, items, image_count


def save_raw(be, comments: list, out_dir: Path, progress=None,
             task_event=None, threads: int = 4, *, output=None,
             basename: str = "comments") -> dict:
    """保存原始数据：basename.json / basename.txt / basename_images/。返回统计。

    评论图片并发下载（threads 控制并发数）；task_event 可选 → 下载浮窗
    进度（plan/start/done 协议，与 DownloadPanel 一致，任意线程可调）。
    """
    if (not isinstance(basename, str) or not basename or len(basename) > 200
            or basename in (".", "..") or any(
                char in '\\/:*?"<>|\x00\r\n' or ord(char) < 32
                or ord(char) == 127 for char in basename)):
        _reject()
    cap = (_LegacyCapability(Path(out_dir).absolute().parent)
           if output is None else output)
    cap.checkpoint()
    raw_json, lines, planned = _raw_text_data(be, comments)
    out_dir = Path(out_dir).absolute()
    cap.mkdir(out_dir)
    planned_targets = [out_dir / f"{basename}.json", out_dir / f"{basename}.txt"]
    planned_targets.extend(out_dir / f"{basename}_images" / name
                           for _, name in planned)
    if any(os.path.lexists(path) for path in planned_targets):
        _reject()
    stage = cap.mkdir_exclusive(out_dir / (".comments-" + secrets.token_hex(8)))
    image_dir = stage / "images"
    jobs = [(url, image_dir / name) for url, name in planned]
    n_img = len(jobs)
    budget = _ImageBudget(n_img)
    published = []

    def _evt(*event):
        if task_event is not None:
            try:
                task_event(*event)
            except Exception:
                pass

    _evt("plan", "parallel", n_img, threads if n_img > 1 else 1)

    def _fetch(job):
        u, path = job
        _evt("start", path.name)
        cap.checkpoint()
        payload = _read_comment_image(
            u, platform=_platform(be), output=cap, budget=budget)
        _evt("done", path.name, payload is not None)
        return path, payload

    try:
        cap.mkdir(image_dir)
        _evt("plan", "parallel", n_img, max(1, min(int(threads or 1), 8)))
        worker_count = max(1, min(int(threads or 1), 8))
        if jobs and worker_count > 1:
            with ThreadPoolExecutor(max_workers=min(worker_count, len(jobs))) as ex:
                results = []
                offset = 0
                while offset < len(jobs):
                    cap.checkpoint()
                    # Finish each admitted batch before calculating capacity.
                    # Retained payloads and every in-flight full-size response
                    # must fit together, even when a worker finishes early.
                    slots = min(worker_count, len(jobs) - offset,
                                (_MAX_COMMENT_TOTAL_IMAGE_BYTES - budget.bytes)
                                // _MAX_COMMENT_IMAGE_BYTES)
                    if budget.failed or slots < 1:
                        budget.reject()
                    futures = [ex.submit(_fetch, job)
                               for job in jobs[offset:offset + slots]]
                    results.extend(future.result() for future in futures)
                    offset += slots
        else:
            results = [_fetch(job) for job in jobs]
        cap.checkpoint()
        with cap.open(stage / "comments.json", max_bytes=MAX_TEXT_BYTES) as sink:
            sink.write(raw_json.encode("utf-8"))
        n_dl = 0
        for i, (path, payload) in enumerate(results, 1):
            cap.checkpoint()
            if payload is not None:
                with cap.open(path, max_bytes=_MAX_COMMENT_IMAGE_BYTES) as sink:
                    sink.write(payload)
                n_dl += 1
            if progress and (i % 5 == 0 or i == n_img):
                progress(f"图片 {n_dl}/{i}", i, n_img)
        summary = _raw_text_summary(lines, len(comments), n_img, n_dl)
        with cap.open(stage / "comments.txt", max_bytes=MAX_TEXT_BYTES) as sink:
            sink.write(summary.encode("utf-8"))
        cap.mkdir(out_dir / f"{basename}_images")
        targets = [(stage / "comments.json", out_dir / f"{basename}.json"),
                   (stage / "comments.txt", out_dir / f"{basename}.txt")]
        targets.extend((path, out_dir / f"{basename}_images" / path.name)
                       for path, payload in results if payload is not None)
        if any(os.path.lexists(target) for _, target in targets):
            _reject()
        for source, target in targets:
            cap.replace(source, target, overwrite=False)
            published.append(target)
        cap.remove_tree_owned(stage)
        return {"comments": len(comments), "images": n_img, "downloaded": n_dl}
    except BaseException:
        for path in reversed(published):
            cap.remove_owned(path)
        cap.remove_tree_owned(stage)
        raise


# ==================== 导出长图（PIL） ====================

def export_comments_png(be, comments: list, meta: dict, out_path: Path,
                        progress=None, *, output=None) -> Path:
    """评论列表导出为 1080 px 长图；绘制统一走 toolbox.image_render。

    meta: {platform, video_desc, filter_desc, stats}（页头信息）。
    评论图片与头像在这里下载；渲染阶段不再发网络请求。超过 20000 px 自动分页。
    """
    from toolbox import image_render
    out_path = Path(out_path).absolute()
    cap = (_LegacyCapability(Path(out_path).absolute().parent)
           if output is None else output)
    cap.checkpoint()
    try:
        title, subtitle, source, planned, image_count = _png_preflight(be, comments, meta)
    except Exception:
        _reject()
    budget = _ImageBudget(image_count)
    owned_images = []
    try:
        items = []
        for idx, item in enumerate(planned):
            cap.checkpoint()
            images = []
            for url in item["urls"]:
                image = _http_img(be, url, cap, budget)
                if image is not None:
                    images.append(image)
                    owned_images.append(image)
            avatar = _http_img(be, item["avatar_url"], cap, budget)
            if avatar is not None:
                owned_images.append(avatar)
            items.append({
                "avatar": avatar,
                "user": item["user"],
                "likes": item["likes"],
                "text": item["text"],
                "extra": item["extra"],
                "images": images,
            })
            if progress and (idx + 1) % 5 == 0:
                progress(f"渲染 {idx + 1}/{len(planned)}", idx + 1, len(planned))

        cap.mkdir(Path(out_path).absolute().parent)
        path = image_render.render_comment_feed(
            title, subtitle, items, out_path, source=source, output=cap,
            share_codes=True)
        if progress:
            progress("导出完成", 1, 1)
        return Path(path)
    finally:
        for image in owned_images:
            try:
                image.close()
            except Exception:
                pass
