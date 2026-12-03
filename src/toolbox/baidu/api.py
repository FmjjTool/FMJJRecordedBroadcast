# -*- coding: utf-8 -*-
"""百度网盘 Web API 客户端（Cookie 直连，纯 Python）。

与夸克同一套引擎接口（`list_index` / `ensure_dir` / `upload_file` / `delete_files`），
所以备份引擎不需要区分后端。上传链路：

1. `POST /api/precreate`  申请上传，返回 `uploadid`；`return_type=2` 表示秒传成功
2. `POST <d/c/c2/c3>.pcs.baidu.com/rest/2.0/pcs/superfile2`  逐块上传（表单字段 `file`）
3. `POST /api/create`     提交文件（`uploadid` + `block_list`）

要点（实测得出）：
- `superfile2` **只认 `app_id`**，传 `access_token=<bdstoken>` 会报 `31024 app id is empty`；
- 目录、删除都按**路径**走，不用 fid，所以 `list_index` 里的 `fid` 直接给路径；
- 百度不允许上传 0 字节文件；
- 分块固定 4 MB，`block_list` 是每块的 md5（大文件不是整文件 md5）。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from toolbox.netdisk_http import (NetdiskSession, PageGuard, upload_guard,
                                 validate_remote_dir as checked_remote_dir,
                                 validate_upload_source, bind_resume)
from urllib3.filepost import encode_multipart_formdata

from toolbox.netdisk_progress import UploadProgress

BASE = "https://pan.baidu.com"
# 官方客户端同款上传集群；单个节点网络/TLS 故障时按顺序切换，成功后固定使用
PCS_HOSTS = ("https://d.pcs.baidu.com", "https://c.pcs.baidu.com",
             "https://c2.pcs.baidu.com", "https://c3.pcs.baidu.com")
APP_ID = 250528
BLOCK_SIZE = 4 * 1024 * 1024
TIMEOUT = 60
PART_TIMEOUT = 300
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

_AUTH_ERRNOS = {-6, -3, 2, 111, 116, 4}


class _MultipartBody(io.BytesIO):
    """保持 requests 原有单字段 multipart 格式，只计传输中的文件字节。"""

    def __init__(self, blob: bytes, transfer, part_key):
        payload, self.content_type = encode_multipart_formdata(
            {"file": ("blob", blob)})
        super().__init__(payload)
        self._length = len(payload)
        self._prefix = payload.index(b"\r\n\r\n") + 4
        self._file_size = len(blob)
        self._transfer = transfer
        self._part_key = part_key
        transfer.update(part_key, 0)

    def __len__(self):
        return self._length

    def read(self, amount=-1):
        chunk = super().read(amount)
        self._transfer.update(
            self._part_key, max(0, min(self._file_size, self.tell() - self._prefix)))
        return chunk


class BaiduError(RuntimeError):
    retryable = False
    def __init__(self, errno, message: str = "", path: str = ""):
        self.errno = errno
        self.message = message or "未知错误"
        self.path = path
        super().__init__(f"[{errno}] {self.message}")

    @property
    def is_auth(self) -> bool:
        return int(self.errno or 0) in _AUTH_ERRNOS


class BaiduParseChangedError(BaiduError):
    """平台列表字段不符合已登记契约时的明确失败。"""

    category = "parse_changed"


def file_digests(path: Path, block_size: int = BLOCK_SIZE, check=None) -> tuple[str, list[str]]:
    """实际读取整文件和分块摘要；读取期间的身份或文件变化均拒绝。"""
    if type(block_size) is not int or not 0 < block_size <= BLOCK_SIZE:
        raise BaiduError(-1, '摘要分块大小无效')
    path, before = validate_upload_source(path)
    def stamp(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if check is not None:
        check()
    whole, blocks, count = hashlib.md5(), [], 0
    with open(path, 'rb') as handle:
        opened = os.fstat(handle.fileno())
        # Windows 的 stat/fstat 可能使用不同 ctime 口径，分别前后比较。
        if stamp(opened)[:-1] != stamp(before)[:-1]:
            raise BaiduError(-1, '摘要读取前文件变化，已停止')
        while True:
            if check is not None:
                check()
            chunk = handle.read(block_size)
            if not chunk:
                break
            count += len(chunk)
            if count > before.st_size:
                raise BaiduError(-1, '摘要读取期间文件变化，已停止')
            whole.update(chunk)
            blocks.append(hashlib.md5(chunk).hexdigest())
        after_handle = os.fstat(handle.fileno())
    if check is not None:
        check()
    _path, after = validate_upload_source(path)
    if (count != before.st_size or stamp(opened) != stamp(after_handle)
            or stamp(before) != stamp(after)):
        raise BaiduError(-1, '摘要读取期间文件变化，已停止')
    return whole.hexdigest(), blocks


class BaiduClient:
    """一个登录态一个实例；`bdstoken` 首次用时取。"""

    download_provider = "baidu"

    def __init__(self, cookie: str, user_agent: str = UA, lanes: int = 3):
        cookie = (cookie or "").strip()
        if not cookie:
            raise BaiduError(-6, "百度网盘未登录")
        self.cookie = cookie
        self.user_agent = user_agent
        self.lanes = max(1, min(4, int(lanes or 3)))
        self._pcs_lock = threading.Lock()
        self.session = NetdiskSession('baidu', cookie)
        self.session.headers.update({
            "Cookie": self.cookie,
            "User-Agent": self.user_agent,
            "Referer": f"{BASE}/disk/main",
            "Accept": "application/json, text/plain, */*",
        })
        self._bdstoken = ""
        self._pcs_index = 0
        self._dir_cache: dict[str, str] = {"": "/", "/": "/"}
        self._index_cache: dict[str, dict] = {}
        # 保留旧实例属性；摘要校验不再读取该缓存。
        self._digest_cache: dict[tuple, tuple[str, list[str]]] = {}

    def digest(self, path) -> tuple[str, str]:
        """引擎只要 (md5, 附加)：百度这里返回 (整文件 md5, 首块 md5)，块列表内部缓存。"""
        md5, blocks = self._digests(path)
        return md5, blocks[0]

    def _digests(self, path) -> tuple[str, list[str]]:
        # path/size/mtime 相同不能证明内容没变；缓存不得决定续传身份。
        self.session.check_active()
        result = file_digests(Path(path), check=self.session.check_active)
        self.session.check_active()
        return result

    # ==================== 基础 ====================

    def _common(self) -> dict:
        return {"app_id": APP_ID, "channel": "chunlei", "clienttype": 0, "web": 1}

    @property
    def bdstoken(self) -> str:
        if self._bdstoken:
            return self._bdstoken
        resp = self.session.get(
            f"{BASE}/api/gettemplatevariable",
            params={"clienttype": 0, "app_id": APP_ID, "web": 1,
                    "fields": '["bdstoken"]'}, timeout=TIMEOUT)
        data = self._check(self._json(resp, "/api/gettemplatevariable"),
                           "/api/gettemplatevariable")
        result = data.get('result')
        token = result.get('bdstoken') if isinstance(result, dict) else None
        if (not isinstance(token, str) or not 0 < len(token) <= 4096
                or any(ord(c) < 32 or ord(c) == 127 for c in token)):
            raise BaiduError(-1, "未取到有效 bdstoken（登录可能已失效）")
        self._bdstoken = token
        return token

    @staticmethod
    def _json(resp, path: str) -> dict:
        try:
            data = resp.json()
        except ValueError:
            raise BaiduError(-1, f"接口返回非 JSON（HTTP {resp.status_code}）", path)
        if not isinstance(data, dict):
            raise BaiduError(-1, "接口返回结构异常", path)
        return data

    def _check(self, data: dict, path: str) -> dict:
        if type(data.get('errno')) is not int:
            raise BaiduError(-1, '接口响应结构已变化', path)
        errno = data['errno']
        if errno not in (0,):
            raise BaiduError(errno, '平台拒绝请求', path)
        return data

    # ==================== 目录 ====================

    def iter_dir(self, remote_path: str, page_size: int = 100):
        """逐页列出一个目录的子项；调用方可边翻页边展示。"""
        guard = PageGuard(page_size, maximum=1000)
        remote_path = '/' + checked_remote_dir(remote_path or '/')
        start = 0
        while True:
            resp = self.session.get(f"{BASE}/api/list", params={
                **self._common(), "dir": remote_path or "/", "order": "name",
                "start": start, "limit": page_size,
                "bdstoken": self.bdstoken}, timeout=guard.timeout(TIMEOUT))
            data = self._check(self._json(resp, "/api/list"), "/api/list")
            batch = data.get('list')
            guard.take(batch)
            batch = [self._validate_list_item(item, remote_path) for item in batch]
            if batch:
                yield batch
            if len(batch) < page_size:
                break
            start += page_size

    def list_dir(self, remote_path: str) -> list[dict]:
        return [item for batch in self.iter_dir(remote_path) for item in batch]

    @staticmethod
    def _validate_list_item(item: dict, remote_path: str | None = None) -> dict:
        """校验并归一化百度列表项；畸形响应不得降级成空值。"""
        if not isinstance(item, dict):
            raise BaiduParseChangedError(-1, "列表项结构异常，已停止", "/api/list")

        name = item.get("server_filename")
        raw_path = item.get("path")
        fsid = BaiduClient._fsid(item.get("fs_id"))
        isdir = item.get("isdir")
        size = item.get("size")
        if (not isinstance(name, str) or not 0 < len(name) <= 255
                or name in (".", "..") or "/" in name or "\\" in name
                or any(ord(c) < 32 or ord(c) == 127 for c in name)
                or not isinstance(raw_path, str) or not 0 < len(raw_path) <= 4096
                or not raw_path.startswith("/")
                or any(ord(c) < 32 or ord(c) == 127 for c in raw_path)
                or not fsid
                or type(isdir) is not int or isdir not in (0, 1)
                or type(size) is not int or not 0 <= size <= 2**63 - 1):
            raise BaiduParseChangedError(-1, "列表响应字段异常，已停止", "/api/list")

        try:
            canonical_path = "/" + checked_remote_dir(raw_path)
        except Exception:
            raise BaiduParseChangedError(-1, "列表路径字段异常，已停止", "/api/list") from None
        if (canonical_path != raw_path
                or raw_path.rsplit("/", 1)[-1] != name):
            raise BaiduParseChangedError(-1, "列表路径与文件名未绑定，已停止", "/api/list")
        if remote_path is not None:
            try:
                expected_parent = "/" + checked_remote_dir(remote_path or "/")
            except Exception:
                raise BaiduParseChangedError(-1, "列表目录字段异常，已停止", "/api/list") from None
            parent = raw_path.rsplit("/", 1)[0] or "/"
            if parent != expected_parent:
                raise BaiduParseChangedError(-1, "列表项不属于请求目录，已停止", "/api/list")

        for field in ("server_mtime", "local_mtime"):
            timestamp = item.get(field)
            if timestamp is not None and (type(timestamp) is not int
                                          or not 0 <= timestamp <= 10**14):
                raise BaiduParseChangedError(-1, "列表时间字段异常，已停止", "/api/list")

        normalized = dict(item)
        normalized.update({
            "server_filename": name,
            "path": raw_path,
            "isdir": isdir,
            "size": size,
        })
        return normalized

    @staticmethod
    def _entry(item: dict) -> dict:
        """下载页使用的统一结构。

        `fid` 用路径（进入目录靠路径），`download_id` 用 fs_id
        （百度 filemetas 的 targets 对中文路径会报 errno 2，必须用 fsids）。
        """
        item = BaiduClient._validate_list_item(item)
        return {
            "file_name": item["server_filename"],
            "fid": item["path"],
            "download_id": str(item["fs_id"]),
            "dir": item["isdir"] == 1,
            "size": item["size"],
            "updated_at": item.get("server_mtime") or item.get("local_mtime") or "",
        }

    def iter_entries(self, remote_path: str = "/", page_size: int = 100):
        """逐页产出下载页统一结构，首分页返回后即可渲染。"""
        for batch in self.iter_dir(remote_path or "/", page_size):
            yield [self._entry(item) for item in batch]

    def list_entries(self, remote_path: str = "/") -> list[dict]:
        return [entry for batch in self.iter_entries(remote_path) for entry in batch]

    def download_links(self, fsids: list[str]) -> dict[str, str]:
        """按 fs_id 批量取 dlink；返回值 `{fs_id: dlink}`。"""
        if not isinstance(fsids, (list, tuple)) or len(fsids) > 1000:
            raise BaiduError(-1, '下载文件号数量超限或格式无效')
        normalized = [self._fsid(value) for value in fsids]
        if any(not value for value in normalized) or len(set(normalized)) != len(normalized):
            raise BaiduError(-1, '下载文件号格式无效或重复')
        ids = [int(value) for value in normalized]
        if not ids:
            return {}
        try:
            token = self.bdstoken
            resp = self.session.get(f"{BASE}/api/filemetas", params={
                **self._common(), "fsids": json.dumps(ids), "dlink": 1,
                "bdstoken": token}, timeout=TIMEOUT, allow_redirects=False)
            if not 200 <= resp.status_code < 300:
                resp.close()
                raise BaiduError(-1, "下载链接接口拒绝请求或发生跳转")
            data = self._check(self._json(resp, "/api/filemetas"), "/api/filemetas")
        except BaiduError:
            raise
        except Exception:
            raise BaiduError(-1, "下载链接接口连接失败或响应异常") from None
        links: dict[str, str] = {}
        entries = data.get('info')
        if not isinstance(entries, list) or len(entries) != len(ids):
            raise BaiduError(-1, '下载链接响应结构或数量未确认')
        requested = set(normalized)
        for item in entries:
            fid = self._fsid(item.get('fs_id')) if isinstance(item, dict) else ''
            url = item.get('dlink') if isinstance(item, dict) else None
            if (fid not in requested or fid in links or not isinstance(url, str)
                    or not 0 < len(url) <= 16384
                    or any(ord(c) < 32 or ord(c) == 127 for c in url)):
                raise BaiduError(-1, '下载链接未绑定请求文件或格式无效')
            links[fid] = url
        if not links:
            raise BaiduError(-1, "未取到下载直链", "/api/filemetas")
        return links

    def download_headers(self) -> dict:
        """直链下载头；UA 必须是 `pan.baidu.com`，浏览器 UA 会被 31326 拒绝。"""
        return {
            "Cookie": self.cookie,
            "User-Agent": "pan.baidu.com",
            "Referer": f"{BASE}/",
            "Accept": "*/*",
        }

    def _directory_item(self, parent: str, name: str) -> dict | None:
        """完整读取父目录；同名文件、重复目录或身份冲突不得选第一个。"""
        self.session.check_active()
        target = parent.rstrip('/') + '/' + name
        items = self.list_dir(parent)
        matches = [item for item in items
                   if item['server_filename'] == name or item['path'] == target]
        if not matches:
            return None
        if len(matches) != 1 or matches[0]['isdir'] != 1:
            raise BaiduError(-1, '云端目录缺失、歧义或同名文件冲突，已停止')
        return matches[0]

    def _resolve_parent(self, remote_dir: str, *, create: bool = False,
                        missing_ok: bool = False) -> tuple[str, str] | None:
        """从根重新解析，不信目录缓存；恢复模式绝不创建替代目录。"""
        remote_dir = checked_remote_dir(remote_dir)
        parent, parent_id, seen = '/', '0', {'0'}
        for name in remote_dir.split('/') if remote_dir else []:
            self.session.check_active()
            target = parent.rstrip('/') + '/' + name
            item = self._directory_item(parent, name)
            if item is None:
                if not create:
                    if missing_ok:
                        self.session.check_active()
                        return None
                    raise BaiduError(-1, '原上传目录已不存在，断点已保留并停止')
                response = self.session.post(f'{BASE}/api/create', data={
                    'path': target, 'isdir': 1, 'block_list': '[]',
                    'bdstoken': self.bdstoken, **self._common()}, timeout=TIMEOUT)
                data = self._json(response, '/api/create')
                if type(data.get('errno')) is not int or data['errno'] not in (0, -8):
                    raise BaiduError(-1, '建目录结果未确认，已停止')
                receipt_id = ''
                if data['errno'] == 0:
                    receipt_id = self._fsid(data.get('fs_id'))
                    if (not receipt_id or data.get('path') != target
                            or type(data.get('isdir')) is not int or data['isdir'] != 1):
                        raise BaiduError(-1, '建目录回执未绑定目标，已停止')
                item = self._directory_item(parent, name)
                if item is None or (receipt_id and self._fsid(item['fs_id']) != receipt_id):
                    raise BaiduError(-1, '新建目录身份未确认，已停止')
            parent_id = self._fsid(item['fs_id'])
            if not parent_id or parent_id in seen:
                raise BaiduError(-1, '云端目录身份冲突，已停止')
            seen.add(parent_id)
            parent = target
        self.session.check_active()
        return parent, parent_id

    def list_index(self, remote_dir: str) -> dict[str, dict]:
        """只读解析当前目录；缺失为空，歧义/错误拒绝，不创建目录。"""
        remote_dir = checked_remote_dir(remote_dir or '')
        resolved = self._resolve_parent(remote_dir, missing_ok=True)
        if resolved is None:
            return {}
        index, names = {}, set()
        for item in self.list_dir(resolved[0]):
            name = item['server_filename']
            if name in names:
                raise BaiduError(-1, '云端同名文件歧义，已停止')
            names.add(name)
            if item['isdir'] == 1:
                continue
            index[name] = {'fid': item['path'], 'size': item['size']}
        self.session.check_active()
        return index

    def ensure_dir(self, remote_dir: str) -> str:
        """逐级确认唯一目录；创建回执与当前列表身份必须一致。"""
        return self._resolve_parent(checked_remote_dir(remote_dir or ''), create=True)[0]

    def delete_files(self, fids: list[str]) -> bool:
        """按路径删到回收站（引擎传入的是 list_index 给的路径）。"""
        paths = [str(f) for f in fids if f]
        if not paths:
            return True
        try:
            resp = self.session.post(
                f"{BASE}/api/filemanager", params={"opera": "delete"},
                data={"filelist": json.dumps(paths), "async": 1,
                      "bdstoken": self.bdstoken, **self._common()}, timeout=TIMEOUT)
            data = self._json(resp, "/api/filemanager")
            return type(data.get('errno')) is int and data['errno'] == 0
        except (BaiduError, requests.RequestException):
            return False

    # ==================== 上传 ====================

    @staticmethod
    def _fsid(value) -> str:
        if (type(value) not in (int, str) or not str(value).isascii()
                or not str(value).isdecimal() or not 0 < len(str(value)) <= 32
                or int(value) <= 0):
            return ''
        return str(int(value))

    def _completion_receipt(self, remote_path: str, data: dict) -> dict:
        fsid = self._fsid(data.get('fs_id')) if isinstance(data, dict) else ''
        if not fsid or data.get('path') != remote_path:
            raise BaiduError(-1, '上传完成回执未确认，断点已保留，须人工核对')
        return {'path': remote_path, 'fs_id': fsid}

    def _confirm_upload(self, remote_path: str, size: int, receipt: dict) -> None:
        """回执与当前目录须指向同一文件；同名同大小的旧文件不能替代确认。"""
        fsid = self._completion_receipt(remote_path, receipt)['fs_id']
        parent, name = remote_path.rsplit('/', 1)
        matches = [item for item in self.list_dir(parent or '/')
                   if (item.get('path') == remote_path or item.get('server_filename') == name
                       or self._fsid(item.get('fs_id')) == fsid)]
        if len(matches) == 1:
            item = matches[0]
            if (item.get('path') == remote_path and item.get('server_filename') == name
                    and self._fsid(item.get('fs_id')) == fsid
                    and type(item.get('size')) is int and item['size'] == size
                    and type(item.get('isdir')) is int and item['isdir'] == 0):
                return
        raise BaiduError(-1, '上传文件身份或大小未确认，断点已保留，须人工核对')

    def _checked_upload_state(self, saved: dict, path: Path, size: int,
                              file_md5: str, remote_dir: str) -> dict:
        fields = {'schema', 'md5', 'size', 'remote_path', 'parent_path', 'parent_fs_id',
                  'uploadid', 'done', 'parts', 'phase', 'receipt', 'instant', '_identity'}
        parent = '/' + remote_dir if remote_dir else '/'
        target = parent.rstrip('/') + '/' + path.name
        total = -(-size // BLOCK_SIZE)
        if not isinstance(saved, dict) or set(saved) != fields:
            raise BaiduError(-1, '上传断点缺少绑定或结构无效，已保留并停止')
        parts, done, task = saved['parts'], saved['done'], saved['uploadid']
        phase, parent_id = saved['phase'], saved['parent_fs_id']
        valid_parent_id = (parent_id == '0' if not remote_dir else
                           bool(self._fsid(parent_id)) and self._fsid(parent_id) == parent_id)
        if (type(saved['schema']) is not int or saved['schema'] != 1
                or saved['_identity'] != self.session.identity
                or saved['md5'] != file_md5 or type(saved['size']) is not int
                or saved['size'] != size or saved['remote_path'] != target
                or saved['parent_path'] != parent
                or not isinstance(parent_id, str)
                or not valid_parent_id
                or phase not in ('upload', 'confirm')
                or not isinstance(task, str) or len(task) > 4096
                or (phase == 'upload' and not task)
                or any(ord(c) < 32 or ord(c) == 127 for c in task)
                or type(done) is not int or not 0 <= done <= total
                or not isinstance(parts, list) or len(parts) > total
                or any(type(x) is not int or not 0 <= x < total for x in parts)
                or len(set(parts)) != len(parts) or type(saved['instant']) is not bool):
            raise BaiduError(-1, '上传断点与文件、目录或身份不符，已保留并停止')
        completed = set(parts)
        prefix = 0
        while prefix in completed:
            prefix += 1
        if done != prefix:
            raise BaiduError(-1, '上传断点分片进度不一致，已保留并停止')
        if phase == 'upload':
            if saved['instant'] or saved['receipt'] != {}:
                raise BaiduError(-1, '上传断点阶段不一致，已保留并停止')
        else:
            instant = saved['instant']
            if ((not instant and done != total) or (instant and (done or completed))
                    or not isinstance(saved['receipt'], dict)
                    or set(saved['receipt']) != {'path', 'fs_id'}):
                raise BaiduError(-1, '上传断点完成状态不一致，已保留并停止')
            self._completion_receipt(target, saved['receipt'])
        return saved

    def validate_upload_resume(self, path, remote_dir: str, *, resume) -> bool:
        """引擎去重前的纯本地预检；不访问云端、不保存或清除记录。"""
        self.session.check_active()
        remote_dir = checked_remote_dir(remote_dir or '')
        path, info = validate_upload_source(path)
        resume = bind_resume(resume, self.session)
        saved = resume.load()
        if not saved:
            return False
        file_md5, _blocks = self._digests(path)
        self._checked_upload_state(saved, path, info.st_size, file_md5, remote_dir)
        self.session.check_active()
        return True

    def _resume_parent(self, saved: dict, remote_dir: str) -> None:
        actual = self._resolve_parent(remote_dir)
        if actual != (saved['parent_path'], saved['parent_fs_id']):
            raise BaiduError(-1, '原上传目录身份已变化，断点已保留并停止')

    @upload_guard
    def upload_file(self, local_path, remote_dir: str, on_progress=None,
                    on_stage=None, hashes=None, resume=None) -> dict:
        """上传一个文件；`resume` 为 `state.ResumeHandle` 时支持断点续传。

        分片按 `lanes` 并发上传，断点记录已完成分片列表（`parts`），
        `done` 只保留连续前缀用于兼容记录；任务失败保留断点，不自动重建。
        """
        path = Path(local_path)
        size = path.stat().st_size
        if size <= 0:
            raise BaiduError(-1, "百度网盘不允许上传 0 字节文件")
        remote_dir = checked_remote_dir(remote_dir or '')
        remote_path = f"/{remote_dir}/{path.name}" if remote_dir else f"/{path.name}"

        if on_stage is not None:
            on_stage("hash", path.name, size)
        _checked_path, hash_info = validate_upload_source(path)
        if hash_info.st_size != size:
            raise BaiduError(-1, '上传期间文件内容变化，断点已保留，须人工核对')
        file_md5, blocks = self._digests(path)

        def _assert_content() -> None:
            _checked_path, info = validate_upload_source(path)
            if info.st_size != size or self._digests(path) != (file_md5, blocks):
                raise BaiduError(-1, '上传期间文件内容变化，断点已保留，须人工核对')

        if hashes is not None and (not isinstance(hashes, (tuple, list))
                                   or tuple(hashes) != (file_md5, blocks[0])):
            raise BaiduError(-1, '上传摘要与当前文件不符，已停止')
        saved = resume.load() if resume is not None else {}
        uploadid, done, completed = '', 0, set()
        phase, receipt, instant = 'initializing', {}, False
        parent_path = '/' + remote_dir if remote_dir else '/'
        parent_fs_id = ''
        total_parts = -(-size // BLOCK_SIZE)
        if saved:
            self._checked_upload_state(saved, path, size, file_md5, remote_dir)
            uploadid, done, completed = saved['uploadid'], saved['done'], set(saved['parts'])
            phase, receipt, instant = saved['phase'], saved['receipt'], saved['instant']
            parent_path, parent_fs_id = saved['parent_path'], saved['parent_fs_id']
            self._resume_parent(saved, remote_dir)

        def _persist() -> None:
            if resume is not None:
                resume.save({"schema": 1, "md5": file_md5, "size": size,
                             "parent_path": parent_path, "parent_fs_id": parent_fs_id,
                             "remote_path": remote_path, "uploadid": uploadid, "done": done,
                             "parts": sorted(completed), "phase": phase,
                             "receipt": receipt, "instant": instant})

        if not saved:
            # 目录创建也是云端写；意图必须在任何 mkdir 之前落盘。
            _persist()
            parent_path, parent_fs_id = self._resolve_parent(remote_dir, create=True)
            _persist()

        upload_token = self.bdstoken if phase != 'confirm' else ''
        _assert_content()

        def _finish() -> dict:
            _assert_content()
            self._confirm_upload(remote_path, size, receipt)
            _assert_content()
            if resume is not None:
                resume.clear()
            self._index_cache.pop(remote_dir, None)
            return {"fid": remote_path, "instant": instant, "visible": True,
                    "md5": file_md5, "size": size}

        try:
            if phase == 'confirm':
                return _finish()
            if not uploadid:
                # 请求发出前记录意图，响应丢失后不把旧任务当新上传重建。
                phase = 'initializing'
                _persist()
                resp = self.session.post(f"{BASE}/api/precreate", data={
                    "path": remote_path, "size": size, "isdir": 0,
                    "block_list": json.dumps(blocks), "autoinit": 1, "rtype": 0,
                    "bdstoken": upload_token, **self._common()}, timeout=TIMEOUT)
                pre = self._check(self._json(resp, "/api/precreate"), "/api/precreate")
                if type(pre.get('return_type')) is not int or pre['return_type'] not in (1, 2):
                    raise BaiduError(-1, '上传初始化结果不明确，已停止')
                if pre['return_type'] == 2:
                    receipt = self._completion_receipt(remote_path, pre)
                    phase, instant = 'confirm', True
                    _persist()
                    return _finish()
                uploadid = pre.get('uploadid')
                if (not isinstance(uploadid, str) or not 0 < len(uploadid) <= 4096
                        or any(ord(c) < 32 or ord(c) == 127 for c in uploadid)):
                    raise BaiduError(-1, '上传初始化未返回有效任务号')
                phase = 'upload'
                _persist()

            if on_stage is not None:
                on_stage("upload", path.name, size)
                _assert_content()

            def part_length(partseq: int) -> int:
                return max(0, min(BLOCK_SIZE, size - partseq * BLOCK_SIZE))

            sent = sum(part_length(i) for i in completed if 0 <= i < total_parts)
            transfer = UploadProgress(size, completed=sent, callback=on_progress)

            def upload_part(partseq: int) -> tuple[int, int]:
                with open(path, "rb") as handle:
                    handle.seek(partseq * BLOCK_SIZE)
                    blob = handle.read(BLOCK_SIZE)
                if (len(blob) != part_length(partseq)
                        or hashlib.md5(blob).hexdigest() != blocks[partseq]):
                    raise BaiduError(-1, '上传分块与当前任务摘要不符，已停止')
                last_error = None
                tried = 0
                for attempt in range(len(PCS_HOSTS)):
                    tried += 1
                    with self._pcs_lock:
                        base = PCS_HOSTS[self._pcs_index]
                    try:
                        with _MultipartBody(blob, transfer, partseq) as body:
                            r = self.session.post(
                                f"{base}/rest/2.0/pcs/superfile2",
                                params={"method": "upload", "type": "tmpfile",
                                        "path": remote_path, "uploadid": uploadid,
                                        "partseq": partseq, "app_id": APP_ID},
                                data=body, headers={"Content-Type": body.content_type},
                                timeout=PART_TIMEOUT)
                        if r.status_code == 200:
                            part = self._json(r, 'superfile2')
                            if part.get('md5') != hashlib.md5(blob).hexdigest():
                                raise BaiduError(-1, '上传分块校验未确认', 'superfile2')
                            return partseq, len(blob)
                        if r.status_code < 500:
                            raise BaiduError(-1, '上传分块被拒绝', 'superfile2')
                        last_error = BaiduError(-1, '上传分块被拒绝', 'superfile2')
                    except BaiduError:
                        raise
                    except (requests.RequestException, OSError) as exc:
                        last_error = exc
                    with self._pcs_lock:
                        self._pcs_index = (self._pcs_index + 1) % len(PCS_HOSTS)
                    if attempt < len(PCS_HOSTS) - 1:
                        time.sleep(1.5 * (attempt + 1))
                hint = f"（已尝试 {tried} 个官方上传节点）" if tried > 1 else ""
                if isinstance(last_error, requests.exceptions.Timeout):
                    hint += "（超时：服务器出网带宽不足或连接中断，可把并发降到 2 路后重试）"
                raise last_error if isinstance(last_error, BaiduError) else BaiduError(
                    -1, f"分块 {partseq} 上传失败{hint}", "superfile2")

            pending = [i for i in range(total_parts) if i not in completed]
            lanes = min(self.lanes, len(pending)) if pending else 0
            if lanes > 1:
                with ThreadPoolExecutor(max_workers=lanes) as pool:
                    futures = {pool.submit(upload_part, i): i for i in pending}
                    try:
                        for future in as_completed(futures):
                            partseq, length = future.result()
                            completed.add(partseq)
                            while done in completed:
                                done += 1
                            sent += length
                            _persist()
                            transfer.finish(partseq, length)
                    except Exception:
                        for future in futures:
                            future.cancel()
                        raise
            else:
                for index in pending:
                    partseq, length = upload_part(index)
                    completed.add(partseq)
                    while done in completed:
                        done += 1
                    sent += length
                    _persist()
                    transfer.finish(partseq, length)

            _assert_content()
            phase = 'committing'
            _persist()
            resp = self.session.post(f"{BASE}/api/create", data={
                "path": remote_path, "size": size, "isdir": 0,
                "block_list": json.dumps(blocks), "uploadid": uploadid, "rtype": 0,
                "bdstoken": upload_token, **self._common()}, timeout=TIMEOUT * 2)
            created = self._check(self._json(resp, "/api/create"), "/api/create")
            receipt = self._completion_receipt(remote_path, created)
            phase = 'confirm'
            _persist()
            return _finish()
        except Exception:
            # 不把结果不明的旧任务清除后重建，保留断点供用户核对。
            raise
