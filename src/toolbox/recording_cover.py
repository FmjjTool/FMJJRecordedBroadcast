"""受控直播封面作业（Qt-free）。

封面 URL 来自平台公开接口，不能直接交给通用 HTTP 或文件写入路径。
本模块把下载、图片解码和最终发布隔离开来：下载层负责匿名 HTTPS 与网络
预算，本层负责图片边界、目录身份、取消竞态和原子不覆盖写入。
"""

from __future__ import annotations

import io
import os
import stat
import threading
import time
import warnings
from contextlib import ExitStack
from pathlib import Path

from toolbox.recording_cover_storage import WindowsDirectoryGuard as _DirectoryGuard


MAX_COVER_BYTES = 8 * 1024 * 1024
MAX_IMAGE_SIDE = 8192
MAX_IMAGE_PIXELS = 16 * 1024 * 1024
MAX_COVER_SECONDS = 15.0
_JOB_SLOTS = threading.BoundedSemaphore(2)
_PIL_LOCK = threading.RLock()

_OK_CODES = {"saved", "exists", "cancelled"}
_ERROR_CODES = {
    "url", "dns", "busy", "timeout", "cancelled", "transport", "headers",
    "size", "image", "path", "write", "dependency", "internal",
}


class CoverJob:
    """一个不阻塞录制的封面任务。

    code 只暴露固定结果类别；完成后清空 URL，不保留底层异常文本。
    publication_lock 必须覆盖 is_current 检查与最终发布，以消除
    停止录制和迟到封面之间的 check-then-act 窗口。
    """

    def __init__(self, url, outdir, base, *, platform, publication_lock,
                 is_current, on_result=None):
        self.url = url
        self.outdir = outdir
        self.base = base
        self.platform = platform
        self.publication_lock = publication_lock
        self.is_current = is_current
        self.on_result = on_result
        self.cancelled_event = threading.Event()
        self.done = threading.Event()
        self.code = None
        self.path = ""
        self._started = False
        self._slot_held = False
        self._thread = None

    def cancelled(self):
        return self.cancelled_event.is_set()

    def cancel(self):
        with self.publication_lock:
            self.cancelled_event.set()
        return True

    def start(self):
        if not _JOB_SLOTS.acquire(blocking=False):
            self._finish("busy")
            self._complete()
            return False
        self._slot_held = True
        try:
            self._thread = threading.Thread(target=self._run, daemon=True,
                                            name="recording-cover")
            self._started = True
            self._thread.start()
            return True
        except Exception:
            self._started = False
            self._release_slot()
            self._finish("internal")
            self._complete()
            return False

    def _release_slot(self):
        if self._slot_held:
            self._slot_held = False
            try:
                _JOB_SLOTS.release()
            except Exception:
                pass

    def _finish(self, code, path=""):
        if code not in _ERROR_CODES and code not in _OK_CODES:
            code = "internal"
        self.code = code
        self.path = path if code == "saved" else ""

    def _complete(self):
        self.url = ""
        self.done.set()
        callback = self.on_result
        if callback is not None:
            try:
                callback(self)
            except Exception:
                pass

    def _run(self):
        deadline = time.monotonic() + MAX_COVER_SECONDS
        temp_path = None
        try:
            if self.cancelled():
                self._finish("cancelled")
                return
            outdir, final_path, identity = _prepare_destination(self.outdir, self.base)
            if outdir is None:
                self._finish("path")
                return
            if os.path.lexists(final_path):
                self._finish("exists")
                return
            if self.cancelled():
                self._finish("cancelled")
                return

            try:
                from toolbox.recording_cover_http import CoverHTTPError, fetch_cover
            except ImportError:
                self._finish("dependency")
                return
            except Exception:
                self._finish("transport")
                return
            try:
                raw = fetch_cover(self.url, platform=self.platform,
                                  cancelled=self.cancelled, deadline=deadline)
            except CoverHTTPError as exc:
                self._finish(_map_http_code(getattr(exc, "code", "transport")))
                return
            except ImportError:
                self._finish("dependency")
                return
            except Exception:
                self._finish("transport")
                return
            if self.cancelled():
                self._finish("cancelled")
                return
            if not isinstance(raw, (bytes, bytearray)) or len(raw) == 0:
                self._finish("size")
                return
            if len(raw) > MAX_COVER_BYTES:
                self._finish("size")
                return
            try:
                encoded = _normalise_image(bytes(raw))
            except ImportError:
                self._finish("dependency")
                return
            if encoded is None:
                self._finish("image")
                return
            if self.cancelled():
                self._finish("cancelled")
                return
            if time.monotonic() >= deadline:
                self._finish("timeout")
                return

            if not _same_directory(outdir, identity):
                self._finish("path")
                return
            guard = _DirectoryGuard(outdir)
            if not guard.open():
                self._finish("path")
                return
            try:
                if not _same_directory(outdir, identity):
                    self._finish("path")
                    return
                temp_path = _stage_bytes(outdir, encoded, self.base, guard=guard)
                if temp_path is None:
                    self._finish("write")
                    return

                with self.publication_lock:
                    if self.cancelled():
                        self._finish("cancelled")
                        return
                    if time.monotonic() >= deadline:
                        self._finish("timeout")
                        return
                    if not _same_directory(outdir, identity):
                        self._finish("path")
                        return
                    try:
                        current = bool(self.is_current())
                    except Exception:
                        current = False
                    if not current:
                        self._finish("cancelled")
                        return
                    if os.path.lexists(final_path):
                        self._finish("exists")
                        return
                    # 目录/任务检查本身也消耗预算；最后一次观察紧邻发布。
                    if self.cancelled():
                        self._finish("cancelled")
                        return
                    if time.monotonic() >= deadline:
                        self._finish("timeout")
                        return
                    if not _publish_no_clobber(temp_path, final_path, guard=guard):
                        if os.path.lexists(final_path):
                            self._finish("exists")
                        else:
                            self._finish("write")
                        return
                    temp_path = None
                    self._finish("saved", final_path)
            finally:
                if temp_path:
                    _unlink_owned(temp_path, guard=guard)
                    temp_path = None
                if not guard.close():
                    self._finish("write")
        except Exception:
            self._finish("internal")
        finally:
            self._release_slot()
            self._complete()


def submit_cover(url, outdir, base, *, platform, publication_lock,
                 is_current, on_result=None):
    """始终返回 CoverJob；繁忙或线程创建失败时返回已完成的失败作业。"""
    job = CoverJob(url, outdir, base, platform=platform,
                   publication_lock=publication_lock, is_current=is_current,
                   on_result=on_result)
    job.start()
    return job


def _map_http_code(code):
    return code if code in {"url", "dns", "busy", "timeout", "cancelled",
                            "transport", "headers", "size"} else "transport"


def _normalise_image(raw):
    try:
        from PIL import Image
        from PIL import ImageFile
    except ImportError:
        raise
    except Exception:
        return None
    with _PIL_LOCK:
        # 不能临时改进程全局解码策略：其它图片线程不受本模块的锁保护。
        if getattr(ImageFile, "LOAD_TRUNCATED_IMAGES", False):
            return None
        try:
            with ExitStack() as stack, warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                probe_buffer = stack.enter_context(io.BytesIO(raw))
                probe = stack.enter_context(Image.open(probe_buffer))
                fmt = str(getattr(probe, "format", "") or "").upper()
                if fmt not in {"JPEG", "PNG", "WEBP"}:
                    return None
                frames = int(getattr(probe, "n_frames", 1) or 1)
                if frames != 1:
                    return None
                width, height = probe.size
                if (width < 1 or height < 1 or width > MAX_IMAGE_SIDE
                        or height > MAX_IMAGE_SIDE or width * height > MAX_IMAGE_PIXELS):
                    return None
                probe.verify()
                image_buffer = stack.enter_context(io.BytesIO(raw))
                image = stack.enter_context(Image.open(image_buffer))
                width, height = image.size
                if (width < 1 or height < 1 or width > MAX_IMAGE_SIDE
                        or height > MAX_IMAGE_SIDE or width * height > MAX_IMAGE_PIXELS):
                    return None
                image.load()
                if getattr(ImageFile, "LOAD_TRUNCATED_IMAGES", False):
                    return None
                if int(getattr(image, "n_frames", 1) or 1) != 1:
                    return None
                if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
                    rgba = stack.enter_context(image.convert("RGBA"))
                    converted = stack.enter_context(Image.new("RGB", rgba.size, (255, 255, 255)))
                    mask = stack.enter_context(rgba.getchannel("A"))
                    converted.paste(rgba, mask=mask)
                else:
                    converted = stack.enter_context(image.convert("RGB"))
                out = stack.enter_context(io.BytesIO())
                converted.save(out, format="JPEG", quality=90, optimize=True)
                value = out.getvalue()
                return value if 0 < len(value) <= MAX_COVER_BYTES else None
        except Exception:
            return None


def _is_reparse(st):
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & 0x400)


def _existing_path_is_safe(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return not stat.S_ISLNK(st.st_mode) and not _is_reparse(st)


def _safe_directory(path):
    if os.name != "nt":
        return None
    try:
        raw_path = os.fspath(path)
        absolute = _DirectoryGuard(raw_path).path
        if not absolute:
            return None
    except (TypeError, ValueError, OSError):
        return None
    if not os.path.isabs(absolute) or not os.path.isdir(absolute):
        return None
    drive, _ = os.path.splitdrive(absolute)
    current = drive + os.sep if drive else os.sep
    tail = os.path.relpath(absolute, current)
    pieces = [] if tail == os.curdir else [p for p in Path(tail).parts if p not in ("", os.curdir)]
    for piece in pieces:
        current = os.path.join(current, piece)
        if not _existing_path_is_safe(current):
            return None
    try:
        st = os.stat(absolute)
        identity = (getattr(st, "st_dev", 0), getattr(st, "st_ino", 0))
    except OSError:
        return None
    return absolute, identity


def _safe_base(base):
    if not isinstance(base, str) or not base or len(base) > 240:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in base):
        return False
    if any(ch in base for ch in '<>"|?*:/\\') or base.endswith((" ", ".")):
        return False
    if os.path.isabs(base) or Path(base).name != base:
        return False
    stem = base.split(".", 1)[0].rstrip(" " ).upper()
    if stem in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} or (
            len(stem) == 4 and stem[:3] in {"COM", "LPT"}
            and stem[3] in "123456789¹²³"):
        return False
    try:
        if len((base + "_封面.jpg").encode("utf-16-le")) // 2 > 255:
            return False
    except UnicodeEncodeError:
        return False
    return True


def _prepare_destination(outdir, base):
    safe = _safe_directory(outdir)
    if safe is None or not _safe_base(base):
        return None, None, None
    absolute, identity = safe
    final_path = os.path.join(absolute, base + "_封面.jpg")
    return absolute, final_path, identity


def _same_directory(outdir, identity):
    safe = _safe_directory(outdir)
    if safe is None:
        return False
    return safe[1] == identity


def _stage_bytes(outdir, data, base, guard=None):
    # No path-based fallback: only the pinned native directory may write.
    if guard is None or os.path.normcase(guard.path) != os.path.normcase(outdir):
        return None
    return guard.stage(data, base)


def _publish_no_clobber(temp_path, final_path, guard=None):
    if guard is None:
        return False
    try:
        return guard.publish(temp_path, final_path)
    except OSError:
        return False


def _unlink_owned(path, guard=None):
    if guard is not None:
        guard.unlink(path)
