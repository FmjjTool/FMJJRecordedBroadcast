"""Native primitives for snapshot.py's private derived namespace, schema 1.

No configuration/account/process access. Receipts contain only random ownership
tokens and roles. Payload remains exclusively owned by snapshot.py; no fallback
to an untagged or non-private file when native creation/EA verification fails.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes as w
import json
import struct
import sys


class ReceiptError(RuntimeError):
    pass


class _Name(ctypes.Structure):
    _fields_ = [("length", w.USHORT), ("maximum", w.USHORT), ("buffer", w.LPWSTR)]


class _Object(ctypes.Structure):
    _fields_ = [("length", w.ULONG), ("root", w.HANDLE),
                ("name", ctypes.POINTER(_Name)), ("attributes", w.ULONG),
                ("security", ctypes.c_void_p), ("quality", ctypes.c_void_p)]


class _Status(ctypes.Union):
    _fields_ = [("status", w.LONG), ("pointer", ctypes.c_void_p)]


class _IO(ctypes.Structure):
    _fields_ = [("status", _Status), ("information", ctypes.c_size_t)]


_EA = b"FMJJ.PROXYSNAPSHOT.V1"


def encode(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def decode(data, limit=4096):
    if type(data) is not bytes or not 0 < len(data) <= limit:
        raise ReceiptError()
    depth = 0
    quoted = escaped = False
    for byte in data:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (91, 123):
            depth += 1
            if depth > 8:
                raise ReceiptError()
        elif byte in (93, 125):
            depth -= 1
            if depth < 0:
                raise ReceiptError()
    if depth or quoted:
        raise ReceiptError()

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ReceiptError()
            result[key] = value
        return result

    def number(raw):
        if len(raw) > 20:
            raise ReceiptError()
        return int(raw)

    def reject(_):
        raise ReceiptError()

    value = json.loads(data.decode("ascii"), object_pairs_hook=pairs, parse_int=number,
                       parse_float=reject, parse_constant=reject)
    if type(value) is not dict or encode(value) != data:
        raise ReceiptError()
    return value


def receipt(native, handle):
    query = ctypes.WinDLL("ntdll").NtQueryEaFile
    query.argtypes = [w.HANDLE, ctypes.POINTER(_IO), ctypes.c_void_p, w.ULONG, w.BOOLEAN,
                      ctypes.c_void_p, w.ULONG, ctypes.c_void_p, w.BOOLEAN]
    query.restype = w.LONG
    buffer, io = ctypes.create_string_buffer(1024), _IO()
    if query(handle, ctypes.byref(io), buffer, len(buffer), False, None, 0, None, True):
        raise ReceiptError()
    if not 9 <= io.information <= len(buffer):
        raise ReceiptError()
    raw = buffer.raw[:io.information]
    next_entry, flags, name_length, value_length = struct.unpack_from("<IBBH", raw)
    if (next_entry or flags or raw[8:8 + name_length] != _EA
            or raw[8 + name_length] != 0 or len(raw) != 9 + name_length + value_length):
        raise ReceiptError()
    return decode(raw[9 + name_length:], 512)


def create(native, path, tag, *, directory=False, share=1):
    """Atomically CREATE_NEW with ownership EA and explicit protected DACL."""
    value = encode(tag)
    if not 0 < len(value) <= 512:
        raise ReceiptError()
    raw = struct.pack("<IBBH", 0, 0, len(_EA), len(value)) + _EA + b"\0" + value
    ea = ctypes.create_string_buffer(raw)
    text = chr(92) + "??" + chr(92) + str(path)
    buffer = ctypes.create_unicode_buffer(text)
    name = _Name(len(text) * 2, (len(text) + 1) * 2, ctypes.cast(buffer, w.LPWSTR))
    descriptor, handle, io = ctypes.c_void_p(), w.HANDLE(), _IO()
    try:
        sddl = f"O:{native.sid}G:{native.sid}D:P(A;;FA;;;{native.sid})(A;;FA;;;SY)"
        if not native.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, ctypes.byref(descriptor), None):
            raise ReceiptError()
        absolute = native.a.MakeAbsoluteSD
        pointer, count = ctypes.c_void_p, ctypes.POINTER(w.DWORD)
        absolute.argtypes = [pointer, pointer, count, pointer, count, pointer, count, pointer, count, pointer, count]
        absolute.restype = w.BOOL
        sizes = [w.DWORD() for _ in range(5)]
        absolute(descriptor, None, ctypes.byref(sizes[0]), None, ctypes.byref(sizes[1]),
                 None, ctypes.byref(sizes[2]), None, ctypes.byref(sizes[3]), None, ctypes.byref(sizes[4]))
        if not sizes[0].value or any(item.value > 65536 for item in sizes):
            raise ReceiptError()
        parts = [ctypes.create_string_buffer(item.value) if item.value else None for item in sizes]
        if not absolute(descriptor, parts[0], ctypes.byref(sizes[0]), parts[1], ctypes.byref(sizes[1]),
                        parts[2], ctypes.byref(sizes[2]), parts[3], ctypes.byref(sizes[3]),
                        parts[4], ctypes.byref(sizes[4])):
            raise ReceiptError()
        attributes = _Object(ctypes.sizeof(_Object), None, ctypes.pointer(name), 0x40,
                             ctypes.cast(parts[0], ctypes.c_void_p), None)
        function = ctypes.WinDLL("ntdll").NtCreateFile
        function.argtypes = [ctypes.POINTER(w.HANDLE), w.ULONG, ctypes.POINTER(_Object),
                             ctypes.POINTER(_IO), pointer, w.ULONG, w.ULONG, w.ULONG, w.ULONG, pointer, w.ULONG]
        function.restype = w.LONG
        status = function(ctypes.byref(handle), 0xc0120000, ctypes.byref(attributes), ctypes.byref(io),
                          None, 0x80, share, 2, 0x200020 | (1 if directory else 0x40), ea, len(raw))
        if status or io.information != 2 or not handle.value:
            raise ReceiptError()
        if hasattr(native, "adopt"):
            native.adopt(handle.value)
        native.info(handle, path, directory=directory)
        native.security(handle)
        if receipt(native, handle) != tag:
            raise ReceiptError()
        if not directory and not native.k.FlushFileBuffers(handle):
            raise ReceiptError()
        # Fallible descriptor release precedes transfer of the created object.
        # If it fails, finally still owns and closes the output handle.
        allocation, descriptor = descriptor, ctypes.c_void_p()
        native.free(allocation)
        result, handle = handle.value, w.HANDLE()
        return result
    finally:
        pending = sys.exception()
        failures = []
        try:
            if handle.value:
                native.close(handle)
        except BaseException as failure:
            failures.append(failure)
        try:
            native.free(descriptor)
        except BaseException as failure:
            failures.append(failure)
        if failures:
            error = next((failure for failure in (pending, *failures)
                          if failure is not None and not isinstance(failure, Exception)), failures[0])
            error.cleanup_incomplete = True
            raise error from None


def read(native, handle, limit):
    if not native.k.SetFilePointerEx(handle, 0, None, 0):
        raise ReceiptError()
    buffer, data = ctypes.create_string_buffer(4096), bytearray()
    try:
        while True:
            done = w.DWORD()
            if (not native.k.ReadFile(handle, buffer, len(buffer), ctypes.byref(done), None)
                    or done.value > len(buffer) or len(data) + done.value > limit):
                raise ReceiptError()
            if not done.value:
                return bytes(data)
            data.extend(memoryview(buffer).cast("B")[:done.value])
    finally:
        ctypes.memset(buffer, 0, len(buffer))
        if data:
            ctypes.memset((ctypes.c_ubyte * len(data)).from_buffer(data), 0, len(data))


def write(native, handle, data, *, append=False):
    if not native.k.SetFilePointerEx(handle, 0, None, 2 if append else 0):
        raise ReceiptError()
    buffer = ctypes.create_string_buffer(data, len(data))
    try:
        offset = 0
        while offset < len(data):
            done = w.DWORD()
            count = min(len(data) - offset, 4096)
            if (not native.k.WriteFile(handle, ctypes.byref(buffer, offset), count, ctypes.byref(done), None)
                    or not 0 < done.value <= count):
                raise ReceiptError()
            offset += done.value
        if not native.k.FlushFileBuffers(handle):
            raise ReceiptError()
    finally:
        ctypes.memset(buffer, 0, len(buffer))


def write_at(native, handle, offset, data):
    """Write one bounded journal region without truncating or reopening it."""
    if (type(offset) is not int or offset < 0 or type(data) is not bytes
            or not data or offset + len(data) > 4096 + 2 * 65536):
        raise ReceiptError()
    if not native.k.SetFilePointerEx(handle, offset, None, 0):
        raise ReceiptError()
    buffer = ctypes.create_string_buffer(data, len(data))
    try:
        written = 0
        while written < len(data):
            done = w.DWORD()
            count = min(4096, len(data) - written)
            if (not native.k.WriteFile(handle, ctypes.byref(buffer, written), count,
                                       ctypes.byref(done), None)
                    or not 0 < done.value <= count):
                raise ReceiptError()
            written += done.value
        if not native.k.FlushFileBuffers(handle):
            raise ReceiptError()
    finally:
        ctypes.memset(buffer, 0, len(buffer))
