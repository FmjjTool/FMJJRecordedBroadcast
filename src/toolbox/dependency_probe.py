"""Bounded optional-dependency probes for explicitly selected local software.

PATH selects a user-trusted local installation; shape and lifetime checks are
not a publisher or DLL-integrity claim. npm is inspected, never shell-executed.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import stat

from .recording_cover_storage import _local_path
from .subprocess_guard import run
from .windows_executable import pinned_executable
from .windows_process_environment import system_process_environment

_GIT_VERSION = re.compile(
    r'git version ([0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}'
    r'(?:\.[A-Za-z0-9]{1,16}){0,5}(?:-[A-Za-z0-9.]{1,32})?)')
_NODE_VERSION = re.compile(
    r'(v[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}'
    r'(?:-[0-9A-Za-z.-]{1,48})?(?:\+[0-9A-Za-z.-]{1,48})?)')


def _regular_file(value, *, limit, allow_hardlinks=False):
    parsed = _local_path(value)
    if parsed is None:
        return None
    path = Path(parsed[0])
    try:
        for parent in reversed(path.parents):
            info = parent.lstat()
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, 'st_file_attributes', 0) & 0x400):
                return None
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode)
                or (not allow_hardlinks and info.st_nlink != 1)
                or not 0 < info.st_size <= limit
                or getattr(info, 'st_file_attributes', 0) & 0x400):
            return None
    except (OSError, ValueError):
        return None
    return path


def _selected_executable(name, *, allow_hardlinks=False):
    value = shutil.which(name)
    if not value:
        return None
    path = _regular_file(value, limit=512 * 1024 * 1024,
                         allow_hardlinks=allow_hardlinks)
    if path is None or path.name.casefold() != name + '.exe':
        return None
    return path


def _version(path, argument, pattern, *, allow_hardlinks=False):
    with pinned_executable(path, allow_hardlinks=allow_hardlinks) as executable:
        result = run([executable, argument], cwd=str(Path(executable).parent),
            env=system_process_environment(), timeout=3, max_output_bytes=64 * 1024,
            capture_output=True, text=True, encoding='utf-8', errors='strict', check=True)
        if result.returncode != 0 or not isinstance(result.stdout, str):
            return None
        value = result.stdout.strip()
        match = pattern.fullmatch(value) if len(value) <= 160 else None
        return match.group(1) if match else None


def probe_git():
    """Return readiness only after one bounded, successful Git version probe."""
    try:
        # Git for Windows ships cmd\\git.exe as a hard link to git-lfs.exe;
        # allow hard links for this bounded version probe only.
        path = _selected_executable('git', allow_hardlinks=True)
        version = _version(path, '--version', _GIT_VERSION,
                           allow_hardlinks=True) if path else None
        return (True, 'git ' + version) if version else (False, '')
    except Exception:
        return False, ''


def _npm_available(node):
    value = shutil.which('npm.cmd') or shutil.which('npm')
    if not value:
        return False
    wrapper = _regular_file(value, limit=128 * 1024)
    if (wrapper is None or wrapper.name.casefold() != 'npm.cmd'
            or os.path.normcase(str(wrapper.parent)) != os.path.normcase(str(node.parent))):
        return False
    cli = node.parent / 'node_modules' / 'npm' / 'bin' / 'npm-cli.js'
    return _regular_file(cli, limit=4 * 1024 * 1024) is not None


def probe_node():
    """Probe Node; require an adjacent npm wrapper and CLI without executing it."""
    try:
        node = _selected_executable('node')
        if node is None:
            return False, ''
        if not _npm_available(node):
            return False, '缺 npm'
        version = _version(node, '-v', _NODE_VERSION)
        return (True, 'node ' + version + ' / npm 就绪') if version else (False, '')
    except Exception:
        return False, ''
