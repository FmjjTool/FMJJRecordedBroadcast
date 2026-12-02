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

import os
import ctypes
import math
import re
import shutil
import stat
import tempfile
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
_RETAINED_PROGRAMS = []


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


def find_7z() -> str:
    """Select and recheck the current source; cache contents never grant trust."""
    from .sevenzip_runtime import select, SevenZipRuntimeError
    if _EXECUTION_BLOCKED.is_set():
        raise SevenZipError('7-Zip 上次执行收尾不明，请重启程序后检查')
    try:
        return select(bin_dir())
    except SevenZipRuntimeError as exc:
        raise SevenZipError(str(exc)) from None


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
    from .process_tree import create_kill_job, assign_job, terminate_job
    from .sevenzip_runtime import Program
    from .subprocess_guard import _resume_windows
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
    if _EXECUTION_BLOCKED.is_set():
        raise SevenZipError('7-Zip 上次执行收尾不明，请重启程序后检查')
    deadline = time.monotonic() + timeout
    _remaining(deadline, stop_event)
    if not _PROCESS_SLOTS.acquire(blocking=False):
        raise SevenZipError('压缩包操作繁忙，请稍后重试')
    proc, job, program = None, None, None
    threads, faults, captured, counts = [], [], bytearray(), [0, 0]
    try:
        program = Program(bin_dir(), cwd)
        program.__enter__()
        _remaining(deadline, stop_event)
        job = create_kill_job()
        if not job or not _limit_job(job):
            raise SevenZipError('无法建立安全子进程边界')
        program.check()
        proc = subprocess.Popen(
            [str(program.path), '-sccUTF-8', *args], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, stdin=subprocess.PIPE if data else subprocess.DEVNULL,
            creationflags=_NO_WINDOW | 4, bufsize=0, cwd=str(program.cwd),
            env=program.env, shell=False, close_fds=True)
        if not assign_job(job, proc):
            raise SevenZipError('无法建立安全子进程边界')
        _remaining(deadline, stop_event)
        program.check()
        _resume_windows(proc)

        def read_output(stream, index, limit):
            try:
                while True:
                    chunk = stream.read(min(65536, max(1, limit - counts[index] + 1)))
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
            except Exception:
                faults.append('读取或保存压缩包输出失败')

        for index, stream, limit in ((0, proc.stdout, max_stdout), (1, proc.stderr, 65536)):
            thread = threading.Thread(target=read_output, args=(stream, index, limit), daemon=True)
            threads.append(thread)
            thread.start()
        if data:
            proc.stdin.write(data)
            proc.stdin.close()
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
        if proc.returncode != 0:
            raise SevenZipError('压缩包操作失败，请检查完整性与口令', proc.returncode)
        return bytes(captured), counts[0]
    except SevenZipError:
        raise
    except Exception:
        raise SevenZipError('压缩包操作失败，未发布输出') from None
    finally:
        cleanup_ok = True
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill(); proc.wait(timeout=2)
                except Exception:
                    cleanup_ok = False
        if job:
            try:
                if not terminate_job(job):
                    cleanup_ok = False
            except Exception:
                cleanup_ok = False
        for thread in threads:
            try:
                thread.join(2)
            except Exception:
                if thread.is_alive():
                    cleanup_ok = False
            if thread.is_alive():
                cleanup_ok = False
        if proc is not None:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        cleanup_ok = False
        try:
            if program is not None:
                if not cleanup_ok or not program.close():
                    _RETAINED_PROGRAMS.append(program)
                    cleanup_ok = False
        finally:
            _PROCESS_SLOTS.release()
        if not cleanup_ok:
            _EXECUTION_BLOCKED.set()
            raise SevenZipError('7-Zip 执行收尾不明，已阻止后续启动')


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
            or not 0 < max_output_bytes <= MAX_LIST_BYTES
            or not 0 < max_line_bytes <= MAX_LINE_BYTES):
        raise SevenZipError('压缩包目录限制无效')
    total_limit = MAX_TOTAL_BYTES if max_total_size is None else min(max_total_size, MAX_TOTAL_BYTES)
    try:
        path = _safe_path(archive)
        if not 0 < path.stat().st_size <= MAX_ARCHIVE_BYTES:
            raise SevenZipError('压缩包大小超过安全上限或为空')
        raw, _ = _execute(['l', '-slt', '--', str(path)], password=password,
                           timeout=min(timeout, 120), stop_event=stop_event,
                           max_stdout=max_output_bytes, cwd=str(path.parent))
        entries = _parse_listing(raw, max_entries=max_entries, max_line_bytes=max_line_bytes,
                                 max_total_size=total_limit)
        unpacked = sum(e.size for e in entries if not e.is_dir)
        packed = sum(e.packed for e in entries if not e.is_dir)
        if unpacked > min(path.stat().st_size, packed or path.stat().st_size) * MAX_RATIO:
            raise SevenZipError('压缩包压缩比超过安全上限')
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


def extract(archive, out_dir, password=None, on_progress=None,
            stop_event=None, overwrite=True, keep_paths=True):
    """预检后逐项向私有目录输出；全部校验成功才发布新的目标目录。

    已存在的目标目录一律拒绝，overwrite 保留兼容签名但不授权覆盖用户数据。
    密码仅通过 stdin 传递；7z 无权按包内路径直接创建输出文件。
    """
    deadline = time.monotonic() + OPERATION_TIMEOUT
    work = None
    try:
        _remaining(deadline, stop_event)
        source = _safe_path(archive)
        out = Path(out_dir).absolute()
        _relative(out.name)
        _safe_path(out.parent, directory=True)
        if out.exists() or out.is_symlink():
            raise SevenZipError('解压目标已存在，请选择新的空闲目录')
        work = Path(tempfile.mkdtemp(prefix='.fmjj-extract-', dir=out.parent))
        snapshot = work / ('archive' + source.suffix)
        before = source.stat()
        if not 0 < before.st_size <= MAX_ARCHIVE_BYTES:
            raise SevenZipError('压缩包大小超过安全上限或为空')
        with source.open('rb') as incoming, snapshot.open('xb') as stored:
            opened = os.fstat(incoming.fileno())
            if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
                    before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns):
                raise SevenZipError('压缩包在读取期间发生变化')
            copied = 0
            while True:
                _remaining(deadline, stop_event)
                chunk = incoming.read(min(262144, before.st_size - copied + 1))
                if not chunk:
                    break
                copied += len(chunk)
                if copied > before.st_size:
                    raise SevenZipError('压缩包在读取期间发生变化')
                stored.write(chunk)
            after = os.fstat(incoming.fileno())
        if copied != before.st_size or (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise SevenZipError('压缩包在读取期间发生变化')
        entries = list_archive_limited(snapshot, password=password, stop_event=stop_event,
                                       timeout=min(120, _remaining(deadline, stop_event)))
        files = [e for e in entries if not e.is_dir]
        if any(Path(e.path).suffix.casefold() not in SAFE_EXTRACT_SUFFIXES for e in files):
            raise SevenZipError('压缩包含不在安全解压白名单内的文件类型')
        mapped = [PurePosixPath(e.path) if keep_paths else PurePosixPath(e.name) for e in files]
        if len({str(p).casefold() for p in mapped}) != len(mapped):
            raise SevenZipError('平铺解压包含重名文件')
        stage = work / 'output'; stage.mkdir()
        for entry in entries:
            if keep_paths and entry.is_dir:
                (stage / entry.path).mkdir(parents=True, exist_ok=True)
        total, done = sum(e.size for e in files), 0
        for entry, relative in zip(files, mapped):
            _remaining(deadline, stop_event)
            destination = stage.joinpath(*relative.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open('xb') as handle:
                def consume(chunk):
                    nonlocal done
                    handle.write(chunk); done += len(chunk)
                    _progress(on_progress, min(99, int(done * 100 / max(1, total))), '正在安全解压')
                _, written = _execute(['x', '-so', '-spd', '-r-', '--', str(snapshot), entry.path],
                                      password=password, stop_event=stop_event,
                                      timeout=_remaining(deadline, stop_event),
                                      max_stdout=entry.size, stdout_sink=consume, cwd=str(work))
                if written != entry.size:
                    raise SevenZipError('解压输出大小与目录不符')
                handle.flush(); os.fsync(handle.fileno())
        _remaining(deadline, stop_event)
        _safe_path(out.parent, directory=True)
        if out.exists() or out.is_symlink():
            raise SevenZipError('解压目标发生变化，未发布输出')
        # 同盘原子发布；Windows rename 不覆盖已存在目录。
        os.rename(stage, out)
        _progress(on_progress, 100, '完成')
    except SevenZipError:
        raise
    except Exception:
        raise SevenZipError('安全解压失败，未覆盖已有文件') from None
    finally:
        if work is not None:
            try:
                shutil.rmtree(work)
            except OSError:
                pass


def test_archive(archive, password=None):
    try:
        list_archive_limited(archive, password=password)
        _execute(['t', '-bso0', '-bse0', '--', str(_safe_path(archive))],
                 password=password, timeout=OPERATION_TIMEOUT)
        return True, '完整'
    except SevenZipError:
        return False, '压缩包校验失败，请检查完整性与口令'


def _level_args(fmt, level):
    return ['-mx0'] if level <= 0 else [f'-mx{max(1, min(9, level))}']


def _check_compress_inputs(items, deadline, stop_event):
    """递归读取前先核对全部输入，不允许子目录链接把选择范围扩到外部。"""
    pending = [(item, 0) for item in items]
    count, total = 0, 0
    while pending:
        _remaining(deadline, stop_event)
        path, depth = pending.pop()
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        _safe_path(path, directory=directory)
        count += 1
        if count > MAX_ENTRIES or depth > 32:
            raise SevenZipError('压缩输入条目或层级超过安全上限')
        if directory:
            with os.scandir(path) as entries:
                for entry in entries:
                    _remaining(deadline, stop_event)
                    if count + len(pending) >= MAX_ENTRIES:
                        raise SevenZipError('压缩输入条目超过安全上限')
                    pending.append((Path(entry.path), depth + 1))
        else:
            if not 0 <= info.st_size <= MAX_FILE_BYTES:
                raise SevenZipError('压缩输入文件超过安全上限')
            total += info.st_size
            if total > MAX_TOTAL_BYTES:
                raise SevenZipError('压缩输入总量超过安全上限')


def compress(paths, out_file, fmt='7z', level=5, password=None, on_progress=None,
             stop_event=None, volume_mb=0):
    """使用有界进程执行；口令从 stdin 读取，输出先在同盘暂存。"""
    work = None
    published = []
    deadline = time.monotonic() + OPERATION_TIMEOUT
    try:
        _remaining(deadline, stop_event)
        _password_input(password)
        if fmt not in ('7z', 'zip') or type(volume_mb) is not int or volume_mb < 0:
            raise SevenZipError('压缩参数不受支持')
        out = Path(out_file).absolute()
        _relative(out.name)
        _safe_path(out.parent, directory=True)
        if out.exists():
            raise SevenZipError('压缩目标已存在，请选择新的文件名')
        items = []
        for path in paths:
            _remaining(deadline, stop_event)
            if len(items) >= MAX_ENTRIES:
                raise SevenZipError('压缩输入条目超过安全上限')
            items.append(_safe_path(path, directory=Path(path).is_dir()))
        if not items:
            raise SevenZipError('没有可压缩的文件')
        if any(item.is_dir() and (out == item or item in out.parents) for item in items):
            raise SevenZipError('压缩包不能放在待压缩的目录内部')
        _check_compress_inputs(items, deadline, stop_event)
        root = items[0].parent if len(items) == 1 else Path(os.path.commonpath(
            [str(p if p.is_dir() else p.parent) for p in items]))
        names = [os.path.relpath(p, root) for p in items]
        work = Path(tempfile.mkdtemp(prefix='.fmjj-compress-', dir=out.parent))
        staged = work / out.name
        args = ['a', '-bso0', '-bsp0', '-bse0', f'-t{fmt}', *_level_args(fmt, level)]
        if password:
            args.append('-p')
            args.append('-mhe=on' if fmt == '7z' else '-mem=AES256')
        if volume_mb:
            args.append(f'-v{volume_mb}m')
        args.extend(['--', str(staged), *names])
        _progress(on_progress, 0, '正在压缩')
        def check_output():
            products = list(work.iterdir())
            if (len(products) > MAX_ENTRIES or any(p.is_symlink() for p in products)
                    or sum(p.stat().st_size for p in products) > MAX_ARCHIVE_BYTES):
                raise SevenZipError('压缩输出超过安全上限')
        _execute(args, password=password, timeout=_remaining(deadline, stop_event),
                 stop_event=stop_event, cwd=str(root), check_resources=check_output)
        products = list(work.iterdir())
        if (not products or len(products) > MAX_ENTRIES
                or sum(p.stat().st_size for p in products) > MAX_ARCHIVE_BYTES):
            raise SevenZipError('压缩输出超过安全上限或为空')
        for product in products:
            _safe_path(product)
            if not (product.name == out.name or re.fullmatch(re.escape(out.name) + r'\.\d{3,6}', product.name)):
                raise SevenZipError('压缩输出格式不受支持')
            if (out.parent / product.name).exists():
                raise SevenZipError('压缩目标已存在，未覆盖原文件')
        if _cancelled(stop_event):
            raise SevenZipError('已停止')
        for product in products:
            destination = out.parent / product.name
            os.rename(product, destination); published.append(destination)
        _progress(on_progress, 100, '完成')
    except Exception as exc:
        for product in published:
            try:
                product.unlink()
            except OSError:
                pass
        if isinstance(exc, SevenZipError):
            raise
        raise SevenZipError('压缩失败，未覆盖已有文件') from None
    finally:
        if work is not None:
            try:
                shutil.rmtree(work)
            except OSError:
                pass


def default_extract_dir(archive) -> Path:
    """双击压缩包时默认解开到「同名文件夹」。"""
    p = Path(archive)
    base = p
    while base.suffix.lower() in ARCHIVE_SUFFIXES and base.suffix:
        base = base.with_suffix("")
    return base if base != p else p.with_name(p.stem + "_解压")
