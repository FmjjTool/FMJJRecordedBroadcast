"""Current-user DPAPI envelopes for the existing proxy stores, schema v1.

This primitive never opens files or account stores. Settings owns subscription
envelopes; provider owns node envelopes. No machine-wide or plaintext fallback.
"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hashlib
import hmac
import sys
import threading

_LIMITS = {"subscription": 4096, "provider": 8 * 1024 * 1024}
_OVERHEAD = 4096
_ERROR = "代理信息加密保护不可用或校验失败，请使用原 Windows 用户检查后重试"
LEGACY_MESSAGE = "代理配置未加密或格式不受支持；请自行保留并移出旧文件后重新配置，程序不会自动迁移"
_native_lock = threading.RLock()
_unknown_outputs = []
_native_blocked = False


class VaultError(RuntimeError):
    pass


def _context(purpose):
    if type(purpose) is not str or purpose not in _LIMITS:
        raise VaultError(_ERROR)
    return b"FMJJRecordedBroadcast/proxy/v1/" + purpose.encode("ascii") + b"\x00"


def _prefix(purpose):
    _context(purpose)
    return b"dpapi:fmjj-proxy:v1:" + purpose.encode("ascii") + b":"


def sealed_limit(purpose):
    """Maximum ASCII envelope size; callers bound disk reads before decoding."""
    return len(_prefix(purpose)) + 4 * ((_LIMITS[purpose] + _OVERHEAD + 2) // 3)


def _dpapi(data, purpose, *, decrypt):
    with _native_lock:
        if _native_blocked:
            error = VaultError(_ERROR)
            error.cleanup_incomplete = True
            raise error
        return _dpapi_owned(data, purpose, decrypt=decrypt)


def _dpapi_owned(data, purpose, *, decrypt):
    """Native buffers are bounded, explicitly typed, cleared and LocalFree'd."""
    context = _context(purpose)
    if (sys.platform != "win32" or type(data) is not bytes or not data
            or len(data) > _LIMITS[purpose] + _OVERHEAD):
        raise VaultError(_ERROR)

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    source_buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    entropy_buffer = (ctypes.c_ubyte * len(context)).from_buffer_copy(context)
    source, entropy = Blob(len(data), source_buffer), Blob(len(context), entropy_buffer)
    output = Blob()
    completed = False
    kernel = None
    try:
        crypt = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
        operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                              ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        operation.restype = wintypes.BOOL
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        if not operation(ctypes.byref(source), None, ctypes.byref(entropy),
                         None, None, 1, ctypes.byref(output)):  # UI_FORBIDDEN; never LOCAL_MACHINE.
            raise VaultError(_ERROR)
        if not output.data or not 0 < output.size <= _LIMITS[purpose] + _OVERHEAD:
            raise VaultError(_ERROR)
        result = ctypes.string_at(output.data, output.size)
        completed = True
        return result
    except Exception:
        raise VaultError(_ERROR) from None
    finally:
        global _native_blocked
        pending = sys.exception()
        failures = []
        try:
            ctypes.memset(source_buffer, 0, len(source_buffer))
        except BaseException as exc:
            failures.append(exc)
        if output.data and kernel is not None:
            pointer = ctypes.cast(ctypes.cast(output.data, ctypes.c_void_p).value,
                                  ctypes.POINTER(ctypes.c_ubyte))
            output.data = None
            try:
                if 0 < output.size <= _LIMITS[purpose] + _OVERHEAD:
                    ctypes.memset(pointer, 0, output.size)
            except BaseException as exc:
                failures.append(exc)
            try:
                if kernel.LocalFree(pointer) is not None:
                    raise VaultError(_ERROR)
            except BaseException as exc:
                _native_blocked = True
                # One operation is serialized; no future native allocation is
                # admitted and this unknown pointer is never freed again.
                _unknown_outputs.append((pointer, int(output.size)))
                failures.append(exc)
        if failures:
            _native_blocked = True
            error = next((failure for failure in (pending, *failures)
                          if failure is not None and not isinstance(failure, Exception)), VaultError(_ERROR))
            error.cleanup_incomplete = True
            raise error from None


def seal(data: bytes, purpose: str) -> bytes:
    """Encrypt a bounded, purpose-bound payload before any caller writes it."""
    try:
        context = _context(purpose)
        if type(data) is not bytes or not 0 < len(data) <= _LIMITS[purpose]:
            raise VaultError(_ERROR)
        clear = context + len(data).to_bytes(4, "little") + hashlib.sha256(data).digest() + data
        cipher = _dpapi(clear, purpose, decrypt=False)
        result = _prefix(purpose) + base64.b64encode(cipher)
        if len(result) > sealed_limit(purpose):
            raise VaultError(_ERROR)
        return result
    except VaultError:
        raise
    except Exception:
        raise VaultError(_ERROR) from None


def unseal(value: bytes, purpose: str) -> bytes:
    """Reject legacy plaintext, cross-purpose blobs, corruption and bad bounds."""
    try:
        prefix, context = _prefix(purpose), _context(purpose)
        if type(value) is not bytes or len(value) > sealed_limit(purpose):
            raise VaultError(_ERROR)
        if not value.startswith(prefix):
            raise VaultError(LEGACY_MESSAGE)
        cipher = base64.b64decode(value[len(prefix):], validate=True)
        clear = _dpapi(cipher, purpose, decrypt=True)
        offset = len(context)
        if not clear.startswith(context) or len(clear) < offset + 37:
            raise VaultError(_ERROR)
        length = int.from_bytes(clear[offset:offset + 4], "little")
        digest, data = clear[offset + 4:offset + 36], clear[offset + 36:]
        if (not 0 < length <= _LIMITS[purpose] or len(data) != length
                or not hmac.compare_digest(digest, hashlib.sha256(data).digest())):
            raise VaultError(_ERROR)
        return data
    except VaultError:
        raise
    except Exception:
        raise VaultError(_ERROR) from None
