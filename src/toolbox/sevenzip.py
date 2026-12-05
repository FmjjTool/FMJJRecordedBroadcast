# -*- coding: utf-8 -*-
"""7-Zip 引擎封装（内置官方 7z.exe + 7z.dll）。

为什么内置而不是依赖 Python 库：
- `py7zr` 只认 7z，`rarfile` 还得外挂 unrar.exe，等于仍然离不开外部 exe；
- 官方 7z.exe + 7z.dll 共约 2.4 MB，一个组合通吃 rar / rar5 / 7z / zip / tar /
  gz / bz2 / xz / cab / iso / 分卷，还能压 7z（同体积比 zip 小）；
- 许可为 LGPL（见同目录 `7-Zip-License.txt` 与 `THIRD_PARTY_NOTICES.md`）。

定位顺序：内置二进制 → 绝对 PATH → 常见安装目录。内置/托管程序缺少独立可信
清单时拒绝执行；本地安装的 PE/路径检查不是发布者证明。每次使用重新核对，
不回退到当前目录、裸命令或不完整的 7za/7zr。

命令行要点：
- 列表：`7z l -slt -ba <包>`，`-slt` 输出 `键 = 值` 段落；
- 解压：`7z x -bsp1 -bso0 -y -o<目录>`，`-bsp1` 把百分比进度送到 stdout；
- 压缩：`7z a -bsp1 -bso0 -t7z|zip -mx=N`。
"""

from __future__ import annotations

from contextlib import contextmanager
import os
import ctypes
import hashlib
import math
import re
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

# 界面过滤用：7z 能打开的常见后缀
ARCHIVE_SUFFIXES = (
    ".7z", ".rar", ".zip", ".tar", ".gz", ".tgz", ".bz2", ".tbz2", ".xz", ".txz",
    ".cab", ".iso", ".zst", ".lzma", ".zipx", ".001", ".jar", ".apk", ".epub",
    ".docx", ".xlsx", ".pptx",
)
# 分卷后续卷：.002/.003 或 .r00/.z01，双击这些也能定位到首卷
_VOLUME_TAIL = re.compile(r"\.(0\d\d|r\d\d|z\d\d)$", re.IGNORECASE)
_PERCENT = re.compile(r"(\d{1,3})%")

# 打包后（--windowed）不能让子进程弹黑框
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
_EXE_NAME = "7z.exe" if sys.platform == "win32" else "7z"

# 这些退出码代表「结束但不能算完全成功」
_WARNING_CODES = {1: "部分文件被跳过（可能有占用或权限问题）"}
_FATAL_CODES = {
    2: "发生致命错误",
    7: "命令行参数错误",
    8: "内存不足",
    255: "操作被中断",
}


class SevenZipError(RuntimeError):
    """7z 找不到 / 执行失败 / 用户中止。"""

    def __init__(self, message: str, code: int | None = None):
        self.code = code
        super().__init__(message)


@dataclass
class Entry:
    """压缩包内的一条记录。"""

    path: str
    size: int = 0
    packed: int = 0
    is_dir: bool = False
    encrypted: bool = False
    modified: str = ""

    @property
    def name(self) -> str:
        return self.path.rstrip("\\/").rsplit("\\", 1)[-1].rsplit("/", 1)[-1]


# ==================== 可执行文件定位 ====================

_found: dict[str, str] = {}
_EXECUTION_BLOCKED = threading.Event()
_EXECUTION_GATE = threading.RLock()
_RETAINED_PROGRAMS = []
_RETAINED_EXECUTIONS = []
_EXTRACTION_BLOCKED = threading.Event()
_RETAINED_EXTRACTIONS = []


def _retain_archive_resources(*owners):
    with _EXECUTION_GATE:
        _EXTRACTION_BLOCKED.set()
        for owner in owners:
            if owner is not None and not any(item is owner for item in _RETAINED_EXTRACTIONS):
                _RETAINED_EXTRACTIONS.append(owner)


def _archive_return_gate(check):
    with _EXECUTION_GATE:
        _ensure_execution_available()
        check()
        _ensure_execution_available()


def _close_archive_resources(output, work, guards=()):
    owners = (output, work, *reversed(guards))
    if _EXECUTION_BLOCKED.is_set():
        _retain_archive_resources(*owners)
        return False
    for owner in owners:
        if owner is None:
            continue
        try:
            closed = owner.close() is True
        except BaseException:
            closed = False
        if not closed:
            _retain_archive_resources(*owners)
            return False
    return True


@contextmanager
def _execution_archive_input(path, limit):
    from archive_safety import archive_input

    manager = archive_input(path, limit)
    stream = manager.__enter__()
    context = {'input_manager': manager, 'stream': stream}
    try:
        yield stream
    finally:
        if _EXECUTION_BLOCKED.is_set():
            # The generator owns the native file and all ancestor pins. Keep
            # the manager itself alive: retaining only its stream is unsafe.
            _retain_archive_resources(context)
            raise SevenZipError('归档执行收尾不明，已保留输入保护')
        try:
            manager.__exit__(*sys.exc_info())
        except BaseException:
            _retain_archive_resources(context)
            raise SevenZipError('归档输入收尾不明，已保留输入保护') from None


def bin_dir() -> Path:
    """内置二进制目录：开发态 src/toolbox/bin，打包后 _MEIPASS/toolbox/bin。"""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "toolbox" / "bin"
    return Path(__file__).resolve().parent / "bin"


def _is_usable(exe: Path) -> bool:
    """Compatibility predicate: only the revalidated selected source is usable."""
    try:
        return Path(find_7z()) == exe
    except SevenZipError:
        return False


def _ensure_execution_available():
    with _EXECUTION_GATE:
        if _EXECUTION_BLOCKED.is_set() or _EXTRACTION_BLOCKED.is_set():
            raise SevenZipError('7-Zip 上次执行收尾不明，请重启程序后检查')
        from archive_safety import ArchiveSafetyError
        from .archive_output import ensure_archive_output_available
        from .sevenzip_runtime import ensure_available, SevenZipRuntimeError
        try:
            ensure_archive_output_available()
            ensure_available()
        except (ArchiveSafetyError, SevenZipRuntimeError) as exc:
            raise SevenZipError(str(exc)) from None


def find_7z() -> str:
    """Select and recheck the current source; cache contents never grant trust."""
    from .sevenzip_runtime import select, SevenZipRuntimeError
    _ensure_execution_available()
    try:
        selected = select(bin_dir())
    except SevenZipRuntimeError as exc:
        raise SevenZipError(str(exc)) from None
    _ensure_execution_available()
    return selected


def invalidate_cache() -> None:
    _found.clear()


def available() -> bool:
    """界面在渲染前用它决定是否可用，不抛异常。"""
    try:
        find_7z()
        return True
    except SevenZipError:
        return False


def version() -> str:
    """形如 `7-Zip 26.06 (x64)`；探测失败返回空串。"""
    try:
        raw, _ = _execute(['i'], timeout=15, max_stdout=65536)
        out = raw.decode('utf-8', 'strict')
    except (SevenZipError, UnicodeError):
        return ""
    for line in out.splitlines():
        line = line.strip()
        if len(line) > 256 or any(not 32 <= ord(c) < 127 for c in line):
            continue
        match = re.fullmatch(r'7-Zip ([0-9]{1,3}\.[0-9]{1,3})(?: \((x64|x86|arm64)\))?(?: : .*)?', line)
        if match:
            try:
                _ensure_execution_available()
            except SevenZipError:
                return ""
            return '7-Zip ' + match[1] + (' (' + match[2] + ')' if match[2] else '')
    return ""


def is_archive(path) -> bool:
    """按后缀粗判（用于界面把文件标成可解压）。"""
    return Path(path).suffix.lower() in ARCHIVE_SUFFIXES


def volume_group(path) -> list[Path]:
    """分卷包给一组同根卷（如 a.7z.001 → a.7z.001/.002…），非分卷返回自身。"""
    p = Path(path)
    if not _VOLUME_TAIL.search(p.name):
        return [p]
    stem = _VOLUME_TAIL.sub("", str(p))
    first = Path(stem)
    if first.is_file():
        return [first]
    # .r00 形态的首卷通常是 .rar
    rar = Path(str(stem) + ".rar")
    return [rar] if rar.is_file() else [p]


# ==================== 有界执行与安全预检 ====================

MAX_ENTRIES = 10000
MAX_LIST_BYTES = 4 * 1024 * 1024
MAX_LINE_BYTES = 8192
MAX_ARCHIVE_BYTES = 32 * 1024 ** 3
MAX_FILE_BYTES = 16 * 1024 ** 3
MAX_TOTAL_BYTES = 64 * 1024 ** 3
MAX_RATIO = 1000
OPERATION_TIMEOUT = 1800
_PROCESS_SLOTS = threading.BoundedSemaphore(2)
_PROCESS_MEMORY_BYTES = 1024 ** 3
SAFE_EXTRACT_SUFFIXES = frozenset({
    '.mp4', '.flv', '.mkv', '.avi', '.mov', '.webm', '.wmv', '.ts', '.m2ts',
    '.mpeg', '.mpg', '.mp3', '.wav', '.flac', '.m4a', '.aac', '.ogg', '.opus',
    '.wma', '.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.avif', '.heic',
    '.txt', '.srt', '.ass', '.ssa', '.vtt', '.lrc', '.json', '.csv', '.xml',
    '.md', '.pdf', '.7z', '.rar', '.zip', '.docx', '.xlsx', '.pptx', '.epub',
})
_RESERVED = {'con', 'prn', 'aux', 'nul', 'clock$', 'conin$', 'conout$',
             'com¹', 'com²', 'com³', 'lpt¹', 'lpt²', 'lpt³',
             *(f'com{i}' for i in range(1, 10)), *(f'lpt{i}' for i in range(1, 10))}


def _cancelled(stop_event):
    return stop_event is not None and stop_event.is_set()


def _remaining(deadline, stop_event=None):
    if _cancelled(stop_event):
        raise SevenZipError('已停止')
    value = deadline - time.monotonic()
    if value <= 0:
        raise SevenZipError('压缩包操作超时，未发布输出')
    return value


def _password_input(password):
    if password is None or password == '':
        return None
    if (not isinstance(password, str) or any(c in password for c in '\r\n\x00')
            or len(password.encode('utf-8')) > 1024):
        raise SevenZipError('压缩包口令格式不受支持')
    # 解密时不传 -p：7z 会从 stdin 读取。裸 -p 在解密时表示空口令。
    return (password + '\n' + password + '\n').encode('utf-8')


def _limit_job(job):
    """沿用既有 KILL_ON_JOB_CLOSE，同时限制不可信归档解码的地址空间。"""
    class Basic(ctypes.Structure):
        _fields_ = [('PerProcessUserTimeLimit', ctypes.c_int64), ('PerJobUserTimeLimit', ctypes.c_int64),
                    ('LimitFlags', ctypes.c_uint32), ('MinimumWorkingSetSize', ctypes.c_size_t),
                    ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', ctypes.c_uint32),
                    ('Affinity', ctypes.c_void_p), ('PriorityClass', ctypes.c_uint32),
                    ('SchedulingClass', ctypes.c_uint32)]
    class IO(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in ('ReadOperationCount', 'WriteOperationCount',
                    'OtherOperationCount', 'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount')]
    class Extended(ctypes.Structure):
        _fields_ = [('BasicLimitInformation', Basic), ('IoInfo', IO),
                    ('ProcessMemoryLimit', ctypes.c_size_t), ('JobMemoryLimit', ctypes.c_size_t),
                    ('PeakProcessMemoryUsed', ctypes.c_size_t), ('PeakJobMemoryUsed', ctypes.c_size_t)]
    try:
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000 | 0x100 | 0x200
        info.ProcessMemoryLimit = _PROCESS_MEMORY_BYTES
        info.JobMemoryLimit = 2 * _PROCESS_MEMORY_BYTES
        return bool(ctypes.windll.kernel32.SetInformationJobObject(
            ctypes.c_void_p(job), 9, ctypes.byref(info), ctypes.sizeof(info)))
    except Exception:
        return False


def _execute(args, *, password=None, timeout=120, stop_event=None,
             max_stdout=MAX_LIST_BYTES, stdout_sink=None, cwd=None, check_resources=None):
    """所有子进程共享硬输出上限、绝对期限、取消及进程树收尾。"""
    from .process_tree import assign_job
    from .sevenzip_runtime import Program, JobLease, ResumeLease
    if (type(timeout) not in (int, float) or not math.isfinite(timeout)
            or not 0 < timeout <= OPERATION_TIMEOUT
            or type(max_stdout) is not int or not 0 <= max_stdout <= MAX_FILE_BYTES
            or (stdout_sink is None and max_stdout > MAX_LIST_BYTES)
            or (stdout_sink is not None and not callable(stdout_sink))
            or (check_resources is not None and not callable(check_resources))
            or not isinstance(args, (list, tuple)) or len(args) > 512
            or any(type(item) is not str or '\x00' in item for item in args)
            or sum(len(item) + 1 for item in args) > 30000):
        raise SevenZipError('压缩包操作限制无效')
    data = _password_input(password)
    _ensure_execution_available()
    deadline = time.monotonic() + timeout
    _remaining(deadline, stop_event)
    if not _PROCESS_SLOTS.acquire(blocking=False):
        raise SevenZipError('压缩包操作繁忙，请稍后重试')
    proc, job, program, lease, resume_owner = None, None, None, None, None
    process_handle = None
    process_handle_closed = False
    spawn_started = spawn_returned = False
    threads, faults, captured, counts = [], [], bytearray(), [0, 0]
    stream_closures = {}
    candidate = None

    def close_stream(stream):
        # An uncertain close is never retried or relabelled as successful.
        key = id(stream)
        if key not in stream_closures:
            stream_closures[key] = False
            try:
                stream.close()
                stream_closures[key] = stream.closed is True
            except BaseException:
                pass
        return stream_closures[key] is True

    try:
        program = Program(bin_dir(), cwd, deadline=deadline, stop_event=stop_event)
        program.__enter__()
        _remaining(deadline, stop_event)
        lease = JobLease.create()
        job = lease.handle
        if not _limit_job(job):
            raise SevenZipError('无法建立安全子进程边界')
        # Block registration and the final spawn/resume admission share a gate.
        # The runtime gate additionally serializes its own failed pin cleanup.
        with _EXECUTION_GATE, program.admission():
            _remaining(deadline, stop_event)
            program.check()
            _remaining(deadline, stop_event)
            _ensure_execution_available()
            spawn_started = True
            proc = subprocess.Popen(
                [str(program.path), '-sccUTF-8', *args], stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, stdin=subprocess.PIPE,
                creationflags=_NO_WINDOW | 4, bufsize=0, cwd=str(program.cwd),
                env=program.env, shell=False, close_fds=True)
            spawn_returned = True
            process_handle = proc._handle
            if not assign_job(job, proc):
                raise SevenZipError('无法建立安全子进程边界')
            if not data and not close_stream(proc.stdin):
                raise SevenZipError('压缩包标准输入关闭失败')
            _remaining(deadline, stop_event)
            program.check()
            _remaining(deadline, stop_event)
            _ensure_execution_available()
            resume_owner = ResumeLease(proc, deadline=deadline, stop_event=stop_event)
            resume_owner.resume()

        def read_output(stream, index, limit):
            try:
                while True:
                    chunk = stream.read(min(65536, max(1, limit - counts[index] + 1)))
                    if not isinstance(chunk, bytes):
                        raise SevenZipError('读取或保存压缩包输出失败')
                    if not chunk:
                        break
                    counts[index] += len(chunk)
                    if counts[index] > limit:
                        faults.append('压缩包程序输出超过安全上限')
                        break
                    if index == 0:
                        if stdout_sink is None:
                            captured.extend(chunk)
                        else:
                            stdout_sink(chunk)
            except BaseException:
                faults.append('读取或保存压缩包输出失败')

        for index, stream, limit in ((0, proc.stdout, max_stdout), (1, proc.stderr, 65536)):
            thread = threading.Thread(target=read_output, args=(stream, index, limit), daemon=True)
            threads.append(thread)
            thread.start()
        if data:
            written = proc.stdin.write(data)
            if type(written) is not int or written != len(data) or not close_stream(proc.stdin):
                raise SevenZipError('压缩包口令输入失败')
        while True:
            _remaining(deadline, stop_event)
            if check_resources is not None:
                check_resources()
            if faults:
                raise SevenZipError(faults[0])
            if proc.poll() is not None and not any(t.is_alive() for t in threads):
                break
            time.sleep(min(0.04, _remaining(deadline, stop_event)))
        if faults:
            raise SevenZipError(faults[0])
        if check_resources is not None:
            check_resources()
        if type(proc.returncode) is not int or proc.returncode != 0:
            raise SevenZipError('压缩包操作失败，请检查完整性与口令', proc.returncode)
        candidate = bytes(captured), counts[0]
    except SevenZipError:
        raise
    except Exception:
        raise SevenZipError('压缩包操作失败，未发布输出') from None
    finally:
        # CPython can fail after CreateProcess but before Popen returns its
        # owner. An empty Job is no proof about that unreturned suspended child.
        cleanup_ok = not (spawn_started and not spawn_returned)
        # Cleanup has a separate, bounded grace period after business expiry.
        cleanup_deadline = time.monotonic() + 6.0
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                status = proc.wait(timeout=max(0.0, min(2.0, cleanup_deadline - time.monotonic())))
                if type(status) is not int or type(proc.returncode) is not int:
                    cleanup_ok = False
            except BaseException:
                try:
                    proc.kill()
                    status = proc.wait(timeout=max(0.0, min(2.0, cleanup_deadline - time.monotonic())))
                    if type(status) is not int or type(proc.returncode) is not int:
                        cleanup_ok = False
                except BaseException:
                    cleanup_ok = False
        if job is not None:
            try:
                # A main-process exit is insufficient: retain the pair until
                # the still-owned Job has proved ActiveProcesses == 0.
                if lease is None or lease.finish() is not True:
                    cleanup_ok = False
            except BaseException:
                cleanup_ok = False
        if resume_owner is not None:
            try:
                if resume_owner.close() is not True:
                    cleanup_ok = False
            except BaseException:
                cleanup_ok = False
        readers_quiescent = True
        for thread in threads:
            try:
                thread.join(max(0.0, cleanup_deadline - time.monotonic()))
                if thread.is_alive():
                    cleanup_ok = False
                    readers_quiescent = False
            except BaseException:
                cleanup_ok = False
                readers_quiescent = False
        # Never close a pipe still used by an unconfirmed reader. Its owner,
        # sink and all dependent inputs stay retained with the execution.
        if proc is not None and readers_quiescent:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not close_stream(stream):
                    cleanup_ok = False
            if cleanup_ok:
                try:
                    # Popen owns this wrapper. Never close its numeric handle
                    # independently, and never retry a failed wrapper close.
                    if process_handle is None or process_handle.closed is not False:
                        raise SevenZipError('无法确认压缩包进程句柄')
                    process_handle.Close()
                    process_handle_closed = process_handle.closed is True
                    if not process_handle_closed:
                        cleanup_ok = False
                except BaseException:
                    cleanup_ok = False
        try:
            if program is not None:
                program_ok = False
                if cleanup_ok:
                    try:
                        program_ok = program.close() is True
                    except BaseException:
                        pass
                if not program_ok:
                    cleanup_ok = False
        finally:
            if not cleanup_ok:
                # Register failure before reopening a process slot.
                with _EXECUTION_GATE:
                    _EXECUTION_BLOCKED.set()
                    context = {'program': program, 'job': job, 'lease': lease,
                               'proc': proc, 'resume_owner': resume_owner,
                               'process_handle': process_handle,
                               'process_handle_closed': process_handle_closed,
                               'spawn_started': spawn_started,
                               'spawn_returned': spawn_returned,
                               'threads': threads,
                               'readers_quiescent': readers_quiescent,
                               'stream_closures': stream_closures, 'faults': faults}
                    _RETAINED_EXECUTIONS.append(context)
                    if program is not None and not any(p is program for p in _RETAINED_PROGRAMS):
                        _RETAINED_PROGRAMS.append(program)
            _PROCESS_SLOTS.release()
        if not cleanup_ok:
            # Preserve every owner, including failed/unassigned suspended
            # processes and still-running output readers, without a retry.
            raise SevenZipError('7-Zip 执行收尾不明，已阻止后续启动') from None
    # A candidate is not a success until cleanup and the original budget agree.
    try:
        with _EXECUTION_GATE:
            _remaining(deadline, stop_event)
            _ensure_execution_available()
            if check_resources is not None:
                check_resources()
            _remaining(deadline, stop_event)
            _ensure_execution_available()
            if candidate is None:
                raise SevenZipError('压缩包操作失败，未发布输出')
            return candidate
    except SevenZipError:
        raise
    except Exception:
        raise SevenZipError('压缩包操作失败，未发布输出') from None


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def _safe_path(path, *, directory=False, missing=False):
    path = Path(path).absolute()
    for parent in reversed(path.parents):
        if _is_link(parent.lstat()):
            raise SevenZipError('压缩包或输出路径包含不支持的链接')
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return path
        raise SevenZipError('压缩包或输出路径不存在') from None
    if (_is_link(info) or (not directory and (not stat.S_ISREG(info.st_mode)
                                             or info.st_nlink != 1))
            or (directory and not stat.S_ISDIR(info.st_mode))):
        raise SevenZipError('压缩包或输出路径类型不安全')
    return path


def _relative(raw):
    if not isinstance(raw, str) or not raw or len(raw) > 2048:
        raise SevenZipError('压缩包包含不安全的路径')
    normalized = raw.replace('\\', '/').rstrip('/')
    parts = normalized.split('/')
    if (not normalized or normalized.startswith('/') or len(parts) > 32
            or any(not p or p in ('.', '..') or p.rstrip(' .') != p
                   or any(ord(c) < 32 or c in ':<>"|?*' for c in p)
                   or p.split('.', 1)[0].casefold() in _RESERVED for p in parts)):
        raise SevenZipError('压缩包包含不安全的路径')
    return PurePosixPath(*parts)


def _parse_listing(raw, *, max_entries, max_line_bytes, max_total_size):
    try:
        text = raw.decode('utf-8', 'strict').replace('\r\r\n', '\n').replace('\r\n', '\n').replace('\r', '\n')
    except UnicodeError:
        raise SevenZipError('压缩包目录编码无效') from None
    if any(len(line.encode('utf-8')) > max_line_bytes for line in text.split('\n')):
        raise SevenZipError('压缩包目录单行内容超过限制')
    if '\n----------\n' not in text:
        raise SevenZipError('压缩包目录格式不受支持')
    header, content = text.split('\n----------\n', 1)
    if any(marker in header for marker in ('Volumes =', 'Volume Index =', 'Type = Split')):
        raise SevenZipError('分卷压缩包暂不支持安全解压')
    entries, block, total, names, spellings = [], {}, 0, {}, {}

    def flush():
        nonlocal total, block
        if not block:
            return
        if 'Path' not in block or 'Size' not in block:
            raise SevenZipError('压缩包目录格式不受支持')
        relative = _relative(block['Path'])
        for count in range(1, len(relative.parts) + 1):
            prefix = '/'.join(relative.parts[:count])
            folded = prefix.casefold()
            if folded in spellings and spellings[folded] != prefix:
                raise SevenZipError('压缩包包含大小写冲突的路径')
            spellings[folded] = prefix
        attrs = block.get('Attributes', '')
        if (block.get('Symbolic Link') or block.get('Hard Link') or 'Reparse' in block
                or block.get('Alternate Stream') == '+' or 'l' in attrs.split(' ')[-1]):
            raise SevenZipError('压缩包包含不支持的链接或数据流')
        try:
            size = int(block['Size'] or 0)
            packed = int(block.get('Packed Size') or 0)
        except ValueError:
            raise SevenZipError('压缩包目录大小无效') from None
        directory = block.get('Folder') == '+' or 'D' in attrs
        if size < 0 or packed < 0 or size > MAX_FILE_BYTES:
            raise SevenZipError('压缩包单文件大小超过安全上限')
        key = str(relative).casefold()
        if key in names:
            raise SevenZipError('压缩包包含重复或大小写冲突的路径')
        for parent in relative.parents:
            if str(parent) != '.' and names.get(str(parent).casefold()) is False:
                raise SevenZipError('压缩包包含文件与目录冲突')
        if not directory and any(name.startswith(key + '/') for name in names):
            raise SevenZipError('压缩包包含文件与目录冲突')
        names[key] = directory
        if not directory:
            total += size
        if len(entries) >= max_entries or total > max_total_size:
            raise SevenZipError('压缩包条目数或总体积超过安全上限')
        entries.append(Entry(str(relative), size, packed, directory,
                             block.get('Encrypted') == '+', block.get('Modified', '')))
        block = {}
    for line in content.split('\n'):
        if not line:
            flush(); continue
        key, sep, value = line.partition(' = ')
        if not sep or key in block:
            raise SevenZipError('压缩包目录格式不受支持')
        block[key] = value
    flush()
    return entries


def list_archive_limited(archive, *, max_entries=MAX_ENTRIES,
                         max_output_bytes=MAX_LIST_BYTES, max_line_bytes=MAX_LINE_BYTES,
                         max_total_size=None, timeout=120, stop_event=None, password=None):
    """底层有界目录检查；拒绝危险路径、链接、重复项与不完整目录。"""
    if (type(max_entries) is not int or not 0 < max_entries <= MAX_ENTRIES
            or type(max_output_bytes) is not int or not 0 < max_output_bytes <= MAX_LIST_BYTES
            or type(max_line_bytes) is not int or not 0 < max_line_bytes <= MAX_LINE_BYTES
            or (max_total_size is not None and
                (type(max_total_size) is not int or not 0 <= max_total_size <= MAX_TOTAL_BYTES))
            or type(timeout) not in (int, float) or not math.isfinite(timeout)
            or not 0 < timeout <= OPERATION_TIMEOUT):
        raise SevenZipError('压缩包目录限制无效')
    total_limit = MAX_TOTAL_BYTES if max_total_size is None else max_total_size
    deadline = time.monotonic() + min(timeout, 120)
    try:
        _archive_return_gate(lambda: _remaining(deadline, stop_event))
        path = _safe_path(archive)
        with _execution_archive_input(path, MAX_ARCHIVE_BYTES) as stream:
            archive_size = os.fstat(stream.fileno()).st_size
            raw, _ = _execute(['l', '-slt', '--', str(path)], password=password,
                               timeout=_remaining(deadline, stop_event), stop_event=stop_event,
                               max_stdout=max_output_bytes, cwd=str(path.parent))
            entries = _parse_listing(raw, max_entries=max_entries, max_line_bytes=max_line_bytes,
                                     max_total_size=total_limit)
            unpacked = sum(e.size for e in entries if not e.is_dir)
            packed = sum(e.packed for e in entries if not e.is_dir)
            if unpacked > min(archive_size, packed or archive_size) * MAX_RATIO:
                raise SevenZipError('压缩包压缩比超过安全上限')
        _archive_return_gate(lambda: _remaining(deadline, stop_event))
        return entries
    except SevenZipError:
        raise
    except Exception:
        raise SevenZipError('无法安全读取压缩包目录') from None


def list_archive(archive, password=None):
    return list_archive_limited(archive, password=password)


def total_size(archive, password=None):
    return sum(e.size for e in list_archive(archive, password) if not e.is_dir)


def _progress(callback, percent, text):
    if callback is not None:
        try:
            callback(percent, text)
        except Exception:
            pass


class _ExtractionFile:
    """One exclusively created member, then a digest-verified read pin."""
    def __init__(self, owner, parts, limit):
        self.owner, self.parts, self.limit = owner, parts, limit
        self.writer = self.reader = self.disposal = None
        self._seal_close_pending = False
        self._publishable = self._publish_pending = self._published = False
        self._close_started = self._close_ok = False
        self.stamp = None
        self.position, self.deleted = 0, False
        self.digest = hashlib.sha256()
        self.parent = owner.directory(parts[:-1])
        self.path = owner.path.joinpath(*parts)
        self.writer = owner.api.relative(self.parent, parts[-1], create=True)
        owner.files[parts] = self
        identity, size = owner.api.file_info(self.writer)
        self.stamp = (identity, 0)
        if size:
            raise SevenZipError('解压输出初始状态无效')

    def check(self):
        self.owner.check()
        if (self.writer is None or self.owner.api.file_info(self.writer)
                != (self.stamp[0], self.position)):
            raise SevenZipError('解压输出身份发生变化')

    def write(self, data):
        self.check()
        view = memoryview(data).cast('B')
        count = len(view)
        if self.position + count > self.limit or self.owner.written + count > self.owner.limit:
            raise SevenZipError('解压输出超过写前资源限制')
        while view:
            self.check()
            block = bytes(view[:65536])
            self.owner.api.seek(self.writer, self.position)
            size = self.owner.api.write(self.writer, block)
            if type(size) is not int or not 0 < size <= len(block):
                raise SevenZipError('解压输出写入失败')
            self.digest.update(block[:size])
            self.position += size
            self.owner.written += size
            self.stamp = (self.stamp[0], self.position)
            view = view[size:]
        return count

    def seal(self, *, for_publication=False):
        from .archive_output import _handle_digest
        self.check()
        self.owner.api.flush(self.writer)
        self.check()
        self._seal_close_pending = True
        try:
            self.owner.api.close(self.writer)
            self.writer = None
            self._seal_close_pending = False
        except BaseException:
            self.owner.cleanup_ok = False
            raise
        self.reader = self.owner.api.relative(
            self.parent, self.parts[-1], delete=for_publication)
        if (self.owner.api.file_info(self.reader) != self.stamp or
                _handle_digest(self.owner.api, self.reader, self.stamp, self.owner.check)
                != self.digest.digest()):
            raise SevenZipError('解压输出封存校验失败')
        self._publishable = for_publication is True

    def publish(self, name):
        # The sealed READ+DELETE handle pins the verified bytes throughout the
        # no-clobber rename. No writer/reader close-and-reopen gap is needed.
        self.owner.check()
        from .recording_cover_storage import _valid_component

        parts = _relative(name).parts
        if (not _valid_component(name) or len(parts) != 1 or parts[0].casefold() == self.parts[-1].casefold()
                or not self._publishable or self.reader is None
                or self._published or self._publish_pending or self._close_started
                or self.owner.api.file_info(self.reader) != self.stamp):
            raise SevenZipError('压缩输出发布状态无效')
        self.owner.check()
        self._publish_pending = True
        try:
            self.owner.api.rename(self.reader, self.parent, parts[0])
            self._published = True
            self._publish_pending = False
        except OSError as error:
            # These exact native negative results confirm a no-clobber refusal.
            # Every other result is uncertain and forbids cleanup by pathname.
            if getattr(error, 'winerror', None) in (80, 183):
                self._publish_pending = False
            else:
                self.owner.cleanup_ok = False
            raise
        except BaseException:
            self.owner.cleanup_ok = False
            raise

    def blocks(self):
        offset = 0
        while offset < self.position:
            self.owner.check()
            if self.reader is None or self.owner.api.file_info(self.reader) != self.stamp:
                raise SevenZipError('解压输出读取身份失效')
            block = self.owner.api.read(self.reader, offset, min(65536, self.position - offset))
            if not block:
                raise SevenZipError('解压输出读取不完整')
            offset += len(block)
            yield block
        if self.owner.api.file_info(self.reader) != self.stamp or self.owner.api.read(self.reader, offset, 1):
            raise SevenZipError('解压输出读取发生变化')

    def close(self, keep):
        if self._close_started:
            return self._close_ok
        self._close_started = True
        api = self.owner.api
        try:
            if (self._seal_close_pending or self._publish_pending
                    or not self.owner.cleanup_ok):
                return False
            if self.reader is not None:
                api.close(self.reader)
                self.reader = None
            if keep or self._published:
                if self.writer is not None or self.disposal is not None:
                    raise SevenZipError('解压输出尚未封存')
                self._close_ok = True
                return True
            if self.writer is not None:
                if not self.deleted:
                    api.delete(self.writer)
                    self.deleted = True
                api.close(self.writer)
                self.writer = None
            elif not self.deleted:
                if self.disposal is None:
                    self.disposal = api.relative(self.parent, self.parts[-1], delete=True)
                if self.stamp is None or api.file_info(self.disposal) != self.stamp:
                    raise SevenZipError('解压清理身份不一致')
                api.delete(self.disposal)
                self.deleted = True
            if self.disposal is not None:
                api.close(self.disposal)
                self.disposal = None
            self._close_ok = self.deleted is True
            return self._close_ok
        except BaseException:
            return False
        finally:
            if not self._close_ok:
                self.owner.cleanup_ok = False


def _publication_directory(api, parent, leaf):
    # Rename may open the destination directory for ADD_FILE internally.
    # This read/traverse-only pin shares WRITE but never DELETE, so its
    # identity stays pinned while allowing the native no-clobber rename.
    import ctypes
    from .recording_cover_storage import (_UnicodeString, _ObjectAttributes,
        _IoStatusBlock, _INVALID_HANDLE, _valid_component)

    if not _valid_component(leaf):
        raise SevenZipError('压缩发布目录无效')
    encoded = leaf.encode('utf-16-le')
    buffer = ctypes.create_unicode_buffer(leaf)
    name = _UnicodeString(len(encoded), len(encoded) + 2,
                          ctypes.cast(buffer, ctypes.c_void_p))
    attrs = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent,
                              ctypes.pointer(name), 0x1040, None, None)
    status_block, handle = _IoStatusBlock(), ctypes.c_void_p()
    status = api._nt_create(ctypes.byref(handle), 0x1000a0, ctypes.byref(attrs),
        ctypes.byref(status_block), None, 0x10, 3, 1, 0x200021, None, 0)
    if status < 0:
        raise ctypes.WinError(api._dos_error(status))
    if handle.value in (None, _INVALID_HANDLE):
        raise SevenZipError('压缩发布目录句柄无效')
    return handle.value


class _ExtractionTree:
    """Relative FILE_CREATE tree; cleanup never enumerates or recursively deletes."""
    def __init__(self, parent, leaf, limit, check, *, existing=False, publication=False):
        from .archive_output import _ArchiveApi, _ArchiveReadOnlyDirectory
        self.parent = _ArchiveReadOnlyDirectory(os.fspath(parent))
        self.path, self.leaf = Path(parent) / leaf, leaf
        self.limit, self.checkpoint = limit, check
        self.existing = existing
        self._publication = publication is True and existing is True
        self.api = _ArchiveApi()
        self.directories, self.files = {}, {}
        self.written, self.keep, self.cleanup_ok = 0, False, True
        self._close_started = self._close_ok = False

    def open(self):
        if self.parent.open() is not True:
            raise SevenZipError('无法建立解压目录保护')
        self._create_directory((), self.parent._handles[-1], self.leaf, create=not self.existing)
        return self

    def _create_directory(self, parts, parent, leaf, *, create=True):
        self.checkpoint()
        if len(self.directories) + len(self.files) >= MAX_ENTRIES + 3:
            raise SevenZipError('解压目录数量超过安全上限')
        handle = (_publication_directory(self.api, parent, leaf)
                  if self._publication and not parts
                  else self.api.relative(parent, leaf, create=create, directory=True))
        entry = {'handle': handle, 'parent': parent, 'leaf': leaf,
                 'identity': None, 'disposal': None, 'deleted': False, 'owned': create}
        self.directories[parts] = entry
        self.parent._check_directory(handle)
        entry['identity'] = self.api.identity(handle)
        return handle

    def check(self):
        self.checkpoint()
        root = self.directories.get(())
        if root is None or root['handle'] is None:
            raise SevenZipError('解压目录保护已关闭')
        self.parent._check_directory(root['handle'])
        if self.api.identity(root['handle']) != root['identity']:
            raise SevenZipError('解压目录身份发生变化')

    def directory(self, parts):
        self.check()
        for depth in range(1, len(parts) + 1):
            prefix = parts[:depth]
            if prefix not in self.directories:
                self._create_directory(prefix, self.directories[prefix[:-1]]['handle'], prefix[-1])
        return self.directories[parts]['handle']

    def file(self, parts, limit):
        self.check()
        if (type(limit) is not int or not 0 <= limit <= MAX_ARCHIVE_BYTES
                or parts in self.files or len(self.directories) + len(self.files) >= MAX_ENTRIES + 3):
            raise SevenZipError('解压成员资源限制无效')
        return _ExtractionFile(self, parts, limit)

    def verify_inventory(self):
        """Inspect names only inside already pinned directories, never recurse."""
        self.check()
        expected = {parts: set() for parts in self.directories}
        for parts in self.directories:
            if parts:
                expected[parts[:-1]].add(parts[-1])
        for parts in self.files:
            expected[parts[:-1]].add(parts[-1])
        count = 0
        for parts, names in expected.items():
            self.check()
            observed = set()
            with os.scandir(self.path.joinpath(*parts)) as entries:
                for entry in entries:
                    self.checkpoint()
                    count += 1
                    if count > MAX_ENTRIES + 3 or entry.name not in names:
                        raise SevenZipError('解压目录出现未登记成员')
                    observed.add(entry.name)
            if observed != names:
                raise SevenZipError('解压目录成员发生变化')

    def close(self):
        if self._close_started:
            return self._close_ok
        self._close_started = True
        try:
            if not self.cleanup_ok:
                return False
            for parts, member in list(self.files.items()):
                if member.close(self.keep) is not True:
                    return False
                del self.files[parts]
            if not self.files:
                child_counts = {parts: 0 for parts in self.directories}
                for parts in self.directories:
                    if parts and parts[:-1] in child_counts:
                        child_counts[parts[:-1]] += 1
                for parts in sorted(list(self.directories), key=len, reverse=True):
                    entry = self.directories[parts]
                    # Retain ancestors of any child whose close/delete failed.
                    if child_counts[parts]:
                        continue
                    if entry['handle'] is not None:
                        self.api.close(entry['handle'])
                        entry['handle'] = None
                    if not self.keep and entry['owned'] and not entry['deleted']:
                        if entry['disposal'] is None:
                            entry['disposal'] = self.api.relative(entry['parent'], entry['leaf'], directory=True, delete=True)
                        self.parent._check_directory(entry['disposal'])
                        if self.api.identity(entry['disposal']) != entry['identity']:
                            raise SevenZipError('解压清理目录身份不一致')
                        self.api.delete(entry['disposal'])
                        entry['deleted'] = True
                    if entry['disposal'] is not None:
                        self.api.close(entry['disposal'])
                        entry['disposal'] = None
                    del self.directories[parts]
                    if parts and parts[:-1] in child_counts:
                        child_counts[parts[:-1]] -= 1
            if not self.files and not self.directories:
                if self.parent.close() is not True:
                    return False
            self._close_ok = (self.cleanup_ok and not self.files and not self.directories
                              and not self.parent._handles)
            return self._close_ok
        except BaseException:
            return False
        finally:
            if not self._close_ok:
                self.cleanup_ok = False
                _retain_archive_resources(self)


def extract(archive, out_dir, password=None, on_progress=None,
            stop_event=None, overwrite=True, keep_paths=True):
    """Seal every private member before copying to a new owned output tree.

    The final directory may be partially visible during the bounded copy. An
    existing target is never overwritten. Failure cleanup touches only owned
    identities and empty directories; foreign content or uncertain cleanup
    stays retained and blocks further extraction. No recursive cleanup.
    """
    if _EXTRACTION_BLOCKED.is_set():
        raise SevenZipError('上次解压文件收尾不明，已阻止后续解压')
    deadline = time.monotonic() + OPERATION_TIMEOUT
    work = output = None
    def check():
        _archive_return_gate(lambda: _remaining(deadline, stop_event))
    try:
        check()
        source = _safe_path(archive)
        out = Path(out_dir).absolute()
        _relative(out.name)
        if os.path.lexists(out):
            raise SevenZipError('解压目标已存在，请选择新的空闲目录')
        with _execution_archive_input(source, MAX_ARCHIVE_BYTES) as incoming:
            import uuid
            work = _ExtractionTree(out.parent, '.fmjj-extract-' + uuid.uuid4().hex,
                                   MAX_ARCHIVE_BYTES + MAX_TOTAL_BYTES, check)
            work.open()
            snapshot = work.file(('archive' + source.suffix,), MAX_ARCHIVE_BYTES)
            while True:
                check()
                chunk = incoming.read(65536)
                if not chunk:
                    break
                snapshot.write(chunk)
            snapshot.seal()
            entries = list_archive_limited(snapshot.path, password=password, stop_event=stop_event,
                                           timeout=min(120, _remaining(deadline, stop_event)))
            files = [entry for entry in entries if not entry.is_dir]
            if any(Path(entry.path).suffix.casefold() not in SAFE_EXTRACT_SUFFIXES for entry in files):
                raise SevenZipError('压缩包含不在安全解压白名单内的文件类型')
            mapped = [tuple(_relative(entry.path if keep_paths else entry.name).parts) for entry in files]
            if len({tuple(part.casefold() for part in parts) for parts in mapped}) != len(mapped):
                raise SevenZipError('平铺解压包含重名文件')
            directories = [tuple(_relative(entry.path).parts) for entry in entries if keep_paths and entry.is_dir]
            work.directory(('output',))
            for parts in directories:
                work.directory(('output',) + parts)
            total, done, members = sum(entry.size for entry in files), 0, []
            for entry, parts in zip(files, mapped):
                check()
                member = work.file(('output',) + parts, entry.size)
                def consume(chunk):
                    nonlocal done
                    member.write(chunk)
                    done += len(chunk)
                    _progress(on_progress, min(98, int(done * 98 / max(1, total))), '正在安全解压')
                _, written = _execute(['x', '-so', '-spd', '-r-', '--', str(snapshot.path), entry.path],
                                      password=password, stop_event=stop_event,
                                      timeout=_remaining(deadline, stop_event), max_stdout=entry.size,
                                      stdout_sink=consume, cwd=str(work.path), check_resources=check)
                if written != entry.size or member.position != entry.size:
                    raise SevenZipError('解压输出大小与目录不符')
                member.seal()
                members.append((parts, member))
            work.verify_inventory()
            check()
            output = _ExtractionTree(out.parent, out.name, MAX_TOTAL_BYTES, check)
            output.open()
            for parts in directories:
                output.directory(parts)
            for parts, member in members:
                copied = output.file(parts, member.position)
                for chunk in member.blocks():
                    copied.write(chunk)
                copied.seal()
                if copied.digest.digest() != member.digest.digest() or copied.position != member.position:
                    raise SevenZipError('解压发布完整性校验失败')
            check()
            output.verify_inventory()
            output.keep = True
    except SevenZipError:
        raise
    except Exception:
        raise SevenZipError('安全解压失败，未覆盖已有文件') from None
    finally:
        if not _close_archive_resources(output, work):
            raise SevenZipError('解压文件收尾不明，已保留现场并阻止后续解压')
    check()
    _progress(on_progress, 100, '完成')
    check()


def test_archive(archive, password=None):
    deadline = time.monotonic() + OPERATION_TIMEOUT
    try:
        _archive_return_gate(lambda: _remaining(deadline))
        path = _safe_path(archive)
        with _execution_archive_input(path, MAX_ARCHIVE_BYTES):
            list_archive_limited(path, password=password, timeout=min(120, _remaining(deadline)))
            _execute(['t', '-bso0', '-bse0', '--', str(path)],
                     password=password, timeout=_remaining(deadline))
        _archive_return_gate(lambda: _remaining(deadline))
        return True, '完整'
    except Exception:
        return False, '压缩包校验失败，请检查完整性与口令'


def _level_args(fmt, level):
    return ['-mx0'] if level <= 0 else [f'-mx{max(1, min(9, level))}']


def _snapshot_compress_inputs(items, root, work, guards, check):
    """Freeze selected files and directories; native ZIP sees only exact files."""
    from archive_safety import archive_input, safe_component
    from .archive_output import _ArchiveReadOnlyDirectory
    import unicodedata
    pending = [(item, tuple(_relative(os.path.relpath(item, root)).parts), 0) for item in items]
    count, total, manifest_bytes = 0, 0, 0
    files, paths, selected, empty_directories = [], {}, set(), []

    def register(parts, directory):
        nonlocal manifest_bytes
        for part in parts:
            safe_component(part, max_length=255)
        key = unicodedata.normalize('NFC', '/'.join(parts)).casefold()
        if key in selected:
            raise SevenZipError('压缩输入包含重复或重叠的路径')
        selected.add(key)
        for depth in range(1, len(parts) + 1):
            name = '/'.join(parts[:depth])
            folded = unicodedata.normalize('NFC', name).casefold()
            kind = directory if depth == len(parts) else True
            previous = paths.get(folded)
            if previous is not None:
                if previous != (name, kind):
                    raise SevenZipError('压缩输入包含大小写或文件目录冲突')
            else:
                size = len(name.encode('utf-8')) + 2
                if len(paths) >= MAX_ENTRIES or manifest_bytes + size > MAX_LIST_BYTES:
                    raise SevenZipError('压缩输入清单超过安全上限')
                manifest_bytes += size
                paths[folded] = (name, kind)

    work.directory(('input',))
    while pending:
        check()
        path, parts, depth = pending.pop()
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        _safe_path(path, directory=directory)
        count += 1
        if count > MAX_ENTRIES or depth > 32:
            raise SevenZipError('压缩输入条目或层级超过安全上限')
        register(parts, directory)
        if directory:
            guard = _ArchiveReadOnlyDirectory(path)
            guards.append(guard)
            if guard.open() is not True:
                raise SevenZipError('无法建立压缩输入目录保护')
            work.directory(('input',) + parts)
            found = False
            with os.scandir(path) as entries:
                for entry in entries:
                    check()
                    found = True
                    if count + len(pending) >= MAX_ENTRIES:
                        raise SevenZipError('压缩输入条目超过安全上限')
                    child = tuple(_relative('/'.join(parts + (entry.name,))).parts)
                    pending.append((Path(entry.path), child, depth + 1))
            if not found:
                empty_directories.append('/'.join(parts))
        else:
            if not 0 <= info.st_size <= MAX_FILE_BYTES:
                raise SevenZipError('压缩输入文件超过安全上限')
            with archive_input(path, MAX_FILE_BYTES, allow_empty=True) as stream:
                pinned = os.fstat(stream.fileno())
                if (pinned.st_dev, pinned.st_ino, pinned.st_size) != (info.st_dev, info.st_ino, info.st_size):
                    raise SevenZipError('压缩输入身份发生变化')
                total += pinned.st_size
                if total > MAX_TOTAL_BYTES:
                    raise SevenZipError('压缩输入总量超过安全上限')
                member = work.file(('input',) + parts, pinned.st_size)
                while True:
                    check()
                    block = stream.read(65536)
                    if not block:
                        break
                    member.write(block)
                if member.position != pinned.st_size:
                    raise SevenZipError('压缩输入快照不完整')
                member.seal()
            files.append(('/'.join(parts), member))
    if not paths:
        raise SevenZipError('没有可压缩的文件或目录')
    return {'files': files,
            'directories': tuple(sorted(name for name, directory in paths.values() if directory)),
            'empty_directories': tuple(empty_directories)}


def _aes_zip_runtime():
    try:
        import pyzipper
    except (ImportError, OSError):
        raise SevenZipError('安全 ZIP 加密依赖不可用，未生成压缩包') from None
    return pyzipper


def _write_directory_zip(product, manifest, level, check, password=None):
    """Emit an exact manifest without giving a directory to a native scanner."""
    import zipfile

    class ForwardWriter:
        def write(self, data):
            check()
            return product.write(data)

        def tell(self):
            return product.position

        def seek(self, *args):
            raise OSError('forward-only ZIP output')

        def flush(self):
            product.check()
            product.owner.api.flush(product.writer)
            product.check()

    runtime = _aes_zip_runtime() if password else zipfile
    factory = runtime.AESZipFile if password else zipfile.ZipFile
    compression = zipfile.ZIP_STORED if level == 0 else zipfile.ZIP_DEFLATED
    with factory(ForwardWriter(), 'w', compression=compression,
                 compresslevel=level, allowZip64=True) as archive:
        if password:
            archive.setpassword(password.encode('utf-8'))
            archive.setencryption(runtime.WZ_AES, nbits=256, force_wz_aes_version=2)
        info_class = archive.zipinfo_cls if password else zipfile.ZipInfo
        for name in manifest['directories']:
            check()
            info = info_class(name + '/')
            info.external_attr = (stat.S_IFDIR | 0o755) << 16 | 0x10
            info.compress_type, info.file_size = zipfile.ZIP_STORED, 0
            archive.writestr(info, b'')
        for name, member in manifest['files']:
            check()
            info = info_class(name)
            info.external_attr = (stat.S_IFREG | 0o600) << 16
            info.compress_type, info.file_size = compression, member.position
            info._compresslevel = level
            with archive.open(info, 'w', force_zip64=member.position > zipfile.ZIP64_LIMIT) as outgoing:
                for block in member.blocks():
                    check()
                    written = outgoing.write(block)
                    if type(written) is not int or written != len(block):
                        raise SevenZipError('ZIP 成员写入不完整')
    check()


def _validate_aes_zip_headers(stream, archive, entries, check):
    """Check raw AES/ZIP64 metadata which pyzipper does not cross-check."""
    import struct

    def reject():
        raise SevenZipError('ZIP 加密成员结构校验失败')

    def read_at(offset, count, end):
        check()
        if offset < 0 or count < 0 or offset + count > end:
            reject()
        stream.seek(offset)
        data = stream.read(count)
        if len(data) != count:
            reject()
        return data

    def extras(raw):
        fields, position = {}, 0
        while position < len(raw):
            check()
            if position + 4 > len(raw):
                reject()
            kind, size = struct.unpack_from('<2H', raw, position)
            position += 4
            if kind not in (0x0001, 0x9901) or kind in fields or position + size > len(raw):
                reject()
            fields[kind] = raw[position:position + size]
            position += size
        return fields

    file_size = os.fstat(stream.fileno()).st_size
    cursor, previous_end = archive.start_dir, 0
    if archive.comment:
        reject()
    for info in entries:
        central = read_at(cursor, 46, file_size)
        if central[:4] != b'PK\x01\x02':
            reject()
        flags, method = struct.unpack_from('<2H', central, 8)
        crc, packed, plain = struct.unpack_from('<3L', central, 16)
        name_size, extra_size, comment_size, disk = struct.unpack_from('<4H', central, 28)
        external, offset = struct.unpack_from('<2L', central, 38)
        if (method != 99 or flags != info.flag_bits or flags & ~0x809 or flags & 9 != 9
                or crc or disk or comment_size or info.comment or external != info.external_attr):
            reject()
        raw = read_at(cursor + 46, name_size + extra_size, file_size)
        raw_name, extra = raw[:name_size], extras(raw[name_size:])
        if not raw_name or raw_name != info.filename.encode('utf-8'):
            reject()
        aes = struct.pack('<H2sBH', 2, b'AE', 3, info.compress_type)
        if extra.get(0x9901) != aes:
            reject()
        values = [plain, packed, offset]
        extended = extra.get(0x0001, b'')
        needed = sum(value == 0xffffffff for value in values)
        if len(extended) != 8 * needed or (0x0001 in extra) != bool(needed):
            reject()
        position = 0
        for index, value in enumerate(values):
            if value == 0xffffffff:
                values[index] = struct.unpack_from('<Q', extended, position)[0]
                position += 8
        plain, packed, offset = values
        if ((plain, packed, offset) != (info.file_size, info.compress_size, info.header_offset)
                or offset != previous_end):
            reject()
        cursor += 46 + name_size + extra_size
        local = read_at(offset, 30, archive.start_dir)
        local_flags, local_method = struct.unpack_from('<2H', local, 6)
        local_crc, local_packed, local_plain = struct.unpack_from('<3L', local, 14)
        local_name_size, local_extra_size = struct.unpack_from('<2H', local, 26)
        if (local[:4] != b'PK\x03\x04' or local_flags != flags or local_method != 99
                or local_crc or local[10:14] != central[12:16]):
            reject()
        local_raw = read_at(offset + 30, local_name_size + local_extra_size, archive.start_dir)
        local_extra = extras(local_raw[local_name_size:])
        if local_raw[:local_name_size] != raw_name or local_extra.get(0x9901) != aes:
            reject()
        zip64 = 0x0001 in local_extra
        if zip64:
            if (local_extra[0x0001] != struct.pack('<2Q', 0, 0)
                    or (local_packed, local_plain) not in ((0, 0), (0xffffffff, 0xffffffff))):
                reject()
        elif local_packed or local_plain:
            reject()
        descriptor_at = offset + 30 + local_name_size + local_extra_size + packed
        descriptor_size = 24 if zip64 else 16
        descriptor = read_at(descriptor_at, descriptor_size, archive.start_dir)
        signature, checksum, actual_packed, actual_plain = struct.unpack(
            '<4sLQQ' if zip64 else '<4s3L', descriptor)
        if (signature != b'PK\x07\x08' or checksum
                or (actual_packed, actual_plain) != (packed, plain)):
            reject()
        previous_end = descriptor_at + descriptor_size
    if previous_end != archive.start_dir:
        reject()
    check()


def _validate_encrypted_directory_zip(product, manifest, check, seconds, password):
    """Authenticate every AES member, including zero-length directories."""
    from archive_safety import safe_component, zip_directory_input
    import unicodedata
    import zipfile

    runtime = _aes_zip_runtime()
    expected = {name + '/': (True, 0, None) for name in manifest['directories']}
    expected.update({name: (False, member.position, member) for name, member in manifest['files']})
    check()
    with zip_directory_input(product.path, max_archive=MAX_FILE_BYTES,
                             max_entries=MAX_ENTRIES, seconds=seconds) as stream:
        with runtime.AESZipFile(stream, 'r') as archive:
            entries = archive.infolist()
            if not entries or len(entries) != len(expected) or len(entries) > MAX_ENTRIES:
                raise SevenZipError('ZIP 输出成员与输入清单不一致')
            seen, declared = set(), 0
            for info in entries:
                check()
                name = info.filename
                parts = name.rstrip('/').split('/')
                folded = unicodedata.normalize('NFC', name.rstrip('/')).casefold()
                if (name not in expected or folded in seen or not name or len(name) > 2048
                        or getattr(info, 'orig_filename', name) != name or len(parts) > 32):
                    raise SevenZipError('ZIP 输出成员名称不安全')
                for part in parts:
                    safe_component(part, max_length=255)
                seen.add(folded)
                directory, size, member = expected[name]
                attributes = ((stat.S_IFDIR | 0o755) << 16 | 0x10 if directory
                              else (stat.S_IFREG | 0o600) << 16)
                if (info.is_dir() is not directory or info.file_size != size
                        or info.external_attr != attributes or info.flag_bits & ~0x809
                        or info.flag_bits & 9 != 9 or info.CRC
                        or getattr(info, 'wz_aes_version', None) != 2
                        or getattr(info, 'wz_aes_vendor_id', None) != b'AE'
                        or getattr(info, 'wz_aes_strength', None) != 3
                        or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or not 0 <= size <= MAX_FILE_BYTES
                        or not 28 <= info.compress_size <= MAX_FILE_BYTES
                        or (directory and (info.compress_type != zipfile.ZIP_STORED
                                          or info.compress_size != 28))
                        or (info.compress_type == zipfile.ZIP_STORED and info.compress_size != size + 28)):
                    raise SevenZipError('ZIP 输出加密、类型或大小校验失败')
                declared += size
                if declared > MAX_TOTAL_BYTES:
                    raise SevenZipError('ZIP 输出总量超过安全上限')
            _validate_aes_zip_headers(stream, archive, entries, check)
            expanded = 0
            for info in entries:
                check()
                directory, size, member = expected[info.filename]
                digest, done = hashlib.sha256(), 0
                with archive.open(info, pwd=password.encode('utf-8')) as incoming:
                    # pyzipper 0.4 clips plaintext to central file_size before
                    # returning it. One bounded sentinel byte exposes hidden
                    # plaintext and lets real codec EOF trigger HMAC checking.
                    if (type(getattr(incoming, '_left', None)) is not int
                            or type(getattr(incoming, '_compress_left', None)) is not int
                            or getattr(incoming, '_eof', None) is not False):
                        raise SevenZipError('ZIP 加密读取接口不受支持')
                    incoming._left = size + 1
                    while True:
                        check()
                        block = incoming.read(min(65536, size - done + 1, MAX_TOTAL_BYTES - expanded + 1))
                        if not block:
                            break
                        done += len(block)
                        expanded += len(block)
                        if done > size or expanded > MAX_TOTAL_BYTES:
                            raise SevenZipError('ZIP 输出实际数据超过安全上限')
                        digest.update(block)
                    if done != size or incoming._eof is not True or incoming._compress_left != 0:
                        raise SevenZipError('ZIP 加密成员未完整认证')
                    if info.compress_type == zipfile.ZIP_DEFLATED:
                        codec = getattr(incoming, '_decompressor', None)
                        if (getattr(codec, 'eof', None) is not True
                                or getattr(codec, 'unconsumed_tail', None) != b''
                                or getattr(codec, 'unused_data', None) != b''):
                            raise SevenZipError('ZIP 压缩流未完整结束')
                if not directory and digest.digest() != member.digest.digest():
                    raise SevenZipError('ZIP 输出成员内容不一致')
                check()
    check()


def _validate_directory_zip(product, manifest, check, seconds, password=None):
    """Bound directory allocation, then verify the exact names, types and SHA."""
    if password:
        return _validate_encrypted_directory_zip(product, manifest, check, seconds, password)
    from archive_safety import BoundedZip
    import zipfile

    check()
    expected = {name + '/': (True, 0, None) for name in manifest['directories']}
    expected.update({name: (False, member.position, member) for name, member in manifest['files']})
    with BoundedZip(product.path, max_archive=MAX_FILE_BYTES, max_entries=MAX_ENTRIES,
                    max_member=MAX_FILE_BYTES, max_total=MAX_TOTAL_BYTES,
                    max_ratio=MAX_TOTAL_BYTES, seconds=seconds) as archive:
        if archive.infos.keys() != expected.keys():
            raise SevenZipError('ZIP 输出成员与输入清单不一致')
        expanded = 0
        for name, (directory, size, member) in expected.items():
            check()
            info = archive.infos[name]
            if info.is_dir() is not directory or info.file_size != size:
                raise SevenZipError('ZIP 输出成员类型或大小不一致')
            if directory:
                if info.compress_size or info.CRC:
                    raise SevenZipError('ZIP 目录成员包含非空数据')
                continue
            digest, done = hashlib.sha256(), 0
            with archive.archive.open(info) as incoming:
                # A sentinel exposes hidden plaintext instead of letting
                # ZipExtFile clip it to the declared size before codec EOF.
                if (type(getattr(incoming, '_left', None)) is not int
                        or type(getattr(incoming, '_compress_left', None)) is not int
                        or getattr(incoming, '_eof', None) is not False):
                    raise SevenZipError('ZIP 读取接口不受支持')
                incoming._left = size + 1
                while True:
                    check()
                    archive.check()
                    block = incoming.read(min(65536, size - done + 1,
                                              MAX_TOTAL_BYTES - expanded + 1))
                    if not block:
                        break
                    done += len(block)
                    expanded += len(block)
                    if done > size or expanded > MAX_TOTAL_BYTES:
                        raise SevenZipError('ZIP 输出实际数据超过安全上限')
                    digest.update(block)
                if done != size or incoming._eof is not True or incoming._compress_left != 0:
                    raise SevenZipError('ZIP 成员未完整读取')
                if info.compress_type == zipfile.ZIP_DEFLATED:
                    codec = getattr(incoming, '_decompressor', None)
                    if (getattr(codec, 'eof', None) is not True
                            or getattr(codec, 'unconsumed_tail', None) != b''
                            or getattr(codec, 'unused_data', None) != b''):
                        raise SevenZipError('ZIP 压缩流未完整结束')
            if digest.digest() != member.digest.digest():
                raise SevenZipError('ZIP 输出成员内容不一致')
            archive.check()
    check()


def compress(paths, out_file, fmt='7z', level=5, password=None, on_progress=None,
             stop_event=None, volume_mb=0):
    """Stream non-volume ZIP to an owned, byte-bounded manifest writer.

    The supported native runtime rejects forward-only 7z output. That format
    and volumes fail closed. Every ZIP uses the frozen manifest streaming
    writer and full bounded payload verification. With a password every
    member, including directories, uses AES-256 AE-2 and is authenticated.
    ZIP output is at most 16 GiB.
    No pathname output or recursive
    cleanup fallback exists. A same-directory stage is fully sealed before
    a handle-bound no-clobber rename exposes the final name. A publication
    survives later close failure or cancellation.
    """
    work = output = None
    guards = []
    deadline = time.monotonic() + OPERATION_TIMEOUT
    def check():
        _archive_return_gate(lambda: _remaining(deadline, stop_event))
    try:
        check()
        if _EXTRACTION_BLOCKED.is_set():
            raise SevenZipError('上次归档文件收尾不明，已阻止后续压缩')
        _password_input(password)
        if (type(fmt) is not str or fmt not in ('7z', 'zip')
                or type(level) is not int or not 0 <= level <= 9
                or type(volume_mb) is not int or volume_mb < 0
                or isinstance(paths, (str, bytes, os.PathLike))):
            raise SevenZipError('压缩参数不受支持')
        if fmt != 'zip' or volume_mb:
            raise SevenZipError('安全压缩当前仅支持非分卷 ZIP；7z 与分卷暂不可用')
        out = Path(out_file).absolute()
        _relative(out.name)
        _safe_path(out.parent, directory=True)
        if os.path.lexists(out):
            raise SevenZipError('压缩目标已存在，请选择新的文件名')
        items = []
        for path in paths:
            check()
            if len(items) >= MAX_ENTRIES:
                raise SevenZipError('压缩输入条目超过安全上限')
            items.append(_safe_path(path, directory=Path(path).is_dir()))
        if not items:
            raise SevenZipError('没有可压缩的文件')
        if any(item.is_dir() and (out == item or item in out.parents) for item in items):
            raise SevenZipError('压缩包不能放在待压缩的目录内部')
        root = items[0].parent if len(items) == 1 else Path(os.path.commonpath(
            [str(p if p.is_dir() else p.parent) for p in items]))
        import uuid
        work = _ExtractionTree(out.parent, '.fmjj-compress-' + uuid.uuid4().hex,
                               MAX_TOTAL_BYTES + MAX_FILE_BYTES + MAX_LIST_BYTES, check)
        work.open()
        manifest = _snapshot_compress_inputs(items, root, work, guards, check)
        product = work.file(('archive.zip',), MAX_FILE_BYTES)
        _progress(on_progress, 0, '正在压缩')
        work.verify_inventory()
        if password:
            _write_directory_zip(product, manifest, level, check, password=password)
        else:
            _write_directory_zip(product, manifest, level, check)
        written = product.position
        if not written or written != product.position:
            raise SevenZipError('压缩输出大小无效')
        product.seal()
        work.verify_inventory()
        if password:
            _validate_directory_zip(product, manifest, check, _remaining(deadline, stop_event),
                                    password=password)
        else:
            _validate_directory_zip(product, manifest, check, _remaining(deadline, stop_event))
        work.verify_inventory()
        output = _ExtractionTree(out.parent.parent, out.parent.name, MAX_FILE_BYTES, check,
                                 existing=True, publication=True)
        output.open()
        published = output.file(('.fmjj-publish-' + uuid.uuid4().hex,), product.position)
        for block in product.blocks():
            published.write(block)
        published.seal(for_publication=True)
        if published.digest.digest() != product.digest.digest() or published.position != product.position:
            raise SevenZipError('压缩输出发布完整性校验失败')
        # The final stage is independently sealed. No source snapshot is
        # read again; release its read-only directory pins before rename.
        # A first cleanup failure must prevent publication and success.
        if not _close_archive_resources(None, work, guards):
            output.cleanup_ok = False
            _retain_archive_resources(output, work, *guards)
            raise SevenZipError('压缩输入收尾不明，未发布最终文件')
        check()
        published.publish(out.name)
        output.keep = True
    except SevenZipError:
        raise
    except Exception:
        raise SevenZipError('压缩失败，未覆盖已有文件') from None
    finally:
        if not _close_archive_resources(output, work, guards):
            raise SevenZipError('压缩文件收尾不明，已保留现场并阻止后续归档')
    check()
    _progress(on_progress, 100, '完成')
    check()


def default_extract_dir(archive) -> Path:
    """双击压缩包时默认解开到「同名文件夹」。"""
    p = Path(archive)
    base = p
    while base.suffix.lower() in ARCHIVE_SUFFIXES and base.suffix:
        base = base.with_suffix("")
    return base if base != p else p.with_name(p.stem + "_解压")
