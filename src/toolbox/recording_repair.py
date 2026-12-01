# -*- coding: utf-8 -*-
"""录制文件修复用例（Qt-free，桌面与 WebUI 共用）。

FLV 复用既有 tag 修复器；TS 由 FFmpeg 丢弃损坏包、补生成时间戳并流复制重封装。
这不恢复已经丢失的画面或声音。源文件只读，结果使用同格式的新文件，不覆盖既有文件。
本模块不读取账号、凭据或录制配置。FFmpeg 查找复用全局依赖定位入口。
"""

from __future__ import annotations

import os
from pathlib import Path
import secrets
import signal
import stat
import shutil
import subprocess
import tempfile
import time


_MAX_REPAIR_SECONDS = 1800


class _RepairStopped(BaseException):
    """穿过既有 FLV 进度回调的 Exception 兜底，及时关闭文件并交还用例收尾。"""

    def __init__(self, cancelled):
        self.cancelled = cancelled


def _is_cancelled(cancel):
    if cancel is None:
        return False
    return bool(cancel.is_set() if hasattr(cancel, "is_set") else cancel())


def _notify(callback, value, *, strict=False):
    if callback:
        try:
            callback(float(value))
        except Exception:
            if strict:
                raise
            pass  # 显示层的进度更新不能破坏已经完成的修复。


def _remove_created(path, identity):
    """Cleanup without deadlines, but never follow a replaced path or ancestor."""
    if identity is None:
        return
    try:
        for parent in path.parents:
            info = parent.lstat()
            if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & 0x400):
                return
        info = path.lstat()
        if (stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)
                and not getattr(info, "st_file_attributes", 0) & 0x400
                and (info.st_dev, info.st_ino) == identity):
            path.unlink()
    except FileNotFoundError:
        pass


def _publish_new(temporary, destination, checkpoint):
    """优先硬链接原子发布；不支持硬链接的文件系统使用独占创建，永不覆盖。"""
    identity = None
    try:
        checkpoint()
        try:
            os.link(temporary, destination)
        except FileExistsError:
            raise
        except OSError:
            pass
        else:
            info = destination.lstat()
            identity = info.st_dev, info.st_ino
            checkpoint()
            return identity
        with open(destination, "xb", buffering=0) as output:
            info = os.fstat(output.fileno())
            identity = info.st_dev, info.st_ino
            with open(temporary, "rb") as source:
                while True:
                    checkpoint()
                    block = source.read(64 * 1024)
                    checkpoint()
                    if not block:
                        break
                    written = 0
                    while written < len(block):
                        checkpoint()
                        count = output.write(block[written:])
                        if type(count) is not int or not 0 < count <= len(block) - written:
                            raise OSError("修复结果写入失败")
                        written += count
                        checkpoint()
        return identity
    except BaseException:
        try:
            _remove_created(destination, identity)
        except OSError:
            pass
        raise


def _pipe_block(pipe):
    """Read at most 64 KiB already ready on our sole stdout pipe reader."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        import msvcrt

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        peek = kernel.PeekNamedPipe
        peek.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                         ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        peek.restype = wintypes.BOOL
        available = wintypes.DWORD()
        if not peek(msvcrt.get_osfhandle(pipe.fileno()), None, 0, None,
                    ctypes.byref(available), None):
            if ctypes.get_last_error() == 109:  # ERROR_BROKEN_PIPE: drained EOF
                return b""
            raise OSError("修复程序输出管道不可用")
        if not available.value:
            return None
        return os.read(pipe.fileno(), min(available.value, 64 * 1024))
    import select

    if not select.select([pipe], [], [], 0)[0]:
        return None
    return os.read(pipe.fileno(), 64 * 1024)


def _repair_ts(source, temporary, checkpoint, open_output=None):
    from .utils import find_ffmpeg_exe
    from .process_tree import assign_job, create_kill_job, terminate_job

    exe = find_ffmpeg_exe()
    if not exe or (not os.path.isfile(exe) and not shutil.which(exe)):
        raise FileNotFoundError("未找到 FFmpeg，请在全局设置中检查依赖")
    args = [exe, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err",
            "-protocol_whitelist", "file", "-f", "mpegts", "-i", str(source),
            "-map", "0:v?", "-map", "0:a?", "-c", "copy",
            "-avoid_negative_ts", "make_zero", "-protocol_whitelist", "pipe",
            "-f", "mpegts", "pipe:1"]
    kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0) | 4}
    job = process = None
    completed = False
    cleanup_ok = True
    try:
        checkpoint()
        if os.name == "nt":
            job = create_kill_job()
            if job is None:
                raise OSError("无法建立修复程序进程保护")
        else:
            kwargs = {"start_new_session": True}
        # Start suspended on Windows: assignment must precede any child work.
        process = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, cwd=str(source.parent),
            shell=False, close_fds=True, bufsize=0, **kwargs)
        if os.name == "nt":
            from .subprocess_guard import _resume_windows

            if not assign_job(job, process):
                raise OSError("无法建立修复程序进程保护")
            checkpoint()
            _resume_windows(process)
        with (open_output(temporary) if open_output else open(temporary, "wb")) as sink:
            total = 0
            exited_without_eof = None
            while True:
                checkpoint()
                block = _pipe_block(process.stdout)
                checkpoint()
                if block is None:
                    if process.poll() is not None:
                        # Exit status is not EOF: a final block can arrive
                        # between peek and poll. Require a real drained EOF;
                        # a descendant retaining the writer fails closed.
                        if exited_without_eof is None:
                            exited_without_eof = time.monotonic()
                        elif time.monotonic() - exited_without_eof > 0.25:
                            raise OSError("修复程序输出管道未关闭")
                    time.sleep(0.05)
                    continue
                if not block:
                    # A quiet process may close stdout and keep running.
                    while process.poll() is None:
                        checkpoint()
                        time.sleep(0.05)
                    break
                checkpoint()
                sink.write(block)
                total += len(block)
                checkpoint()
        code = process.wait(timeout=2)
        checkpoint()
        if code != 0 or not total:
            raise ValueError("未能修复有效音视频流，请确认录制已结束且文件含有可读取的音视频")
        completed = True
    finally:
        # Only this invocation's process/group/Job is ever stopped. No readers
        # or queue puts can remain blocked when cancellation reaches here.
        if job is not None:
            cleanup_ok = terminate_job(job)
        elif process is not None and os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                cleanup_ok = False
        if process is not None:
            try:
                if process.poll() is None:
                    process.kill()  # includes an unassigned suspended child
                process.wait(timeout=2)
            except Exception:
                cleanup_ok = False
            if process.stdout is not None:
                try:
                    process.stdout.close()
                except OSError:
                    cleanup_ok = False
        if completed and not cleanup_ok:
            raise OSError("修复程序收尾失败")


def repair_recording(src, dst=None, on_progress=None, cancel=None, *, output=None):
    """修复 .flv / .ts，返回 ``ok/out/error/cancelled/format`` 与 FLV 原统计。

    ``dst`` 省略时输出为同目录的 ``原名_修复.原扩展名``，重名返回错误。
    ``cancel`` 接收 threading.Event 或无参数的布尔回调；FLV 每轮、读写前后检查，
    TS 以最多 64 KiB 就绪管道块和 0.05 秒轮询检查。Web 的 ``output`` 能力
    贯穿同一个 Job 写前配额，缺失能力只允许桌面兼容调用使用原本的文件入口。
    单次处理上限 30 分钟；失败/取消清理本次临时输出，源文件与既有结果不受影响。
    """
    if output is not None:
        from .export_output import ExportOutputs

        if not isinstance(output, ExportOutputs):
            raise ValueError("修复资源保护不可用，请重新创建任务")
    result = {"ok": False, "out": "", "error": "", "cancelled": False, "format": ""}
    temporary = None
    destination = None
    temporary_identity = published_identity = None
    started = time.monotonic()

    def checkpoint():
        if output is not None:
            output.checkpoint()
        if _is_cancelled(cancel):
            raise _RepairStopped(True)
        if time.monotonic() - started >= _MAX_REPAIR_SECONDS:
            raise _RepairStopped(False)

    try:
        checkpoint()
        source = Path(src).expanduser().resolve(strict=True)
        suffix = source.suffix.lower()
        result["format"] = suffix.lstrip(".")
        if suffix not in (".flv", ".ts") or not source.is_file():
            raise ValueError("请选择 FLV 或 TS 录制文件")
        destination = Path(dst).expanduser().absolute() if dst else source.with_name(source.stem + "_修复" + suffix)
        result["out"] = str(destination)
        if source == destination.resolve():
            raise ValueError("输出文件不能覆盖源文件，请选择其他文件名")
        if destination.suffix.lower() != suffix:
            raise ValueError("修复输出须与源文件格式相同")
        if os.path.lexists(destination):
            raise FileExistsError("输出文件已存在，请选择其他文件名")
        if not destination.parent.is_dir():
            raise ValueError("输出目录不存在，请选择有效目录")
        checkpoint()
        _notify(on_progress, 0.0, strict=output is not None)
        if output is not None:
            destination = output.path(destination, missing=True)
            temporary = output.path(destination.with_name(
                ".recording-repair-" + secrets.token_hex(16) + suffix), missing=True)
        else:
            fd, name = tempfile.mkstemp(prefix=".recording-repair-", suffix=suffix, dir=destination.parent)
            info = os.fstat(fd)
            temporary_identity = info.st_dev, info.st_ino
            os.close(fd)
            temporary = Path(name)
        opener = None
        if output is not None:
            def opener(path):
                nonlocal temporary_identity
                sink = output.open(path)
                # ExportOutputs' writer records its verified creation identity;
                # a later pathname lstat must never claim a replacement file.
                temporary_identity = sink.identity
                return sink
        if suffix == ".flv":
            from .flv_repair import repair_flv

            def progress(value):
                checkpoint()
                _notify(on_progress, value, strict=output is not None)
                checkpoint()

            stats = repair_flv(str(source), str(temporary), on_progress=progress,
                               checkpoint=checkpoint, open_output=opener)
            if not stats.get("ok"):
                raise ValueError(stats.get("error") or "没有可修复的 FLV 数据，请检查源文件")
            result.update({key: value for key, value in stats.items() if key not in ("ok", "out", "error")})
        else:
            _repair_ts(source, temporary, checkpoint, opener)
        checkpoint()
        info = temporary.lstat()
        if (info.st_dev, info.st_ino) != temporary_identity:
            raise ValueError("修复临时结果校验失败")
        if output is not None:
            # Retain the claimed inode even if the capability's post-rename
            # checkpoint fails before its ownership bookkeeping can complete.
            published_identity = temporary_identity
            output.replace(temporary, destination, overwrite=False)
        else:
            published_identity = _publish_new(temporary, destination, checkpoint)
        checkpoint()
        _notify(on_progress, 1.0, strict=output is not None)
        checkpoint()
        result["ok"] = True
    except _RepairStopped as stopped:
        result["cancelled"] = stopped.cancelled
        result["error"] = "已取消修复" if stopped.cancelled else "修复超过 30 分钟，请缩短文件后重试"
    except Exception as error:
        if output is not None:
            raise  # Resource/checkpoint failures must retain their identity.
        if isinstance(error, FileExistsError):
            result["error"] = "输出文件已存在，请选择其他文件名"
        elif isinstance(error, FileNotFoundError):
            result["error"] = "找不到源文件或 FFmpeg，请检查文件与全局设置中的依赖"
        elif isinstance(error, (TypeError, ValueError)):
            result["error"] = str(error)
        elif isinstance(error, PermissionError):
            result["error"] = "无法读写文件，请检查文件占用与输出目录权限"
        elif isinstance(error, OSError):
            result["error"] = "修复文件失败，请检查文件占用、输出目录权限与磁盘空间"
        else:
            result["error"] = "修复失败，请检查录制文件后重试"
    finally:
        if temporary is not None:
            try:
                if output is not None:
                    output.remove_owned(temporary)
                else:
                    _remove_created(temporary, temporary_identity)
            except OSError:
                if result["ok"]:
                    result["ok"] = False
                    result["error"] = "无法清理本次临时结果，请检查输出目录"
        if not result["ok"] and destination is not None:
            try:
                if output is not None:
                    output.remove_owned(destination)
                _remove_created(destination, published_identity)
            except OSError:
                pass  # Never replace the original quota/cancellation failure.
    return result
