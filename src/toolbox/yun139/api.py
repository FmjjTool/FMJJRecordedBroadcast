# -*- coding: utf-8 -*-
"""移动云盘（139）新版 Web API 客户端（Cookie + 签名直连）。

接口族（实测于 `personal-kd-njs.yun.139.com`）：
- `POST /hcy/file/list`              列目录（`parentFileId` 为 `/` 或目录 fileId）
- `POST /hcy/file/create`            建目录（type=folder）/ 申请上传（type=file）
- `POST /hcy/file/getUploadUrl`      追加分片上传地址（超过 100 片时）
- `PUT  <partInfo.uploadUrl>`        直传分片（不带 Cookie、不需要签名）
- `POST /hcy/file/complete`          合并完成
- `POST /hcy/recyclebin/batchTrash`  删除到回收站

鉴权要点（踩坑记录）：
- 必须带 `Authorization`（取 Cookie 里的 `authorization`），少了报 `04000005 认证失败`；
- 每个请求都要 `mcloud-sign`（见 `sign.py`）；
- `x-DeviceInfo` / `x-yun-client-info` 必须带设备指纹，格式不对报 `04000003 请求头不合法`；
- `/file/create` 的 `partInfos` 不能是空数组，要按 100 MB 切片申报，否则报
  `04000002 分片信息列表数量不符合标准`。
"""

from __future__ import annotations

import ctypes
import hashlib
import math
import os
import re
import stat
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from toolbox.netdisk_http import (NetdiskSession, PageGuard, bind_resume, upload_guard,
                                 validate_upload_source,
                                 validate_remote_dir as checked_remote_dir)
from toolbox.netdisk_progress import UploadProgress

from . import sign as ysign

HOST = "https://personal-kd-njs.yun.139.com"
BASE = f"{HOST}/hcy"
TIMEOUT = 60
PART_TIMEOUT = 1800
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
PART_SIZE = 100 * 1024 * 1024
BIG_PART_SIZE = 512 * 1024 * 1024

# 设备指纹：服务端校验设备串格式，缺了会报「请求头不合法 00010003」
DEVICE_ID = "09dd2e466fce159c14ecc5ce24afee33"
DEVICE_INFO = f"||9|7.18.1|edge||{DEVICE_ID}||windows 10||zh-CN|||"
CLIENT_INFO = f"{DEVICE_INFO}ZWRnZQ==||"

_AUTH_HINTS = ("认证失败", "登录")
_SOURCE_ERROR = '上传源文件内容、身份或读取状态已变化，断点已保留并停止'


class _PartReader:
    """逐块绑定实际发送内容；保持 100/512 MB 分片流式，不允许未读完就成功。"""

    def __init__(self, handle, length: int, expected: bytes, check):
        self._handle = handle
        self._left = self._length = length
        self._expected, self._check = expected, check
        self._sha256 = hashlib.sha256()

    def __len__(self) -> int:
        return self._length

    def tell(self) -> int:
        return self._length - self._left

    def seek(self, offset, whence=0):
        position = (offset if whence == 0 else self.tell() + offset
                    if whence == 1 else self._length + offset if whence == 2 else -1)
        if position != self.tell():
            raise Yun139Error(-1, '上传请求体不能重放，断点已保留并停止')
        return position

    def verify(self) -> None:
        self._check()
        if self._left or self._sha256.digest() != self._expected:
            raise Yun139Error(-1, _SOURCE_ERROR)

    def read(self, size: int = -1) -> bytes:
        self._check()
        if self._left <= 0:
            self.verify()
            return b""
        size = (min(size, self._left, 1024 * 1024) if size is not None and size >= 0
                else min(self._left, 1024 * 1024))
        if size == 0:
            return b""
        data = self._handle.read(size)
        if not isinstance(data, bytes) or not data or len(data) > size:
            raise Yun139Error(-1, _SOURCE_ERROR)
        self._left -= len(data)
        self._sha256.update(data)
        if self._left == 0:
            self.verify()
        self._check()
        return data


class Yun139Error(RuntimeError):
    retryable = False
    def __init__(self, code, message: str = "", path: str = ""):
        self.code = code
        self.message = message or "未知错误"
        self.path = path
        super().__init__(f"[{code}] {self.message}")

    @property
    def is_auth(self) -> bool:
        text = str(self.message)
        return any(hint in text for hint in _AUTH_HINTS)


class Yun139ParseChangedError(Yun139Error):
    category = 'ParseChanged'

    def __init__(self):
        super().__init__(-1, '移动云盘列表响应结构已变化，已停止', '/file/list')


def _source_identity(path: Path, handle) -> tuple:
    """路径与实际句柄必须相同；Windows 用 ChangeTime，不能用创建时间替代。"""
    def fields(info):
        if not stat.S_ISREG(info.st_mode) or info.st_size < 0:
            raise Yun139Error(-1, _SOURCE_ERROR)
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                info.st_ctime_ns if sys.platform != 'win32' else None)
    current = path.lstat()
    if (stat.S_ISLNK(current.st_mode)
            or getattr(current, 'st_file_attributes', 0) & 0x400):
        raise Yun139Error(-1, _SOURCE_ERROR)
    value = fields(os.fstat(handle.fileno()))
    if value != fields(current):
        raise Yun139Error(-1, _SOURCE_ERROR)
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
            raise Yun139Error(-1, _SOURCE_ERROR)
        change = info.change
    return value + (change,)


@contextmanager
def _source_reader(path: Path, check, expected=None):
    """每次打开源都校验受控普通文件与句柄，错误不携带本地路径。"""
    try:
        check()
        path, _ = validate_upload_source(path)
        with open(path, 'rb') as handle:
            before = _source_identity(path, handle)
            if expected is not None and before != expected:
                raise Yun139Error(-1, _SOURCE_ERROR)
            yield handle, before
            check()
            if before != _source_identity(path, handle):
                raise Yun139Error(-1, _SOURCE_ERROR)
        check()
    except requests.RequestException:
        # 请求异常交回既有分片重试分支，不能误判为本地源读取失败。
        raise
    except (OSError, ValueError, AttributeError):
        raise Yun139Error(-1, _SOURCE_ERROR) from None


def _scan_source(path: Path, check, expected=None, part_size=None):
    md5, sha256, parts = hashlib.md5(), hashlib.sha256(), []
    with _source_reader(path, check, expected) as (handle, identity):
        remaining = identity[2]
        while remaining:
            length = min(part_size or 1024 * 1024, remaining)
            part = hashlib.sha256() if part_size is not None else None
            left = length
            while left:
                check()
                chunk = handle.read(min(1024 * 1024, left))
                if not isinstance(chunk, bytes) or not chunk or len(chunk) > left:
                    raise Yun139Error(-1, _SOURCE_ERROR)
                md5.update(chunk)
                sha256.update(chunk)
                if part is not None:
                    part.update(chunk)
                left -= len(chunk)
            remaining -= length
            if part is not None:
                parts.append(part.digest())
                if len(parts) > 10000:
                    raise Yun139Error(-1, _SOURCE_ERROR)
        if handle.read(1):
            raise Yun139Error(-1, _SOURCE_ERROR)
    return (md5.hexdigest(), sha256.hexdigest()), identity, parts


class _UploadContent:
    """本次摘要与每个计划分片的指纹；空间按分片数有界，不缓存文件字节。"""
    def __init__(self, path: Path, check):
        self.path, self.check = path, check
        _, info = validate_upload_source(path)
        self.part_size = BIG_PART_SIZE if info.st_size > 30 * 1024 ** 3 else PART_SIZE
        self.hashes, self.identity, self.parts = _scan_source(path, check, part_size=self.part_size)
        if self.identity[2] != info.st_size:
            raise Yun139Error(-1, _SOURCE_ERROR)

    def verify(self) -> None:
        hashes, _, _ = _scan_source(self.path, self.check, self.identity)
        if hashes != self.hashes:
            raise Yun139Error(-1, _SOURCE_ERROR)

    @contextmanager
    def part(self, index: int):
        if type(index) is not int or not 0 <= index < len(self.parts):
            raise Yun139Error(-1, _SOURCE_ERROR)
        length = min(self.part_size, self.identity[2] - index * self.part_size)
        with _source_reader(self.path, self.check, self.identity) as (handle, _):
            handle.seek(index * self.part_size)
            reader = _PartReader(handle, length, self.parts[index], self.check)
            yield reader
            reader.verify()


def _list_id(value, *, root=False):
    if root and value == '/':
        return value
    if (not isinstance(value, str) or not 0 < len(value) <= 1024
            or value != value.strip() or value in ('.', '..')
            or '/' in value or '\\' in value
            or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in value)):
        raise Yun139ParseChangedError()
    return value


def _list_time(value):
    if value is None or value == '':
        return ''
    number = value
    if isinstance(value, str):
        if value.isascii() and value.isdecimal() and len(value) <= 15:
            number = int(value)
        else:
            # 原生 ISO（含本地时间、Z、时区及小数秒），不接受任意文本。
            if not re.fullmatch(
                    r'\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}'
                    r'(?:\.\d{1,9})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)?)?',
                    value, re.ASCII):
                raise Yun139ParseChangedError()
            try:
                datetime.fromisoformat(value.replace('Z', '+00:00'))
            except ValueError:
                raise Yun139ParseChangedError() from None
            return value
    if (type(number) not in (int, float) or not 0 <= number <= 253402300799999
            or not math.isfinite(number)):
        raise Yun139ParseChangedError()
    try:
        # 避免以年份猜单位，也不依赖 Windows C 时间库的可表示范围。
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        epoch + (timedelta(seconds=number) if number <= 253402300799
                 else timedelta(milliseconds=number))
    except (ValueError, OverflowError, OSError):
        raise Yun139ParseChangedError() from None
    return value


def _list_entry(item, parent_file_id=None):
    if not isinstance(item, dict) or item.get('type') not in ('file', 'folder'):
        raise Yun139ParseChangedError()
    file_key = _list_id(item.get('fileId'))
    if file_key == parent_file_id:
        raise Yun139ParseChangedError()
    name = item.get('name')
    if (not isinstance(name, str) or not 0 < len(name) <= 255 or not name.strip()
            or name in ('.', '..') or '/' in name or '\\' in name
            or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in name)):
        raise Yun139ParseChangedError()
    if 'parentFileId' in item:
        parent = _list_id(item['parentFileId'], root=True)
        if parent == file_key or (parent_file_id is not None and parent != parent_file_id):
            raise Yun139ParseChangedError()
    is_dir = item['type'] == 'folder'
    size = item.get('size')
    if size is None and is_dir:
        size = 0
    elif (isinstance(size, str) and size.isascii() and size.isdecimal()
          and len(size) <= 19):
        size = int(size)
    if type(size) is not int or not 0 <= size <= 2 ** 63 - 1:
        raise Yun139ParseChangedError()
    updated = _list_time(item.get('updatedAt'))
    created = _list_time(item.get('createdAt'))
    return {
        'file_name': name, 'fid': file_key, 'download_id': file_key,
        'dir': is_dir, 'size': 0 if is_dir else size,
        'updated_at': updated if updated != '' else created,
    }


class Yun139Client:
    """一个登录态一个实例（fileId 语义：`/` 为根，其余为字符串 id）。"""

    download_provider = "yun139"

    def __init__(self, cookie: str, user_agent: str = UA, lanes: int = 3):
        cookie = (cookie or "").strip()
        if not cookie:
            raise Yun139Error(-1, "移动云盘未登录")
        self.cookie = cookie
        self.user_agent = user_agent
        self.lanes = max(1, min(4, int(lanes or 3)))
        self.session = NetdiskSession('yun139', cookie)
        self._dir_cache: dict[str, str] = {"": "/", "/": "/"}
        self._index_cache: dict[str, dict] = {}
        self._authz = ""
        for part in cookie.split(";"):
            if "=" in part:
                key, _, value = part.partition("=")
                if key.strip() == "authorization":
                    self._authz = value.strip()

    # ==================== 基础 ====================

    def _headers(self, body: str) -> dict:
        return self.authentication_headers(self.cookie, self.user_agent, body)

    @staticmethod
    def authentication_headers(cookie: str, user_agent: str, body: str) -> dict:
        authz = next((piece.partition('=')[2].strip() for piece in cookie.split(';')
                      if piece.partition('=')[0].strip() == 'authorization'), '')
        return {
            "Cookie": cookie,
            "Authorization": authz,
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://yun.139.com/",
            "Origin": "https://yun.139.com",
            "User-Agent": user_agent,
            "mcloud-channel": "1000101",
            "mcloud-client": "10701",
            "mcloud-version": "7.18.1",
            "mcloud-route": "001",
            "x-m4c-caller": "PC",
            "x-m4c-src": "10002",
            "x-inner-ntwk": "2",
            "x-SvcType": "1",
            "x-yun-svc-type": "1",
            "x-yun-api-version": "v1",
            "x-DeviceInfo": DEVICE_INFO,
            "x-yun-client-info": CLIENT_INFO,
            "x-yun-module-type": "100",
            "x-yun-app-channel": "10000034",
            "x-yun-channel-source": "10000034",
            "x-huawei-channelSrc": "10000034",
            "CMS-DEVICE": "default",
            "INNER-HCY-ROUTER-HTTPS": "1",
            "mcloud-sign": ysign.make_sign(body),
        }

    def _post(self, path: str, body: dict, retries: int = 1, *,
              secure_download: bool = False, timeout=TIMEOUT) -> dict:
        data = ysign.json_body(body)
        url = f"{BASE}{path}"
        last_error: Exception | None = None
        for attempt in range(retries + 1):
            try:
                resp = self.session.post(url, headers=self._headers(data),
                                         data=data.encode(), timeout=timeout,
                                         allow_redirects=not secure_download)
                if secure_download and not 200 <= resp.status_code < 300:
                    resp.close()
                    raise Yun139Error(-1, "下载链接接口拒绝请求或发生跳转", path)
                payload = resp.json()
                if not isinstance(payload, dict) or type(payload.get('success')) is not bool:
                    raise Yun139Error(-1, '接口响应结构已变化', path)
                if payload.get('success') is True:
                    if not isinstance(payload.get('data'), dict):
                        raise Yun139Error(-1, '接口响应结构已变化', path)
                    return payload['data']
                if str(payload.get('code')) in ('04000005', '401', '403'):
                    raise Yun139Error(-1, '登录已失效', path)
                raise Yun139Error(-1, '平台拒绝请求', path)
            except Yun139Error:
                raise
            except (requests.RequestException, OSError, ValueError) as exc:
                last_error = exc
                if attempt >= retries:
                    break
                time.sleep(1.5)
        if secure_download:
            raise Yun139Error(-1, "下载链接接口连接失败或响应异常", path) from None
        raise Yun139Error(-1, '网络连接失败', path) from None

    # ==================== 目录 ====================

    def iter_dir(self, file_id: str = "/", page_size: int = 100):
        """逐页列出一个目录的子项；调用方可边翻页边展示。"""
        file_id = _list_id('/' if file_id is None or file_id == '' else file_id, root=True)
        guard = PageGuard(page_size, maximum=100)
        cursors = set()
        seen_ids = set()
        cursor = None
        while True:
            data = self._post("/file/list", {
                "pageInfo": {"pageSize": page_size, "pageCursor": cursor},
                "orderBy": "updated_at", "orderDirection": "DESC",
                "parentFileId": file_id,
                "imageThumbnailStyleList": ["Small", "Large"],
            }, timeout=guard.timeout(TIMEOUT))
            if not isinstance(data, dict):
                raise Yun139ParseChangedError()
            batch = data.get('items')
            if not isinstance(batch, list) or len(batch) > page_size:
                raise Yun139ParseChangedError()
            page_ids = set()
            checked_batch = []
            for item in batch:
                entry = _list_entry(item, file_id)
                if entry['fid'] in page_ids or entry['fid'] in seen_ids:
                    raise Yun139ParseChangedError()
                page_ids.add(entry['fid'])
                # 保留原生字段；统一大小类型，供上传完成确认等原始列表消费者使用。
                checked_batch.append({**item, 'size': 0 if item.get('size') is None
                                       else int(item['size'])})
            info = data.get('pageInfo', {})
            if not isinstance(info, dict):
                raise Yun139ParseChangedError()
            if ('pageSize' in info and (type(info['pageSize']) is not int
                                        or info['pageSize'] != page_size)):
                raise Yun139ParseChangedError()
            if 'pageCursor' in info and info['pageCursor'] != cursor:
                raise Yun139ParseChangedError()
            next_cursor = info.get('nextPageCursor')
            if next_cursor is not None and next_cursor != '':
                if (not isinstance(next_cursor, str) or len(next_cursor) > 4096
                        or next_cursor != next_cursor.strip() or next_cursor in cursors
                        or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in next_cursor)
                        or not batch):
                    raise Yun139ParseChangedError()
            # 所有条目与分页元信息先验证，任何坏页均不暴露合法前缀。
            guard.take(checked_batch)
            seen_ids.update(page_ids)
            if next_cursor:
                cursors.add(next_cursor)
            if checked_batch:
                yield checked_batch
            if not next_cursor:
                break
            cursor = next_cursor

    def list_dir(self, file_id: str = "/") -> list[dict]:
        return [item for batch in self.iter_dir(file_id) for item in batch]

    @staticmethod
    def _entry(item: dict) -> dict:
        """下载页使用的统一结构；`fid` 与 `download_id` 都是 fileId。"""
        return _list_entry(item)

    def iter_entries(self, file_id: str = "/", page_size: int = 100):
        """逐页产出下载页统一结构，首分页返回后即可渲染。"""
        for batch in self.iter_dir(file_id, page_size):
            yield [self._entry(item) for item in batch]

    def list_entries(self, file_id: str = "/") -> list[dict]:
        return [entry for batch in self.iter_entries(file_id) for entry in batch]

    def download_links(self, file_ids: list[str]) -> dict[str, str]:
        """逐个取下载地址（接口一次只接受一个 fileId，返回 data.url）。"""
        links: dict[str, str] = {}
        for fid in [str(f) for f in file_ids if f]:
            data = self._post("/file/getDownloadUrl", {"fileId": fid}, secure_download=True)
            url = str(data.get("url") or "")
            if url:
                links[fid] = url
        if not links:
            raise Yun139Error(-1, "未取到下载直链", "/file/getDownloadUrl")
        return links

    def download_headers(self) -> dict:
        """直链下载头；139 直链需要登录态 Cookie。"""
        return {
            "Cookie": self.cookie,
            "User-Agent": self.user_agent or UA,
            "Referer": "https://yun.139.com/",
            "Accept": "*/*",
        }

    def list_index(self, remote_dir: str) -> dict[str, dict]:
        self.session.check_active()
        remote_dir = checked_remote_dir(remote_dir or '')
        if remote_dir and any(not part.strip() or any(127 <= ord(c) < 160 for c in part)
                              for part in remote_dir.split('/')):
            raise Yun139Error(-1, '云端目标目录名称异常，已停止')
        fid = '/'
        seen = {'/'}
        for name in remote_dir.split('/') if remote_dir else ():
            matches = [item for item in self.list_dir(fid) if item.get('name') == name]
            if not matches:
                self.session.check_active()
                return {}
            if (len(matches) != 1 or matches[0].get('type') != 'folder'
                    or matches[0].get('fileId') in seen):
                raise Yun139Error(-1, '云端目标目录不唯一或层级异常，已停止')
            fid = matches[0]['fileId']
            seen.add(fid)
        index: dict[str, dict] = {}
        names = set()
        for item in self.list_dir(fid):
            if item['name'] in names:
                raise Yun139Error(-1, '云端目录存在同名条目，无法安全建立索引')
            names.add(item['name'])
            if item.get("type") == "folder":
                continue
            index[item['name']] = {'fid': item['fileId'], 'size': item['size']}
        self.session.check_active()
        self._index_cache[remote_dir] = index
        return index

    def ensure_dir(self, remote_dir: str) -> str:
        self.session.check_active()
        remote_dir = checked_remote_dir(remote_dir or '')
        if remote_dir and any(not part.strip() or any(127 <= ord(c) < 160 for c in part)
                              for part in remote_dir.split('/')):
            raise Yun139Error(-1, '云端目标目录名称异常，已停止')
        if not remote_dir:
            return "/"
        fid = "/"
        walked = ""
        seen = {'/'}
        resolved = {}
        for part in remote_dir.split("/"):
            walked = f"{walked}/{part}" if walked else part
            matches = [item for item in self.list_dir(fid) if item.get('name') == part]
            if matches:
                if len(matches) != 1 or matches[0].get('type') != 'folder':
                    raise Yun139Error(-1, '云端目标目录不唯一或类型异常，已停止')
                next_id = _list_id(matches[0].get('fileId'))
            else:
                data = self._post("/file/create", {
                    "parentFileId": fid, "name": part, "description": "",
                    "type": "folder", "fileRenameMode": "force_rename"}, retries=0)
                try:
                    next_id = _list_id(data.get('fileId'))
                    if (next_id in seen
                            or ('parentFileId' in data and _list_id(data['parentFileId'], root=True) != fid)
                            or ('name' in data and data['name'] != part)
                            or ('type' in data and data['type'] != 'folder')):
                        raise ValueError('binding')
                except (Yun139Error, ValueError):
                    raise Yun139Error(-1, '新建目录响应结构异常，已停止', '/file/create') from None
                matches = [item for item in self.list_dir(fid) if item.get('name') == part]
                if (len(matches) != 1 or matches[0].get('type') != 'folder'
                        or matches[0].get('fileId') != next_id):
                    raise Yun139Error(-1, '新建目录尚未唯一确认，已停止', '/file/create')
            if next_id in seen:
                raise Yun139Error(-1, '云端目录层级异常，已停止')
            seen.add(next_id)
            fid = next_id
            resolved[walked] = fid
        self.session.check_active()
        self._dir_cache.update(resolved)
        return fid

    def delete_files(self, fids: list[str]) -> bool:
        ids = [str(f) for f in fids if f]
        if not ids:
            return True
        try:
            self._post("/recyclebin/batchTrash", {"fileIds": ids})
            return True
        except Yun139Error:
            return False

    # ==================== 上传 ====================

    def digest(self, path) -> tuple[str, str]:
        """新鲜读取 MD5/SHA256，验证实际句柄、长度与 EOF，不信元数据缓存。"""
        return _scan_source(Path(path), self.session.check_active)[0]

    def validate_upload_resume(self, path, remote_dir: str, *, resume) -> bool:
        """共用引擎目录查询/去重前的纯本地预检；不保存或清除断点。"""
        self.session.check_active()
        path, info = validate_upload_source(path)
        remote_dir = checked_remote_dir(remote_dir or '')
        saved = bind_resume(resume, self.session).load()
        if not saved:
            return False
        md5, sha256 = self.digest(path)
        self._checked_upload_state(saved, path, remote_dir, info.st_size, md5, sha256)
        self.session.check_active()
        return True

    def _checked_upload_state(self, saved, path, remote_dir, size, md5, sha256) -> dict:
        if not saved:
            return {}
        plan = self._plan_parts(size)
        done, parts = saved.get('done'), saved.get('parts')
        phase, instant = saved.get('phase'), saved.get('instant')
        stored_plan = saved.get('plan')
        fields = {'_identity', 'version', 'md5', 'sha256', 'size', 'remote_dir',
                  'name', 'parent_id', 'file_id', 'upload_id', 'plan', 'done',
                  'parts', 'phase', 'instant'}
        if (set(saved) != fields or type(saved.get('version')) is not int or saved['version'] not in (1, 2)
                or saved.get('md5') != md5 or saved.get('sha256') != sha256
                or type(saved.get('size')) is not int or saved['size'] != size
                or saved.get('remote_dir') != remote_dir or saved.get('name') != path.name
                or phase not in ('upload', 'confirm') or type(instant) is not bool
                or not isinstance(stored_plan, list) or len(stored_plan) != len(plan)
                or any(not isinstance(item, dict) or set(item) != set(expected)
                       or any(type(item.get(key)) is not int or item[key] != value
                              for key, value in expected.items())
                       for item, expected in zip(stored_plan, plan))
                or type(done) is not int or not 0 <= done <= len(plan)
                or not isinstance(parts, list) or len(parts) != done
                or any(type(x) is not int or x != i for i, x in enumerate(parts))
                or (phase == 'upload' and instant)
                or (phase == 'confirm' and done != (0 if instant else len(plan)))):
            raise Yun139Error(-1, '上传断点与文件、目标或阶段不符，已保留并停止')
        if saved['version'] == 1 and done > 0:
            raise Yun139Error(-1, '旧版上传断点缺少分片内容校验，已保留并停止，须人工核对')
        _list_id(saved.get('parent_id'), root=True)
        _list_id(saved.get('file_id'))
        if not (instant and saved.get('upload_id') == ''):
            self._upload_id(saved.get('upload_id'))
        return saved

    def _resume_parent(self, remote_dir: str, expected: str) -> str:
        """从根只读核对原目标，不能用目录缓存或创建缺失目录。"""
        self.session.check_active()
        parent = '/'
        seen = {'/'}
        for name in remote_dir.split('/') if remote_dir else ():
            self.session.check_active()
            matches = [item for item in self.list_dir(parent) if item.get('name') == name]
            if len(matches) != 1 or matches[0].get('type') != 'folder':
                raise Yun139Error(-1, '原上传目录缺失或不唯一，断点已保留并停止')
            parent = _list_id(matches[0].get('fileId'))
            if parent in seen:
                raise Yun139Error(-1, '原上传目录层级异常，断点已保留并停止')
            seen.add(parent)
        self.session.check_active()
        if parent != expected:
            raise Yun139Error(-1, '原上传目录身份已变化，断点已保留并停止')
        return parent

    @staticmethod
    def _plan_parts(size: int) -> list[dict]:
        part_size = BIG_PART_SIZE if size > 30 * 1024 ** 3 else PART_SIZE
        plan: list[dict] = []
        offset = 0
        number = 1
        while True:
            chunk = min(part_size, size - offset) if size else 0
            plan.append({"partNumber": number, "partSize": chunk, "partOffset": offset})
            offset += chunk
            number += 1
            if offset >= size:
                break
        return plan

    @staticmethod
    def _upload_id(value) -> str:
        if (not isinstance(value, str) or not 0 < len(value) <= 1024
                or not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise Yun139Error(-1, '上传任务或文件标识异常，已保留断点并停止')
        return value

    def _confirm_upload(self, parent: str, file_id: str, name: str, size: int) -> None:
        matches = [item for item in self.list_dir(parent)
                   if item.get('fileId') == file_id or item.get('name') == name]
        if len(matches) == 1:
            item = matches[0]
            if (item.get('fileId') == file_id and item.get('name') == name
                    and item.get('type') == 'file'
                    and type(item.get('size')) is int and item['size'] == size):
                return
        raise Yun139Error(-1, '上传文件身份或大小未确认，断点已保留，须人工核对')

    @upload_guard
    def upload_file(self, local_path, remote_dir: str, on_progress=None,
                    on_stage=None, hashes=None, resume=None) -> dict:
        """上传文件；`resume` 为 `state.ResumeHandle` 时按分片续传。

        续传绑定目标、摘要、分片与阶段；结果不明的初始化或提交不自动重发。
        分片严格按序 PUT；上传地址不入断点，恢复时重新领取。
        """
        path = Path(local_path)
        size = path.stat().st_size
        remote_dir = checked_remote_dir(remote_dir or '')
        if on_stage is not None:
            on_stage("hash", path.name, size)
        content = _UploadContent(path, self.session.check_active)
        if content.identity[2] != size:
            raise Yun139Error(-1, _SOURCE_ERROR)
        md5, sha256 = content.hashes
        if hashes is not None and (not isinstance(hashes, (tuple, list)) or len(hashes) != 2
                                   or hashes[0] != md5 or hashes[1] != sha256):
            raise Yun139Error(-1, '上传摘要与当前文件不符，已停止')

        saved = self._checked_upload_state(resume.load() if resume is not None else {},
                                           path, remote_dir, size, md5, sha256)
        parent = ""
        file_id = ""
        upload_id = ""
        plan = self._plan_parts(size)
        done = 0
        completed: set[int] = set()
        phase, instant = 'upload', False
        if saved:
            parent = self._resume_parent(remote_dir, saved['parent_id'])
            file_id, upload_id = saved['file_id'], saved['upload_id']
            done, completed = saved['done'], set(saved['parts'])
            phase, instant = saved['phase'], saved['instant']
        if on_stage is not None:
            on_stage("upload", path.name, size)
        content.verify()

        def _persist() -> None:
            self.session.check_active()
            if resume is not None:
                resume.save({"version": 2, "md5": md5, "sha256": sha256, "size": size,
                             "remote_dir": remote_dir, "name": path.name, "parent_id": parent,
                             "file_id": file_id, "upload_id": upload_id, "plan": plan,
                             "done": done, "parts": sorted(completed),
                             "phase": phase, "instant": instant})

        def _finish() -> dict:
            content.verify()
            self._confirm_upload(parent, file_id, path.name, size)
            content.verify()
            if resume is not None:
                resume.clear()
            self._index_cache.pop(remote_dir, None)
            return {"fid": file_id, "instant": instant, "visible": True,
                    "md5": md5, "size": size}

        urls: dict[int, str] = {}
        url_lock = threading.RLock()

        def _accept_urls(infos, pending: list[dict]) -> None:
            expected = {part['partNumber'] for part in pending}
            if not isinstance(infos, list) or len(infos) != len(expected):
                raise Yun139Error(-1, '上传分片票据结构异常，已保留断点并停止')
            batch: dict[int, str] = {}
            for item in infos:
                if (not isinstance(item, dict) or type(item.get('partNumber')) is not int
                        or item['partNumber'] not in expected or item['partNumber'] in batch
                        or not isinstance(item.get('uploadUrl'), str)
                        or not 0 < len(item['uploadUrl']) <= 8192):
                    raise Yun139Error(-1, '上传分片票据归属异常，已保留断点并停止')
                batch[item['partNumber']] = item['uploadUrl']
            for url in batch.values():
                self.session.authorize_upload(url)
            urls.update(batch)

        def _fetch_urls(start_index: int) -> None:
            pending = plan[start_index:start_index + 100]
            if not pending:
                return
            with url_lock:
                more = self._post("/file/getUploadUrl", {
                    "fileId": file_id, "uploadId": upload_id, "partInfos": pending})
                _accept_urls(more.get('partInfos'), pending)

        try:
            if phase == 'confirm':
                return _finish()
            if not upload_id:
                # 先保存意图，连目录创建的响应不明也不能重建任务。
                phase = 'initializing'
                _persist()
                parent = self._upload_id(self.ensure_dir(remote_dir))
                _persist()
                content.verify()
                data = self._post("/file/create", {
                    "contentHash": sha256,
                    "contentHashAlgorithm": "SHA256",
                    "contentType": "application/octet-stream",
                    "parallelUpload": False,
                    "partInfos": plan[:100],
                    "size": size,
                    "parentFileId": parent,
                    "name": path.name,
                    "type": "file",
                    "fileRenameMode": "auto_rename",
                }, retries=0)
                file_id = self._upload_id(data.get('fileId'))
                upload_id = data.get('uploadId', '')
                infos = data.get('partInfos', data.get('uploadPartInfos'))
                if ('partInfos' in data and 'uploadPartInfos' in data
                        and data['partInfos'] != data['uploadPartInfos']):
                    raise Yun139Error(-1, '上传初始化票据不一致，已停止')
                if not infos:
                    if data.get('rapidUpload') is not True:
                        raise Yun139Error(-1, '上传初始化结果不明确，已停止')
                    if upload_id != '':
                        upload_id = self._upload_id(upload_id)
                    if infos is not None and infos != []:
                        raise Yun139Error(-1, '上传初始化票据结构异常，已停止')
                    phase, instant = 'confirm', True
                    _persist()
                    return _finish()
                if data.get('rapidUpload', False) is not False:
                    raise Yun139Error(-1, '上传初始化状态不一致，已停止')
                upload_id = self._upload_id(upload_id)
                _accept_urls(infos, plan[:100])
                phase = 'upload'
                _persist()

            def part_length(index: int) -> int:
                return max(0, int(plan[index]["partSize"]))

            sent = sum(part_length(i) for i in completed if 0 <= i < len(plan))
            transfer = UploadProgress(size, completed=sent, callback=on_progress)

            # 顺序上传时按需领取下一批票据，避免大文件预取淘汰尚未使用的票据。

            def upload_part(offset_index: int) -> tuple[int, int]:
                item = plan[offset_index]
                number = int(item["partNumber"])
                length = part_length(offset_index)
                url = urls.get(number) or ""
                last_error = None
                for attempt in range(2):
                    if not url:
                        _fetch_urls(offset_index)
                        url = urls.get(number) or ""
                    if not url:
                        break
                    try:
                        def _send():
                            # 每次重建 reader：重试时旧 body 已经消费过，不能复用
                            with content.part(offset_index) as reader:
                                body = transfer.reader(reader, length, offset_index)
                                return self.session.put(
                                    url, data=body,
                                    headers={"Content-Type": "application/octet-stream",
                                             "Content-Length": str(length)},
                                    timeout=PART_TIMEOUT)

                        resp = _send()
                        if resp.status_code in (200, 201, 204):
                            return offset_index, length
                        last_error = Yun139Error(-1, '上传分片被拒绝', 'uploadUrl')
                        if resp.status_code in (401, 403, 404):
                            # 上传地址过期：重新取一次再试
                            with url_lock:
                                urls.pop(number, None)
                            _fetch_urls(offset_index)
                            url = urls.get(number) or ""
                            continue
                        if resp.status_code < 500:
                            break
                    except (requests.RequestException, OSError) as exc:
                        last_error = exc
                    if attempt == 0:
                        time.sleep(1.5)
                if not url:
                    raise Yun139Error(-1, f"第 {number} 片缺少上传地址", "/file/getUploadUrl")
                hint = ("（超时：服务器出网带宽不足或连接中断，可把并发降到 2 路后重试）"
                        if isinstance(last_error, requests.exceptions.Timeout) else "")
                raise last_error if isinstance(last_error, Yun139Error) else Yun139Error(
                    -1, f"分片 {number} 上传失败{hint}", "uploadUrl")

            pending = [i for i in range(len(plan)) if i not in completed]
            # 移动云盘的 EOS 要求分片**严格按 partNumber 顺序**上传：乱序会回
            # `400 InvalidPartOrder: fail to get previous part hash context`，
            # 并发下还会先表现为 SSL EOF（连接被服务端掐断）。
            # 总耗时受上行带宽限制，顺序上传并不会更慢，但能消掉这整类失败。
            for index in pending:
                offset_index, length = upload_part(index)
                completed.add(offset_index)
                while done in completed:
                    done += 1
                sent += length
                _persist()
                transfer.finish(offset_index, length)

            # 末次进度回调可能取消、换号或改源；先拒绝，保留仍可恢复的 upload 阶段。
            content.verify()
            phase = 'committing'
            _persist()
            content.verify()
            completed_file = self._post("/file/complete", {
                "contentHash": sha256, "contentHashAlgorithm": "SHA256",
                "fileId": file_id, "uploadId": upload_id}, retries=0)
            if completed_file.get('fileId') != file_id:
                raise Yun139Error(-1, '上传完成文件号未确认，须人工核对')
            phase = 'confirm'
            _persist()
            return _finish()
        except Exception:
            # 保留断点；不在结果不明时重新创建云端文件。
            raise
