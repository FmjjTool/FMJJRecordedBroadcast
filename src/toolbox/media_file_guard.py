"""L5: pinned local NTFS media reads and no-clobber output publication.

Paths are opened one component at a time relative to verified handles. This
adapter deliberately fails closed on unsupported platforms/filesystems. It
does not locate application data or manage configuration.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import ctypes
import os
from pathlib import Path, PureWindowsPath
import re
import secrets


def valid_name(name):
    return (type(name) is str and 0 < len(name) <= 255
            and name not in {".", ".."} and not name.endswith((" ", "."))
            and not any(ord(ch) < 32 or ch in '\\/:*?"<>|'
                        or 0xD800 <= ord(ch) <= 0xDFFF for ch in name)
            and len(name.encode("utf-16-le")) <= 510
            and not re.fullmatch(r"(?i)(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", name))


def validate_relative_paths(raw, max_files=200):
    if type(raw) is not list or not 0 < len(raw) <= max_files:
        raise ValueError(f"请选择 1–{max_files} 个文件")
    paths, seen = [], set()
    for value in raw:
        if type(value) is not str or len(value) > 16000:
            raise ValueError("文件路径格式无效")
        value = value.replace("\\", "/")
        parts = value.split("/")
        if (len(parts) > 64 or PureWindowsPath(value).drive
                or any(not valid_name(part) for part in parts)):
            raise ValueError("文件路径格式无效")
        key = value.casefold()
        if key in seen:
            raise ValueError("文件列表包含重复项")
        seen.add(key)
        paths.append(value)
    return paths


class _Native:
    def __init__(self):
        if os.name != "nt":
            raise ValueError("当前环境不支持受保护的媒体文件操作")
        from ctypes import wintypes as w
        self.w = w

        class Unicode(ctypes.Structure):
            _fields_ = [("length", w.USHORT), ("maximum", w.USHORT), ("buffer", w.LPWSTR)]

        class Attributes(ctypes.Structure):
            _fields_ = [("length", w.ULONG), ("root", w.HANDLE),
                        ("name", ctypes.POINTER(Unicode)), ("attributes", w.ULONG),
                        ("security", ctypes.c_void_p), ("quality", ctypes.c_void_p)]

        class Status(ctypes.Union):
            _fields_ = [("code", w.LONG), ("pointer", ctypes.c_void_p)]

        class IO(ctypes.Structure):
            _fields_ = [("status", Status), ("information", ctypes.c_size_t)]

        class Info(ctypes.Structure):
            _fields_ = [("attributes", w.DWORD), ("created", w.FILETIME),
                        ("accessed", w.FILETIME), ("modified", w.FILETIME),
                        ("volume", w.DWORD), ("size_high", w.DWORD),
                        ("size_low", w.DWORD), ("links", w.DWORD),
                        ("index_high", w.DWORD), ("index_low", w.DWORD)]

        self.Unicode, self.Attributes, self.IO, self.Info = Unicode, Attributes, IO, Info
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.n = ctypes.WinDLL("ntdll", use_last_error=True)
        for name, args, result in (
            ("CloseHandle", [w.HANDLE], w.BOOL),
            ("GetFileType", [w.HANDLE], w.DWORD),
            ("GetFileInformationByHandle", [w.HANDLE, ctypes.POINTER(Info)], w.BOOL),
            ("GetFinalPathNameByHandleW", [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD], w.DWORD),
            ("QueryDosDeviceW", [w.LPCWSTR, w.LPWSTR, w.DWORD], w.DWORD),
            ("GetVolumeInformationByHandleW", [w.HANDLE, w.LPWSTR, w.DWORD, ctypes.POINTER(w.DWORD),
                ctypes.POINTER(w.DWORD), ctypes.POINTER(w.DWORD), w.LPWSTR, w.DWORD], w.BOOL),
            ("SetFileInformationByHandle", [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD], w.BOOL),
        ):
            fn = getattr(self.k, name)
            fn.argtypes, fn.restype = args, result
        self.n.NtCreateFile.argtypes = [ctypes.POINTER(w.HANDLE), w.DWORD, ctypes.POINTER(Attributes),
            ctypes.POINTER(IO), ctypes.c_void_p, w.DWORD, w.DWORD, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD]
        self.n.NtCreateFile.restype = w.LONG
        self.n.NtSetInformationFile.argtypes = [w.HANDLE, ctypes.POINTER(IO), ctypes.c_void_p, w.ULONG, ctypes.c_int]
        self.n.NtSetInformationFile.restype = w.LONG

    def device(self, drive):
        buf = ctypes.create_unicode_buffer(1024)
        count = self.k.QueryDosDeviceW(drive, buf, 1024)
        items = [p for p in buf[:count].split("\0") if p] if 0 < count <= 1024 else []
        if len(items) != 1 or not re.fullmatch(r"\\Device\\HarddiskVolume[1-9][0-9]*", items[0]):
            raise ValueError("仅支持本地 NTFS 媒体目录")
        return items[0]

    def info(self, handle, links=1):
        info = self.Info()
        if (self.k.GetFileType(handle) != 1
                or not self.k.GetFileInformationByHandle(handle, ctypes.byref(info))
                or info.attributes & 0x400):
            raise ValueError("文件不可读或包含链接")
        if not info.attributes & 0x10 and info.links != links:
            raise ValueError("不支持链接文件")
        buf = ctypes.create_unicode_buffer(32768)
        size = self.k.GetFinalPathNameByHandleW(handle, buf, 32768, 2)
        if not 0 < size < 32768:
            raise ValueError("无法验证文件位置")
        return info, os.path.normcase(os.path.normpath(buf.value))

    @contextmanager
    def opened(self, name, parent=None, directory=True, create=False, temp=False, delete=False, links=1, write=False):
        if parent is not None and not valid_name(name):
            raise ValueError("文件名无效")
        encoded = name.encode("utf-16-le")
        buffer = ctypes.create_unicode_buffer(name)
        u = self.Unicode(len(encoded), len(encoded) + 2, ctypes.cast(buffer, self.w.LPWSTR))
        attrs = self.Attributes(ctypes.sizeof(self.Attributes), parent, ctypes.pointer(u), 0x1040, None, None)
        io, out = self.IO(), self.w.HANDLE()
        # Sources deny both write and delete sharing. Directories allow changes
        # to their contents, but their own names cannot be renamed/replaced.
        access = (0x100080 | (0 if directory else 1)
                  | (0x10000 if delete else 0) | (2 if write else 0))
        share = 1 if write else 3 if directory or temp else 1
        status = int(self.n.NtCreateFile(ctypes.byref(out), access, ctypes.byref(attrs), ctypes.byref(io),
            None, 0, share, 2 if temp else 3 if create else 1,
            0x20 | (1 if directory else 0x40), None, 0)) & 0xFFFFFFFF
        handle = out.value
        if status or handle in (None, 0, ctypes.c_void_p(-1).value):
            if handle not in (None, 0, ctypes.c_void_p(-1).value):
                self.k.CloseHandle(handle)
            if status in (0xC000000F, 0xC0000034, 0xC000003A):
                raise FileNotFoundError("文件不存在")
            if status == 0xC0000035:
                raise FileExistsError("目标已存在")
            raise ValueError("文件不可读、被占用或包含链接")
        try:
            info, native_path = self.info(handle, links=links)
            if bool(info.attributes & 0x10) != directory:
                raise ValueError("文件类型不正确")
            yield handle, info, native_path
        finally:
            self.k.CloseHandle(handle)


class _Temporary:
    def __init__(self, guard, name, handle, identity):
        self.guard, self.name, self.handle = guard, name, handle
        self.path = guard.path / name
        self.published = False
        self.identity = identity

    def reset(self):
        """Discard bytes from a failed attempt without replacing the file."""
        native = self.guard.native
        with native.opened(self.name, self.guard.handle, directory=False, write=True) as (handle, info, _):
            if self.published or (info.volume, info.index_high, info.index_low) != self.identity:
                raise ValueError("临时输出身份已变化")
            size, io = ctypes.c_int64(0), native.IO()
            status = int(native.n.NtSetInformationFile(handle, ctypes.byref(io), ctypes.byref(size),
                ctypes.sizeof(size), 20)) & 0xFFFFFFFF
            if status or io.status.code:
                raise OSError("临时输出无法安全重置")

    def publish(self, name):
        if not valid_name(name):
            raise ValueError("输出文件名无效")
        native = self.guard.native
        w = native.w
        encoded = name.encode("utf-16-le")

        class Link(ctypes.Structure):
            _fields_ = [("replace", w.BOOLEAN), ("root", w.HANDLE),
                        ("size", w.DWORD), ("name", ctypes.c_wchar * (len(encoded) // 2 + 1))]

        # The initial handle permits FFmpeg's writes but never name replacement.
        # This second read-only handle excludes any writer before publication.
        with native.opened(self.name, self.guard.handle, directory=False) as (handle, info, _):
            if (info.volume, info.index_high, info.index_low) != self.identity:
                raise ValueError("临时输出身份已变化")
            link, io = Link(False, self.guard.handle, len(encoded), name), native.IO()
            status = int(native.n.NtSetInformationFile(handle, ctypes.byref(io), ctypes.byref(link),
                ctypes.sizeof(link), 11)) & 0xFFFFFFFF
            if status or io.status.code:
                if status == 0xC0000035:
                    raise FileExistsError("目标已存在")
                raise OSError("输出发布失败")
            self.published = True
        return self.guard.path / name

    def discard(self):
        # Called only after releasing the writer-compatible temporary handle.
        # Reopen with DELETE access, validate the original identity, then delete
        # this exact entry by handle. Never unlink a subsequently substituted name.
        with self.guard.native.opened(self.name, self.guard.handle, directory=False,
                delete=True, links=2 if self.published else 1) as (handle, info, _):
            current = (info.volume, info.index_high, info.index_low)
            if current != self.identity:
                raise ValueError("临时输出身份已变化，已拒绝清理")
            delete = ctypes.c_ubyte(1)
            if not self.guard.native.k.SetFileInformationByHandle(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
                raise OSError("临时输出清理失败")


class Directory:
    def __init__(self, native, path, handle):
        self.native, self.path, self.handle = native, path, handle

    @contextmanager
    def file(self, name):
        import msvcrt
        with self.native.opened(name, self.handle, directory=False) as (handle, info, native_path):
            # Duplicate the handle before transferring ownership to Python's fd.
            w = self.native.w
            k = self.native.k
            k.GetCurrentProcess.restype = w.HANDLE
            k.DuplicateHandle.argtypes = [w.HANDLE, w.HANDLE, w.HANDLE, ctypes.POINTER(w.HANDLE), w.DWORD, w.BOOL, w.DWORD]
            k.DuplicateHandle.restype = w.BOOL
            duplicate = w.HANDLE()
            process = k.GetCurrentProcess()
            if not k.DuplicateHandle(process, handle, process, ctypes.byref(duplicate), 0, False, 2):
                raise OSError("无法读取媒体文件")
            try:
                fd = msvcrt.open_osfhandle(duplicate.value, os.O_RDONLY | os.O_BINARY)
            except Exception:
                k.CloseHandle(duplicate)
                raise
            with os.fdopen(fd, "rb") as stream:
                yield stream

    def check(self, name, missing_ok=False):
        try:
            with self.file(name):
                return True
        except FileNotFoundError:
            if missing_ok:
                return False
            raise

    @contextmanager
    def temporary(self, suffix=".tmp"):
        if suffix not in {".mp4", ".mkv", ".mov", ".tmp"}:
            raise ValueError("临时输出格式无效")
        name = ".fmjj-media-" + secrets.token_hex(16) + suffix
        temporary = None
        try:
            with self.native.opened(name, self.handle, directory=False, temp=True) as (handle, info, _):
                temporary = _Temporary(self, name, handle, (info.volume, info.index_high, info.index_low))
                yield temporary
        finally:
            if temporary is not None:
                try:
                    temporary.discard()
                except Exception:
                    raise OSError("输出已发布，但临时文件未能安全清理" if temporary.published
                                  else "临时输出未能安全清理，请刷新目录核对") from None

    def publish_bytes(self, name, data, max_bytes):
        if type(data) is not bytes or len(data) > max_bytes:
            raise ValueError("字幕输出超过大小限制")
        if self.check(name, missing_ok=True):
            raise FileExistsError("目标已存在")
        with self.temporary() as temp:
            with open(temp.path, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            return temp.publish(name)


@contextmanager
def locked_directory(path, create=False):
    text = os.fspath(path)
    p = PureWindowsPath(text)
    if (not re.match(r"^[A-Za-z]:[\\/]", text) or len(text) > 16000
            or len(p.parts) > 64 or any(not valid_name(x) for x in p.parts[1:])):
        raise ValueError("媒体目录路径无效")
    native = _Native()
    device = native.device(p.drive)
    with ExitStack() as stack:
        handle, _, native_path = stack.enter_context(native.opened(device + "\\"))
        filesystem = ctypes.create_unicode_buffer(32)
        if (not native.k.GetVolumeInformationByHandleW(handle, None, 0, None, None, None, filesystem, 32)
                or filesystem.value != "NTFS"):
            raise ValueError("仅支持本地 NTFS 媒体目录")
        expected = device
        for name in p.parts[1:]:
            expected += "\\" + name
            handle, _, native_path = stack.enter_context(native.opened(name, handle, create=create))
            if native_path != os.path.normcase(os.path.normpath(expected)):
                raise ValueError("媒体目录位置已变化")
        if native.device(p.drive) != device:
            raise ValueError("媒体目录位置已变化")
        yield Directory(native, Path(text), handle)
        if native.device(p.drive) != device:
            raise ValueError("媒体目录位置已变化")
