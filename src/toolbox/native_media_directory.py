"""L5: no-follow NTFS directory pins with effective deny-delete sharing.

This owner requests FILE_LIST_DIRECTORY, not only FILE_READ_ATTRIBUTES, for
every ancestor. It retains the existing Directory file/publication contract
and does not locate application data or change the shared media-file guard.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import ctypes
import os
from pathlib import Path, PureWindowsPath
import re

from .media_file_guard import _Native, Directory, valid_name


class _DirectoryNative(_Native):
    @contextmanager
    def opened(self, name, parent=None, directory=True, create=False, temp=False,
               delete=False, links=1, write=False):
        if parent is not None and not valid_name(name):
            raise ValueError("媒体文件名无效")
        encoded = name.encode("utf-16-le")
        buffer = ctypes.create_unicode_buffer(name)
        text = self.Unicode(len(encoded), len(encoded) + 2,
                            ctypes.cast(buffer, self.w.LPWSTR))
        attributes = self.Attributes(ctypes.sizeof(self.Attributes), parent,
            ctypes.pointer(text), 0x1040, None, None)
        io, output = self.IO(), self.w.HANDLE()
        # FILE_READ_DATA / FILE_LIST_DIRECTORY activates Windows sharing checks.
        # Attribute-only handles do not prevent directory rename/replacement.
        access = 0x100081 | (0x10000 if delete else 0) | (2 if write else 0)
        share = 1 if write else 3 if directory or temp else 1
        status = int(self.n.NtCreateFile(ctypes.byref(output), access,
            ctypes.byref(attributes), ctypes.byref(io), None, 0, share,
            2 if temp else 3 if create else 1,
            0x20 | (1 if directory else 0x40), None, 0)) & 0xFFFFFFFF
        handle = output.value
        if status or handle in (None, 0, ctypes.c_void_p(-1).value):
            if handle not in (None, 0, ctypes.c_void_p(-1).value):
                self.k.CloseHandle(handle)
            if status in (0xC000000F, 0xC0000034, 0xC000003A):
                raise FileNotFoundError("文件不存在")
            if status == 0xC0000035:
                raise FileExistsError("目标已存在")
            raise ValueError("媒体目录或文件被占用、权限不足或包含链接")
        try:
            info, native = self.info(handle, links=links)
            if bool(info.attributes & 0x10) != directory:
                raise ValueError("媒体目录或文件类型不正确")
            yield handle, info, native
        finally:
            self.k.CloseHandle(handle)


@contextmanager
def locked_directory(path, create=False):
    """Yield the existing Directory contract while pinning its full ancestry."""
    value = os.fspath(path)
    parts = PureWindowsPath(value)
    if (not re.match(r"^[A-Za-z]:[\\/]", value) or len(value) > 16000
            or len(parts.parts) > 64
            or any(not valid_name(part) for part in parts.parts[1:])):
        raise ValueError("仅支持受控本地媒体目录")
    api = _DirectoryNative()
    device = api.device(parts.drive)
    with ExitStack() as stack:
        handle, _, native = stack.enter_context(api.opened(device + "\\"))
        filesystem = ctypes.create_unicode_buffer(32)
        if (not api.k.GetVolumeInformationByHandleW(
                handle, None, 0, None, None, None, filesystem, 32)
                or filesystem.value != "NTFS"):
            raise ValueError("仅支持本地 NTFS 媒体目录")
        expected = device
        for component in parts.parts[1:]:
            expected += "\\" + component
            handle, _, native = stack.enter_context(
                api.opened(component, handle, create=create))
            if native != os.path.normcase(os.path.normpath(expected)):
                raise ValueError("媒体目录位置已变化")
        if api.device(parts.drive) != device:
            raise ValueError("媒体目录卷映射已变化")
        yield Directory(api, Path(value), handle)
        if api.device(parts.drive) != device:
            raise ValueError("媒体目录卷映射已变化")
