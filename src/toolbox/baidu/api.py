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
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from toolbox.netdisk_http import (NetdiskSession, PageGuard, upload_guard,
                                 validate_remote_dir as checked_remote_dir)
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


def file_digests(path: Path, block_size: int = BLOCK_SIZE, check=None) -> tuple[str, list[str]]:
    """一次读完同时算：整文件 md5 + 每 4 MB 块的 md5 列表。

    - 整文件 md5 给状态库做「内容是否变化」判断
    - 块 md5 列表是百度 `block_list` 的口径（大文件必须按块给）
    3 GB 视频只读一遍盘，不做二次遍历。
    """
    whole = hashlib.md5()
    blocks: list[str] = []
    with open(path, "rb") as handle:
        while True:
            if check is not None:
                check()
            chunk = handle.read(block_size)
            if not chunk:
                break
            whole.update(chunk)
            blocks.append(hashlib.md5(chunk).hexdigest())
    return whole.hexdigest(), (blocks or [hashlib.md5(b"").hexdigest()])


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
        # (路径, 大小, mtime) → (整文件 md5, 4MB 块 md5 列表)
        self._digest_cache: dict[tuple, tuple[str, list[str]]] = {}

    def digest(self, path) -> tuple[str, str]:
        """引擎只要 (md5, 附加)：百度这里返回 (整文件 md5, 首块 md5)，块列表内部缓存。"""
        md5, blocks = self._digests(path)
        return md5, blocks[0]

    def _digests(self, path) -> tuple[str, list[str]]:
        p = Path(path)
        stat = p.stat()
        key = (str(p), stat.st_size, stat.st_mtime)
        if key not in self._digest_cache:
            self._digest_cache[key] = file_digests(p, check=self.session.check_active)
        return self._digest_cache[key]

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
            if batch:
                yield batch
            if len(batch) < page_size:
                break
            start += page_size

    def list_dir(self, remote_path: str) -> list[dict]:
        return [item for batch in self.iter_dir(remote_path) for item in batch]

    @staticmethod
    def _entry(item: dict) -> dict:
        """下载页使用的统一结构。

        `fid` 用路径（进入目录靠路径），`download_id` 用 fs_id
        （百度 filemetas 的 targets 对中文路径会报 errno 2，必须用 fsids）。
        """
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        return {
            "file_name": str(item.get("server_filename") or ""),
            "fid": str(item.get("path") or ""),
            "download_id": str(item.get("fs_id") or ""),
            "dir": str(item.get("isdir")) == "1",
            "size": size,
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
        ids: list[int] = []
        for value in fsids:
            try:
                ids.append(int(value))
            except (TypeError, ValueError):
                continue
        if not ids:
            return {}
        try:
            # 下载调用链首次取 token 也禁止自动跳转；其它业务仍沿用原属性。
            if not self._bdstoken:
                token_resp = self.session.get(
                    f"{BASE}/api/gettemplatevariable",
                    params={"clienttype": 0, "app_id": APP_ID, "web": 1,
                            "fields": '["bdstoken"]'}, timeout=TIMEOUT, allow_redirects=False)
                if not 200 <= token_resp.status_code < 300:
                    token_resp.close()
                    raise BaiduError(-1, "下载认证接口拒绝请求或发生跳转")
                token_data = self._json(token_resp, "/api/gettemplatevariable")
                self._bdstoken = str((token_data.get("result") or {}).get("bdstoken") or "")
                if not self._bdstoken:
                    raise BaiduError(-1, "下载认证接口未返回有效凭据")
            resp = self.session.get(f"{BASE}/api/filemetas", params={
                **self._common(), "fsids": json.dumps(ids), "dlink": 1,
                "bdstoken": self._bdstoken}, timeout=TIMEOUT, allow_redirects=False)
            if not 200 <= resp.status_code < 300:
                resp.close()
                raise BaiduError(-1, "下载链接接口拒绝请求或发生跳转")
            data = self._json(resp, "/api/filemetas")
            if int(data.get("errno") or 0):
                raise BaiduError(-1, "下载链接接口拒绝请求")
        except BaiduError:
            raise
        except Exception:
            raise BaiduError(-1, "下载链接接口连接失败或响应异常") from None
        links: dict[str, str] = {}
        for index, item in enumerate(data.get("info") or []):
            fid = str(item.get("fs_id") or (ids[index] if index < len(ids) else ""))
            url = str(item.get("dlink") or "")
            if fid and url:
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

    def list_index(self, remote_dir: str) -> dict[str, dict]:
        """`文件名 → {fid: 路径, size}`（百度按路径删除，fid 直接放路径）。"""
        remote_dir = checked_remote_dir(remote_dir or '')
        if remote_dir in self._index_cache:
            return self._index_cache[remote_dir]
        path = "/" + remote_dir if remote_dir else "/"
        index: dict[str, dict] = {}
        try:
            items = self.list_dir(path)
        except BaiduError as exc:
            if int(exc.errno or 0) == -9:      # 目录还不存在，等价于空目录
                self._index_cache[remote_dir] = index
                return index
            raise
        for item in items:
            if int(item.get("isdir") or 0):
                continue
            index[str(item.get("server_filename"))] = {
                "fid": str(item.get("path") or ""),
                "size": int(item.get("size") or 0),
            }
        self._index_cache[remote_dir] = index
        return index

    def ensure_dir(self, remote_dir: str) -> str:
        """逐级建目录，返回最终路径（百度用路径而不是 fid）。"""
        remote_dir = checked_remote_dir(remote_dir or '')
        if not remote_dir:
            return "/"
        current = ""
        for part in [p for p in remote_dir.split("/") if p.strip()]:
            current = f"{current}/{part}"
            if current in self._dir_cache:
                continue
            resp = self.session.post(f"{BASE}/api/create", data={
                "path": current, "isdir": 1, "block_list": "[]",
                "bdstoken": self.bdstoken, **self._common()}, timeout=TIMEOUT)
            data = self._json(resp, "/api/create")
            # errno -8 = 目录已存在
            if type(data.get('errno')) is not int or data['errno'] not in (0, -8):
                raise BaiduError(-1, '建目录失败')
            self._dir_cache[current] = current
        return "/" + remote_dir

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
        target_dir = self.ensure_dir(remote_dir)
        remote_path = f"{target_dir.rstrip('/')}/{path.name}"

        if on_stage is not None:
            on_stage("hash", path.name, size)
        file_md5, blocks = self._digests(path)

        saved = resume.load() if resume is not None else {}
        uploadid = ""
        done = 0
        completed: set[int] = set()
        if (saved.get("md5") == file_md5 and int(saved.get("size") or -1) == size
                and saved.get("uploadid")):
            uploadid = str(saved["uploadid"])
            done = max(0, int(saved.get("done") or 0))
            completed = {int(x) for x in (saved.get("parts") or range(done))}
            while done in completed:
                done += 1

        def _persist() -> None:
            if resume is not None:
                resume.save({"md5": file_md5, "size": size,
                             "uploadid": uploadid, "done": done,
                             "parts": sorted(completed)})

        try:
            if not uploadid:
                resp = self.session.post(f"{BASE}/api/precreate", data={
                    "path": remote_path, "size": size, "isdir": 0,
                    "block_list": json.dumps(blocks), "autoinit": 1, "rtype": 0,
                    "bdstoken": self.bdstoken, **self._common()}, timeout=TIMEOUT)
                pre = self._check(self._json(resp, "/api/precreate"), "/api/precreate")
                uploadid = str(pre.get("uploadid") or "")
                if not uploadid and int(pre.get('return_type') or 0) != 2:
                    raise BaiduError(-1, '上传初始化未返回有效任务号')
                if int(pre.get("return_type") or 0) == 2:
                    if resume is not None:
                        resume.clear()
                    self._index_cache.pop(remote_dir, None)
                    return {"fid": remote_path, "instant": True,
                            "md5": file_md5, "size": size}
                _persist()

            if on_stage is not None:
                on_stage("upload", path.name, size)
            total_parts = max(1, -(-size // BLOCK_SIZE))

            def part_length(partseq: int) -> int:
                return max(0, min(BLOCK_SIZE, size - partseq * BLOCK_SIZE))

            sent = sum(part_length(i) for i in completed if 0 <= i < total_parts)
            transfer = UploadProgress(size, completed=sent, callback=on_progress)

            def upload_part(partseq: int) -> tuple[int, int]:
                with open(path, "rb") as handle:
                    handle.seek(partseq * BLOCK_SIZE)
                    blob = handle.read(BLOCK_SIZE)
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

            resp = self.session.post(f"{BASE}/api/create", data={
                "path": remote_path, "size": size, "isdir": 0,
                "block_list": json.dumps(blocks), "uploadid": uploadid, "rtype": 0,
                "bdstoken": self.bdstoken, **self._common()}, timeout=TIMEOUT * 2)
            created = self._check(self._json(resp, "/api/create"), "/api/create")
            if created.get('path') != remote_path:
                raise BaiduError(-1, '上传完成路径未确认，须人工核对')
            if resume is not None:
                resume.clear()
            self._index_cache.pop(remote_dir, None)
            return {"fid": str(created.get("path") or remote_path), "instant": False,
                    "md5": file_md5, "size": size}
        except Exception:
            # 不把结果不明的旧任务清除后重建，保留断点供用户核对。
            raise
