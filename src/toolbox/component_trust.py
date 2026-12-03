"""Integrity boundary for publisher-pinned optional components.

Specs are reviewed source constants, never remote JSON or user import receipts.
This module does not install, execute, unpack, or select user-supplied models.
Every cache hit and copy is checked against the independent publisher digest.
"""
from __future__ import annotations

import ctypes
import hashlib
import hmac
import http.client
import ipaddress
import os
import queue
import re
import select
import socket
import ssl
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

_HASH = re.compile(r"[0-9a-f]{64}")
_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}")
_CHUNK = 256 * 1024
_MAX_SIZE = 8 * 1024 ** 3
_MAX_SECONDS = 1800
_MAX_REDIRECTS = 4
_DNS_SLOTS = threading.BoundedSemaphore(4)
_RESERVED = {"con", "prn", "aux", "nul", "clock$",
             *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


class _LockedFileInfo(ctypes.Structure):
    _fields_ = [("attributes", wintypes.DWORD), ("created", wintypes.FILETIME),
                ("accessed", wintypes.FILETIME), ("written", wintypes.FILETIME),
                ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
                ("size_low", wintypes.DWORD), ("links", wintypes.DWORD),
                ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD)]


class ComponentTrustError(RuntimeError):
    """Contains a fixed, safe message, never a path, URL or response body."""


class ComponentCancelled(ComponentTrustError):
    pass


@dataclass(frozen=True)
class AssetSpec:
    identifier: str
    version: str
    url: str
    size: int
    sha256: str
    redirect_hosts: tuple[str, ...] = ()

    def __post_init__(self):
        if (not isinstance(self.identifier, str) or not _IDENTIFIER.fullmatch(self.identifier)
                or not isinstance(self.version, str) or not 1 <= len(self.version) <= 128
                or type(self.size) is not int or not 0 < self.size <= _MAX_SIZE
                or not isinstance(self.sha256, str) or not _HASH.fullmatch(self.sha256)
                or not isinstance(self.redirect_hosts, tuple)):
            raise ComponentTrustError("组件缺少受信任的固定版本或完整性清单，已停止操作")
        source = _url_host(self.url)
        if not source or any(not _valid_host(host) for host in self.redirect_hosts):
            raise ComponentTrustError("组件来源不在受信任范围，已停止操作")


def _valid_host(host):
    return (isinstance(host, str) and host == host.lower()
            and re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", host)
            and "." in host and not host.endswith(".")
            and not re.fullmatch(r"[0-9.]+", host))


def _url_host(url):
    try:
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme != "https" or parts.username is not None
                or parts.password is not None or parts.fragment
                or parts.port not in (None, 443) or not _valid_host(parts.hostname)):
            return ""
        return parts.hostname
    except (TypeError, ValueError):
        return ""


def _check_cancel(cancel):
    try:
        stopped = cancel is not None and (cancel.is_set() if hasattr(cancel, "is_set") else cancel())
    except Exception:
        raise ComponentTrustError("无法确认组件操作状态，已停止操作") from None
    if stopped:
        raise ComponentCancelled("已停止组件操作，原有文件保持不变")


def _deadline(started, cancel):
    _check_cancel(cancel)
    if time.monotonic() - started > _MAX_SECONDS:
        raise ComponentTrustError("组件操作超时，原有文件保持不变")


def _is_link(info):
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & 0x400))


def _checked_path(path):
    try:
        raw = os.fspath(path)
    except (TypeError, ValueError, OSError):
        raise ComponentTrustError("组件目标路径不安全，已停止操作") from None
    if isinstance(raw, bytes):
        raise ComponentTrustError("组件目标路径不安全，已停止操作")
    raw = str(raw)
    normalized = raw.replace("/", "\\").casefold()
    if (normalized.startswith("\\\\.\\\\")
            or normalized.startswith("\\device\\")
            or normalized.startswith("\\??\\")
            or (normalized.startswith("\\\\?\\\\")
                and not (len(normalized) >= 7 and normalized[4].isalpha()
                         and normalized[5:7] == ":\\\\"))
            or (normalized.startswith("\\\\") and not normalized.startswith("\\\\?\\\\"))):
        raise ComponentTrustError("组件目标路径不安全，已停止操作")
    path = Path(raw)
    if (not path.name or any(part in (".", "..") for part in path.parts)
            or any(part.rstrip(" .") != part or ":" in part
                   or part.split(".", 1)[0].casefold() in _RESERVED
                   for part in path.parts if part != path.anchor)):
        raise ComponentTrustError("组件目标路径不安全，已停止操作")
    path = path.absolute()
    for parent in reversed((path.parent, *path.parents)):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            continue
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise ComponentTrustError("组件目标目录不安全，已停止操作")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if (_is_link(info) or not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_nlink", 1) != 1):
        raise ComponentTrustError("组件文件类型不安全，已停止操作")
    return path


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _report_progress(progress, done, total, started, cancel):
    if progress is None:
        return
    _deadline(started, cancel)
    try:
        progress(done, total)
    except ComponentCancelled:
        raise
    except Exception:
        raise ComponentTrustError("组件进度通知失败，已停止操作") from None
    _deadline(started, cancel)


def verify_asset(path, spec: AssetSpec, *, cancel=None) -> Path:
    """Verify a regular, independent file against a publisher-pinned spec."""
    if not isinstance(spec, AssetSpec):
        raise ComponentTrustError("组件缺少受信任的完整性清单，已停止操作")
    started = time.monotonic()
    try:
        path = _checked_path(path)
        before = path.lstat()
        if before.st_size != spec.size:
            raise ComponentTrustError("组件大小与受信任清单不符，原有文件保持不变")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if (_identity(opened) != _identity(before) or _is_link(opened)
                    or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1):
                raise ComponentTrustError("组件在校验期间发生变化，已停止操作")
            digest, done = hashlib.sha256(), 0
            while True:
                _deadline(started, cancel)
                chunk = handle.read(min(_CHUNK, spec.size - done + 1))
                if not chunk:
                    break
                done += len(chunk)
                if done > spec.size:
                    raise ComponentTrustError("组件大小与受信任清单不符，已停止操作")
                digest.update(chunk)
            after = os.fstat(handle.fileno())
        _checked_path(path)
        if (_identity(after) != _identity(before)
                or _identity(path.lstat()) != _identity(before)
                or done != spec.size or not hmac.compare_digest(digest.hexdigest(), spec.sha256)):
            raise ComponentTrustError("组件完整性校验失败，原有文件保持不变")
        return path
    except ComponentTrustError:
        raise
    except Exception:
        raise ComponentTrustError("无法安全读取或校验组件，已停止操作") from None


@contextmanager
def lock_component_paths(files, *, directories=()):
    """Hold Windows sharing locks while callers verify and consume components.

    File handles permit read access only. Ancestor directory objects cannot be
    renamed while held. Directory handles do not freeze their entry namespace,
    so callers must verify every listed file inside this context.
    """
    handles = []
    close = None
    try:
        if (sys.platform != "win32" or type(files) not in (list, tuple) or not files
                or type(directories) not in (list, tuple)):
            raise ComponentTrustError("当前环境无法安全固定组件文件，已停止操作")
        file_paths = tuple(_checked_path(path) for path in files)
        directory_paths = tuple(Path(os.fspath(path)).absolute() for path in directories)
        file_keys = [os.path.normcase(os.path.normpath(str(path))) for path in file_paths]
        directory_keys = [os.path.normcase(os.path.normpath(str(path))) for path in directory_paths]
        if (len(set(file_keys)) != len(file_keys) or len(set(directory_keys)) != len(directory_keys)
                or any(not path.is_absolute() or not path.anchor
                       for path in (*file_paths, *directory_paths))):
            raise ComponentTrustError("组件文件清单或路径不合法，已停止操作")
        for path in directory_paths:
            _checked_path(path / ".fmjj-component-boundary")

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes, close.restype = [wintypes.HANDLE], wintypes.BOOL
        info_of = kernel.GetFileInformationByHandle
        info_of.argtypes = [wintypes.HANDLE, ctypes.POINTER(_LockedFileInfo)]
        info_of.restype = wintypes.BOOL
        final = kernel.GetFinalPathNameByHandleW
        final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        final.restype = wintypes.DWORD
        drive_type = kernel.GetDriveTypeW
        drive_type.argtypes, drive_type.restype = [wintypes.LPCWSTR], wintypes.UINT
        file_type = kernel.GetFileType
        file_type.argtypes, file_type.restype = [wintypes.HANDLE], wintypes.DWORD

        directory_modes = {}

        def add_directory(path, share):
            key = os.path.normcase(os.path.normpath(str(path)))
            current = directory_modes.get(key)
            if current is None or share == 1:
                directory_modes[key] = (path, share)

        for path in file_paths:
            for parent in path.parents:
                add_directory(parent, 3)  # READ | WRITE; never share DELETE.
        for path in directory_paths:
            for parent in path.parents:
                add_directory(parent, 3)
            add_directory(path, 1)  # Pin the directory object, not its namespace.

        def pin(path, *, is_directory, share):
            if drive_type(path.anchor) != 3:  # DRIVE_FIXED only.
                raise ComponentTrustError("组件必须位于本机固定磁盘，已停止操作")
            flags = 0x00200000 | (0x02000000 if is_directory else 0)
            handle = create(str(path), 0x81, share, None, 3, flags, None)
            if handle in (None, ctypes.c_void_p(-1).value):
                raise ComponentTrustError("组件文件正在使用或无法安全固定，已停止操作")
            handles.append(handle)
            info = _LockedFileInfo()
            if (not info_of(handle, ctypes.byref(info)) or file_type(handle) != 1
                    or info.attributes & 0x400
                    or bool(info.attributes & 0x10) != is_directory
                    or not (info.index_high or info.index_low)
                    or not is_directory and info.links != 1):
                raise ComponentTrustError("组件路径包含链接或无法核验的文件，已停止操作")
            buffer = ctypes.create_unicode_buffer(4097)
            length = final(handle, buffer, len(buffer), 0)
            actual = buffer.value
            if actual.startswith("\\\\?\\"):
                actual = actual[4:]
            if (not 0 < length < len(buffer)
                    or os.path.normcase(os.path.normpath(actual))
                    != os.path.normcase(os.path.normpath(str(path)))):
                raise ComponentTrustError("组件路径在固定期间发生变化，已停止操作")

        for path, share in sorted(directory_modes.values(), key=lambda item: len(item[0].parts)):
            pin(path, is_directory=True, share=share)
        for path in file_paths:
            pin(path, is_directory=False, share=1)
        yield file_paths
    except ComponentTrustError:
        raise
    except Exception:
        raise ComponentTrustError("无法安全固定组件文件与目录，已停止操作") from None
    finally:
        release_failed = False
        if close is not None:
            for handle in reversed(handles):
                try:
                    release_failed = not close(handle) or release_failed
                except Exception:
                    release_failed = True
        if release_failed:
            raise ComponentTrustError("组件保护句柄未能释放，已停止操作") from None


class _NetworkBudget:
    """Interrupt this call's socket during connect, headers and body reads."""

    def __init__(self, started, cancel):
        self.started, self.cancel = started, cancel
        self.socket = None
        self.error = None
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._watch, name="component-budget", daemon=True)
        self.thread.start()

    def _watch(self):
        while not self.stopped.wait(0.1):
            try:
                _deadline(self.started, self.cancel)
            except ComponentTrustError as exc:
                self.error = exc
                with self.lock:
                    if self.socket is not None:
                        try:
                            self.socket.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                return

    def attach(self, raw_socket):
        # Duplicate before TLS wraps the socket; shutdown also interrupts the TLS
        # stream, without closing/reusing a descriptor owned by HTTPResponse.
        with self.lock:
            if self.socket is not None:
                self.socket.close()
            self.socket = raw_socket.dup()
        self.check()

    def check(self):
        if self.error is not None:
            raise self.error
        _deadline(self.started, self.cancel)

    def close(self):
        self.stopped.set()
        self.thread.join(timeout=0.3)
        with self.lock:
            if self.socket is not None:
                self.socket.close()
                self.socket = None


def _resolve(host, timeout, budget):
    # DNS itself has no portable socket timeout. Only a bounded daemon resolver
    # may outlive a timed-out call; it never owns files or component sockets.
    if not _DNS_SLOTS.acquire(blocking=False):
        raise ComponentTrustError("组件来源解析繁忙，已停止操作")
    output = queue.Queue(maxsize=1)

    def resolve():
        try:
            output.put((socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM), None))
        except Exception as exc:
            output.put((None, exc.__class__.__name__))
        finally:
            _DNS_SLOTS.release()

    threading.Thread(target=resolve, name="component-dns", daemon=True).start()
    end = time.monotonic() + timeout
    while True:
        budget.check()
        if time.monotonic() >= end:
            raise ComponentTrustError("组件来源解析超时，已停止操作")
        try:
            addresses, error = output.get(timeout=0.1)
            break
        except queue.Empty:
            continue
    if error or not addresses or len(addresses) > 32:
        raise ComponentTrustError("组件来源解析失败，已停止操作")
    safe = []
    for family, kind, proto, _canonical, address in addresses:
        try:
            public = ipaddress.ip_address(address[0]).is_global
        except ValueError:
            public = False
        if public and family in (socket.AF_INET, socket.AF_INET6):
            safe.append((family, kind, proto, address))
    if not safe:
        raise ComponentTrustError("组件来源解析到不安全地址，已停止操作")
    return safe


class _PinnedConnection(http.client.HTTPSConnection):
    def __init__(self, host, timeout, budget):
        super().__init__(host, timeout=timeout, context=ssl.create_default_context())
        self.budget = budget

    def connect(self):
        for family, kind, proto, address in _resolve(self.host, self.timeout, self.budget):
            self.budget.check()
            raw = socket.socket(family, kind, proto)
            try:
                raw.settimeout(self.timeout)
                self.budget.attach(raw)
                raw.setblocking(False)
                result = raw.connect_ex(address)
                end = time.monotonic() + self.timeout
                while result:
                    self.budget.check()
                    if time.monotonic() >= end:
                        raise TimeoutError
                    _readable, writable, exceptional = select.select([], [raw], [raw], 0.1)
                    if exceptional:
                        raise OSError
                    if writable:
                        result = raw.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        if result:
                            raise OSError
                raw.settimeout(self.timeout)
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                self.budget.check()
                return
            except Exception:
                raw.close()
                self.budget.check()
        raise ComponentTrustError("无法安全连接组件来源，已停止操作")


class _ComponentResponse:
    def __init__(self, response, connection, budget):
        self.response, self.connection, self.budget = response, connection, budget
        self.status, self.headers = response.status, response.headers

    def read(self, amount):
        self.budget.check()
        try:
            data = self.response.read(amount)
        except Exception:
            self.budget.check()
            raise
        self.budget.check()
        return data

    def close(self):
        self.budget.close()
        self.response.close()
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def _open(request, timeout, *, started, cancel):
    """Single test seam; verified TLS, no ambient auth/proxy or redirects."""
    parts = urllib.parse.urlsplit(request.full_url)
    budget = _NetworkBudget(started, cancel)
    connection = _PinnedConnection(parts.hostname, timeout, budget)
    try:
        path = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
        connection.request("GET", path, headers=dict(request.header_items()))
        response = connection.getresponse()
        budget.check()
        return _ComponentResponse(response, connection, budget)
    except Exception:
        budget.close()
        connection.close()
        raise


def _response(spec, started, cancel):
    current = spec.url
    allowed = {_url_host(spec.url), *spec.redirect_hosts}
    for hop in range(_MAX_REDIRECTS + 1):
        _deadline(started, cancel)
        if _url_host(current) not in allowed:
            raise ComponentTrustError("组件下载重定向越出受信任来源，已停止操作")
        request = urllib.request.Request(current, headers={
            "User-Agent": "FengMingToolbox/component-installer", "Accept-Encoding": "identity"})
        response = None
        try:
            response = _open(request, timeout=30, started=started, cancel=cancel)
        except urllib.error.HTTPError as exc:
            if exc.code not in (301, 302, 303, 307, 308):
                exc.close()
                raise ComponentTrustError("组件下载源返回错误，原有文件保持不变") from None
            response = exc
        code = getattr(response, "status", None) or response.getcode()
        if code in (301, 302, 303, 307, 308):
            location = response.headers.get("Location", "")
            response.close()
            if not location or hop == _MAX_REDIRECTS:
                raise ComponentTrustError("组件下载重定向无效或过多，已停止操作")
            current = urllib.parse.urljoin(current, location)
            continue
        if code != 200:
            response.close()
            raise ComponentTrustError("组件下载源返回错误，原有文件保持不变")
        return response
    raise ComponentTrustError("组件下载重定向过多，已停止操作")


def download_asset(spec: AssetSpec, target, *, progress=None, cancel=None) -> Path:
    """Download with exact length/hash, safe cache reuse and atomic promotion."""
    if not isinstance(spec, AssetSpec):
        raise ComponentTrustError("组件缺少受信任的完整性清单，已停止操作")
    temporary = None
    started = time.monotonic()
    try:
        target = _checked_path(target)
        _check_cancel(cancel)
        if target.exists():
            try:
                return verify_asset(target, spec, cancel=cancel)
            except ComponentCancelled:
                raise
            except ComponentTrustError:
                pass  # A corrupt cache is never accepted; replace only after verification.
        target.parent.mkdir(parents=True, exist_ok=True)
        _checked_path(target)
        with _response(spec, started, cancel) as response:
            length = response.headers.get("Content-Length")
            if length is not None and (not re.fullmatch(r"[0-9]{1,12}", length) or int(length) != spec.size):
                raise ComponentTrustError("组件下载大小与受信任清单不符，已停止操作")
            encoding = response.headers.get("Content-Encoding", "identity").lower()
            if encoding not in ("", "identity"):
                raise ComponentTrustError("组件下载编码不受支持，已停止操作")
            with tempfile.NamedTemporaryFile(prefix=".fmjj-component-", suffix=".part",
                                             dir=target.parent, delete=False) as handle:
                temporary = Path(handle.name)
                digest, done = hashlib.sha256(), 0
                while True:
                    _deadline(started, cancel)
                    chunk = response.read(min(_CHUNK, spec.size - done + 1))
                    if not chunk:
                        break
                    done += len(chunk)
                    if done > spec.size:
                        raise ComponentTrustError("组件下载超过受信任大小，已停止操作")
                    _deadline(started, cancel)
                    handle.write(chunk)
                    digest.update(chunk)
                    _report_progress(progress, done, spec.size, started, cancel)
                if done != spec.size or not hmac.compare_digest(digest.hexdigest(), spec.sha256):
                    raise ComponentTrustError("组件下载完整性校验失败，原有文件保持不变")
                _deadline(started, cancel)
                handle.flush()
                _deadline(started, cancel)
                os.fsync(handle.fileno())
                _deadline(started, cancel)
        verify_asset(temporary, spec, cancel=cancel)
        _deadline(started, cancel)
        _checked_path(target)
        _deadline(started, cancel)
        os.replace(temporary, target)
        temporary = None
        return target  # Promotion is the commit point; no cancellable work follows it.
    except ComponentTrustError:
        raise
    except Exception:
        raise ComponentTrustError("组件下载或保存失败，原有文件保持不变") from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass  # Only this call's random staging file is eligible for cleanup.


def copy_verified_asset(source, target, spec: AssetSpec, *, cancel=None) -> Path:
    """Copy only content matching the same immutable publisher specification."""
    temporary = None
    started = time.monotonic()
    try:
        source = verify_asset(source, spec, cancel=cancel)
        target = _checked_path(target)
        if source == target:
            return source
        target.parent.mkdir(parents=True, exist_ok=True)
        _checked_path(target)
        with source.open("rb") as incoming, tempfile.NamedTemporaryFile(
                prefix=".fmjj-component-", suffix=".part", dir=target.parent, delete=False) as outgoing:
            temporary = Path(outgoing.name)
            copied = 0
            while True:
                _deadline(started, cancel)
                chunk = incoming.read(min(_CHUNK, spec.size - copied + 1))
                if not chunk:
                    break
                copied += len(chunk)
                if copied > spec.size:
                    raise ComponentTrustError("组件复制期间发生变化，已停止操作")
                _deadline(started, cancel)
                outgoing.write(chunk)
            _deadline(started, cancel)
            outgoing.flush()
            _deadline(started, cancel)
            os.fsync(outgoing.fileno())
            _deadline(started, cancel)
        verify_asset(temporary, spec, cancel=cancel)
        _deadline(started, cancel)
        verify_asset(source, spec, cancel=cancel)
        _deadline(started, cancel)
        _checked_path(target)
        _deadline(started, cancel)
        os.replace(temporary, target)
        temporary = None
        return target
    except ComponentTrustError:
        raise
    except Exception:
        raise ComponentTrustError("组件复制或保存失败，已停止操作") from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
