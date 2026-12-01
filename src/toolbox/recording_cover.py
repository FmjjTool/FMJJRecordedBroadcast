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
import uuid
import ctypes
import errno
import ntpath
from pathlib import Path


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

    code 只暴露固定结果类别，不保存 URL 或底层异常文本。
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
                guard.close()
        except Exception:
            self._finish("internal")
        finally:
            if temp_path:
                _unlink_owned(temp_path)
            self._release_slot()
            self._complete()


def submit_cover(url, outdir, base, *, platform, publication_lock,
                 is_current, on_result=None):
    """提交一个有界封面任务；繁忙或线程创建失败时返回 None。"""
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
        old_truncated = getattr(ImageFile, "LOAD_TRUNCATED_IMAGES", False)
        ImageFile.LOAD_TRUNCATED_IMAGES = False
        try:
            with Image.open(io.BytesIO(raw)) as probe:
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
            with Image.open(io.BytesIO(raw)) as image:
                width, height = image.size
                if (width < 1 or height < 1 or width > MAX_IMAGE_SIDE
                        or height > MAX_IMAGE_SIDE or width * height > MAX_IMAGE_PIXELS):
                    return None
                image.load()
                if int(getattr(image, "n_frames", 1) or 1) != 1:
                    return None
                if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
                    rgba = image.convert("RGBA")
                    background = Image.new("RGB", rgba.size, (255, 255, 255))
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    image = background
                else:
                    image = image.convert("RGB")
                out = io.BytesIO()
                image.save(out, format="JPEG", quality=90, optimize=True)
                value = out.getvalue()
                return value if 0 < len(value) <= MAX_COVER_BYTES else None
        except Exception:
            return None
        finally:
            ImageFile.LOAD_TRUNCATED_IMAGES = old_truncated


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
    try:
        raw_path = os.fspath(path)
        if not os.path.isabs(raw_path):
            return None
        absolute = os.path.abspath(raw_path)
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


class _DirectoryGuard:
    """Pin every directory component while a temp file is staged/published.

    POSIX uses directory descriptors and relative no-follow operations. Windows
    holds each component without FILE_SHARE_DELETE and checks the opened handle
    itself for reparse attributes, preventing rename/junction replacement while
    the path-based create/link calls are in progress. Failure is fail-closed.
    """

    def __init__(self, path):
        self.path = os.path.abspath(os.fspath(path))
        self._handles = []
        self._fd = None

    def open(self):
        try:
            if os.name == "nt":
                return self._open_windows()
            return self._open_posix()
        except Exception:
            self.close()
            return False

    def _open_windows(self):
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel32.CreateFileW
        create.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                           ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                           ctypes.c_void_p]
        create.restype = ctypes.c_void_p
        get_info = kernel32.GetFileInformationByHandleEx
        get_info.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        get_info.restype = ctypes.c_int
        drive, tail = ntpath.splitdrive(self.path)
        if not drive or not tail.startswith(("\\", "/")):
            return False
        current = drive + "\\"
        components = [p for p in tail.replace("/", "\\").split("\\") if p]
        if not components:
            components = []
        for component in components:
            current = ntpath.join(current, component)
            handle = create(current, 0x80, 0x1 | 0x2, None, 3, 0x02000000 | 0x00200000, None)
            if handle in (None, ctypes.c_void_p(-1).value):
                return False
            self._handles.append(handle)
            class _TAG_INFO(ctypes.Structure):
                _fields_ = [("attributes", ctypes.c_uint32), ("tag", ctypes.c_uint32)]
            info = _TAG_INFO()
            if not get_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                return False
            if info.attributes & 0x400 or not (info.attributes & 0x10):
                return False
        return bool(self._handles)

    def _open_posix(self):
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(os.path.sep, flags)
        self._handles.append(fd)
        current = os.path.sep
        for component in Path(self.path).parts[1:]:
            if component in ("", os.path.curdir):
                continue
            next_fd = os.open(component, flags, dir_fd=fd)
            self._handles.append(next_fd)
            fd = next_fd
            current = os.path.join(current, component)
        self._fd = fd
        return True

    def stage(self, data, base):
        return _stage_bytes(self.path, data, base, guard=self)

    def _leaf(self, path):
        if os.path.dirname(os.path.abspath(path)) != self.path:
            raise OSError(errno.EPERM, "outside guarded directory")
        return os.path.basename(path)

    def publish(self, temp_path, final_path):
        temp_leaf = self._leaf(temp_path)
        final_leaf = self._leaf(final_path)
        if self._fd is not None:
            os.link(temp_leaf, final_leaf, src_dir_fd=self._fd, dst_dir_fd=self._fd,
                    follow_symlinks=False)
            os.unlink(temp_leaf, dir_fd=self._fd)
            return True
        return _publish_no_clobber(temp_path, final_path)

    def unlink(self, path):
        try:
            leaf = self._leaf(path)
            if self._fd is not None:
                os.unlink(leaf, dir_fd=self._fd)
            else:
                os.unlink(path)
        except OSError:
            pass

    def close(self):
        handles, self._handles = self._handles, []
        self._fd = None
        if os.name == "nt":
            try:
                close = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle
                close.argtypes = [ctypes.c_void_p]
                close.restype = ctypes.c_int
                for handle in reversed(handles):
                    close(handle)
            except Exception:
                pass
        else:
            for fd in reversed(handles):
                try:
                    os.close(fd)
                except OSError:
                    pass


def _safe_base(base):
    if not isinstance(base, str) or not base or len(base) > 240:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in base):
        return False
    if "/" in base or chr(92) in base or ":" in base or base in {".", ".."}:
        return False
    if os.path.isabs(base) or Path(base).name != base:
        return False
    stem = base.rstrip(" .").split(".", 1)[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL"} or (len(stem) == 4 and stem[:3] in {"COM", "LPT"}
                                                       and stem[3].isdigit()):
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
    temp_path = os.path.join(outdir, ".%s.cover.%s.tmp" % (base, uuid.uuid4().hex))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = None
    try:
        if guard is not None and guard._fd is not None:
            fd = os.open(os.path.basename(temp_path), flags, 0o600, dir_fd=guard._fd)
        else:
            fd = os.open(temp_path, flags, 0o600)
        view = memoryview(data)
        while view:
            n = os.write(fd, view[:1024 * 1024])
            if n <= 0:
                raise OSError("short write")
            view = view[n:]
        os.fsync(fd)
        os.close(fd)
        fd = None
        return temp_path
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        _unlink_owned(temp_path, guard=guard)
        return None


def _publish_no_clobber(temp_path, final_path, guard=None):
    try:
        if guard is not None:
            return guard.publish(temp_path, final_path)
        os.link(temp_path, final_path)
    except FileExistsError:
        return False
    except OSError:
        if os.path.lexists(final_path):
            return False
        return False
    try:
        os.unlink(temp_path)
    except OSError:
        pass
    return True


def _unlink_owned(path, guard=None):
    if guard is not None:
        guard.unlink(path)
        return
    try:
        os.unlink(path)
    except OSError:
        pass

