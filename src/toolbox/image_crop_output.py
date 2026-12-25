"""L3: caller-owned image encoding with identity-bound output publication.

The codec receives only a descriptor for one owned same-directory stage. No Qt,
configuration or shared recording state is owned here. New names are published
without replacement; explicit replacement pins the exact old object before the
caller confirms, and retains it until the complete new image is published.
"""
from __future__ import annotations

from contextlib import ExitStack
import ctypes
import os
from pathlib import Path, PureWindowsPath
import secrets

from .date_folders import date_folder_value, split_date_range
from .media_file_guard import valid_name
from .native_media_directory import _DirectoryNative, locked_directory


class CropOutputError(RuntimeError):
    """Safe error text; platform errors and paths are never exposed."""


class CropExportCancelled(RuntimeError):
    pass


class _EncodingFailed(Exception):
    pass


def _identity(info):
    return info.volume, info.index_high, info.index_low


def _check(cancel):
    if cancel is not None and cancel.is_set():
        raise CropExportCancelled("已取消图片导出")


def crop_date_parts(source):
    """只保留最靠近原图的有效日期目录，忽略文件名、普通目录和文件时间。"""
    folders = PureWindowsPath(source).parent.parts
    for i in range(len(folders) - 1, -1, -1):
        name = folders[i]
        if not valid_name(name):
            continue
        start, end = split_date_range(name.replace("_", "-"))
        if start and start <= end:
            return (name,)
        # 兼容项目的「20260506_活动」目录，排除长数字编号和无效日期。
        prefix = date_folder_value(name)
        if (prefix and name[8:9] in ("_", "-", " ") and split_date_range(prefix)[0]):
            return (name,)
        if i >= 2:
            parts = folders[i - 2:i + 1]
            if all(part.isdecimal() for part in parts) and split_date_range("/".join(parts))[0]:
                return parts
    return ()


class CropBatchOutput:
    """一次批次固定统一导出根目录，按需安全创建日期子目录。"""

    def __init__(self):
        from .config_manager import export_output_dir
        self.root = export_output_dir("image_crop")
        self._created = set()

    def path_for(self, source, filename):
        if not valid_name(filename):
            raise CropOutputError("图片导出失败，请检查文件名或缩短名称后重试")
        parts = crop_date_parts(source)
        folder = self.root.joinpath(*parts)
        if parts and folder not in self._created:
            try:
                with locked_directory(folder, create=True):
                    # 仅省略重复建目录。CropDestination 发布每张结果前仍逐层重新校验并锁定。
                    self._created.add(folder)
            except (OSError, ValueError):
                raise CropOutputError("无法创建日期目录，请检查目录权限和链接后重试") from None
        return str(folder / filename)


class CropDestination:
    def __init__(self, path, *, unique=True, cancel=None):
        self.path = Path(path)
        self.unique, self.cancel = unique, cancel
        self._stack = ExitStack()
        self._old = None
        self._replace_allowed = False
        self._used = False

    def __enter__(self):
        _check(self.cancel)
        try:
            raw = os.fspath(self.path)
            parts = PureWindowsPath(raw)
            if (os.name != "nt" or not parts.is_absolute()
                    or raw.startswith(("\\\\?\\", "\\\\.\\"))
                    or any(not valid_name(p) for p in parts.parts[1:])
                    or len(parts.parts) < 2):
                raise ValueError
            self.native = _DirectoryNative()
            native = self.native
            w = native.w
            create = native.k.CreateFileW
            create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p,
                               w.DWORD, w.DWORD, w.HANDLE]
            create.restype = w.HANDLE
            anchor = parts.anchor
            root = ("\\\\?\\UNC\\" + anchor[2:] if anchor.startswith("\\\\")
                    else "\\\\?\\" + anchor)
            handle = create(root, 0x100081, 3, None, 3, 0x02200000, None)
            if handle in (None, 0, ctypes.c_void_p(-1).value):
                raise OSError
            self._stack.callback(native.k.CloseHandle, handle)
            info, _ = native.info(handle)
            if not info.attributes & 0x10:
                raise ValueError
            for component in parts.parts[1:-1]:
                handle, _, _ = self._stack.enter_context(native.opened(component, handle))
            self.handle = handle
            self.name = parts.name
            if not self.unique:
                try:
                    self._old = self._stack.enter_context(native.opened(
                        self.name, handle, directory=False, delete=True))
                except FileNotFoundError:
                    pass
            return self
        except BaseException as exc:
            self._stack.close()
            if isinstance(exc, (KeyboardInterrupt, SystemExit, CropExportCancelled)):
                raise
            raise CropOutputError("图片导出失败：目标不可安全写入，请选择其它目录后重试") from None

    def __exit__(self, kind, value, trace):
        self._stack.close()

    @property
    def has_existing_target(self):
        return self._old is not None

    def confirm_replace(self):
        if self._old is None or self._used:
            raise CropOutputError("图片导出失败：覆盖确认已失效，请重新选择目标")
        self._replace_allowed = True

    def _move(self, handle, name):
        if not valid_name(name):
            raise CropOutputError("图片导出失败：文件名无效，请缩短名称后重试")
        encoded, w = name.encode("utf-16-le"), self.native.w

        class Rename(ctypes.Structure):
            _fields_ = [("replace", w.BOOLEAN), ("root", w.HANDLE),
                        ("size", w.DWORD),
                        ("name", ctypes.c_wchar * (len(encoded) // 2 + 1))]

        value = Rename(False, self.handle, len(encoded), name)
        io = self.native.IO()
        status = int(self.native.n.NtSetInformationFile(
            handle, ctypes.byref(io), ctypes.byref(value), ctypes.sizeof(value), 10)) & 0xFFFFFFFF
        if status or io.status.code:
            if status == 0xC0000035:
                raise FileExistsError
            raise CropOutputError("图片导出失败：文件被占用或目标不可写，请检查后重试")

    def _discard(self, handle):
        value = ctypes.c_ubyte(1)
        if not self.native.k.SetFileInformationByHandle(
                handle, 4, ctypes.byref(value), ctypes.sizeof(value)):
            raise CropOutputError("图片导出临时文件未能清理，请核对目标目录")

    def _descriptor(self, handle):
        import msvcrt
        native, w = self.native, self.native.w
        native.k.GetCurrentProcess.restype = w.HANDLE
        native.k.DuplicateHandle.argtypes = [w.HANDLE, w.HANDLE, w.HANDLE,
                                            ctypes.POINTER(w.HANDLE), w.DWORD, w.BOOL, w.DWORD]
        native.k.DuplicateHandle.restype = w.BOOL
        process, duplicate = native.k.GetCurrentProcess(), w.HANDLE()
        if not native.k.DuplicateHandle(process, handle, process, ctypes.byref(duplicate), 0, False, 2):
            raise CropOutputError("图片导出失败：无法创建临时编码文件，请重试")
        try:
            return msvcrt.open_osfhandle(duplicate.value, os.O_RDWR | os.O_BINARY)
        except BaseException:
            native.k.CloseHandle(duplicate)
            raise

    def _publish(self, handle, requested, *, unique):
        if unique:
            stem, suffix = os.path.splitext(requested)
            for number in range(1, 10001):
                _check(self.cancel)
                name = requested if number == 1 else f"{stem}_{number}{suffix}"
                try:
                    self._move(handle, name)
                    self._stage_published = True
                    return name
                except FileExistsError:
                    continue
            raise CropOutputError("图片导出失败：同名文件过多，请更换名称后重试")
        if self._old is not None:
            if not self._replace_allowed:
                raise CropOutputError("图片导出失败：尚未确认覆盖，原文件保持不变")
            backup = ".fmjj-crop-recovery-" + secrets.token_hex(16) + ".bak"
            self._move(self._old[0], backup)
            try:
                self._move(handle, requested)
                self._stage_published = True
            except BaseException:
                try:
                    self._move(self._old[0], self.name)
                except Exception:
                    raise CropOutputError("图片导出失败：原文件恢复副本已保留，请核对目标目录") from None
                raise
            # Replacement was explicitly confirmed, and publication has completed.
            # Remove only the held original object, never a subsequently named file.
            self._discard(self._old[0])
        else:
            self._move(handle, requested)
            self._stage_published = True
        return requested

    def _attempt(self, encoder, fmt, quality, requested, *, unique):
        _check(self.cancel)
        name = ".fmjj-crop-" + secrets.token_hex(16) + ".tmp"
        with self.native.opened(name, self.handle, directory=False, temp=True,
                                delete=True, write=True) as (handle, info, _):
            identity = _identity(info)
            self._stage_published = False
            try:
                with os.fdopen(self._descriptor(handle), "w+b", buffering=0) as stream:
                    _check(self.cancel)
                    encoded = encoder(stream.fileno(), fmt, quality)
                    _check(self.cancel)
                    if not encoded:
                        raise _EncodingFailed
                    stream.flush()
                    os.fsync(stream.fileno())
                current, _ = self.native.info(handle)
                if (_identity(current) != identity
                        or not ((int(current.size_high) << 32) | int(current.size_low))):
                    raise CropOutputError("图片导出失败：临时图片不完整，请重试")
                _check(self.cancel)
                saved = self._publish(handle, requested, unique=unique)
                return str(self.path.with_name(saved))
            finally:
                if not self._stage_published:
                    self._discard(handle)

    def save(self, encoder, fmt, quality):
        if self._used:
            raise CropOutputError("图片导出任务已结束，请重新导出")
        self._used = True
        try:
            try:
                return self._attempt(encoder, fmt, quality, self.name, unique=self.unique)
            except _EncodingFailed:
                if fmt == "PNG":
                    return None
                # Only a codec failure permits fallback, never publication failure.
                alternate = os.path.splitext(self.name)[0] + ".png"
                try:
                    return self._attempt(encoder, "PNG", -1, alternate, unique=True)
                except _EncodingFailed:
                    return None
        except (CropOutputError, CropExportCancelled):
            raise
        except Exception:
            raise CropOutputError("图片导出失败：无法完整保存图片，请检查目标目录后重试") from None
