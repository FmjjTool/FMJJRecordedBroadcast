# -*- coding: utf-8 -*-
"""录制文件修复用例（Qt-free；Web 输出能力未就绪时明确拒绝执行）。

FLV 复用既有 tag 修复器；TS 由 FFmpeg 丢弃损坏包、补生成时间戳并流复制重封装。
这不恢复已经丢失的画面或声音。源文件只读，结果使用同格式的新文件，不覆盖既有文件。
本模块不读取账号、凭据或录制配置。FFmpeg 查找复用全局依赖定位入口。
"""

from __future__ import annotations

import os
from pathlib import Path
from contextlib import nullcontext
import time


_MAX_REPAIR_SECONDS = 1800
_MAX_INPUT_BYTES = 64 * 1024 ** 3
_MAX_OUTPUT_BYTES = 32 * 1024 ** 3


class _RepairFailure(ValueError):
    """Only fixed, presentation-safe repair failures cross the result boundary."""


class _RepairStopped(BaseException):
    """穿过既有 FLV 进度回调的 Exception 兜底，及时关闭文件并交还用例收尾。"""

    def __init__(self, cancelled):
        self.cancelled = cancelled


def _is_cancelled(cancel):
    if cancel is None:
        return False
    return bool(cancel.is_set() if hasattr(cancel, "is_set") else cancel())


def _notify(callback, value, *, strict=False):
    try:
        if callback:
            callback(float(value))
    except Exception:
        if strict:
            raise
        pass  # 显示层的进度更新不能破坏已经完成的修复。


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


def _repair_ts(source, sink, checkpoint):
    from .utils import find_ffmpeg_exe
    from .media_stream_input import media_input
    from .media_stream_process import spawn_media_stream

    exe = find_ffmpeg_exe()
    if not exe:
        raise FileNotFoundError("未找到 FFmpeg，请在全局设置中检查依赖")
    checkpoint()
    with media_input(str(source), timeout=_MAX_REPAIR_SECONDS,
                     cancel=lambda: (checkpoint(), False)[1]) as transport:
        # Keep the parser fixed to MPEG-TS and retain the transport's local-only
        # protocol/format whitelist; FFmpeg never receives arbitrary input URLs.
        input_args = list(transport.input_args)
        input_args[input_args.index("-i"):input_args.index("-i")] = ["-f", "mpegts"]
        args = [exe, "-hide_banner", "-loglevel", "error", "-nostdin",
                "-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err",
                *input_args, "-map", "0:v?", "-map", "0:a?", "-c", "copy",
                "-avoid_negative_ts", "make_zero", "-protocol_whitelist", "pipe",
                "-f", "mpegts", "pipe:1"]
        process = None
        try:
            checkpoint()
            process = spawn_media_stream(args, timeout=_MAX_REPAIR_SECONDS,
                                         max_stderr_bytes=1024 * 1024)
            transport.bind(process)
            total = 0
            exited_without_eof = None
            while True:
                checkpoint()
                block = _pipe_block(process.stdout)
                checkpoint()
                if block is None:
                    if process.poll() is not None:
                        # Exit is not drained EOF: reject a retained descendant
                        # pipe or a child which exits without closing its writer.
                        if exited_without_eof is None:
                            exited_without_eof = time.monotonic()
                        elif time.monotonic() - exited_without_eof > 0.25:
                            raise OSError("修复程序输出管道未关闭")
                    time.sleep(0.05)
                    continue
                if not block:
                    while process.poll() is None:
                        checkpoint()
                        time.sleep(0.05)
                    break
                sink.write(block)
                total += len(block)
                checkpoint()
            code = process.wait(timeout=2)
            checkpoint()
            if code != 0 or not total:
                raise _RepairFailure("未能修复有效音视频流，请确认录制已结束且文件含有可读取的音视频")
        finally:
            # The owner closes only this invocation's process tree, stderr
            # drainer, watchdog, pipes and executable pin. Uncertain close is
            # sticky in that boundary and can never become a successful repair.
            if process is not None and process.close() is not True:
                raise OSError("修复程序收尾失败")


def repair_recording(src, dst=None, on_progress=None, cancel=None, *, output=None):
    """修复 .flv / .ts，返回 ``ok/out/error/cancelled/format`` 与 FLV 原统计。

    ``dst`` 省略时输出为同目录的 ``原名_修复.原扩展名``，重名返回错误。
    源文件全程持有原生只读固定，结果由原生独占句柄直接创建，单文件最大
    32 GiB、单次最长 30 分钟；失败/取消保留本次部分结果，不按路径回滚删除。
    ``cancel`` 接收 threading.Event 或无参数布尔回调，读写块至多 64 KiB。
    Web 的输出能力尚不能组合原生句柄与 Job 写前额度，在媒体读取或创建
    结果前明确拒绝；不回落到旧的路径写入链。
    """
    if output is not None:
        from .export_output import ExportOutputs

        if not isinstance(output, ExportOutputs):
            raise ValueError("修复资源保护不可用，请重新创建任务")
    result = {"ok": False, "out": "", "error": "", "cancelled": False, "format": ""}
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
        if output is not None:
            raise ValueError("Web 录制修复的原生输出与任务额度保护暂不可用，请使用桌面修复")
        from archive_safety import archive_input
        from .recording_stream_output import RecordingOutput

        # Do not resolve away links before the native boundary examines them.
        source = Path(src).expanduser().absolute()
        suffix = source.suffix.lower()
        result["format"] = suffix.lstrip(".")
        if suffix not in (".flv", ".ts"):
            raise _RepairFailure("请选择 FLV 或 TS 录制文件")
        destination = Path(dst).expanduser().absolute() if dst else source.with_name(source.stem + "_修复" + suffix)
        result["out"] = str(destination)
        if os.path.normcase(str(source)) == os.path.normcase(str(destination)):
            raise _RepairFailure("输出文件不能覆盖源文件，请选择其他文件名")
        if destination.suffix.lower() != suffix:
            raise _RepairFailure("修复输出须与源文件格式相同")

        with archive_input(source, _MAX_INPUT_BYTES):
            checkpoint()
            _notify(on_progress, 0.0, strict=True)
            checkpoint()
            native_sink = RecordingOutput(destination,
                max_file_bytes=_MAX_OUTPUT_BYTES, max_total_bytes=_MAX_OUTPUT_BYTES,
                max_segments=1, timeout=_MAX_REPAIR_SECONDS).open()
            try:
                class CheckedSink:
                    def write(self, data):
                        view = memoryview(data).cast("B")
                        total = len(view)
                        while view:
                            checkpoint()
                            block = bytes(view[:64 * 1024])
                            count = native_sink.write(block)
                            if type(count) is not int or count != len(block):
                                raise OSError("修复结果写入失败")
                            view = view[len(block):]
                            checkpoint()
                        return total

                sink = CheckedSink()
                if suffix == ".flv":
                    from .flv_repair import repair_flv

                    def progress(value):
                        checkpoint()
                        # Only this use case emits 1.0, after every owner closed.
                        _notify(on_progress, min(0.99, max(0.0, float(value))), strict=True)
                        checkpoint()

                    stats = repair_flv(str(source), str(destination), on_progress=progress,
                                       checkpoint=checkpoint,
                                       open_output=lambda _: nullcontext(sink))
                    if stats.get("ok") is not True:
                        raise _RepairFailure("没有可修复的 FLV 数据，请检查源文件")
                    result.update({key: value for key, value in stats.items()
                                   if key not in ("ok", "out", "error")})
                else:
                    _repair_ts(source, sink, checkpoint)
                checkpoint()
                native_sink.flush()
                checkpoint()
            finally:
                if native_sink.close() is not True:
                    raise OSError("修复结果未能完整收尾")
            checkpoint()
        checkpoint()
        result["ok"] = True
        _notify(on_progress, 1.0)
    except _RepairStopped as stopped:
        result["cancelled"] = stopped.cancelled
        result["error"] = "已取消修复" if stopped.cancelled else "修复超过 30 分钟，请缩短文件后重试"
    except Exception as error:
        if output is not None:
            raise  # Preserve the Job's quota/cancellation exception identity.
        if isinstance(error, FileExistsError):
            result["error"] = "输出文件已存在，请选择其他文件名"
        elif isinstance(error, FileNotFoundError):
            result["error"] = "找不到源文件或 FFmpeg，请检查文件与全局设置中的依赖"
        elif isinstance(error, _RepairFailure):
            result["error"] = str(error)
        elif isinstance(error, PermissionError):
            result["error"] = "无法读写文件，请检查文件占用与输出目录权限"
        elif isinstance(error, OSError):
            result["error"] = "修复文件失败，请检查文件占用、输出目录权限与磁盘空间"
        else:
            result["error"] = "修复失败，请检查录制文件后重试"
    return result
