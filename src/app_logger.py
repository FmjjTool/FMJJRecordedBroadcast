"""Continuous, private application logs in app-root/logs.

A session is split into 16 MiB files, never stopped merely because a part is
full. Startup keeps the configured number of newest app_*.log files (default
50; 0 disables cleanup). Diagnostic frames/causes are filtered, without
arbitrary exception formatting, source lines or local variables.
"""

import atexit
import logging
import os
import re
import sys
import threading
import time

from toolbox.output_privacy import (
    PrivacyStream, clean_text, final_log_text, install_logging_filter,
    safe_exception_text,
)
from toolbox.config_manager import get_app_root, get_log_dir, log_file_limit_readonly
from toolbox.task_file_log import _open_exclusive

LOG_DIR = get_app_root() / "logs"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_APP_LOG_NAME_RE = re.compile(r"app_\d{8}_\d{6}_[0-9A-Za-z_.-]+\.log\Z")
MAX_LOG_BYTES = 16 * 1024 * 1024
_setup_done = False
_original_stdout = None
_original_stderr = None
_log_file_obj = None
_io_warning_sent = False


def _report_io_failure():
    global _io_warning_sent
    if not _io_warning_sent:
        _io_warning_sent = True
        stream = _original_stderr or sys.__stderr__
        if stream is not None:
            try:
                stream.write("应用日志写入失败：请检查磁盘空间与日志目录权限。\n")
                stream.flush()
            except Exception:
                pass


class _TeeTargets:
    def __init__(self, console_stream, file_obj):
        self._console = console_stream
        self._file = file_obj

    def write(self, data):
        if self._console is not None:
            try:
                self._console.write(data)
            except Exception:
                pass
        try:
            self._file.write(_ANSI_RE.sub("", data))
            self._file.flush()
        except Exception:
            _report_io_failure()
        return len(data)

    def flush(self):
        for stream in (self._console, self._file):
            if stream is not None:
                try:
                    stream.flush()
                except Exception:
                    _report_io_failure()

    def isatty(self):
        return False

    def fileno(self):
        try:
            return self._console.fileno() if self._console is not None else -1
        except Exception:
            return -1


class _Tee(PrivacyStream):
    def __init__(self, console_stream, file_obj):
        self._targets = _TeeTargets(console_stream, file_obj)
        super().__init__(self._targets)

    def fileno(self):
        return self._targets.fileno()


class _BoundedLogSink:
    """Bound each part, not session duration. Only clean complete lines enter IO."""

    def __init__(self, raw, maximum, *, next_segment):
        if type(maximum) is not int or maximum < 4 or not callable(next_segment):
            raise ValueError("应用日志资源保护不可用")
        self._raw, self._maximum = raw, maximum
        self._next_segment = next_segment
        self._size = 0
        self._failed = False
        self._lock = threading.RLock()
        self._private = PrivacyStream(self._CleanWriter(self))

    class _CleanWriter:
        def __init__(self, owner):
            self.owner = owner

        def write(self, text):
            owner = self.owner
            with owner._lock:
                if owner._failed:
                    raise OSError("应用日志不可用")
                # Split only already-filtered data; UTF-8 fragments reconstruct
                # exactly when the parts are read in sequence.
                for line in text.splitlines(keepends=True):
                    data = line.encode("utf-8")
                    if owner._size and owner._size + len(data) > owner._maximum:
                        owner._rotate()
                    offset = 0
                    while offset < len(data):
                        if owner._size >= owner._maximum:
                            owner._rotate()
                        end = min(len(data), offset + owner._maximum - owner._size)
                        # Avoid breaking a code point between physical files.
                        if end < len(data):
                            while end > offset and data[end] & 0xC0 == 0x80:
                                end -= 1
                            if end == offset:
                                owner._rotate()
                                continue
                        count = owner._raw.write(data[offset:end])
                        if type(count) is not int or not 0 < count <= end - offset:
                            raise OSError("应用日志写入失败")
                        offset += count
                        owner._size += count
                owner._raw.flush()
            return len(text)

        def flush(self):
            self.owner.flush()

    def _rotate(self):
        new = self._next_segment()  # No overwrite or fallback on a failed open.
        try:
            self._raw.flush()
            self._raw.close()
        except BaseException:
            new.close()
            raise
        self._raw, self._size = new, 0

    def write(self, data):
        if type(data) is not str:
            return 0
        try:
            return self._private.write(data)
        except BaseException:
            self._failed = True
            _report_io_failure()
            raise

    def flush(self):
        with self._lock:
            self._raw.flush()

    def close(self):
        with self._lock:
            self._private.finish()
            self._raw.close()


class _PrivateFormatter(logging.Formatter):
    def __init__(self, factory):
        super().__init__("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        self._factory = factory

    def format(self, record):
        try:
            safe = self._factory(record.name, record.levelno, record.pathname,
                                 record.lineno, record.msg, record.args, None,
                                 func=record.funcName, sinfo=None)
            # The record factory has already reduced the exception to plain,
            # private text; never give Formatter an exception object again.
            if type(record.exc_text) is str:
                safe.exc_text = final_log_text(record.exc_text, "[异常诊断已拒绝]")
            return "\n".join(clean_text(line) for line in super().format(safe).split("\n"))
        except Exception:
            return "[日志内容已拒绝]"


def _rotate_logs(max_files):
    # Delete only timestamped application log files directly under LOG_DIR.
    if type(max_files) is not int or not 1 <= max_files <= 100000:
        return
    if not LOG_DIR.is_dir():
        return
    logs = sorted((
        path for path in LOG_DIR.glob("app_*.log")
        if _APP_LOG_NAME_RE.fullmatch(path.name)
        and not path.is_symlink() and path.is_file()
    ), key=lambda path: path.name)
    while len(logs) >= max_files:
        path = logs.pop(0)
        try:
            path.unlink()
        except OSError:
            pass


def _excepthook(exc_type, exc_value, exc_tb):
    text = safe_exception_text(exc_value, exc_tb)
    logging.getLogger(__name__).error("未处理异常:\n%s", text)
    if _original_stderr is not None:
        try:
            PrivacyStream(_original_stderr).write(text + "\n")
        except Exception:
            pass


def _thread_excepthook(args):
    _excepthook(args.exc_type, args.exc_value, args.exc_traceback)


def _unraisablehook(args):
    logging.getLogger(__name__).error("无法抛出的异常:\n%s",
                                    safe_exception_text(args.exc_value, args.exc_traceback))


def _flush_on_exit():
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, PrivacyStream):
            try:
                stream.finish()
            except Exception:
                _report_io_failure()
    try:
        logging.shutdown()
        if _log_file_obj is not None:
            _log_file_obj.close()
    except Exception:
        _report_io_failure()


def setup_logging(max_files=None, console=True):
    """Idempotent setup; None reads the configured retention limit at startup."""
    global _setup_done, _original_stdout, _original_stderr, _log_file_obj, LOG_DIR
    if _setup_done:
        return ""
    if max_files is None:
        try:
            max_files = log_file_limit_readonly()
        except Exception:
            max_files = 0
    install_logging_filter(full_errors=True)
    LOG_DIR = get_log_dir()
    _rotate_logs(max_files)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    base = f"app_{stamp}_{os.getpid()}_{time.time_ns() % 1_000_000_000:09d}"
    part = 0
    first_path = LOG_DIR / (base + ".log")

    def next_segment():
        nonlocal part
        part += 1
        path = first_path if part == 1 else LOG_DIR / f"{base}_part{part:05d}.log"
        fd = _open_exclusive(path, create_new=True)
        return os.fdopen(fd, "wb", buffering=0)

    _log_file_obj = _BoundedLogSink(next_segment(), MAX_LOG_BYTES, next_segment=next_segment)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    handler = logging.StreamHandler(_log_file_obj)
    handler.setFormatter(_PrivateFormatter(logging.getLogRecordFactory()))
    root.addHandler(handler)
    _original_stdout, _original_stderr = sys.stdout, sys.stderr
    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook
    sys.unraisablehook = _unraisablehook
    sys.stdout = _Tee(_original_stdout if console else None, _log_file_obj)
    sys.stderr = _Tee(_original_stderr if console else None, _log_file_obj)
    atexit.register(_flush_on_exit)
    _setup_done = True
    logging.info("应用启动，日志文件: %s", str(first_path))
    return str(first_path)
