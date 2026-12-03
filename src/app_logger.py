"""应用日志：每次运行生成独立 log 文件（logs/），自动轮转清理旧文件，捕获未处理异常。

用途：溯源、复现问题。程序启动时调用 setup_logging() 即可。
- 日志文件命名 app_YYYYMMDD_HHMMSS.log，存项目根 logs/ 目录
- 超出 max_files（默认 50）自动删除最旧的
- 标准日志与 stdout/stderr 复用共用隐私过滤，分段输出仅在完整行校验后写入
- 每次日志累计最多 16 MiB；异常仅记录有限堆栈位置，不格式化任意异常对象
"""

import atexit
import logging
import re
import sys
import threading
import time
import types
from pathlib import Path

from toolbox.output_privacy import PrivacyStream, clean_text, final_log_text, install_logging_filter

# logs 目录 = 应用根/logs（源码=项目根，打包后=exe 旁）
try:
    from toolbox.config_manager import get_app_root
    LOG_DIR = get_app_root() / "logs"
except Exception:  # 兜底：按 __file__ 推导
    LOG_DIR = Path(__file__).resolve().parent.parent / "logs"

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
MAX_LOG_BYTES = 16 * 1024 * 1024
_CAPACITY_NOTE = "[日志已达到本次容量上限]\n"

_setup_done = False
_original_stdout = None
_original_stderr = None
_log_file_obj = None


class _TeeTargets:
    """同时写控制台和日志文件；写文件时过滤 ANSI 颜色码（rich 进度条等）。

    console_stream=None 时只写日志文件（GUI 模式：控制台不再刷下载进度/警告，
    容量上限内的输出仍进 logs/app_*.log 供溯源）。
    """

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
            self._file.flush()  # 实时落盘，崩溃时也能溯源到最近的输出
        except Exception:
            pass
        return len(data)

    def flush(self):
        for s in (self._console, self._file):
            if s is None:
                continue
            try:
                s.flush()
            except Exception:
                pass

    def isatty(self):
        return False

    def fileno(self):
        if self._console is None:
            return -1
        try:
            return self._console.fileno()
        except Exception:
            return -1


class _Tee(PrivacyStream):
    """Both destinations receive complete, filtered lines, including direct use."""

    def __init__(self, console_stream, file_obj):
        self._targets = _TeeTargets(console_stream, file_obj)
        super().__init__(self._targets)

    def fileno(self):
        return self._targets.fileno()


class _BoundedLogSink:
    """One append-only byte budget shared by logging, stdout and stderr."""

    def __init__(self, raw, maximum):
        self._raw = raw
        self._maximum = maximum
        self._size = 0
        self._saturated = False
        self._lock = threading.RLock()
        self._private = PrivacyStream(self._CleanWriter(self))

    class _CleanWriter:
        def __init__(self, owner):
            self.owner = owner

        def write(self, text):
            owner = self.owner
            with owner._lock:
                if owner._saturated:
                    return len(text)
                data = text.encode("utf-8")
                note = _CAPACITY_NOTE.encode("utf-8")
                if len(data) > owner._maximum - len(note) - owner._size:
                    data = final_log_text(_CAPACITY_NOTE).encode("utf-8")
                    owner._saturated = True
                offset = 0
                while offset < len(data):
                    count = owner._raw.write(data[offset:])
                    if type(count) is not int or not 0 < count <= len(data) - offset:
                        owner._saturated = True
                        raise OSError("应用日志写入失败")
                    offset += count
                    owner._size += count
                owner._raw.flush()
            return len(text)

        def flush(self):
            self.owner.flush()

    def write(self, data):
        if type(data) is not str:
            return 0
        if self._saturated:
            return len(data)
        try:
            return self._private.write(data)
        except BaseException:
            self._saturated = True
            raise

    def flush(self):
        with self._lock:
            try:
                self._raw.flush()
            except BaseException:
                self._saturated = True
                raise

    def close(self):
        with self._lock:
            self._raw.close()


class _PrivateFormatter(logging.Formatter):
    """Reapply the captured privacy factory after caller filters have run."""

    def __init__(self, factory):
        super().__init__("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        self._factory = factory

    def format(self, record):
        try:
            safe = self._factory(record.name, record.levelno, record.pathname,
                                 record.lineno, record.msg, record.args, None,
                                 func=record.funcName, sinfo=None)
            return clean_text(super().format(safe))
        except Exception:
            return "[日志内容已拒绝]"


def _rotate_logs(max_files: int):
    """删除最旧的日志，保留最近 max_files 个（含即将新建的）。"""
    if max_files <= 0:
        return
    if not LOG_DIR.is_dir():
        return
    logs = sorted(LOG_DIR.glob("app_*.log"), key=lambda p: p.name)
    # 即将新建 1 个，所以最多保留 max_files - 1 个旧的
    while len(logs) >= max_files:
        oldest = logs.pop(0)
        try:
            oldest.unlink()
        except OSError:
            pass


def _excepthook(exc_type, exc_value, exc_tb):
    """Bounded frame metadata; never call exception __str__ or read source lines."""
    try:
        name = type.__dict__["__name__"].__get__(exc_type, type)
        lines = ["未处理异常: " + clean_text(
            name if type(name) is str and 0 < len(name) <= 256 else "Exception")]
        current = exc_tb
        for _index in range(32):
            if current is None:
                break
            if type(current) is not types.TracebackType:
                raise TypeError("异常堆栈类型无效")
            code = current.tb_frame.f_code
            # Reject an oversized field whole: truncation can expose a prefix
            # of a registered secret that is no longer recognized afterwards.
            filename = code.co_filename if len(code.co_filename) <= 2048 else "[路径已省略]"
            function = code.co_name if len(code.co_name) <= 256 else "[函数名已省略]"
            location = f"  {filename}:{current.tb_lineno} {function}"
            lines.append(clean_text(location))
            current = current.tb_next
        if current is not None:
            lines.append("  [其余堆栈已省略]")
        tb_text = "\n".join(lines) + "\n"
    except Exception:
        tb_text = "[未处理异常信息已拒绝]\n"
    try:
        logging.error("未处理异常:\n%s", tb_text)
    except Exception:
        pass
    if _original_stderr is not None:
        try:
            PrivacyStream(_original_stderr).write(tb_text)
        except Exception:
            pass


def _flush_on_exit():
    try:
        logging.shutdown()
    except Exception:
        pass
    if _log_file_obj is not None:
        try:
            _log_file_obj.flush()
            _log_file_obj.close()
        except Exception:
            pass


def setup_logging(max_files: int = 50, console: bool = True) -> str:
    """初始化日志系统，返回日志文件路径。可重复调用（幂等）。

    console=False：stdout/stderr 只写日志文件不回显控制台（GUI 启动用，
    控制台不再被下载进度/Qt 警告刷屏；未处理异常仍回显真实 stderr）。
    """
    global _setup_done, _original_stdout, _original_stderr, _log_file_obj
    if _setup_done:
        return ""
    if type(MAX_LOG_BYTES) is not int or MAX_LOG_BYTES < len(_CAPACITY_NOTE.encode("utf-8")):
        raise ValueError("应用日志资源保护不可用")
    # Explicitly configured process only; do not import credential stores.
    install_logging_filter()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _rotate_logs(max_files)

    now = time.time()
    ts = time.strftime("%Y%m%d_%H%M%S", time.localtime(now))
    ms = int((now % 1) * 1000)
    log_path = LOG_DIR / f"app_{ts}_{ms:03d}.log"
    # Exclusive creation prevents truncating another session's colliding log.
    for index in range(128):
        if index:
            log_path = LOG_DIR / f"app_{ts}_{ms:03d}_{index + 1}.log"
        try:
            raw = open(log_path, "xb", buffering=0)
            break
        except FileExistsError:
            continue
    else:
        raise OSError("应用日志文件名冲突，请稍后重试")
    _log_file_obj = _BoundedLogSink(raw, MAX_LOG_BYTES)

    # 配置根 logger（写入文件；控制台仍靠原 stdout）
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = logging.StreamHandler(_log_file_obj)
    fh.setFormatter(_PrivateFormatter(logging.getLogRecordFactory()))
    root.addHandler(fh)

    # 捕获未处理异常
    sys.excepthook = _excepthook

    # Tee stdout/stderr 到日志文件（console=False 时控制台侧静默，文件侧过滤 ANSI）
    _original_stdout = sys.stdout
    _original_stderr = sys.stderr
    sys.stdout = _Tee(_original_stdout if console else None, _log_file_obj)
    sys.stderr = _Tee(_original_stderr if console else None, _log_file_obj)

    atexit.register(_flush_on_exit)

    logging.info("=" * 60)
    logging.info("应用启动，日志文件: %s", log_path)
    logging.info("=" * 60)

    _setup_done = True
    return str(log_path)
