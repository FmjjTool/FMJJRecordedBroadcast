# -*- coding: utf-8 -*-
"""抖音直播视频引擎：FFmpeg 拉流解码预览 / 直播录制 / 时长探测。

- VideoStreamPlayer: ffmpeg 子进程解码为 rawvideo rgb24 帧流（stdout 管道），
  固定画布（scale+pad 16:9）保证帧大小确定；后台读帧线程 + 主线程定时渲染，
  支持直播 / 本地文件、seek、倍速、播放位置推算。
"""

import math
import subprocess
import threading
import time
from contextlib import ExitStack
from urllib.parse import urlsplit

from .utils import find_ffmpeg_exe
from .media_runtime import media_process_environment
from .media_stream_process import pinned_media_executable, spawn_media_stream
from .media_stream_input import MediaInputError, media_input
from .subprocess_guard import ProcessError, run as run_process

_ffmpeg_path = [""]
_ffmpeg_https = [False]


def _is_full_ffmpeg(exe):
    """完整版判定：rawvideo 封装 + https 协议。

    只探测当前已选工具；能力不足不能改选其它来源。
    """
    try:
        with pinned_media_executable(exe) as executable:
            r = run_process([executable, "-hide_banner", "-muxers"],
                            capture_output=True, timeout=8, max_output_bytes=1024 * 1024,
                            env=media_process_environment())
            if r.returncode != 0 or b"rawvideo" not in r.stdout.split():
                return False
            r = run_process([executable, "-hide_banner", "-protocols"],
                            capture_output=True, timeout=8, max_output_bytes=1024 * 1024,
                            env=media_process_environment())
            return r.returncode == 0 and b"https" in r.stdout.split()
    except Exception:
        return False


_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")




def _input_headers(source):
    if not isinstance(source, str) or not source.lower().startswith(('http://', 'https://')):
        return {}
    try:
        host = (urlsplit(source).hostname or '').lower()
    except Exception:
        raise ProcessError('input') from None
    result = {'User-Agent': _UA}
    if any(host == suffix or host.endswith('.' + suffix)
           for suffix in ('bilivideo.com', 'bilivideo.cn')):
        result['Referer'] = 'https://live.bilibili.com/'
    elif any(host == suffix or host.endswith('.' + suffix) for suffix in
             ('douyin.com', 'douyincdn.com', 'douyinvod.com', 'bytefcdn.com', 'bytecdn.cn', 'amemv.com')):
        result['Referer'] = 'https://live.douyin.com/'
    return result


def find_ffmpeg():
    """每次按权威定位器重新验证选定来源，不以缓存或硬编码路径降级。

    返回的工具即使不含网络能力仍可用于本地操作；直播调用方须核对能力。
    """
    _ffmpeg_path[0] = ""
    _ffmpeg_https[0] = False
    exe = find_ffmpeg_exe()
    if not exe:
        return None
    _ffmpeg_https[0] = _is_full_ffmpeg(exe)
    _ffmpeg_path[0] = exe
    return exe


_MAX_SECONDS = 86400
_MAX_MEDIA_BYTES = 128 * 1024 ** 3
_RETAINED = []


class _Session:
    def __init__(self):
        self.resources = ExitStack()
        self.inputs = ExitStack()
        self.proc = self.worker = None
        self.cancel = threading.Event()
        self.stop_requested = threading.Event()
        self.ready = threading.Event()
        self.done = threading.Event()
        self.lock = threading.RLock()
        self.latest = None
        self.frame_count = 0
        self.error = ''
        self.cleanup_ok = True
        self.notified = False
        self.output = None
        self.proc_closed = False
        self.input_ok = True

    def abort(self):
        self.cancel.set()
        if self.proc is not None:
            try:
                self.proc.terminate()
            except Exception:
                self.cleanup_ok = False
                self.error = 'cleanup'

    def close_process(self):
        if not self.proc_closed and self.proc is not None:
            try:
                self.cleanup_ok = self.proc.close() is True and self.cleanup_ok
            except Exception:
                self.cleanup_ok = False
            self.proc_closed = True
        return self.cleanup_ok

    def close_input(self):
        if self.cleanup_ok:
            try:
                self.inputs.close()
            except MediaInputError as error:
                self.input_ok = False
                self.error = 'input'
                if error.code == 'cleanup':
                    self.cleanup_ok = False
            except Exception:
                self.cleanup_ok = False
        return self.cleanup_ok and self.input_ok

    def close(self):
        """Only the consumer calls this, after all pipe I/O has stopped."""
        self.close_process()
        self.close_input()
        if self.cleanup_ok:
            try:
                self.resources.close()
            except Exception:
                self.cleanup_ok = False
        if not self.cleanup_ok:
            self.error = 'cleanup'
            if self not in _RETAINED:
                _RETAINED.append(self)
        return self.cleanup_ok


def _number(value, low, high):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not low <= value <= high):
        raise ProcessError('input')
    return float(value)


class VideoStreamPlayer:
    """Owned decoder; scheduled callbacks belong to one playback generation."""
    def __init__(self, on_frame=None, on_status=None, width=640, fps=15, schedule=None):
        self.on_frame, self.on_status = on_frame, on_status
        self.width, self.fps = width, fps
        self.height = width * 9 // 16 if type(width) is int else 0
        self._schedule = schedule or self._default_schedule
        self._control = threading.RLock()
        self._state = threading.RLock()
        self._session = self._proc = self._reader = None
        self._source = None
        self._is_live = True
        self._speed = 1.0
        self._blocked = False

    @staticmethod
    def _default_schedule(delay_ms, callback):
        timer = threading.Timer(delay_ms / 1000.0, callback)
        timer.daemon = True
        timer.start()

    def start(self, source, is_live=True, start_sec=0.0, speed=1.0):
        with self._control:
            if not self.stop() or self._blocked:
                self._emit_status('error', str(ProcessError('cleanup')))
                return False
            session = _Session()
            try:
                if (type(is_live) is not bool or type(self.width) is not int
                        or not 16 <= self.width <= 1920 or type(self.fps) is not int
                        or not 1 <= self.fps <= 60 or not 1 <= self.height <= 1080):
                    raise ProcessError('input')
                position = _number(start_sec, 0, 366 * _MAX_SECONDS)
                rate = _number(speed, 0.1, 16)
                source_input = session.inputs.enter_context(
                    media_input(source, headers=_input_headers(source),
                                timeout=_MAX_SECONDS, cancel=session.cancel.is_set))
                exe = find_ffmpeg()
                if not exe:
                    raise ProcessError('start')
                filters = []
                if rate != 1:
                    filters.append(f'setpts=PTS/{rate}')
                filters += [f'scale={self.width}:{self.height}:force_original_aspect_ratio=decrease',
                            f'pad={self.width}:{self.height}:(ow-iw)/2:(oh-ih)/2',
                            f'fps={self.fps}']
                args = [exe, '-hide_banner', '-loglevel', 'error', '-nostdin']
                if is_live:
                    args += ['-fflags', 'nobuffer', '-flags', 'low_delay',
                             '-probesize', '64k', '-analyzeduration', '0']
                else:
                    args += ['-ss', f'{position:.3f}']
                args += source_input.input_args + ['-vf', ','.join(filters), '-an', '-f',
                                       'rawvideo', '-pix_fmt', 'rgb24', '-']
                session.proc = spawn_media_stream(args, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, timeout=_MAX_SECONDS, max_stderr_bytes=1024 * 1024)
                source_input.bind(session.proc)
                session.width, session.height, session.fps = self.width, self.height, self.fps
                session.is_live = is_live
                session.worker = threading.Thread(target=self._read_frames,
                    args=(session,), daemon=True, name='video-preview-consumer')
                with self._state:
                    self._session, self._proc = session, session.proc
                    self._reader = session.worker
                    self._source, self._is_live = source, is_live
                    self._speed = rate
                session.worker.start()
            except Exception:
                session.abort()
                self._blocked |= not session.close()
                with self._state:
                    if self._session is session:
                        self._session = self._proc = self._reader = None
                self._emit_status('error', '视频输入或播放工具不可安全使用，已停止播放')
                return False
            self._emit_status('connecting', '正在获取直播流...' if is_live else '正在解码视频...')
            self._poll_status(session)
            return True

    def stop(self):
        with self._control:
            with self._state:
                session, self._session = self._session, None
                self._proc = self._reader = None
            if session is None:
                return not self._blocked
            session.abort()
            worker = session.worker
            if worker is not None and worker.ident is not None and worker is not threading.current_thread():
                worker.join(10)
            if not session.done.is_set() or not session.cleanup_ok:
                self._blocked = True
                if session not in _RETAINED:
                    _RETAINED.append(session)
                self._emit_status('error', str(ProcessError('cleanup')))
            return not self._blocked

    def is_running(self):
        with self._state:
            return self._session is not None and not self._session.done.is_set()

    def seek(self, sec):
        if self._source and not self._is_live:
            return self.start(self._source, is_live=False, start_sec=sec, speed=self._speed)
        return False


    def _read_frames(self, session):
        size = session.width * session.height * 3
        buffer = bytearray()
        next_frame = time.monotonic()
        try:
            while not session.cancel.is_set():
                chunk = session.proc.stdout.read(size - len(buffer))
                if not chunk:
                    if buffer:
                        raise ProcessError('pipe')
                    break
                buffer.extend(chunk)
                if len(buffer) == size:
                    with session.lock:
                        session.latest = (session.width, session.height, bytes(buffer))
                    buffer.clear()
                    if not session.is_live:
                        next_frame += 1 / session.fps
                        session.cancel.wait(max(0, next_frame - time.monotonic()))
            if not session.cancel.is_set() and session.proc.wait(timeout=3) != 0:
                raise ProcessError('exit')
        except Exception as error:
            session.error = error.reason if isinstance(error, ProcessError) else 'pipe'
        finally:
            if session.cancel.is_set() or session.error:
                session.abort()
            session.close()
            session.done.set()

    def _poll_status(self, session=None):
        with self._control, self._state:
            session = session or self._session
            if session is None or session is not self._session or session.cancel.is_set():
                return
            with session.lock:
                frame, session.latest = session.latest, None
            if frame is not None and self.on_frame:
                try:
                    self.on_frame(*frame)
                    session.frame_count += 1
                except Exception:
                    session.abort()
                    self._emit_status('error', '视频帧显示失败，已停止播放')
                    return
            if session is not self._session or session.cancel.is_set():
                return
            if session.done.is_set():
                self._proc = None
                self._blocked |= not session.cleanup_ok
                if not session.notified:
                    session.notified = True
                    if session.error:
                        self._emit_status('error', str(ProcessError(session.error)))
                    else:
                        self._emit_status('stopped', '直播流中断' if self._is_live else '视频播放结束')
                return
            try:
                self._schedule(max(1, int(1000 / self.fps)), lambda: self._poll_status(session))
            except Exception:
                session.abort()
                self._emit_status('error', '视频调度失败，已停止播放')

    def _emit_status(self, state, detail):
        if self.on_status:
            try:
                self.on_status(state, detail)
            except Exception:
                pass
