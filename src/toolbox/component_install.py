"""Qt-free component install use cases; this module owns only new staging data.

Existing invalid component directories are never rewritten or removed. A new
directory is published in one rename after every allowlisted file is verified.
Local receipts are compatibility metadata and never establish trust.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath

from .component_assets import FFMPEG_ARCHIVE
from .component_trust import (AssetSpec, ComponentTrustError, _checked_path,
                              _deadline, _is_link, download_asset, verify_asset)


def _directory(path, *, exists=False):
    path = Path(path)
    _checked_path(path / ".fmjj-boundary-check")
    try:
        info = path.lstat()
    except FileNotFoundError:
        if exists:
            raise ComponentTrustError("组件目录不完整，已停止操作") from None
        return path.absolute()
    if _is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise ComponentTrustError("组件目录类型不安全，已停止操作")
    return path.absolute()


def verify_files(target, specs, *, cancel=None, allow_legacy_marker=False):
    """Verify a flat, exact allowlist, including every cache hit."""
    try:
        target = _directory(target, exists=True)
        expected = set(specs)
        if not expected or any(Path(name).name != name or name in (".", "..")
                               or not isinstance(specs[name], AssetSpec) for name in expected):
            raise ComponentTrustError("组件文件清单无效，已停止操作")
        allowed = expected | ({".ready.json"} if allow_legacy_marker else set())
        entries = []
        with os.scandir(target) as iterator:
            for entry in iterator:
                if len(entries) >= len(allowed):
                    raise ComponentTrustError("组件目录条目数超过可信清单，已停止操作")
                entries.append(Path(entry.path))
        if not expected.issubset({p.name for p in entries}):
            raise ComponentTrustError("组件目录与可信文件清单不符，已停止操作")
        for entry in entries:
            if entry.name not in allowed:
                raise ComponentTrustError("组件目录含未验证文件，已停止操作")
            _checked_path(entry)
        for name, spec in specs.items():
            verify_asset(target / name, spec, cancel=cancel)
        return target
    except ComponentTrustError:
        raise
    except Exception:
        raise ComponentTrustError("组件目录校验失败，已停止操作") from None


def install_files(target, specs, *, progress=None, cancel=None):
    """Download immutable, publisher-pinned model files as a single new group."""
    staging = None
    started = time.monotonic()
    try:
        target = _directory(target)
        if target.exists():
            return verify_files(target, specs, cancel=cancel, allow_legacy_marker=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        _directory(target)
        staging = Path(tempfile.mkdtemp(prefix=".fmjj-component-install-", dir=target.parent))
        total, completed = sum(s.size for s in specs.values()), 0
        for name, spec in specs.items():
            _deadline(started, cancel)
            if Path(name).name != name or name in (".", ".."):
                raise ComponentTrustError("组件文件清单无效，已停止操作")
            def report(done, _size, base=completed):
                if progress is not None:
                    progress(base + done, total)
            download_asset(spec, staging / name, progress=report, cancel=cancel)
            completed += spec.size
        verify_files(staging, specs, cancel=cancel)
        _directory(target)
        if target.exists():
            raise ComponentTrustError("组件目录已变化，原有目录保持不变")
        _deadline(started, cancel)
        os.rename(staging, target)
        staging = None
        return target
    except ComponentTrustError:
        raise
    except Exception:
        raise ComponentTrustError("组件安装失败，原有目录保持不变") from None
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


def _ffmpeg_members(archive, *, cancel=None):
    """Derive EXE digests only from the independently authenticated archive."""
    verify_asset(archive, FFMPEG_ARCHIVE, cancel=cancel)
    started = time.monotonic()
    specs, selected = {}, {}
    with zipfile.ZipFile(archive) as package:
        members = package.infolist()
        if not members or len(members) > 512:
            raise ComponentTrustError("FFmpeg 压缩包条目数不安全，已停止安装")
        total, seen = 0, set()
        for item in members:
            _deadline(started, cancel)
            name = item.filename
            parts = PurePosixPath(name).parts
            if (not name or "\\" in name or name.startswith("/")
                    or any(p in (".", "..") or ":" in p for p in parts)
                    or name.casefold() in seen or item.flag_bits & 1
                    or stat.S_ISLNK(item.external_attr >> 16)
                    or item.file_size < 0 or item.file_size > 512 * 1024**2
                    or item.file_size > max(1, item.compress_size) * 200):
                raise ComponentTrustError("FFmpeg 压缩包路径或资源限制不安全，已停止安装")
            seen.add(name.casefold())
            total += item.file_size
            if total > 1536 * 1024**2:
                raise ComponentTrustError("FFmpeg 解压大小超过安全限制，已停止安装")
            for exe in ("ffmpeg.exe", "ffprobe.exe"):
                if name == f"ffmpeg-{FFMPEG_ARCHIVE.version}-essentials_build/bin/{exe}":
                    if item.is_dir() or exe in selected:
                        raise ComponentTrustError("FFmpeg 可执行文件清单异常，已停止安装")
                    selected[exe] = item
        if set(selected) != {"ffmpeg.exe", "ffprobe.exe"}:
            raise ComponentTrustError("FFmpeg 缺少固定版本可执行文件，已停止安装")
        for exe, item in selected.items():
            digest, size = hashlib.sha256(), 0
            with package.open(item) as incoming:
                while True:
                    _deadline(started, cancel)
                    chunk = incoming.read(256 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > item.file_size:
                        raise ComponentTrustError("FFmpeg 解压大小异常，已停止安装")
                    digest.update(chunk)
            if size != item.file_size or not size:
                raise ComponentTrustError("FFmpeg 可执行文件不完整，已停止安装")
            specs[exe] = AssetSpec("ffmpeg-" + exe, FFMPEG_ARCHIVE.version,
                                  FFMPEG_ARCHIVE.url, size, digest.hexdigest())
    verify_asset(archive, FFMPEG_ARCHIVE, cancel=cancel)
    return selected, specs


def verify_ffmpeg(target, archive, *, cancel=None):
    try:
        _members, specs = _ffmpeg_members(archive, cancel=cancel)
        return verify_files(target, specs, cancel=cancel)
    except ComponentTrustError:
        raise
    except Exception:
        raise ComponentTrustError("FFmpeg 完整性校验失败，已停止操作") from None


def extract_ffmpeg(archive, target, *, cancel=None):
    staging = None
    started = time.monotonic()
    try:
        members, specs = _ffmpeg_members(archive, cancel=cancel)
        target = _directory(target)
        if target.exists():
            return verify_files(target, specs, cancel=cancel)
        target.parent.mkdir(parents=True, exist_ok=True)
        _directory(target)
        staging = Path(tempfile.mkdtemp(prefix=".fmjj-component-install-", dir=target.parent))
        with zipfile.ZipFile(archive) as package:
            for exe, item in members.items():
                with package.open(item.filename) as incoming, (staging / exe).open("xb") as outgoing:
                    done = 0
                    while True:
                        _deadline(started, cancel)
                        chunk = incoming.read(min(256 * 1024, specs[exe].size - done + 1))
                        if not chunk:
                            break
                        done += len(chunk)
                        if done > specs[exe].size:
                            raise ComponentTrustError("FFmpeg 解压大小异常，已停止安装")
                        outgoing.write(chunk)
                    outgoing.flush()
                    os.fsync(outgoing.fileno())
        verify_files(staging, specs, cancel=cancel)
        verify_asset(archive, FFMPEG_ARCHIVE, cancel=cancel)
        _directory(target)
        if target.exists():
            raise ComponentTrustError("FFmpeg 目标目录已变化，原有目录保持不变")
        _deadline(started, cancel)
        os.rename(staging, target)
        staging = None
        return target
    except ComponentTrustError:
        raise
    except Exception:
        raise ComponentTrustError("FFmpeg 安装失败，原有文件保持不变") from None
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


def install_ffmpeg(target, *, progress=None, cancel=None):
    """Download, authenticate and atomically install the pinned FFmpeg pair."""
    target = Path(target)
    archive = target.parent.parent / ".packages" / "ffmpeg-9.1-essentials.zip"
    download_asset(FFMPEG_ARCHIVE, archive, progress=progress, cancel=cancel)
    return extract_ffmpeg(archive, target, cancel=cancel)
