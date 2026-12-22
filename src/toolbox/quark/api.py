# -*- coding: utf-8 -*-
"""夸克网盘 API 客户端（Cookie 直连，纯 Python）。

**上传默认走客户端 PDS 通路**（对齐夸克网盘 PC 2.5.40）；结果不明不换协议重建：

PDS（首选）：
1. `POST /file/upload/pre`            `pds_version=std` + `upload_type=single_part|multi_part`
2. `POST /file/upload/getUploadUrls`  一次取最多 50 片预签名地址（省掉逐片 auth）
3. `PUT  <upload_url>`                带 `Authorization: signature_info.signature`
4. `POST /file/upload/listPart`       断点续传：拉回服务端已收到的分片
5. `POST /file/upload/finish`         交 etag 列表收尾
   `POST /file/update/hash`           并行探测秒传（命中即 finish）

网页五步（回退）：

1. `POST /file/upload/pre`      申请上传任务，拿 task_id / obj_key / bucket / auth_info / part_size
2. `POST /file/update/hash`     交 md5 + sha1，命中即「秒传」（返回 finish=true 直接完成）
3. `POST /file/upload/auth`     取 OSS 分片签名，再 `PUT` 到 {bucket}.{upload_url} 上传分片
4. `POST /file/upload/auth`     取 CompleteMultipartUpload 签名，POST XML 合并分片
5. `POST /file/upload/finish`   通知服务端收尾

为什么优先 PDS：网页版每片都要单独 `upload/auth` 再手工拼 OSS 签名，任何一次往返
抖动都会让整片重来；PDS 一次批量拿 50 片地址、签名过期才刷新，且 listPart 能续传，
这是客户端上传比网页协议稳的根本原因。

约定：
- 任务固定使用统一管理入口的有效身份；响应票据不入罐、不替换任务身份、不回写。
- `pre` 不自动重试：响应丢失时任务可能已分配，重试会重复占用任务。
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import hashlib
import json
import mimetypes
import os
import stat as stat_module
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from email.utils import formatdate
from pathlib import Path

import requests
from toolbox.netdisk_http import (NetdiskSession, NetdiskHTTPError, PageGuard,
                                 upload_guard, load_json_object,
                                 validate_remote_dir as checked_remote_dir)
from toolbox.netdisk_progress import UploadProgress

from .config import SHARE_EXPIRED_TYPE

API_BASE = "https://drive-pc.quark.cn/1/clouddrive"
REFERER = "https://pan.quark.cn/"
# 客户端 PDS 上传参数（对齐夸克网盘 PC 2.5.40）
PDS_HEADER_VER = "std"
PDS_URL_BATCH = 50          # getUploadUrls 单次最多申请 50 片（客户端行为）
PDS_SINGLE_MAX = 4 * 1024 * 1024   # 不超过一片的文件走 single_part
PDS_MIN_PART = 64 * 1024    # 服务端要求 part_size 按 65536 对齐
PDS_MAX_PARTS = 10000      # 本地资源上限，不代表平台的完整能力
# 与 alist 一致的 OSS 客户端标识（服务端会校验 auth_meta 里的这段）
OSS_USER_AGENT = "aliyun-sdk-js/6.6.1 Chrome 98.0.4758.80 on Windows 10 64-bit"
DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
DEFAULT_PART_SIZE = 4 * 1024 * 1024
TIMEOUT = 60
# 单个分片（默认 4 MB）的传输超时：太长会「假死」，太短会误杀低带宽云服务器
PART_TIMEOUT = 300

_AUTH_HINTS = ("未登录", "登录", "token", "授权", "认证")
# Web schema 1 keeps ticket ciphertext in the existing ResumeHandle writer only
# (config/quark_backup.db/resume). Legacy plaintext is never migrated or replaced.
_WEB_SEAL_PREFIX = 'dpapi:fmjj-quark-web:v1:'
_WEB_SEAL_LIMIT = 128 * 1024
_WEB_SEAL_OVERHEAD = 4096
_WEB_SEAL_ERROR = '网页上传断点加密保护不可用或校验失败，已保留并停止'


class _Sha1StateReader:
    """顺序读文件，导出每个分片起点的 SHA1 中间状态（h0..h4）。

    PDS 的 `parallel_sha1_ctx` 要求第 2 片起必须带「该片之前所有字节」的 SHA1
    内部状态：缺这个字段服务端直接回 43001，填假数据 finish 时回 43008
    （实测）。hashlib 不暴露中间状态，这里借 OpenSSL 的 SHA_CTX 结构直接读，
    全程 C 速度，只多读一遍文件。
    """

    _lock = threading.Lock()
    _lib = None
    _tried = False

    class _Ctx(ctypes.Structure):
        # OpenSSL 的 SHA_CTX 布局：5 个状态字 + 长度 + 64 字节缓冲区 + 计数
        _fields_ = [
            ("h0", ctypes.c_uint), ("h1", ctypes.c_uint),
            ("h2", ctypes.c_uint), ("h3", ctypes.c_uint),
            ("h4", ctypes.c_uint),
            ("Nl", ctypes.c_uint), ("Nh", ctypes.c_uint),
            ("data", ctypes.c_uint * 16),
            ("num", ctypes.c_uint),
        ]

    @classmethod
    def _library(cls):
        with cls._lock:
            if cls._tried:
                return cls._lib
            cls._tried = True
            candidates: list[str] = []
            dll_dir = Path(sys.prefix) / "DLLs"
            for name in ("libcrypto-3-x64.dll", "libcrypto-3.dll",
                         "libcrypto-1_1-x64.dll"):
                candidates.append(str(dll_dir / name))
            found = ctypes.util.find_library("crypto")
            if found:
                candidates.append(found)
            for candidate in candidates:
                try:
                    lib = ctypes.CDLL(candidate)
                    lib.SHA1_Init.argtypes = [ctypes.POINTER(cls._Ctx)]
                    lib.SHA1_Update.argtypes = [ctypes.POINTER(cls._Ctx),
                                                ctypes.c_char_p, ctypes.c_size_t]
                except (OSError, AttributeError):
                    continue
                cls._lib = lib
                return lib
            return None

    @classmethod
    def available(cls) -> bool:
        return cls._library() is not None

    @classmethod
    def states(cls, path: Path, part_size: int, total: int,
               size: int, check=None, *, expected_hashes=None, expected_identity=None) -> dict[int, list[int]]:
        """返回 `{分片号: [h0, h1, h2, h3, h4]}`，第 1 片不在结果里。"""
        lib = cls._library()
        if lib is None:
            raise QuarkError(-1, "缺少 libcrypto，无法计算分片 SHA1（PDS 上传必需）")
        ctx = cls._Ctx()
        lib.SHA1_Init(ctypes.byref(ctx))
        out: dict[int, list[int]] = {}
        md5, sha1 = hashlib.md5(), hashlib.sha1()
        with _source_reader(path, check, expected_identity) as (handle, identity):
            if size != identity[2] or total != -(-size // part_size):
                raise QuarkError(-1, _SOURCE_ERROR)
            for number in range(1, total + 1):
                if number > 1:
                    out[number] = [ctx.h0, ctx.h1, ctx.h2, ctx.h3, ctx.h4]
                left = min(part_size, size - (number - 1) * part_size)
                while left > 0:
                    if check is not None:
                        check()
                    chunk = handle.read(min(4 * 1024 * 1024, left))
                    if not chunk or len(chunk) > left:
                        raise QuarkError(-1, _SOURCE_ERROR)
                    lib.SHA1_Update(ctypes.byref(ctx), chunk, len(chunk))
                    md5.update(chunk); sha1.update(chunk)
                    left -= len(chunk)
            if handle.read(1):
                raise QuarkError(-1, _SOURCE_ERROR)
        if expected_hashes is not None and (md5.hexdigest(), sha1.hexdigest()) != expected_hashes:
            raise QuarkError(-1, _SOURCE_ERROR)
        return out


class QuarkError(RuntimeError):
    """接口返回非 0 code（业务错误）。"""
    retryable = False
    def __init__(self, code, message: str, path: str = ""):
        self.code = code
        self.message = message or "未知错误"
        self.path = path
        super().__init__(f"[{code}] {self.message}")

    @property
    def is_auth(self) -> bool:
        text = str(self.message).lower()
        return any(hint in text for hint in _AUTH_HINTS)


def _web_resume_dpapi(data: bytes, entropy: bytes, *, decrypt: bool) -> bytes:
    """只用当前 Windows 用户 DPAPI；无文件、密钥副本或明文回退。"""
    from ctypes import wintypes
    limit = _WEB_SEAL_LIMIT + _WEB_SEAL_OVERHEAD
    input_limit = limit if decrypt is True else _WEB_SEAL_LIMIT
    if (sys.platform != 'win32' or type(decrypt) is not bool
            or type(data) is not bytes or not 0 < len(data) <= input_limit
            or type(entropy) is not bytes or not 0 < len(entropy) <= 1024):
        raise QuarkError(-1, _WEB_SEAL_ERROR)

    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]

    source_buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    entropy_buffer = (ctypes.c_ubyte * len(entropy)).from_buffer_copy(entropy)
    source, extra = Blob(len(data), source_buffer), Blob(len(entropy), entropy_buffer)
    output, kernel, completed = Blob(), None, False
    try:
        # LOAD_LIBRARY_SEARCH_SYSTEM32，不从 cwd 或应用目录加载同名 DLL。
        crypt = ctypes.WinDLL('crypt32.dll', use_last_error=True, winmode=0x00000800)
        kernel = ctypes.WinDLL('kernel32.dll', use_last_error=True, winmode=0x00000800)
        operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
        operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                              ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        operation.restype = wintypes.BOOL
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        if not operation(ctypes.byref(source), None, ctypes.byref(extra),
                         None, None, 1, ctypes.byref(output)):  # UI_FORBIDDEN，绝不 LOCAL_MACHINE。
            raise QuarkError(-1, _WEB_SEAL_ERROR)
        maximum = _WEB_SEAL_LIMIT if decrypt else limit
        if not output.data or not 0 < output.size <= maximum:
            raise QuarkError(-1, _WEB_SEAL_ERROR)
        result = ctypes.string_at(output.data, output.size)
        completed = True
        return result
    except Exception:
        raise QuarkError(-1, _WEB_SEAL_ERROR) from None
    finally:
        try:
            ctypes.memset(source_buffer, 0, len(source_buffer))
            ctypes.memset(entropy_buffer, 0, len(entropy_buffer))
            if output.data and kernel is not None:
                if 0 < output.size <= limit:
                    ctypes.memset(output.data, 0, output.size)
                released = kernel.LocalFree(output.data) is None
                if completed and not released:
                    raise ValueError('native release failed')
        except Exception:
            raise QuarkError(-1, _WEB_SEAL_ERROR) from None


def _mime_of(path: Path) -> str:
    guess, _ = mimetypes.guess_type(str(path))
    return guess or "application/octet-stream"


_SOURCE_ERROR = '上传源文件内容、身份或读取状态已变化，断点已保留并停止'


def _source_identity(path: Path, handle) -> tuple:
    """核对路径与实际句柄；Windows 额外读取 ChangeTime，不能用创建时间代替。"""
    def fields(info):
        if not stat_module.S_ISREG(info.st_mode) or info.st_size < 0:
            raise QuarkError(-1, _SOURCE_ERROR)
        # Windows stat/fstat 的 ctime 口径并不一致，统一使用下方原生 ChangeTime。
        return (info.st_dev, info.st_ino, info.st_size,
                info.st_mtime_ns, info.st_ctime_ns if sys.platform != 'win32' else None)
    current = path.lstat()
    if (stat_module.S_ISLNK(current.st_mode)
            or getattr(current, 'st_file_attributes', 0) & 0x400):
        raise QuarkError(-1, _SOURCE_ERROR)
    value = fields(os.fstat(handle.fileno()))
    if value != fields(current):
        raise QuarkError(-1, _SOURCE_ERROR)
    change = None
    if sys.platform == 'win32':
        import msvcrt
        from ctypes import wintypes
        class BasicInfo(ctypes.Structure):
            _fields_ = [('creation', ctypes.c_longlong), ('access', ctypes.c_longlong),
                        ('write', ctypes.c_longlong), ('change', ctypes.c_longlong),
                        ('attributes', wintypes.DWORD)]
        kernel = ctypes.WinDLL('kernel32.dll', use_last_error=True, winmode=0x00000800)
        query = kernel.GetFileInformationByHandleEx
        query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        query.restype = wintypes.BOOL
        info = BasicInfo()
        if (not query(msvcrt.get_osfhandle(handle.fileno()), 0, ctypes.byref(info), ctypes.sizeof(info))
                or info.change <= 0):
            raise QuarkError(-1, _SOURCE_ERROR)
        change = info.change
    return value + (change,)


@contextmanager
def _source_reader(path: Path, check=None, expected=None):
    """所有源文件读取都验证实际句柄，失败只给受控错误，不回显本地路径。"""
    try:
        if check is not None:
            check()
        with open(path, 'rb') as handle:
            before = _source_identity(path, handle)
            if expected is not None and before != expected:
                raise QuarkError(-1, _SOURCE_ERROR)
            yield handle, before
            if check is not None:
                check()
            if before != _source_identity(path, handle):
                raise QuarkError(-1, _SOURCE_ERROR)
        if check is not None:
            check()
    except (OSError, ValueError, AttributeError):
        raise QuarkError(-1, _SOURCE_ERROR) from None


def _scan_source(path: Path, check=None, expected=None, part_size=None):
    md5, sha1 = hashlib.md5(), hashlib.sha1()
    parts = []
    with _source_reader(path, check, expected) as (handle, identity):
        remaining = identity[2]
        while remaining:
            length = min(part_size or 1024 * 1024, remaining)
            part = hashlib.sha256() if part_size is not None else None
            left = length
            while left:
                if check is not None:
                    check()
                chunk = handle.read(min(1024 * 1024, left))
                if not chunk or len(chunk) > left:
                    raise QuarkError(-1, _SOURCE_ERROR)
                md5.update(chunk); sha1.update(chunk)
                if part is not None:
                    part.update(chunk)
                left -= len(chunk)
            remaining -= length
            if part is not None:
                parts.append(part.digest())
        if handle.read(1):
            raise QuarkError(-1, _SOURCE_ERROR)
    return (md5.hexdigest(), sha1.hexdigest()), identity, parts


def file_hashes(path: Path, check=None) -> tuple[str, str]:
    """新鲜读取真实普通文件，保持平台要求的 MD5/SHA1，不缓存元数据命中。"""
    return _scan_source(Path(path), check)[0]


class _UploadContent:
    """一次上传的内容基线；按服务端分片建指纹，最多 10000 条而非按文件大小增长。"""
    def __init__(self, path: Path, check):
        self.path, self.check = path, check
        self.hashes, self.identity, _ = _scan_source(path, check)
        self.part_size, self.parts = None, []

    def verify(self) -> None:
        hashes, _, _ = _scan_source(self.path, self.check, self.identity)
        if hashes != self.hashes:
            raise QuarkError(-1, _SOURCE_ERROR)

    def prepare(self, part_size: int) -> None:
        hashes, _, parts = _scan_source(self.path, self.check, self.identity, part_size)
        if hashes != self.hashes:
            raise QuarkError(-1, _SOURCE_ERROR)
        self.part_size, self.parts = part_size, parts

    def read(self, number: int) -> bytes:
        if self.part_size is None or not 1 <= number <= len(self.parts):
            raise QuarkError(-1, _SOURCE_ERROR)
        size = min(self.part_size, self.identity[2] - (number - 1) * self.part_size)
        with _source_reader(self.path, self.check, self.identity) as (handle, _):
            handle.seek((number - 1) * self.part_size)
            blob = handle.read(size)
            if len(blob) != size or hashlib.sha256(blob).digest() != self.parts[number - 1]:
                raise QuarkError(-1, _SOURCE_ERROR)
        return blob


class QuarkClient:
    """一个登录态一个实例；`ensure_dir` 的结果按路径缓存。"""

    download_provider = "quark"

    def __init__(self, cookie: str, user_agent: str = DEFAULT_UA, lanes: int = 3):
        cookie = (cookie or "").strip()
        if not cookie:
            raise QuarkError(-1, "夸克网盘未登录")
        self.cookie = cookie
        self.user_agent = user_agent
        self.lanes = max(1, min(4, int(lanes or 3)))
        self.session = NetdiskSession('quark', cookie)
        self._dir_cache: dict[str, str] = {"": "0", "/": "0"}
        self._name_cache: dict[str, dict[str, int]] = {}
        # 客户端 PDS 通路开关；已经发出的任务不能通过切协议重建。
        self._pds_enabled = True
        self._pds_last_error = ""

    def digest(self, path) -> tuple[str, str]:
        """新鲜计算 (md5, sha1)；元数据相同不能证明内容未变化。"""
        return file_hashes(Path(path), self.session.check_active)

    # ==================== 基础请求 ====================

    def _headers(self) -> dict:
        return {
            "Cookie": self.cookie,
            "Accept": "application/json, text/plain, */*",
            "Referer": REFERER,
            "User-Agent": self.user_agent,
        }

    def _request(self, method: str, path: str, body: dict | None = None,
                 params: dict | None = None, retries: int = 2, *,
                 secure_download: bool = False, timeout=TIMEOUT):
        query = {"pr": "ucpro", "fr": "pc"}
        if params:
            query.update(params)
        url = f"{API_BASE}{path}"
        for attempt in range(retries + 1):
            try:
                resp = self.session.request(
                    method, url, params=query, json=body, headers=self._headers(),
                    timeout=timeout, allow_redirects=not secure_download)
                if secure_download and 300 <= resp.status_code < 400:
                    resp.close()
                    raise QuarkError(-1, "下载链接接口发生跳转，已拒绝", path)
                try:
                    payload = resp.json()
                except ValueError:
                    raise QuarkError(-1, f"接口返回非 JSON（HTTP {resp.status_code}）", path)
                if not isinstance(payload, dict) or 'code' not in payload:
                    raise QuarkError(-1, '接口响应结构已变化', path)
                code = payload.get("code")
                if resp.status_code >= 400 or not (
                        type(code) is int and code == 0 or type(code) is str and code == '0'):
                    if secure_download:
                        # 仅保留内部超限回退所需枚举，不回显不可信 code 字段。
                        safe_code = 23018 if code in (23018, "23018") else -1
                        raise QuarkError(safe_code, "下载链接接口拒绝请求", path)
                    safe_code = code if type(code) is int and -100000 <= code <= 100000 else -1
                    raise QuarkError(safe_code, '平台拒绝请求', path)
                return payload
            except QuarkError:
                raise
            except (requests.RequestException, OSError):
                if attempt >= retries:
                    break
                time.sleep(1.5 * (attempt + 1))
        if secure_download:
            raise QuarkError(-1, "下载链接接口连接失败", path) from None
        raise QuarkError(-1, '网络连接失败', path) from None

    # ==================== 目录 ====================

    @staticmethod
    def _list_id(value) -> str:
        if type(value) is int and 0 <= value <= 2 ** 63 - 1:
            value = str(value)
        if (not isinstance(value, str) or not 0 < len(value) <= 1024
                or any(not (ch.isascii() and (ch.isalnum() or ch in '-_')) for ch in value)):
            raise QuarkError(-1, '列表文件标识异常，已停止')
        return value

    @staticmethod
    def _list_number(value) -> int:
        if (isinstance(value, str) and value.isascii() and value.isdecimal()
                and len(value) <= 19):
            value = int(value)
        if type(value) is not int or not 0 <= value <= 2 ** 63 - 1:
            raise QuarkError(-1, '列表数值字段异常，已停止')
        return value

    @classmethod
    def _checked_list_item(cls, item: dict, parent_fid: str | None = None) -> dict:
        """校验原始列表入口，统一平台合法的布尔/整数字段表示。"""
        if not isinstance(item, dict):
            raise QuarkError(-1, '列表条目结构异常，已停止')
        fid = cls._list_id(item.get('fid'))
        if fid == '0' or fid == parent_fid:
            raise QuarkError(-1, '列表子项与请求目录不一致，已停止')
        if 'pdir_fid' in item:
            claimed_parent = cls._list_id(item['pdir_fid'])
            if claimed_parent == fid or parent_fid is not None and claimed_parent != parent_fid:
                raise QuarkError(-1, '列表条目不属于请求目录，已停止')
        name, directory = item.get('file_name'), item.get('dir')
        if (not isinstance(name, str) or not 0 < len(name) <= 1024
                or name in ('.', '..') or '/' in name or '\\' in name
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)):
            raise QuarkError(-1, '列表文件名异常，已停止')
        if type(directory) is bool:
            pass
        elif type(directory) is int and directory in (0, 1):
            directory = directory == 1
        elif type(directory) is str and directory in ('0', '1'):
            directory = directory == '1'
        else:
            raise QuarkError(-1, '列表目录类型异常，已停止')
        size = cls._list_number(item.get('size', 0 if directory else None))
        for key in ('updated_at', 'created_at'):
            value = item.get(key)
            if value is None or type(value) is str and value == '':
                continue
            if type(value) is int or (isinstance(value, str) and value.isascii()
                                     and value.isdecimal()):
                from datetime import datetime, timedelta, timezone
                stamp = cls._list_number(value)
                if stamp > 253402300799999:
                    raise QuarkError(-1, '列表时间字段超出范围，已停止')
                # 支持秒与毫秒纪元值，并用整数运算确认其处于 datetime 范围。
                epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
                epoch + (timedelta(seconds=stamp) if stamp <= 253402300799
                         else timedelta(milliseconds=stamp))
            elif isinstance(value, str) and len(value) <= 64:
                from datetime import datetime
                import re
                pattern = (r'[0-9]{4}-[0-9]{2}-[0-9]{2}'
                           r'(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?'
                           r'(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?)?')
                try:
                    if not re.fullmatch(pattern, value):
                        raise ValueError('time format')
                    datetime.fromisoformat(value.replace('Z', '+00:00'))
                except ValueError:
                    raise QuarkError(-1, '列表时间字段异常，已停止') from None
            else:
                raise QuarkError(-1, '列表时间字段异常，已停止')
        return {**item, 'fid': fid, 'file_name': name, 'dir': directory, 'size': size}

    @classmethod
    def _list_metadata(cls, payload: dict, data: dict, page: int, size: int):
        totals = set()
        for parent in (payload, data):
            if 'metadata' in parent and not isinstance(parent['metadata'], dict):
                raise QuarkError(-1, '列表分页结构异常，已停止')
        for holder in (payload.get('metadata', {}), data.get('metadata', {}), data):
            for key, expected in (('_page', page), ('_size', size)):
                if key in holder and cls._list_number(holder[key]) != expected:
                    raise QuarkError(-1, '列表分页位置不一致，已停止')
            if '_total' in holder:
                totals.add(cls._list_number(holder['_total']))
        if len(totals) > 1:
            raise QuarkError(-1, '列表分页总数不一致，已停止')
        return next(iter(totals)) if totals else None

    def iter_dir(self, fid: str = "0", page_size: int = 100):
        """逐页列出一个目录的直接子项；调用方可边翻页边展示。"""
        guard = PageGuard(page_size, maximum=100)
        fid = '0' if type(fid) is str and fid in ('', '/', '0') else self._list_id(fid)
        page = 1
        fetched = 0
        known_total = None
        seen_ids = set()
        while True:
            payload = self._request("GET", "/file/sort", timeout=guard.timeout(TIMEOUT), params={
                "pdir_fid": fid,
                "_page": page,
                "_size": page_size,
                "_fetch_total": 1,
                "fetch_all_file": 1,
                "fetch_risk_file_name": 1,
                "_sort": "file_type:asc,updated_at:desc",
            })
            data = payload.get('data') if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                raise QuarkError(-1, '夸克云端目录列表响应结构已变化')
            batch = data.get('list')
            try:
                guard.take(batch)
            except NetdiskHTTPError as exc:
                raise NetdiskHTTPError(f'夸克云端目录{exc}') from None
            # 原始接口也在整页及分页元信息通过后才输出，不能漏出前半页。
            batch = [self._checked_list_item(item, fid) for item in batch]
            total = self._list_metadata(payload, data, page, page_size)
            if total is not None:
                if known_total is not None and total != known_total:
                    raise QuarkError(-1, '列表分页总数已变化，已停止')
                known_total = total
            next_count = fetched + len(batch)
            if known_total is not None and (next_count > known_total or (
                    len(batch) < page_size and next_count != known_total)):
                raise QuarkError(-1, '列表分页数量不完整或不一致，已停止')
            ids = {item['fid'] for item in batch}
            if len(ids) != len(batch) or seen_ids.intersection(ids):
                raise QuarkError(-1, '列表文件标识重复，已停止')
            seen_ids.update(ids)
            if batch:
                fetched = next_count
                yield batch
            if (not batch or len(batch) < page_size
                    or known_total is not None and fetched == known_total):
                break
            page += 1

    def list_dir(self, fid: str = "0", page_size: int = 100) -> list[dict]:
        """列出一个目录的全部直接子项（自动翻页）。"""
        return [item for batch in self.iter_dir(fid, page_size) for item in batch]

    @classmethod
    def _entry(cls, item: dict) -> dict:
        """下载页使用的统一结构，与百度 / 移动云盘字段对齐。"""
        item = cls._checked_list_item(item)
        file_id = item['fid']
        return {
            "file_name": item['file_name'],
            "fid": file_id,
            "download_id": file_id,
            "dir": item['dir'],
            "size": item['size'],
            "updated_at": item.get("updated_at") or item.get("created_at") or "",
        }

    def iter_entries(self, fid: str = "0", page_size: int = 100):
        """逐页产出下载页统一结构，首分页返回后即可渲染。"""
        for batch in self.iter_dir(fid, page_size):
            yield [self._entry(item) for item in batch]

    def list_entries(self, fid: str = "0") -> list[dict]:
        return [entry for batch in self.iter_entries(fid) for entry in batch]

    def download_headers(self) -> dict:
        """直链下载头；夸克直链要求 Cookie + Referer。"""
        return {
            "Cookie": self.cookie,
            "Referer": REFERER,
            "User-Agent": self.user_agent or DEFAULT_UA,
            "Accept": "*/*",
        }

    def _directory_child(self, parent_fid: str, name: str, *,
                         ancestors=(), create: bool = False,
                         allow_missing: bool = False) -> str | None:
        """同名项须唯一且为目录；创建响应须由只读列表确认。"""
        self.session.check_active()
        parent_fid = self._list_id(parent_fid)
        if (not isinstance(name, str) or not 0 < len(name) <= 255
                or name in ('.', '..') or '/' in name or '\\' in name
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)):
            raise QuarkError(-1, '目标目录名称异常，已停止')
        forbidden = {'0', parent_fid, *ancestors}

        def selected(matches) -> str:
            if len(matches) != 1 or matches[0]['dir'] is not True:
                raise QuarkError(-1, '目标目录不唯一或类型不符，已停止')
            fid = self._list_id(matches[0]['fid'])
            if fid in forbidden:
                raise QuarkError(-1, '目标目录标识与路径不符，已停止')
            return fid

        matches = [item for item in self.list_dir(parent_fid)
                   if item['file_name'] == name]
        self.session.check_active()
        if matches:
            return selected(matches)
        if not create:
            if allow_missing:
                return None
            raise QuarkError(-1, '原目标目录未确认，已保留断点并停止')
        payload = self._request('POST', '/file', body={
            'pdir_fid': parent_fid, 'file_name': name,
            'dir_path': '', 'dir_init_lock': False,
        }, retries=0)
        self.session.check_active()
        data = payload.get('data')
        if not isinstance(data, dict):
            raise QuarkError(-1, '创建目录响应结构异常，已停止', '/file')
        fid = self._list_id(data.get('fid'))
        if fid in forbidden:
            raise QuarkError(-1, '创建目录标识与路径不符，已停止', '/file')
        matches = [item for item in self.list_dir(parent_fid)
                   if item['file_name'] == name]
        self.session.check_active()
        # 创建成功后的列表可能短暂滞后；只重读，绝不重复创建请求。
        for delay in (0.2, 0.5, 1.0):
            if matches:
                break
            self.session.check_active()
            time.sleep(delay)
            self.session.check_active()
            matches = [item for item in self.list_dir(parent_fid)
                       if item['file_name'] == name]
            self.session.check_active()
        if not matches:
            raise QuarkError(-1, '已收到创建目录回执，但目录尚未可见；已停止且未重复创建', '/file')
        if selected(matches) != fid:
            raise QuarkError(-1, '创建目录回执尚未确认，已停止', '/file')
        return fid

    def mkdir(self, parent_fid: str, name: str) -> str:
        """确认已有唯一同名目录；缺失时只创建一次并核对回执。"""
        return self._directory_child(parent_fid, name, create=True)

    def ensure_dir(self, remote_dir: str) -> str:
        """把 `备份/2026` 这类相对路径逐级建好，返回最深一级的 fid。"""
        self.session.check_active()
        remote_dir = checked_remote_dir(remote_dir or '')
        if not remote_dir:
            return "0"
        fid = "0"
        walked, resolved, ancestors = [], {}, {'0'}
        for part in remote_dir.split('/'):
            walked.append(part)
            fid = self._directory_child(fid, part, ancestors=ancestors, create=True)
            ancestors.add(fid)
            resolved['/'.join(walked)] = fid
        self.session.check_active()
        self._dir_cache.update(resolved)
        return fid


    def list_index(self, remote_dir: str) -> dict[str, dict]:
        """云端某目录下的 `文件名 → {fid, size}`（不含子目录）。

        覆盖旧版本时要拿到云端那一份的 fid，光有大小不够。
        """
        self.session.check_active()
        remote_dir = checked_remote_dir(remote_dir or '')
        fid, ancestors = '0', {'0'}
        for name in remote_dir.split('/') if remote_dir else ():
            fid = self._directory_child(fid, name, ancestors=ancestors, allow_missing=True)
            if fid is None:
                return {}
            ancestors.add(fid)
        index: dict[str, dict] = {}
        items = self.list_dir(fid)
        self.session.check_active()
        names = set()
        for item in items:
            name = item['file_name']
            if name in names:
                raise QuarkError(-1, '目标目录含同名条目，已停止建立索引')
            names.add(name)
            if item['dir']:
                continue
            index[name] = {'fid': item['fid'], 'size': item['size']}
        self.session.check_active()
        self._name_cache[remote_dir] = index
        return index

    # ==================== 上传 ====================

    def _pre(self, path: Path, parent_fid: str, md5: str, sha1: str) -> dict:
        now_ms = int(time.time() * 1000)
        body = {
            "ccp_hash_update": True,
            "ccp_sha1": base64.b64encode(bytes.fromhex(sha1)).decode(),
            "md5": md5,
            "sha1": sha1,
            "dir_name": "",
            "file_name": path.name,
            "format_type": _mime_of(path),
            "l_created_at": now_ms,
            "l_updated_at": now_ms,
            "pdir_fid": parent_fid or "0",
            "size": path.stat().st_size,
        }
        payload = self._request("POST", "/file/upload/pre", body=body, retries=0)
        data, metadata = payload.get('data'), payload.get('metadata', {})
        if not isinstance(data, dict) or not isinstance(metadata, dict):
            raise QuarkError(-1, '网页上传初始化结构异常，已保留断点并停止')
        fields = ('task_id', 'obj_key', 'upload_id', 'bucket', 'auth_info',
                  'upload_url', 'callback', 'fid')
        pre = {key: data[key] for key in fields if key in data}
        part_size = metadata.get('part_size', DEFAULT_PART_SIZE)
        if (isinstance(part_size, str) and part_size.isascii() and part_size.isdecimal()
                and len(part_size) <= 8):
            part_size = int(part_size)
        pre['_part_size'] = part_size
        return self._checked_web_pre(pre, path.stat().st_size)

    # ==================== 上传 · 客户端 PDS 通路 ====================
    #
    # 官方客户端（PC 2.5.40）上传走 PDS，与网页版五步不是一套：
    #
    #   1. POST /file/upload/pre            pds_version=std + upload_type=single_part|multi_part
    #   2. POST /file/upload/getUploadUrls  一次取最多 50 片预签名地址
    #   3. PUT  <upload_url>                只带 Authorization: signature_info.signature
    #   4. POST /file/upload/listPart       断点续传：拉回服务端已收到的分片
    #   5. POST /file/upload/finish         交 etag 列表收尾
    #      POST /file/update/hash           并行跑，命中即秒传（FLASH_FINISH）
    #
    # 相比网页版，每片少两次往返（auth + 手工拼 OSS 签名），且能续传；
    # 网页协议上传容易失败，主要就差在这里。

    @staticmethod
    def _pds_id(value: str) -> str:
        if (not isinstance(value, str) or not 0 < len(value) <= 1024
                or any(not 33 <= ord(c) <= 126 for c in value)):
            raise QuarkError(-1, 'PDS 任务或文件标识异常，已保留断点并停止')
        return value

    @staticmethod
    def _pds_etag(value: str) -> str:
        if not isinstance(value, str) or not 0 < len(value) <= 256:
            raise QuarkError(-1, 'PDS 分片校验值异常，已保留断点并停止')
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        if not value or any(not 33 <= ord(c) <= 126 or c == '"' for c in value):
            raise QuarkError(-1, 'PDS 分片校验值异常，已保留断点并停止')
        return value

    @staticmethod
    def _pds_directory_only(saved: dict) -> bool:
        """空父目录屏障证明上传初始化尚未发送，但目录写入结果仍可能未知。"""
        return (saved.get('phase') == 'initializing'
                and saved.get('parent_fid') == ''
                and saved.get('pre') == {} and saved.get('etags') == {}
                and saved.get('states') == {} and saved.get('receipt') == ''
                and saved.get('instant') is False)

    def _checked_pds_state(self, saved: dict, path: Path, size: int,
                           md5: str, sha1: str, remote_dir: str) -> None:
        """PDS schema 1；未知/旧记录只保留，不推断为新上传或迁移。"""
        fields = {'schema', 'kind', 'md5', 'sha1', 'size', 'remote_dir', 'name',
                  'parent_fid', 'phase', 'pre', 'etags', 'states', 'receipt',
                  'instant', '_identity'}
        if (not isinstance(saved, dict) or set(saved) - fields
                or type(saved.get('schema')) is not int or saved['schema'] != 1
                or saved.get('kind') != 'pds' or saved.get('md5') != md5
                or saved.get('sha1') != sha1 or type(saved.get('size')) is not int
                or saved['size'] != size or saved.get('remote_dir') != remote_dir
                or saved.get('name') != path.name
                or saved.get('phase') not in ('upload', 'confirm', 'initializing')
                or type(saved.get('instant')) is not bool):
            raise QuarkError(-1, 'PDS 断点与文件、目标或阶段不符，已保留并停止')
        if saved['phase'] == 'initializing':
            if self._pds_directory_only(saved):
                return
            raise QuarkError(-1, 'PDS 上传初始化结果待核对，已保留断点且未重发')
        self._pds_id(saved.get('parent_fid'))
        pre = saved.get('pre')
        if (not isinstance(pre, dict)
                or set(pre) - {'task_id', 'upload_id', 'fid', '_part_size', '_pds', '_single'}
                or pre.get('_pds') is not True
                or pre.get('_single') is not (size <= PDS_SINGLE_MAX)):
            raise QuarkError(-1, 'PDS 断点任务结构异常，已保留并停止')
        for key in ('task_id', 'upload_id'):
            self._pds_id(pre.get(key))
        if 'fid' in pre:
            self._pds_id(pre['fid'])
        part_size = pre.get('_part_size')
        if (type(part_size) is not int or not PDS_MIN_PART <= part_size <= 64 * 1024 * 1024
                or part_size % PDS_MIN_PART):
            raise QuarkError(-1, 'PDS 分片长度异常，已保留并停止')
        total = -(-size // part_size)
        if not 1 <= total <= PDS_MAX_PARTS:
            raise QuarkError(-1, 'PDS 分片数量超限，已保留并停止')
        etags, states = saved.get('etags'), saved.get('states')
        if not isinstance(etags, dict) or not isinstance(states, dict):
            raise QuarkError(-1, 'PDS 分片断点结构异常，已保留并停止')
        for mapping, first in ((etags, 1), (states, 2)):
            if len(mapping) > total:
                raise QuarkError(-1, 'PDS 分片断点超限，已保留并停止')
            for key, value in mapping.items():
                if (not isinstance(key, str) or not key.isascii() or not key.isdecimal()
                        or len(key) > 5 or str(int(key)) != key
                        or not first <= int(key) <= total):
                    raise QuarkError(-1, 'PDS 分片序号异常，已保留并停止')
                if first == 1:
                    self._pds_etag(value)
                elif (not isinstance(value, list) or len(value) != 5
                        or any(type(v) is not int or not 0 <= v < 2 ** 32 for v in value)):
                    raise QuarkError(-1, 'PDS 分片摘要状态异常，已保留并停止')
        if states and len(states) != total - 1:
            raise QuarkError(-1, 'PDS 分片摘要状态不完整，已保留并停止')
        if saved['phase'] == 'confirm':
            receipt = self._pds_id(saved.get('receipt'))
            if pre.get('fid') and receipt != pre['fid']:
                raise QuarkError(-1, 'PDS 完成文件号不一致，已保留并停止')
        elif saved.get('receipt') != '' or saved['instant']:
            raise QuarkError(-1, 'PDS 未完成断点含异常回执，已保留并停止')

    def validate_upload_resume(self, path, remote_dir: str, *, resume) -> bool:
        """供共用引擎在目录查询/去重前执行；只声明本适配器已核验的协议断点。"""
        self.session.check_active()
        saved = resume.load()
        if saved and saved.get('kind') != 'pds':
            path = Path(path)
            md5, sha1 = self.digest(path)
            self._checked_web_state(saved, path, path.stat().st_size, md5, sha1,
                                    checked_remote_dir(remote_dir))
            return True
        if self._resume_protocol(saved) != 'pds':
            return False
        path = Path(path)
        md5, sha1 = self.digest(path)
        self._checked_pds_state(saved, path, path.stat().st_size, md5, sha1,
                                checked_remote_dir(remote_dir))
        # 目录初始化尚无上传任务，仍应让引擎先按云端索引去重。
        return not self._pds_directory_only(saved)

    @staticmethod
    def _resume_protocol(saved: dict) -> str:
        if not saved:
            return ''
        if saved.get('kind') == 'pds':
            return 'pds'
        # 仅识别既有网页断点；未知 kind 或丢失 kind 的 PDS 不得转成网页新任务。
        if (set(saved) <= {'md5', 'size', 'pre', 'etags', '_identity'}
                and isinstance(saved.get('pre'), dict) and saved['pre'].get('obj_key')):
            return 'web'
        raise QuarkError(-1, '上传断点协议不明确，已保留并停止')

    def _pds_resume_parent(self, remote_dir: str, expected: str | None) -> str:
        """续传只读定位原目录，目录缺失/歧义不重新创建。"""
        self.session.check_active()
        remote_dir = checked_remote_dir(remote_dir)
        if expected is not None:
            expected = self._list_id(expected)
        fid = '0'
        ancestors = {'0'}
        for name in remote_dir.split('/') if remote_dir else ():
            fid = self._directory_child(fid, name, ancestors=ancestors,
                                        allow_missing=expected is None)
            if fid is None:
                raise QuarkError(-1, '原目录初始化尚未确认，上传请求未发送；已保留断点且未重新建目录')
            ancestors.add(fid)
        self.session.check_active()
        if expected is not None and fid != expected:
            raise QuarkError(-1, 'PDS 原目标目录已变化，已保留断点并停止')
        return fid

    def _pre_pds(self, path: Path, parent_fid: str, size: int,
                 md5: str, sha1: str) -> dict:
        """申请 PDS 上传任务；小文件单分片，大文件由服务端下发 part_size。"""
        now_ms = int(time.time() * 1000)
        body = {
            "pds_version": "std",
            "header_ver": PDS_HEADER_VER,
            "upload_type": ("single_part" if 0 < size <= PDS_SINGLE_MAX
                            else "multi_part"),
            "pdir_fid": parent_fid or "0",
            "dir_name": "",
            "size": size,
            "file_name": path.name,
            "format_type": _mime_of(path),
            "same_path_reuse": False,
            "ccp_hash_update": True,
            "parallel_upload": True,
            "l_shot_at": now_ms,
            "l_created_at": int(path.stat().st_ctime * 1000),
            "l_updated_at": int(path.stat().st_mtime * 1000),
            "file_local_path": path.name,
        }
        if size <= PDS_SINGLE_MAX:
            # 单分片：客户端带整文件 md5/sha1，服务端可当场判秒传
            body.update(md5=md5, sha1=sha1, part_info_list=[{
                "content_type": "application/json",
                "part_number": 1,
                "part_size": size,
            }])
        payload = self._request("POST", "/file/upload/pre", body=body, retries=0)
        data, metadata = payload.get('data'), payload.get('metadata')
        if not isinstance(data, dict) or not isinstance(metadata, dict):
            raise QuarkError(-1, 'PDS 初始化响应结构异常，已停止')
        # 仅保留恢复所需标识；签名、上传地址及其它原始字段不进入断点。
        data = {key: data[key] for key in ('task_id', 'upload_id', 'fid') if key in data}
        data["_pds"] = True
        data["_part_size"] = metadata.get('part_size')
        data["_single"] = size <= PDS_SINGLE_MAX
        return data

    def _pds_urls(self, task_id: str, upload_id: str,
                  parts: list[dict]) -> tuple[dict, dict]:
        """取一批分片的预签名地址；返回 ({part_no: url}, 公共 headers)。"""
        payload = self._request("POST", "/file/upload/getUploadUrls", body={
            "header_ver": PDS_HEADER_VER,
            "task_id": task_id,
            "upload_id": upload_id,
            "part_info_list": parts,
        })
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            raise QuarkError(-1, 'PDS 上传票据结构异常，已停止')
        headers = data.get("headers") or {}
        entries = data.get('upload_urls')
        expected = {item['part_number'] for item in parts}
        if (not isinstance(headers, dict) or not isinstance(entries, list)
                or len(entries) != len(expected)):
            raise QuarkError(-1, 'PDS 上传票据数量或结构异常，已停止')
        urls: dict[int, dict] = {}
        for item in entries:
            if not isinstance(item, dict):
                raise QuarkError(-1, 'PDS 上传票据结构异常，已停止')
            number, signature = item.get('part_number'), item.get('signature_info')
            if (type(number) is not int or number not in expected or number in urls
                    or not isinstance(signature, dict)
                    or not isinstance(signature.get('signature'), str)
                    or not 0 < len(signature['signature']) <= 8192):
                raise QuarkError(-1, 'PDS 上传票据与分片不符，已停止')
            self.session.authorize_upload(item.get('upload_url'))
            urls[number] = {"url": item.get("upload_url"), "signature": signature['signature']}
        return urls, headers

    def _pds_put(self, url: str, signature: str, blob: bytes,
                 extra_headers: dict | None = None, *, transfer=None, part_key=0) -> str:
        """PUT 一个分片，返回 etag。签名过期由上层重新取地址后重试。"""
        headers = {"Content-Type": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        if signature:
            headers["Authorization"] = signature
        def body():
            return transfer.reader(blob, len(blob), part_key) if transfer is not None else blob

        resp = self.session.put(url, data=body(), headers=headers, timeout=PART_TIMEOUT)
        if resp.status_code not in (200, 201):
            raise QuarkError(-1, '分片上传被拒绝', '/upload_url')
        etag = resp.headers.get('ETag') or resp.headers.get('Etag')
        return self._pds_etag(etag)

    def _pds_list_parts(self, task_id: str, *, expected_fid: str) -> tuple[dict[int, str], int]:
        """断点续传：服务端已收到的分片 {part_no: etag} 与完成状态。"""
        done: dict[int, str] = {}
        marker = 0
        status = 0
        guard = PageGuard(100)
        while True:
            payload = self._request("POST", "/file/upload/listPart", timeout=guard.timeout(TIMEOUT), body={
                "task_id": task_id,
                "next_part_number_marker": str(marker),
            })
            data = payload.get('data')
            if (not isinstance(data, dict) or type(data.get('finish_status')) is not int
                    or data['finish_status'] not in (0, 1, 2)):
                raise QuarkError(-1, '夸克上传分片列表状态异常，已停止')
            if (('task_id' in data and data['task_id'] != task_id)
                    or ('fid' in data and self._pds_id(data['fid']) != expected_fid)):
                raise QuarkError(-1, '夸克上传分片列表与原任务不符，已停止')
            if marker and status != data['finish_status']:
                raise QuarkError(-1, '夸克上传分片列表分页状态不一致，已停止')
            status = data['finish_status']
            batch = data.get('uploaded_parts')
            # 首次查询已完成的任务可能没有分片明细。只允许转入原文件的只读确认，
            # 不能将未完成任务或第二页的缺失清单解释为“没有已上传分片”。
            if batch is None:
                cursor = data.get('next_part_number_marker')
                at_end = cursor in (None, '', '0') or (type(cursor) is int and cursor == 0)
                if (status == 2 and not marker and expected_fid and at_end
                        and data.get('is_truncated', False) is False
                        and data.get('has_more', False) is False):
                    return done, status
                raise NetdiskHTTPError('夸克上传分片列表缺失，无法确认任务进度，已停止')
            if isinstance(batch, dict):
                batch = [batch]
            try:
                guard.take(batch)
            except NetdiskHTTPError as exc:
                raise NetdiskHTTPError(f'夸克上传分片{exc}') from None
            for item in batch:
                number = item.get('part_number')
                if (type(number) is not int or not 1 <= number <= PDS_MAX_PARTS
                        or number in done):
                    raise QuarkError(-1, 'PDS 服务端分片序号异常，已停止')
                done[number] = self._pds_etag(item.get('etag'))
                if len(done) > PDS_MAX_PARTS:
                    raise QuarkError(-1, 'PDS 服务端分片数量超限，已停止')
            marker += len(batch)
            if len(batch) < 100:
                break
        return done, status

    def _pds_finish(self, task_id: str, etags: dict[int, str]) -> dict:
        # 服务端要求 etag 带双引号；PUT 响应本身带，listPart 回包不带，
        # 这里统一规范化，避免续传文件 finish 时报 etag 不匹配。
        parts = [{"etag": f'"{str(etags[n]).strip(chr(34))}"', "part_number": n}
                 for n in sorted(etags)]
        payload = self._request("POST", "/file/upload/finish", body={
            "task_id": task_id,
            "pds_version": "std",
            "part_info_list": parts,
        }, retries=0)
        return payload.get("data") or {}

    def _pds_hash(self, task_id: str, md5: str, sha1: str) -> tuple[bool, str]:
        """PDS 秒传探测：命中返回 (True, fid)。"""
        payload = self._request("POST", "/file/update/hash", body={
            "task_id": task_id,
            "md5": md5,
            "sha1": sha1,
            "allow_repeat_backup": False,
        })
        data = payload.get("data") or {}
        if not isinstance(data, dict) or type(data.get('finish')) is not bool:
            raise QuarkError(-1, '秒传响应结构已变化，已停止')
        return data['finish'], self._pds_id(data.get('fid')) if data['finish'] else ''

    def _upload_pds(self, path: Path, parent_fid: str, size: int, md5: str,
                    sha1: str, remote_dir: str, on_progress, on_stage,
                    resume, *, content=None) -> dict:
        """PDS 主流程；内部处理续传票据与进度落库。"""
        content = content or _UploadContent(path, self.session.check_active)
        if content.hashes != (md5, sha1) or content.identity[2] != size:
            raise QuarkError(-1, _SOURCE_ERROR)
        saved = resume.load() if resume is not None else {}
        pre: dict = {}
        etags: dict[int, str] = {}
        states: dict[int, list[int]] = {}
        phase, receipt, instant = 'upload', '', False
        if saved:
            self._checked_pds_state(saved, path, size, md5, sha1, remote_dir)
            if saved['parent_fid'] != parent_fid:
                raise QuarkError(-1, 'PDS 原目标目录已变化，已保留断点并停止')
            pre = dict(saved["pre"])
            etags = {int(k): self._pds_etag(v) for k, v in saved['etags'].items()}
            states = {int(k): list(v) for k, v in saved['states'].items()}
            phase, receipt, instant = saved['phase'], saved['receipt'], saved['instant']

        def _snapshot() -> dict:
            return {"schema": 1, "kind": "pds", "md5": md5, "sha1": sha1,
                    "size": size, "remote_dir": remote_dir, "name": path.name,
                    "parent_fid": parent_fid, "phase": phase, "pre": pre,
                    "receipt": receipt, "instant": instant,
                    "states": {str(k): list(v) for k, v in states.items()},
                    "etags": {str(k): v for k, v in etags.items()}}

        def _persist() -> None:
            if resume is None:
                return
            resume.save(_snapshot())

        def _confirmed() -> dict:
            if not self._wait_visible(parent_fid, path.name, fid=receipt, size=size):
                raise QuarkError(-1, 'PDS 完成文件尚未确认，断点已保留，须人工核对')
            if resume is not None:
                resume.clear()
            self._name_cache.pop(remote_dir, None)
            return {"fid": receipt, "instant": instant, "md5": md5,
                    "size": size, "visible": True}

        def _complete(fid: str, is_instant: bool) -> dict:
            nonlocal phase, receipt, instant
            fid = self._pds_id(fid)
            if pre.get('fid') and fid != pre['fid']:
                raise QuarkError(-1, 'PDS 完成回执与原文件不符，断点已保留')
            phase, receipt, instant = 'confirm', fid, is_instant
            _persist()
            return _confirmed()

        if phase == 'confirm':
            return _confirmed()

        if not pre:
            phase = 'initializing'
            if saved:
                # 仅空父目录的严格初始化形态能到这里；只读确认原路径，
                # 不重发可能已经执行的 mkdir。非空父目录屏障仍禁止恢复。
                parent_fid = self._pds_resume_parent(remote_dir, None)
            else:
                _persist()
                # 建目录也可能结果不明；先保存意图，禁止下次自动重建。
                parent_fid = self.ensure_dir(remote_dir)
            _persist()
            pre = self._pre_pds(path, parent_fid, size, md5, sha1)
            phase = 'upload'
            self._checked_pds_state(_snapshot(), path, size, md5, sha1, remote_dir)
            _persist()

        task_id = str(pre["task_id"])
        part_size = pre['_part_size']
        total = -(-size // part_size)

        if on_stage is not None:
            on_stage("upload", path.name, size)
        content.verify()

        def part_length(number: int) -> int:
            offset = (number - 1) * part_size
            return max(0, min(part_size, size - offset))

        # 先只读核对原任务。已完成任务不再重发有副作用的秒传探测。
        server_parts, status = self._pds_list_parts(task_id, expected_fid=pre.get('fid', ''))
        if any(n > total or (n in etags and etags[n] != tag)
               for n, tag in server_parts.items()):
            raise QuarkError(-1, 'PDS 服务端分片与断点不符，已保留并停止')
        if status == 2:
            return _complete(pre.get('fid'), False)
        etags = dict(server_parts)
        _persist()

        # hash 可直接完成上传；响应不明时后续任务也不得重放。
        phase = 'hashing'
        _persist()
        finish, instant_fid = self._pds_hash(task_id, md5, sha1)
        if finish:
            return _complete(instant_fid, True)
        phase = 'upload'
        _persist()

        sent = sum(part_length(n) for n in etags if 1 <= n <= total)
        transfer = UploadProgress(size, completed=sent, callback=on_progress)

        pending = [n for n in range(1, total + 1) if n not in etags]
        upload_id = str(pre.get("upload_id") or "")

        # 第 2 片起必须带真实 SHA1 中间状态（服务端 finish 时用它拼整文件 sha1
        # 与上报值比对）；状态会随断点一起落库，重试时不再重算。
        if any(number > 1 for number in pending) and not states:
            if not _Sha1StateReader.available():
                # 环境缺 libcrypto 时 PDS 走不通，按「接口不可用」降级网页通路
                raise QuarkError(404, "PDS 不可用：缺少 libcrypto，无法计算分片 SHA1")
            if on_stage is not None:
                on_stage("hash", path.name, size)
            states = _Sha1StateReader.states(
                path, part_size, total, size, self.session.check_active,
                expected_hashes=content.hashes, expected_identity=content.identity)
            _persist()
        if pending:
            content.prepare(part_size)

        def _part_body(number: int) -> dict:
            body = {"content_type": "application/json",
                    "part_number": number,
                    "part_size": part_length(number)}
            if number > 1:
                body["parallel_sha1_ctx"] = {
                    "h": states.get(number) or [],
                    "part_offset": (number - 1) * part_size,
                }
            return body

        def _put_one(number: int, url: str, signature: str,
                     headers: dict) -> tuple[int, int, str]:
            """PUT 一片；签名过期就重新申请这一片的地址再试一次。"""
            blob = content.read(number)
            try:
                return number, len(blob), self._pds_put(
                    url, signature, blob, headers, transfer=transfer, part_key=number)
            except QuarkError as exc:
                if str(exc.code) != "SIGN_EXPIRED":
                    raise
                urls, fresh_headers = self._pds_urls(
                    task_id, upload_id, [_part_body(number)])
                item = urls.get(number) or {}
                if not item.get("url"):
                    raise
                return number, len(blob), self._pds_put(
                    item["url"], item.get("signature") or "", blob, fresh_headers,
                    transfer=transfer, part_key=number)

        def _report_done(number: int, length: int, etag: str) -> None:
            nonlocal sent
            etags[number] = etag
            sent += length
            _persist()
            transfer.finish(number, length)

        # 按 50 片一批申请预签名地址（客户端同样批量），再并发上传这一批；
        # 逐片申请会把 getUploadUrls 打成高频请求，服务端容易限流。
        for start in range(0, len(pending), PDS_URL_BATCH):
            batch = pending[start:start + PDS_URL_BATCH]
            urls, headers = self._pds_urls(
                task_id, upload_id, [_part_body(n) for n in batch])
            jobs: list[tuple[int, str, str, dict]] = []
            for number in batch:
                item = urls.get(number) or {}
                if not item.get("url"):
                    raise QuarkError(-1, f"分片 {number} 未取到上传地址",
                                     "/file/upload/getUploadUrls")
                jobs.append((number, item["url"], item.get("signature") or "", headers))
            lanes = min(self.lanes, len(jobs))
            if lanes > 1:
                with ThreadPoolExecutor(max_workers=lanes) as pool:
                    futures = {pool.submit(_put_one, *job): job[0] for job in jobs}
                    try:
                        for future in as_completed(futures):
                            _report_done(*future.result())
                    except Exception:
                        for future in futures:
                            future.cancel()
                        raise
            else:
                for job in jobs:
                    _report_done(*_put_one(*job))

        # 服务端实测不校验分片是否齐全（只传 1 片也能 finish 成功），
        # 这里自己把关，避免漏片时静默产出损坏文件。
        missing = [n for n in range(1, total + 1) if n not in etags]
        if missing:
            raise QuarkError(-1, f"分片未传齐：缺 {len(missing)}/{total}"
                                 f"（首个缺失 {missing[0]}）", "/file/upload/finish")

        phase = 'committing'
        content.verify()
        _persist()
        data = self._pds_finish(task_id, etags)
        if not isinstance(data, dict):
            raise QuarkError(-1, 'PDS 完成回执结构异常，断点已保留')
        return _complete(data.get('fid'), False)

    def _hash(self, md5: str, sha1: str, task_id: str) -> tuple[bool, str]:
        payload = self._request("POST", "/file/update/hash", body={
            "md5": md5, "sha1": sha1, "task_id": task_id}, retries=0)
        data = payload.get("data") or {}
        if not isinstance(data, dict) or type(data.get('finish')) is not bool:
            raise QuarkError(-1, '秒传响应结构已变化，已停止')
        fid = self._web_token(data.get('fid')) if data['finish'] else ''
        return data['finish'], fid

    def _auth_key(self, auth_info: str, auth_meta: str, task_id: str) -> str:
        payload = self._request("POST", "/file/upload/auth", body={
            "auth_info": auth_info, "auth_meta": auth_meta, "task_id": task_id})
        key = str((payload.get("data") or {}).get("auth_key") or "")
        if not key:
            raise QuarkError(-1, "未取到 OSS 上传签名", "/file/upload/auth")
        return key

    def _oss_base(self, pre: dict) -> str:
        upload_url = str(pre.get("upload_url") or "")
        from urllib.parse import urlsplit
        import re
        parts = urlsplit(upload_url if '://' in upload_url else 'https://' + upload_url)
        bucket = pre.get('bucket')
        if (not isinstance(bucket, str) or not re.fullmatch('[a-z0-9][a-z0-9-]{1,61}', bucket)
                or parts.scheme != 'https' or parts.path not in ('', '/')
                or parts.query or parts.fragment or parts.username or parts.password
                or parts.port not in (None, 443)):
            raise NetdiskHTTPError('上传存储地址结构异常')
        base = f'https://{bucket}.{parts.hostname}'
        return base

    def _put_part(self, pre: dict, part_number: int, blob: bytes, mime: str,
                  on_progress=None, sent_before: int = 0, total: int = 0,
                  *, transfer=None) -> str:
        """上传一个分片。网络抖动/超时重试一次，避免 3 GB 文件因一片失败整份重来。"""
        last_error: Exception | None = None
        for attempt in range(2):
            oss_date = formatdate(time.time(), usegmt=True)
            obj_key = pre["obj_key"]
            auth_meta = (
                f"PUT\n\n{mime}\n{oss_date}\n"
                f"x-oss-date:{oss_date}\n"
                f"x-oss-user-agent:{OSS_USER_AGENT}\n"
                f"/{pre['bucket']}/{obj_key}?partNumber={part_number}&uploadId={pre['upload_id']}"
            )
            try:
                auth_key = self._auth_key(pre["auth_info"], auth_meta, pre["task_id"])
                url = self.session.authorize_upload(
                    f"{self._oss_base(pre)}/{obj_key}",
                    params={"partNumber": part_number, "uploadId": pre["upload_id"]})
                resp = self.session.put(
                    url,
                    data=(transfer.reader(blob, len(blob), part_number)
                          if transfer is not None else blob),
                    headers={
                        "Authorization": auth_key,
                        "Content-Type": mime,
                        "Referer": REFERER,
                        "x-oss-date": oss_date,
                        "x-oss-user-agent": OSS_USER_AGENT,
                    },
                    timeout=PART_TIMEOUT,
                )
                if resp.status_code == 200:
                    if on_progress is not None:
                        try:
                            on_progress(sent_before + len(blob), total)
                        except Exception:  # noqa: BLE001 - 进度回调异常不影响上传
                            pass
                    etag = resp.headers.get('ETag') or resp.headers.get('Etag')
                    if not isinstance(etag, str) or not etag or len(etag) > 256:
                        raise QuarkError(-1, '上传未返回有效分片校验值')
                    return etag
                last_error = QuarkError(
                    -1, '分片上传被拒绝')
                if resp.status_code < 500:
                    raise last_error
            except QuarkError:
                raise
            except (requests.RequestException, OSError) as exc:
                last_error = exc
            if attempt == 0:
                time.sleep(1.5)
        hint = ("（超时：服务器出网带宽不足或连接中断，可把并发降到 2 路后重试）"
                if isinstance(last_error, requests.exceptions.Timeout) else "")
        raise QuarkError(-1, f"分片 {part_number} 上传失败{hint}")

    def _commit(self, pre: dict, etags: list[str]) -> None:
        from xml.sax.saxutils import escape
        body_parts = "".join(
            f"<Part>\n<PartNumber>{index}</PartNumber>\n<ETag>{escape(str(etag))}</ETag>\n</Part>\n"
            for index, etag in enumerate(etags, start=1))
        xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<CompleteMultipartUpload>\n'
               f"{body_parts}</CompleteMultipartUpload>")
        content_md5 = base64.b64encode(hashlib.md5(xml.encode()).digest()).decode()
        callback = pre.get("callback") or {}
        callback_b64 = base64.b64encode(json.dumps(
            callback, ensure_ascii=False, separators=(",", ":")).encode()).decode()
        oss_date = formatdate(time.time(), usegmt=True)
        obj_key = pre["obj_key"]
        auth_meta = (
            f"POST\n{content_md5}\napplication/xml\n{oss_date}\n"
            f"x-oss-callback:{callback_b64}\n"
            f"x-oss-date:{oss_date}\n"
            f"x-oss-user-agent:{OSS_USER_AGENT}\n"
            f"/{pre['bucket']}/{obj_key}?uploadId={pre['upload_id']}"
        )
        auth_key = self._auth_key(pre["auth_info"], auth_meta, pre["task_id"])
        url = self.session.authorize_upload(
            f"{self._oss_base(pre)}/{obj_key}", method='POST',
            params={"uploadId": pre["upload_id"]})
        resp = self.session.post(
            url,
            data=xml.encode(),
            headers={
                "Authorization": auth_key,
                "Content-MD5": content_md5,
                "Content-Type": "application/xml",
                "Referer": REFERER,
                "x-oss-callback": callback_b64,
                "x-oss-date": oss_date,
                "x-oss-user-agent": OSS_USER_AGENT,
            },
            timeout=TIMEOUT * 5,
        )
        if resp.status_code != 200:
            raise QuarkError(-1, '分片合并被拒绝')

    def _finish(self, pre: dict) -> dict:
        payload = self._request("POST", "/file/upload/finish", body={
            "obj_key": pre["obj_key"], "task_id": pre["task_id"]}, retries=0)
        data = payload.get('data')
        if data is not None and not isinstance(data, dict):
            raise QuarkError(-1, '网页上传完成回执结构异常，已保留断点并停止')
        return data if data is not None else {}

    # ==================== 分享 ====================

    def create_share(self, fids, title: str = "", *, expire: str = "永久",
                     passcode: str = "") -> tuple[str, str]:
        """给一个或多个文件/文件夹建分享，返回 (分享地址, 提取码)。

        `fids` 可以是单个 fid 或 fid 列表；走三步：`POST /share` 建任务 →
        `GET /task` 取 share_id → `POST /share/password` 取真实地址。
        `passcode` 留空表示公开分享；有效期见 `SHARE_EXPIRED_TYPE`。
        """
        items = [str(f) for f in ([fids] if isinstance(fids, str) else (fids or [])) if f]
        if not items:
            raise QuarkError(-1, "分享对象为空")
        body = {
            "fid_list": items,
            "title": (title or "备份")[:100],
            "url_type": 2 if passcode else 1,
            "expired_type": SHARE_EXPIRED_TYPE.get(str(expire), 1),
        }
        if passcode:
            body["passcode"] = passcode
        task = (self._request("POST", "/share", body=body).get("data") or {})
        task_id = str(task.get("task_id") or "")
        if not task_id:
            raise QuarkError(-1, "创建分享没有返回任务号", "/share")
        share_id = ""
        for attempt in range(10):
            data = self._request("GET", "/task", params={
                "task_id": task_id, "retry_index": attempt}).get("data") or {}
            share_id = str(data.get("share_id") or "")
            if share_id:
                break
            if attempt < 9:
                time.sleep(0.8)
        if not share_id:
            raise QuarkError(-1, "分享任务还没完成，请稍后在夸克网盘里查看", "/task")
        data = self._request("POST", "/share/password", body={"share_id": share_id}).get("data") or {}
        url = str(data.get("share_url") or "")
        code = str(data.get("passcode") or "")
        if not url:
            raise QuarkError(-1, "创建分享没有返回地址", "/share/password")
        return (f"{url}?pwd={code}" if code else url), code

    # ==================== 下载 ====================

    def download_links(self, fids: list[str]) -> dict[str, str]:
        """批量取下载直链：`{fid: url}`。

        直链有分钟级时效，大文件跑到一半就可能 403；调用方拿到 403 要重新
        调一次本接口，再用 `Range` 从断点续传（见 `download.Downloader`）。
        只能传文件 fid，目录会走打包任务，不在本工具范围内。

        单文件超过网页端限额时 `/file/download` 会回 `23018 download file size
        limit`（实测连 SUPER_VIP 也一样），此时改走播放链路拿**原片直链**：
        `/batch/file/play/info` 的 `video_list` 里与文件大小一致的那一项就是原始
        文件（其余是同名 m3u8 转码流），该 CDN 支持 Range 且**不能带 Cookie**。
        """
        fids = [str(f) for f in fids if f]
        if not fids:
            return {}
        links: dict[str, str] = {}
        oversize: list[str] = []
        try:
            payload = self._request("POST", "/file/download", body={"fids": fids},
                                    secure_download=True)
            for item in payload.get("data") or []:
                if not isinstance(item, dict):
                    continue
                fid = str(item.get("fid") or "")
                url = str(item.get("download_url") or "")
                if fid and url:
                    links[fid] = url
        except QuarkError as exc:
            if str(exc.code) != "23018":
                raise
            # 整批被拒：逐个重试，把真正超限的文件挑出来走播放链路
            for fid in fids:
                try:
                    payload = self._request("POST", "/file/download", body={"fids": [fid]},
                                            secure_download=True)
                except QuarkError as one:
                    if str(one.code) == "23018":
                        oversize.append(fid)
                        continue
                    raise
                for item in payload.get("data") or []:
                    url = str((item or {}).get("download_url") or "")
                    if url:
                        links[fid] = url
        if oversize:
            links.update(self._play_links(oversize))
        if not links:
            raise QuarkError(-1, "未取到下载直链", "/file/download")
        return links

    def _play_links(self, fids: list[str]) -> dict[str, str]:
        """播放链路取原片直链（绕过网页端单文件大小限制）。"""
        links: dict[str, str] = {}
        body = {
            "fids": fids,
            "resolutions": "normal,low,high,super,2k,4k",
            "fetch_credits_setting": 1,
            "fetch_play_video_resolution_setting": 1,
            "fetch_play_audio_type_setting": 1,
            "support_resolution_free_limit_ab": 1,
            "fetch_pdir": 1,
            "support_right": "trial_1080P_zhizhen_pc",
        }
        payload = self._request("POST", "/batch/file/play/info",
                                body=body, params={"uc_param_str": "utfrpr"},
                                secure_download=True)
        data = payload.get("data") or {}
        for fid, info in data.items():
            if not isinstance(info, dict):
                continue
            size = int(info.get("size") or 0)
            videos = info.get("video_list") or []
            picked = ""
            # 原片的 size 与文件总大小一致；其余是同名转码流（m3u8）
            for item in videos:
                video = (item or {}).get("video_info") or {}
                url = str(video.get("url") or "")
                if not url or "m3u8" in url:
                    continue
                if size and int(video.get("size") or 0) == size:
                    picked = url
                    break
            if not picked:
                for item in videos:
                    video = (item or {}).get("video_info") or {}
                    url = str(video.get("url") or "")
                    if url and "m3u8" not in url:
                        picked = url
                        break
            if picked:
                links[str(fid)] = picked
        if not links:
            raise QuarkError(
                -1, "文件超过网页端下载限额，且不是可播放视频，无法取到原片直链",
                "/batch/file/play/info")
        return links

    def headers_for_download(self, url: str) -> dict:
        """显式凭据只准发给受控确切主机，CDN 一律不附账户 Cookie。"""
        from .download_http import prepare_headers
        return prepare_headers(self.download_headers(), self.download_provider, url)

    def delete_files(self, fids: list[str]) -> bool:
        """把指定 fid 删到回收站（用于替换本工具上传过的旧版本）。

        只接受调用方明确给出的 fid；接口失败返回 False，由上层决定是否继续上传。
        """
        fids = [str(f) for f in fids if f]
        if not fids:
            return True
        try:
            self._request("POST", "/file/delete", body={
                "action_type": 1, "exclude_fids": [], "filelist": fids})
            return True
        except QuarkError:
            return False

    def _wait_visible(self, parent_fid: str, name: str, timeout: float = 8.0,
                      *, fid: str = '', size: int = -1) -> bool:
        """确认同一文件号、名称和长度；同名旧文件不能充当上传成功。"""
        if not fid:
            return False
        deadline = time.monotonic() + timeout
        while True:
            try:
                for item in self.list_dir(parent_fid):
                    if (item.get('file_name') == name and not item.get('dir')
                            and str(item.get('fid') or '') == fid
                            and type(item.get('size')) is int and item['size'] == size):
                        return True
            except NetdiskHTTPError:
                raise
            except Exception:
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.8)

    def _web_resume_binding(self, saved: dict) -> dict:
        """明文任务绑定与阶段摘要同时进入 DPAPI entropy 和密文内层。"""
        try:
            identity = self.session.identity
            if not isinstance(identity, str) or not 0 < len(identity) <= 1024:
                raise ValueError('identity')
            digest = hashlib.sha256(identity.encode('utf-8')).hexdigest()
            if saved.get('identity_sha256') != digest:
                raise ValueError('identity')
            fields = ('identity_sha256', 'md5', 'sha1', 'size', 'name',
                      'remote_dir', 'parent_fid')
            binding = {key: saved[key] for key in fields}
            state = {key: saved[key] for key in ('phase', 'etags', 'receipt', 'instant')}
            encoded = json.dumps(state, sort_keys=True, ensure_ascii=False,
                                 separators=(',', ':'), allow_nan=False).encode('utf-8')
            if len(encoded) > 3 * 1024 * 1024:
                raise ValueError('state limit')
            binding['state_sha256'] = hashlib.sha256(encoded).hexdigest()
            return binding
        except Exception:
            raise QuarkError(-1, _WEB_SEAL_ERROR) from None

    @staticmethod
    def _seal_web_pre(pre: dict, binding: dict) -> str:
        """ResumeHandle 是既有唯一 writer；交给它的 pre 必须先变成有界密文。"""
        try:
            data = json.dumps({'binding': binding, 'pre': pre}, sort_keys=True,
                              ensure_ascii=False, separators=(',', ':'),
                              allow_nan=False).encode('utf-8')
            if not 0 < len(data) <= _WEB_SEAL_LIMIT:
                raise ValueError('clear limit')
            context = json.dumps(binding, sort_keys=True, ensure_ascii=False,
                                 separators=(',', ':'), allow_nan=False).encode('utf-8')
            entropy = b'FMJJRecordedBroadcast/quark-web/v1\0' + hashlib.sha256(context).digest()
            cipher = _web_resume_dpapi(data, entropy, decrypt=False)
            if not 0 < len(cipher) <= _WEB_SEAL_LIMIT + _WEB_SEAL_OVERHEAD:
                raise ValueError('cipher limit')
            return _WEB_SEAL_PREFIX + base64.b64encode(cipher).decode('ascii')
        except Exception:
            raise QuarkError(-1, _WEB_SEAL_ERROR) from None

    @staticmethod
    def _unseal_web_pre(value: str, binding: dict) -> dict:
        try:
            maximum = len(_WEB_SEAL_PREFIX) + 4 * ((_WEB_SEAL_LIMIT + _WEB_SEAL_OVERHEAD + 2) // 3)
            if (not isinstance(value, str) or len(value) > maximum
                    or not value.startswith(_WEB_SEAL_PREFIX)):
                raise ValueError('cipher format')
            cipher = base64.b64decode(value[len(_WEB_SEAL_PREFIX):], validate=True)
            if not 0 < len(cipher) <= _WEB_SEAL_LIMIT + _WEB_SEAL_OVERHEAD:
                raise ValueError('cipher limit')
            context = json.dumps(binding, sort_keys=True, ensure_ascii=False,
                                 separators=(',', ':'), allow_nan=False).encode('utf-8')
            entropy = b'FMJJRecordedBroadcast/quark-web/v1\0' + hashlib.sha256(context).digest()
            data = _web_resume_dpapi(cipher, entropy, decrypt=True)
            if not 0 < len(data) <= _WEB_SEAL_LIMIT:
                raise ValueError('clear limit')
            payload = load_json_object(data)
            if (set(payload) != {'binding', 'pre'} or payload['binding'] != binding
                    or not isinstance(payload['pre'], dict)):
                raise ValueError('binding')
            return payload['pre']
        except Exception:
            raise QuarkError(-1, _WEB_SEAL_ERROR) from None

    @staticmethod
    def _web_token(value) -> str:
        if (not isinstance(value, str) or not 0 < len(value) <= 8192
                or any(not 33 <= ord(ch) <= 126 for ch in value)):
            raise QuarkError(-1, '网页上传任务标识异常，已保留断点并停止')
        return value

    @classmethod
    def _web_etag(cls, value) -> str:
        value = cls._web_token(value)
        inner = value[1:-1] if value.startswith('"') and value.endswith('"') else value
        if not inner or len(value) > 256 or '"' in inner:
            raise QuarkError(-1, '网页上传分片回执异常，已保留断点并停止')
        return value

    def _checked_web_pre(self, pre: dict, size: int) -> dict:
        """网页上传任务的最小可恢复信息；不接受未知字段或任意对象存储目标。"""
        fields = {'task_id', 'obj_key', 'upload_id', 'bucket', 'auth_info',
                  'upload_url', 'callback', 'fid', '_part_size'}
        if not isinstance(pre, dict) or set(pre) - fields:
            raise QuarkError(-1, '网页上传任务结构异常，已保留断点并停止')
        for key in ('task_id', 'obj_key', 'upload_id', 'bucket', 'auth_info', 'upload_url'):
            self._web_token(pre.get(key))
        if 'fid' in pre:
            self._web_token(pre['fid'])
        key = pre['obj_key']
        if (len(key) > 2048 or any(ch in key for ch in '?%#\\')
                or any(part in ('', '.', '..') for part in key.split('/'))):
            raise QuarkError(-1, '网页上传对象路径异常，已保留断点并停止')
        part_size = pre.get('_part_size')
        if (type(part_size) is not int or not PDS_MIN_PART <= part_size <= 64 * 1024 * 1024
                or part_size % PDS_MIN_PART or not 1 <= -(-size // part_size) <= 10000):
            raise QuarkError(-1, '网页上传分片长度或数量异常，已保留断点并停止')
        callback = pre.get('callback', {})
        try:
            valid_callback = (isinstance(callback, dict) and len(callback) <= 32
                              and all(isinstance(k, str) and len(k) <= 128
                                      and isinstance(v, (str, int, float, bool, type(None)))
                                      for k, v in callback.items())
                              and len(json.dumps(callback, ensure_ascii=False,
                                                 allow_nan=False).encode('utf-8')) <= 16384)
            from urllib.parse import urlsplit
            base = self._oss_base(pre)
            host, _path = NetdiskSession._target(f'{base}/{key}')
            valid_target = (any(host.endswith('.' + suffix)
                                for suffix in ('quark.cn', 'aliyuncs.com'))
                            and urlsplit(base).hostname == host)
        except (ValueError, TypeError, NetdiskHTTPError):
            valid_callback = valid_target = False
        if not valid_callback or not valid_target:
            raise QuarkError(-1, '网页上传票据或存储地址异常，已保留断点并停止')
        return dict(pre)

    def _checked_web_state(self, saved: dict, path: Path, size: int,
                           md5: str, sha1: str, remote_dir: str) -> dict:
        """schema 1：只恢复绑定完整且结果明确的上传/确认阶段。"""
        fields = {'schema', 'kind', 'md5', 'sha1', 'size', 'remote_dir', 'name',
                  'parent_fid', 'phase', 'sealed_pre', 'etags', 'receipt', 'instant',
                  'identity_sha256', '_identity'}
        if (not isinstance(saved, dict) or set(saved) - fields
                or type(saved.get('schema')) is not int or saved['schema'] != 1
                or saved.get('kind') != 'web' or saved.get('md5') != md5
                or saved.get('sha1') != sha1 or type(saved.get('size')) is not int
                or saved['size'] != size or saved.get('remote_dir') != remote_dir
                or saved.get('name') != path.name
                or saved.get('phase') not in ('upload', 'confirm')
                or type(saved.get('instant')) is not bool):
            raise QuarkError(-1, '网页上传断点与文件、目标或阶段不符，已保留并停止')
        self._web_token(saved.get('parent_fid'))
        if not remote_dir and saved['parent_fid'] != '0':
            raise QuarkError(-1, '网页上传原目标目录不一致，已保留断点并停止')
        binding = self._web_resume_binding(saved)
        pre = self._checked_web_pre(self._unseal_web_pre(saved.get('sealed_pre'), binding), size)
        etags = saved.get('etags')
        total = -(-size // pre['_part_size'])
        if not isinstance(etags, dict) or len(etags) > total:
            raise QuarkError(-1, '网页上传分片断点结构异常，已保留并停止')
        for key, value in etags.items():
            if (not isinstance(key, str) or not key.isascii() or not key.isdecimal()
                    or len(key) > 5 or str(int(key)) != key or not 1 <= int(key) <= total):
                raise QuarkError(-1, '网页上传分片序号异常，已保留并停止')
            self._web_etag(value)
        if saved['phase'] == 'confirm':
            receipt = self._web_token(saved.get('receipt'))
            if pre.get('fid') and receipt != pre['fid']:
                raise QuarkError(-1, '网页上传完成回执与原任务不符，已保留并停止')
        elif saved.get('receipt') != '' or saved['instant']:
            raise QuarkError(-1, '网页上传未完成断点含异常回执，已保留并停止')
        return pre

    def _web_resume_parent(self, remote_dir: str, expected: str) -> str:
        """已存在任务仅只读找原目录，不能在目录缺失时创建新目录。"""
        self.session.check_active()
        remote_dir, expected = checked_remote_dir(remote_dir), self._list_id(expected)
        fid = '0'
        ancestors = {'0'}
        for name in remote_dir.split('/') if remote_dir else ():
            fid = self._directory_child(fid, name, ancestors=ancestors)
            ancestors.add(fid)
        self.session.check_active()
        if fid != expected:
            raise QuarkError(-1, '网页上传原目标目录已变化，已保留断点并停止')
        return fid

    def _upload_web(self, path: Path, size: int, md5: str, sha1: str,
                    remote_dir: str, on_progress, on_stage, resume, saved: dict, *, content=None) -> dict:
        """网页协议的阶段屏障：pre/hash/commit/finish 结果不明均禁止重放。"""
        self.session.check_active()
        content = content or _UploadContent(path, self.session.check_active)
        if (md5, sha1) != content.hashes or size != content.identity[2]:
            raise QuarkError(-1, '网页上传摘要与实际文件不符，已保留断点并停止')
        pre, etags = {}, {}
        phase, receipt, instant = 'initializing', '', False
        if saved:
            pre = self._checked_web_state(saved, path, size, md5, sha1, remote_dir)
            parent_fid = self._web_resume_parent(remote_dir, saved['parent_fid'])
            etags = {int(key): value for key, value in saved['etags'].items()}
            phase, receipt, instant = saved['phase'], saved['receipt'], saved['instant']
        else:
            parent_fid = ''

        def persist() -> None:
            if resume is not None:
                snapshot = {'schema': 1, 'kind': 'web', 'md5': md5, 'sha1': sha1,
                            'size': size, 'remote_dir': remote_dir, 'name': path.name,
                            'parent_fid': parent_fid, 'phase': phase,
                            'etags': {str(k): v for k, v in etags.items()},
                            'receipt': receipt, 'instant': instant,
                            'identity_sha256': hashlib.sha256(
                                self.session.identity.encode('utf-8')).hexdigest()}
                binding = self._web_resume_binding(snapshot)
                snapshot['sealed_pre'] = self._seal_web_pre(pre, binding)
                resume.save(snapshot)

        def confirmed() -> dict:
            if not self._wait_visible(parent_fid, path.name, fid=receipt, size=size):
                raise QuarkError(-1, '网页上传完成文件尚未确认，断点已保留，须人工核对')
            if resume is not None:
                resume.clear()
            self._name_cache.pop(remote_dir, None)
            return {'fid': receipt, 'instant': instant, 'md5': md5,
                    'size': size, 'visible': True}

        def complete(fid: str, is_instant: bool) -> dict:
            nonlocal phase, receipt, instant
            fid = self._web_token(fid)
            if pre.get('fid') and fid != pre['fid']:
                raise QuarkError(-1, '网页上传完成回执与原文件不符，断点已保留')
            phase, receipt, instant = 'confirm', fid, is_instant
            persist()
            return confirmed()

        if phase == 'confirm':
            return confirmed()
        if not pre:
            # 先持久化意图；连 mkdir 结果不明也不能在下次自动重建。
            persist()
            parent_fid = self._web_token(self.ensure_dir(remote_dir))
            persist()
            initialized = self._pre(path, parent_fid, md5, sha1)
            pre = self._checked_web_pre(initialized, size)
            phase = 'hashing'
            persist()
            finish, fid = self._hash(md5, sha1, pre['task_id'])
            if finish:
                return complete(fid, True)
            phase = 'upload'
            persist()

        part_size = pre['_part_size']
        total = -(-size // part_size)
        mime = _mime_of(path)
        if on_stage is not None:
            on_stage('upload', path.name, size)

        def part_length(number: int) -> int:
            return min(part_size, size - (number - 1) * part_size)

        transfer = UploadProgress(size, completed=sum(part_length(n) for n in etags),
                                  callback=on_progress)

        def upload_part(number: int) -> tuple[int, int, str]:
            blob = content.read(number)
            etag = self._web_etag(self._put_part(pre, number, blob, mime, transfer=transfer))
            return number, len(blob), etag

        def record_part(result):
            number, length, etag = result
            etags[number] = etag
            persist()
            transfer.finish(number, length)

        pending = [n for n in range(1, total + 1) if n not in etags]
        if pending:
            content.prepare(part_size)
        if len(pending) > 1 and self.lanes > 1:
            with ThreadPoolExecutor(max_workers=min(self.lanes, len(pending))) as pool:
                futures = [pool.submit(upload_part, n) for n in pending]
                try:
                    for future in as_completed(futures):
                        record_part(future.result())
                except Exception:
                    for future in futures:
                        future.cancel()
                    raise
        else:
            for number in pending:
                record_part(upload_part(number))
        phase = 'committing'
        content.verify()
        persist()
        self._commit(pre, [etags[n] for n in range(1, total + 1)])
        phase = 'finishing'
        persist()
        data = self._finish(pre)
        if data is not None and not isinstance(data, dict):
            raise QuarkError(-1, '网页上传完成回执结构异常，已保留断点并停止')
        return complete((data or {}).get('fid') or pre.get('fid'), False)

    @upload_guard
    def upload_file(self, local_path, remote_dir: str, on_progress=None,
                    on_stage=None, hashes: tuple[str, str] | None = None,
                    resume=None, _clean_retry: bool = False) -> dict:
        """上传一个文件到 `remote_dir`（相对路径，自动建目录）。

        - `on_stage("hash" | "upload", 文件名, 字节数)`：大文件算校验、开始传输时给界面反馈
        - `hashes=(md5, sha1)`：仅作预期值，仍新鲜核对本次实际文件
        - `resume`：`state.ResumeHandle`，分片进度落库；中断后下次从断点续传

        返回 `{"fid", "instant", "md5", "size"}`；秒传时 instant=True。
        """
        path = Path(local_path)
        if hashes is not None and (type(hashes) is not tuple or len(hashes) != 2
                or any(type(value) is not str or len(value) != length
                       or any(c not in '0123456789abcdef' for c in value)
                       for value, length in zip(hashes, (32, 40)))):
            raise QuarkError(-1, '上传摘要格式异常，已保留断点并停止')
        if on_stage is not None:
            on_stage("hash", path.name, path.stat().st_size)
        content = _UploadContent(path, self.session.check_active)
        size = content.identity[2]
        md5, sha1 = content.hashes
        if hashes is not None and hashes != content.hashes:
            raise QuarkError(-1, '上传摘要与实际文件不符，已保留断点并停止')
        remote_dir = checked_remote_dir(remote_dir)
        saved = resume.load() if resume is not None else {}
        if ((saved and saved.get('kind') != 'pds')
                or (not saved and not self._pds_enabled)):
            result = self._upload_web(path, size, md5, sha1, remote_dir,
                                      on_progress, on_stage, resume, saved, content=content)
            content.verify()
            return result
        protocol = self._resume_protocol(saved)
        use_pds = protocol == 'pds' or self._pds_enabled and not saved
        if protocol == 'pds':
            self._checked_pds_state(saved, path, size, md5, sha1, remote_dir)
            parent_fid = ('' if self._pds_directory_only(saved) else
                          self._pds_resume_parent(remote_dir, saved['parent_fid']))
        else:
            parent_fid = '' if use_pds else self.ensure_dir(remote_dir)

        # 客户端 PDS 通路优先：批量预签名 + 断点续传，比网页五步少往返。
        # 旧票据（无 kind）留在旧通路续传，避免中途换协议；
        # 即使实例关闭 PDS，已有 PDS 断点也不得送到网页协议重建。
        if use_pds:
            result = self._upload_pds(path, parent_fid, size, md5, sha1,
                                      remote_dir, on_progress, on_stage, resume, content=content)
        else:
            result = self._upload_web(path, size, md5, sha1, remote_dir,
                                      on_progress, on_stage, resume, saved, content=content)
        # 所有平台/进度/可见性回调之后，在共享 guard 真正清断点之前新鲜复验。
        content.verify()
        return result
