"""Private fixed-operation entry; never deserialize code or import descriptors."""
from __future__ import annotations

import json
import os
import sys


def _private_pipes():
    """Duplicate inherited PIPE handles even when --windowed sets streams None."""
    import ctypes
    from ctypes import wintypes
    import msvcrt
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel.GetStdHandle.restype = wintypes.HANDLE
    kernel.GetFileType.argtypes = [wintypes.HANDLE]
    kernel.GetFileType.restype = wintypes.DWORD
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.DuplicateHandle.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
        ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.DuplicateHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handles, reserved, streams = [], [], []
    try:
        # Snapshot both native handles before opening any CRT descriptor: in a
        # windowed executable fd 0/1/2 may be vacant, and opening one can change
        # the process standard handle that has not yet been duplicated.
        for number in (-10, -11):
            handle = kernel.GetStdHandle(number & 0xffffffff)
            if not handle or handle == ctypes.c_void_p(-1).value or kernel.GetFileType(handle) != 3:
                raise OSError()
            current = kernel.GetCurrentProcess()
            duplicate = wintypes.HANDLE()
            if not kernel.DuplicateHandle(current, handle, current, ctypes.byref(duplicate), 0, False, 2):
                raise OSError()
            handles.append(duplicate.value)
        # Keep protocol descriptors above 2 so silencing C/native stdout cannot
        # overwrite a newly reconstructed protocol pipe.
        for _ in range(3):
            reserved.append(os.open(os.devnull, os.O_RDWR | os.O_BINARY | os.O_NOINHERIT))
        for index, mode in enumerate(("rb", "wb")):
            flags = (os.O_RDONLY if mode == "rb" else os.O_WRONLY) | os.O_BINARY | os.O_NOINHERIT
            descriptor = msvcrt.open_osfhandle(handles[index], flags)
            handles[index] = None  # CRT now owns this duplicate.
            try:
                streams.append(os.fdopen(descriptor, mode, buffering=0))
            except BaseException:
                os.close(descriptor)
                raise
        return streams[0], streams[1]
    except BaseException:
        for stream in streams:
            stream.close()
        raise
    finally:
        for handle in handles:
            if handle is not None:
                kernel.CloseHandle(handle)
        for descriptor in reserved:
            if descriptor > 2:
                os.close(descriptor)


def _silence_output():
    import ctypes
    from ctypes import wintypes
    import msvcrt
    with open(os.devnull, "w", encoding="utf-8") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.SetStdHandle.argtypes = [wintypes.DWORD, wintypes.HANDLE]
    kernel.SetStdHandle.restype = wintypes.BOOL
    for number, descriptor in ((-11, 1), (-12, 2)):
        if not kernel.SetStdHandle(number & 0xffffffff, msvcrt.get_osfhandle(descriptor)):
            raise OSError()
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
    sys.stderr = open(os.devnull, "w", encoding="utf-8")


def main():
    # Capture only the protocol descriptor, then silence Python and native
    # stdout/stderr before importing any business module.
    if sys.argv[1:] != ["--webui-isolated-worker"]:
        return 2
    protocol = reader = None
    try:
        reader, protocol = _private_pipes()
        _silence_output()
        from toolbox.webui.isolated_calls import (decode_json, validate_payload, validate_result,
                                                 _PREVIEW_OPERATIONS, _MUSIC_OPERATIONS, _MAX_PREVIEW_INPUT,
                                                 _MAX_PREVIEW_OUTPUT)
        from toolbox.webui.privacy import install_logging_filter
        install_logging_filter()
        data = bytearray()
        while len(data) <= _MAX_PREVIEW_INPUT:
            block = reader.read(_MAX_PREVIEW_INPUT + 1 - len(data))
            if not block:
                break
            data.extend(block)
        request = decode_json(data, _MAX_PREVIEW_INPUT)
        if (type(request) is not dict or set(request) != {"version", "operation", "payload"} or
                type(request["version"]) is not int or request["version"] != 1 or
                type(request["operation"]) is not str or
                request["operation"] not in ({"record_inspect_bili"} | _PREVIEW_OPERATIONS | _MUSIC_OPERATIONS)):
            return 2
        operation = request["operation"]
        if operation == "record_inspect_bili":
            if len(data) > 16 * 1024:
                return 2
            payload = validate_payload(request["payload"])
            from toolbox.webui_record_inspect import inspect_bili
            result = validate_result(inspect_bili(payload))
        elif operation in _MUSIC_OPERATIONS:
            if operation == "music_tag_xlsx_read":
                # openpyxl optionally imports NumPy. Bound its native helper
                # pools before that first import, within this private worker.
                for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS",
                             "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
                    os.environ[name] = "1"
            from toolbox.music_tag_operations import run_operation
            result = run_operation(operation, request["payload"])
        else:
            from toolbox.webui_preview_operations import run_preview
            result = run_preview(operation, request["payload"])
        data = json.dumps({"version": 1, "ok": True, "result": result}, ensure_ascii=False,
                          allow_nan=False).encode("utf-8")
        if len(data) > (_MAX_PREVIEW_OUTPUT if operation in (_PREVIEW_OPERATIONS | _MUSIC_OPERATIONS) else 1024 * 1024):
            return 2
        offset = 0
        while offset < len(data):
            written = protocol.write(data[offset:])
            if type(written) is not int or not 0 < written <= len(data) - offset:
                return 2
            offset += written
        return 0
    except Exception:
        # Neither exception text nor raw child output crosses the boundary.
        return 2
    finally:
        for stream in (reader, protocol):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
