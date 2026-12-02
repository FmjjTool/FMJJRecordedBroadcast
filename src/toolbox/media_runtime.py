"""Select user-installed media tools without weakening managed package pins.

An explicit local setting, or an absolute directory in the user's PATH, is a
local-software trust decision; neither a PE header nor a version string proves
publisher provenance. Application-managed and bundled tools still require the
independent pinned archive and exact pair. No local receipt establishes trust.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import stat
import struct
import sys

from .component_assets import FFMPEG_ARCHIVE
from .component_install import verify_ffmpeg
from .component_trust import ComponentTrustError, _checked_path, _is_link

_LOCAL_ERROR = 'FFmpeg 本地工具路径或程序形态不安全，已停止执行'
_CONFIG_ERROR = '无法读取 FFmpeg 位置设置，已停止选择程序'
_RESERVED = {'con', 'prn', 'aux', 'nul', 'clock$',
             *(f'com{i}' for i in range(1, 10)), *(f'lpt{i}' for i in range(1, 10))}


def _absolute_path(value) -> Path:
    raw = os.fspath(value)
    if (not isinstance(raw, str) or not raw or len(raw) > 32760
            or any(ord(c) < 32 or ord(c) == 127 for c in raw)
            or raw.startswith(('\\\\', '//'))
            or any(c in raw for c in '<>"|?*')):
        raise ComponentTrustError(_LOCAL_ERROR)
    parts = raw.replace('\\', '/').split('/')
    path = Path(raw)
    if (not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ':'
            or not path.drive[0].isalpha()
            or any(part in ('.', '..') or part.rstrip(' .') != part or ':' in part
                   or part.split('.', 1)[0].casefold() in _RESERVED
                   for part in parts[1:] if part)):
        raise ComponentTrustError(_LOCAL_ERROR)
    return path


def _application_root() -> Path:
    return (Path(sys.executable).absolute().parent if getattr(sys, 'frozen', False)
            else Path(__file__).absolute().parents[2])


def _fixed_drive(path: Path) -> bool:
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    function = kernel.GetDriveTypeW
    function.argtypes, function.restype = [ctypes.c_wchar_p], ctypes.c_uint
    return function(path.anchor) == 3  # DRIVE_FIXED; excludes mapped network drives.


def _configured_location() -> str:
    try:
        from .config_manager import load_convert_config_readonly
        settings = load_convert_config_readonly()
        value = settings.get('ffmpeg_path', '')
        if (not isinstance(value, str)
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ValueError
        return value.strip()
    except Exception:
        raise ComponentTrustError(_CONFIG_ERROR) from None


def _existing(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def _path_directories() -> list[Path]:
    raw = os.environ.get('PATH', '')
    if len(raw) > 131072:
        raise ComponentTrustError(_LOCAL_ERROR)
    entries = raw.split(';')
    if len(entries) > 2048:
        raise ComponentTrustError(_LOCAL_ERROR)
    result, seen = [], set()
    cwd = Path.cwd()
    for entry in entries:
        if any(ord(c) < 32 or ord(c) == 127 for c in entry):
            continue
        entry = entry.strip()
        if len(entry) >= 2 and entry[0] == entry[-1] == '"':
            entry = entry[1:-1]
        try:
            directory = _absolute_path(entry)
            if directory == cwd or directory in seen or not _fixed_drive(directory):
                continue
        except (ComponentTrustError, OSError, ValueError):
            continue
        seen.add(directory)
        result.append(directory)
    return result


def _managed_roots() -> list[Path]:
    roots = []
    for key in ('LOCALAPPDATA', 'APPDATA'):
        raw = os.environ.get(key)
        if raw:
            root = _absolute_path(raw) / 'FengMingToolbox' / 'ffmpeg'
            if root not in roots:
                roots.append(root)
    return roots


def media_executable_source(value) -> str:
    """Classify paths only; a 'local' result is not permission to execute."""
    path = _absolute_path(value)
    app = _absolute_path(_application_root())
    if (path.parent == app or path.is_relative_to(app / 'bin')
            or path.is_relative_to(app / 'ffmpeg')
            or any(path.is_relative_to(root) for root in _managed_roots())):
        return 'managed'
    # Do not relabel an older managed location when AppData has since changed.
    parts = [part.casefold() for part in path.parts]
    if any(parts[index:index + 2] == ['fengmingtoolbox', 'ffmpeg']
           for index in range(len(parts) - 1)):
        return 'managed'
    return 'local'


def media_executable_candidates(*, probe=False) -> list[str]:
    """Choose one source; an invalid selected tool never falls through to another."""
    try:
        if os.name != 'nt' or type(probe) is not bool:
            raise ValueError
        name = 'ffprobe.exe' if probe else 'ffmpeg.exe'
        raw = _configured_location()
        if raw:
            custom = _absolute_path(raw)
            if not _existing(custom):
                return []
            if custom.is_dir():
                candidate = custom / name
            elif custom.name.lower() == 'ffmpeg.exe':
                candidate = custom.with_name(name) if probe else custom
            else:
                raise ValueError
            return [str(candidate)] if _existing(candidate) else []
        for directory in _path_directories():
            candidate = directory / name
            if _existing(candidate):
                return [str(candidate)]
        app = _absolute_path(_application_root())
        for directory in (app, app / 'bin', app / 'ffmpeg' / 'bin', app / 'ffmpeg'):
            candidate = directory / name
            if _existing(candidate):
                return [str(candidate)]
        for root in _managed_roots():
            candidate = root / FFMPEG_ARCHIVE.version / 'bin' / name
            if _existing(candidate):
                return [str(candidate)]
        return []
    except ComponentTrustError:
        raise
    except Exception:
        raise ComponentTrustError(_LOCAL_ERROR) from None


def _identity(info):
    # Windows stat/fstat differ in permission bits and ctime semantics on 3.12.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _verify_local_pe(path: Path) -> str:
    """Check file shape and read consistency, never publisher authenticity."""
    _checked_path(path)
    before = path.lstat()
    if not 64 <= before.st_size <= 512 * 1024**2:
        raise ComponentTrustError(_LOCAL_ERROR)
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    with os.fdopen(os.open(path, flags), 'rb') as handle:
        opened = os.fstat(handle.fileno())
        if (_identity(opened) != _identity(before) or _is_link(opened)
                or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1):
            raise ComponentTrustError(_LOCAL_ERROR)
        header = handle.read(64)
        if len(header) != 64 or header[:2] != b'MZ':
            raise ComponentTrustError(_LOCAL_ERROR)
        offset = struct.unpack_from('<I', header, 60)[0]
        if not 64 <= offset <= min(1024 * 1024, before.st_size - 26):
            raise ComponentTrustError(_LOCAL_ERROR)
        handle.seek(offset)
        header = handle.read(26)
        if len(header) != 26 or header[:4] != b'PE\0\0':
            raise ComponentTrustError(_LOCAL_ERROR)
        machine, sections, _, _, _, optional_size, characteristics = struct.unpack_from('<HHIIIHH', header, 4)
        magic = struct.unpack_from('<H', header, 24)[0]
        if (not 1 <= sections <= 96 or not 2 <= optional_size <= 4096
                or offset + 24 + optional_size + sections * 40 > before.st_size
                or not characteristics & 2 or characteristics & 0x2000
                or {0x14c: 0x10b, 0x8664: 0x20b, 0xaa64: 0x20b}.get(machine) != magic):
            raise ComponentTrustError(_LOCAL_ERROR)
        after = os.fstat(handle.fileno())
    _checked_path(path)
    if _identity(after) != _identity(before) or _identity(path.lstat()) != _identity(before):
        raise ComponentTrustError(_LOCAL_ERROR)
    return str(path)


def verify_media_executable(value, *, probe=False) -> str:
    """Recheck selected local tools or independent managed proof on every call."""
    try:
        if os.name != 'nt' or type(probe) is not bool:
            raise ValueError
        path = _absolute_path(value)
        name = 'ffprobe.exe' if probe else 'ffmpeg.exe'
        if path.name.lower() != name or not _fixed_drive(path):
            raise ValueError
        selected = media_executable_candidates(probe=probe)
        if len(selected) != 1 or path != Path(selected[0]):
            raise ComponentTrustError('FFmpeg 不属于当前选定的工具来源，已停止执行')
        if media_executable_source(path) == 'local':
            return _verify_local_pe(path)
        archive = path.parent.parent.parent / '.packages' / (
            'ffmpeg-' + FFMPEG_ARCHIVE.version + '-essentials.zip')
        verified = verify_ffmpeg(path.parent, archive)
        return str(verified / name)
    except ComponentTrustError:
        raise
    except Exception:
        raise ComponentTrustError(_LOCAL_ERROR) from None


def verify_media_preview_executable(value) -> str:
    """Only the ffplay sibling of the selected local FFmpeg installation.

    Managed archives currently authenticate a pair, not ffplay. Do not treat
    that pair's receipt, directory membership or an unrelated PATH hit as proof
    for a third executable.
    """
    try:
        candidates = media_executable_candidates()
        if len(candidates) != 1:
            raise ValueError
        selected = Path(verify_media_executable(candidates[0]))
        path = _absolute_path(value)
        if path != selected.with_name('ffplay.exe') or media_executable_source(path) != 'local':
            raise ValueError
        return _verify_local_pe(path)
    except Exception:
        raise ComponentTrustError('直播预览程序来源或完整性无法确认，已停止执行') from None


def media_process_environment() -> dict[str, str]:
    """Limit inherited execution inputs; local DLLs remain the user's trust boundary."""
    try:
        if os.name != 'nt':
            raise ValueError
        allowed = {'systemroot', 'windir', 'systemdrive', 'temp', 'tmp', 'userprofile',
                   'localappdata', 'appdata', 'programdata', 'processor_architecture',
                   'number_of_processors'}
        result = {key: value for key, value in os.environ.items()
                  if key.casefold() in allowed and '\0' not in value and len(value) <= 32760}
        directories = []
        for directory in _path_directories():
            try:
                _checked_path(directory / '.fmjj-media-boundary-check')
                if not stat.S_ISDIR(directory.lstat().st_mode):
                    continue
            except (ComponentTrustError, OSError):
                continue
            directories.append(str(directory))
        result['PATH'] = ';'.join(directories)
        return result
    except ComponentTrustError:
        raise
    except Exception:
        raise ComponentTrustError(_LOCAL_ERROR) from None
