"""Qt-free owned ffplay previews for one live-record pane.

The use case owns its resolver thread, private media input and native process.
Event tokens let presentation discard queued events from a replaced or closed
preview. It never exposes platform errors, upstream addresses or child output.
"""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import subprocess
import threading
import time

from .media_runtime import verify_media_preview_executable
from .media_stream_input import MediaInputError, media_input
from .media_stream_process import spawn_media_stream
from .subprocess_guard import ProcessError
from .utils import find_ffmpeg_exe

_SECONDS = 86400
_JOIN_SECONDS = 15
_RETAINED = []
_PLATFORMS = frozenset({'douyin', 'bili', 'kuaishou', 'weibo', 'xiaohongshu', 'netease', 'cctv'})


class _LocalWorkerInput:
    """受控的本机投屏 worker HLS 输入（地址已由 cctv_cast 校验）。"""

    def __init__(self, url):
        self.input_args = ['-protocol_whitelist', 'http,tcp', '-i', url]

    def bind(self, owner):
        return None


class _PreviewSession:
    def __init__(self):
        self.token = object()
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.lock = threading.RLock()
        self.proc = self.worker = None
        self.preparation_deadline = time.monotonic() + 30
        self.inputs = ExitStack()
        self.cleanup_ok = True
        self.error = ''

    def terminate(self):
        self.cancel.set()
        with self.lock:
            if self.proc is not None:
                try:
                    self.proc.terminate()
                except Exception:
                    self.cleanup_ok = False


class LivePreview:
    """A single replaceable preview, with a permanent explicit close boundary."""
    def __init__(self, on_event=None):
        self.on_event = on_event
        self._control = threading.RLock()
        self._state = threading.RLock()
        self._session = None
        self._closed = self._blocked = False

    def has_pending_work(self):
        """预览还在准备、播放或等待释放时保留录制页面。"""
        with self._state:
            session = self._session
            return self._blocked or (session is not None and (
                not session.done.is_set() or session.cleanup_ok is not True))

    def is_current(self, token):
        with self._state:
            return (not self._closed and self._session is not None
                    and self._session.token is token)

    def _emit(self, session, level, message):
        if self.is_current(session.token) and not session.cancel.is_set() and self.on_event:
            try:
                self.on_event(session.token, level, message)
            except Exception:
                pass

    def start(self, platform, room, quality=''):
        with self._control:
            if (not isinstance(platform, str) or platform not in _PLATFORMS
                    or not isinstance(room, str)
                    or not 0 < len(room) <= 2048 or not isinstance(quality, str)
                    or len(quality) > 128
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in room + quality)):
                return False
            if self._closed or self._blocked or not self._stop_current():
                return False
            session = _PreviewSession()
            with self._state:
                self._session = session
            try:
                session.worker = threading.Thread(target=self._run,
                    args=(session, platform, room, quality), daemon=True, name='live-preview-owner')
                session.worker.start()
            except Exception:
                session.done.set()
                self._emit(session, 'error', '直播预览启动失败，请稍后重试')
                return False
            return True

    def _run(self, session, platform, room, quality):
        try:
            exe = find_ffmpeg_exe()
            if not exe:
                raise ProcessError('start')
            preview = verify_media_preview_executable(str(Path(exe).with_name('ffplay.exe')))
            if session.cancel.is_set():
                return
            if time.monotonic() >= session.preparation_deadline:
                raise ProcessError('timeout')
            from . import live_record
            info = live_record.fetch_info(platform, room, quality)
            if session.cancel.is_set():
                return
            if time.monotonic() >= session.preparation_deadline:
                raise ProcessError('timeout')
            if not isinstance(info, dict) or not isinstance(info.get('stream'), str):
                raise ProcessError('input')
            source = info['stream']
            if not source:
                self._emit(session, 'warn', '未开播或无法取得直播流，请稍后重试')
                return
            if platform == 'cctv':
                from .cctv_cast import service as cctv_cast
                if not cctv_cast.is_local_stream_url(source):
                    raise ProcessError('input')
                source_input = _LocalWorkerInput(source)
            else:
                headers = None
                if source.startswith(('http://', 'https://')):
                    headers = {'User-Agent': live_record.UA,
                               'Referer': live_record.PLATFORMS[platform]['referer']}
                source_input = session.inputs.enter_context(media_input(
                    source, headers=headers, timeout=_SECONDS, cancel=session.cancel.is_set))
            args = [preview, '-hide_banner', '-loglevel', 'error', '-nostats', '-autoexit',
                    '-window_title', '直播预览'] + source_input.input_args
            with session.lock:
                if session.cancel.is_set():
                    return
                session.proc = spawn_media_stream(args, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, timeout=_SECONDS,
                    max_stderr_bytes=1024 * 1024, preview=True)
                source_input.bind(session.proc)
            if session.proc.poll() is None:
                self._emit(session, 'info', '直播预览程序已启动，正在打开媒体')
            while session.proc.poll() is None:
                if session.cancel.wait(0.05):
                    session.terminate()
                    break
            code = session.proc.wait(timeout=3)
            # ffplay can return zero even when opening or decoding has failed.
            # With error-only diagnostics, any bytes mean no clean completion.
            if (code != 0 or session.proc.stderr_bytes) and not session.cancel.is_set():
                raise ProcessError('exit')
        except Exception:
            session.error = 'operation'
        finally:
            if session.proc is not None:
                try:
                    session.cleanup_ok = session.proc.close() is True and session.cleanup_ok
                except Exception:
                    session.cleanup_ok = False
            if session.cleanup_ok:
                try:
                    session.inputs.close()
                except MediaInputError as error:
                    session.error = 'operation'
                    if error.code == 'cleanup':
                        session.cleanup_ok = False
                except Exception:
                    session.cleanup_ok = False
            if not session.cleanup_ok:
                self._blocked = True
                if session not in _RETAINED:
                    _RETAINED.append(session)
            session.done.set()
            if not session.cleanup_ok:
                self._emit(session, 'error', '直播预览收尾失败，请稍后重试关闭')
            elif session.error:
                self._emit(session, 'error', '直播预览失败：媒体来源、程序或传输不可安全使用，请检查设置后重试')

    def _stop_current(self):
        with self._state:
            session = self._session
        if session is None:
            return not self._blocked
        session.terminate()
        if session.worker is threading.current_thread():
            return False
        if session.worker is not None and session.worker.ident is not None:
            session.worker.join(_JOIN_SECONDS)
        if not session.done.is_set() or not session.cleanup_ok:
            self._blocked = True
            if session not in _RETAINED:
                _RETAINED.append(session)
            return False
        # A timed-out resolver may later return and complete safe cleanup.
        # It remains quarantined from new starts, but closing can then finish.
        if session in _RETAINED:
            _RETAINED.remove(session)
        return True

    def close(self):
        with self._control:
            with self._state:
                self._closed = True
            return self._stop_current()
