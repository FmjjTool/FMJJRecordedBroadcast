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
from pathlib import Path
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
            if (self.reserved_bytes + _MAX_COMMENT_IMAGE_BYTES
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

    def checkpoint(self):
        if self.failed:
            _reject()

    def _path(self, value, *, missing=False):
        self.checkpoint()
        path = Path(value).absolute()
        try:
            path.relative_to(self.root)
        except ValueError:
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
            if (stat.S_ISLNK(info.st_mode)
                    or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                    or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)
                    or (current != path and not stat.S_ISDIR(info.st_mode))):
                self.failed = True
                _reject()
        return path

    def mkdir(self, value):
        path = self._path(value, missing=True)
        pending = []
        current = path
        while not current.exists():
            pending.append(current)
            current = current.parent
        for item in reversed(pending):
            self.entries += 1
            if self.entries > 4096:
                self.failed = True
                _reject()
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
        self.entries += 1
        try:
            path.mkdir()
            info = path.lstat()
            self._dirs[path] = (info.st_dev, info.st_ino)
            return path
        except OSError:
            self.failed = True
            _reject()

    def open(self, value, *, max_bytes=32 * 1024 * 1024):
        path = self._path(value, missing=True)
        self.mkdir(path.parent)
        self.entries += 1
        try:
            raw = open(path, "xb", buffering=0)
            info = path.lstat()
            self._owned[path] = (info.st_dev, info.st_ino)
            return _LegacySink(self, raw, path, max_bytes, info)
        except OSError:
            self.failed = True
            _reject()

    def replace(self, source, target, *, overwrite=True):
        source = self._path(source)
        target = self._path(target, missing=True)
        if target.exists():
            self.failed = True
            _reject()
        identity = self._owned.get(source)
        try:
            info = source.lstat()
            if identity != (info.st_dev, info.st_ino):
                raise OSError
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
        except OSError:
            self.failed = True
            _reject()

    def remove_owned(self, value):
        path = Path(value).absolute()
        identity = self._owned.get(path)
        if identity is None:
            return
        try:
            info = path.lstat()
            if (info.st_dev, info.st_ino) == identity and info.st_nlink == 1:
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

    def write(self, data):
        try:
            self.owner.checkpoint()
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
                self.owner.checkpoint()
                chunk = view[offset:offset + 64 * 1024]
                count = self.raw.write(chunk)
                if type(count) is not int or not 0 < count <= chunk.nbytes:
                    self.owner.failed = True
                    _reject()
                offset += count
            self.raw.flush()
            self.owner.checkpoint()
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
        self.owner.checkpoint()
        if self.closed:
            self.owner.failed = True
            _reject()
        try:
            self.raw.flush()
        except Exception:
            self.owner.failed = True
            _reject()
        self.owner.checkpoint()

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
                        budget: _ImageBudget | None = None) -> bytes | None:
    if not _safe_image_url(url):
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
        from PIL import Image
        with Image.open(io.BytesIO(payload)) as image:
            if str(getattr(image, "format", "") or "").lower() not in _COMMENT_IMAGE_FORMATS:
                if budget is not None:
                    budget.release(reservation)
                return None
            if image.width <= 0 or image.height <= 0 \
                    or image.width * image.height > _MAX_COMMENT_IMAGE_PIXELS:
                if budget is not None:
                    budget.release(reservation)
                return None
            if budget is not None:
                budget.settle(reservation, len(payload))
                budget.add_pixels(image.width * image.height)
            image.load()
        return payload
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
        payload = _read_comment_image(
            url, platform=_platform(be), output=output, budget=budget)
        if payload is None:
            return None
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(payload)) as source:
            return ImageOps.exif_transpose(source).convert("RGB").copy()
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
        if type(comments) is not list:
            raise PrivacyError("评论文本导出格式或资源限制校验失败")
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


def _png_preflight(be, comments, meta) -> int:
    """Bound all PNG text and image references before the first network call."""
    if (type(comments) not in (list, tuple)
            or len(comments) > _MAX_COMMENT_ITEMS or type(meta) is not dict):
        _reject()
    text_bytes = 0
    image_count = 0

    def text(value, limit):
        nonlocal text_bytes
        if value is None:
            value = ""
        if type(value) is not str or len(value) > limit:
            _reject()
        clean = clean_text(value)
        text_bytes += len(clean.encode("utf-8"))
        if text_bytes > MAX_TEXT_BYTES:
            _reject()
        return clean

    platform = text(str(meta.get("platform") or ""), 4096)
    desc = text(str(meta.get("video_desc") or "未知")[:60], 4096)
    filter_desc = text(str(meta.get("filter_desc") or ""), 4096)
    title = f"{platform}评论区" if platform else "评论区"
    subtitle = f"视频：{desc} · 共导出 {len(comments)} 条评论"
    if filter_desc:
        subtitle += f" · 筛选：{filter_desc}"
    text(title, 4096)
    text(subtitle, 16384)

    for comment in comments:
        text(be.comment_user(comment), 1024)
        text(be.comment_text(comment), 16384)
        text(be.comment_extra(comment), 4096)
        try:
            urls = list(be.image_urls(comment) or [])
        except Exception:
            _reject()
        image_count += len(urls)
        avatar = be.avatar_url(comment)
        if avatar:
            image_count += 1
        if image_count > _MAX_COMMENT_IMAGES:
            _reject()
        for url in [*urls, avatar] if avatar else urls:
            if type(url) is not str or len(url) > MAX_TEXT_BYTES:
                _reject()
    return image_count


def save_raw(be, comments: list, out_dir: Path, progress=None,
             task_event=None, threads: int = 4, *, output=None) -> dict:
    """保存原始数据：comments.json / comments.txt / images/。返回统计。

    评论图片并发下载（threads 控制并发数）；task_event 可选 → 下载浮窗
    进度（plan/start/done 协议，与 DownloadPanel 一致，任意线程可调）。
    """
    cap = output or _LegacyCapability(Path(out_dir).absolute().parent)
    raw_json, lines, planned = _raw_text_data(be, comments)
    out_dir = Path(out_dir).absolute()
    cap.mkdir(out_dir)
    stage = cap.mkdir_exclusive(out_dir / (".comments-" + secrets.token_hex(8)))
    image_dir = stage / "images"
    cap.mkdir(image_dir)
    jobs = [(url, image_dir / name) for url, name in planned]
    n_img = len(jobs)
    budget = _ImageBudget(n_img)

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
        _evt("plan", "parallel", n_img, max(1, min(int(threads or 1), 8)))
        worker_count = max(1, min(int(threads or 1), 8))
        if jobs and worker_count > 1:
            with ThreadPoolExecutor(max_workers=min(worker_count, len(jobs))) as ex:
                results = [future.result() for future in
                           [ex.submit(_fetch, job) for job in jobs]]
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
        cap.mkdir(out_dir / "images")
        targets = [(stage / "comments.json", out_dir / "comments.json"),
                   (stage / "comments.txt", out_dir / "comments.txt")]
        targets.extend((path, out_dir / "images" / path.name)
                       for path, payload in results if payload is not None)
        for source, target in targets:
            if target.exists():
                _reject()
            cap.replace(source, target, overwrite=False)
        cap.remove_tree_owned(stage)
        return {"comments": len(comments), "images": n_img, "downloaded": n_dl}
    except BaseException:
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
    cap = output or _LegacyCapability(Path(out_path).absolute().parent)
    cap.checkpoint()
    image_count = _png_preflight(be, comments, meta)
    budget = _ImageBudget(image_count)
    owned_images = []
    try:
        items = []
        for idx, c in enumerate(comments):
            cap.checkpoint()
            try:
                urls = list(be.image_urls(c) or [])[:9]
            except Exception:
                _reject()
            images = []
            for url in urls:
                image = _http_img(be, url, cap, budget)
                if image is not None:
                    images.append(image)
                    owned_images.append(image)
            avatar = _http_img(be, be.avatar_url(c), cap, budget)
            if avatar is not None:
                owned_images.append(avatar)
            items.append({
                "avatar": avatar,
                "user": clean_text(be.comment_user(c)),
                "likes": be.comment_likes(c),
                "text": clean_text(be.comment_text(c)),
                "extra": clean_text(be.comment_extra(c)),
                "images": images,
            })
            if progress and (idx + 1) % 5 == 0:
                progress(f"渲染 {idx + 1}/{len(comments)}", idx + 1, len(comments))

        platform = clean_text(str(meta.get("platform") or ""))
        title = f"{platform}评论区" if platform else "评论区"
        desc = clean_text(str(meta.get("video_desc") or "未知"))[:60]
        subtitle = f"视频：{desc} · 共导出 {len(comments)} 条评论"
        if meta.get("filter_desc"):
            subtitle += f" · 筛选：{clean_text(str(meta['filter_desc']))}"

        cap.mkdir(Path(out_path).absolute().parent)
        path = image_render.render_comment_feed(
            title, subtitle, items, out_path, source=title, output=cap)
        if progress:
            progress("导出完成", 1, 1)
        return Path(path)
    finally:
        for image in owned_images:
            try:
                image.close()
            except Exception:
                pass
