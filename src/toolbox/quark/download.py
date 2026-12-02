# -*- coding: utf-8 -*-
"""网盘下载引擎（夸克 / 百度 / 移动云盘）：目录递归 + Range 断点续传。

各后端的客户端只需提供同一组接口：
`list_entries(fid)` / `download_links(ids)` / `download_headers()` / `session`。

大文件的三个真实难点，以及各自对策：

1. **直链有时效** —— 大文件跑到一半链接就废了。
   对策：401/403 时自动重新申请直链，再用 `Range: bytes=N-` 从断点续传。
2. **长连接必断** —— 单连接跑几十 GB 几乎不可能一次成功。
   对策：`.part` 文件本身就是断点（文件系统记已下载字节，不用额外数据库），
   中断后下次启动自动从 `.part` 长度接着要。
3. **非会员限速是服务端策略** —— 不做任何绕过。
   本引擎只保证「单线程、不重下、断了能接」，把有限带宽用满。

落盘约定：先写 `<文件名>.part`，字节数等于远端大小才重命名为正式文件。
所以中途出现 `.part` 属于正常未完成状态，不会污染目标目录。
"""

from __future__ import annotations

import re
import os
import stat
import time
from contextlib import contextmanager
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .download_http import (DownloadHTTPError, MAX_FILE_BYTES, MAX_TRANSFER_BYTES,
                            MAX_TRANSFER_SECONDS, open_download)

CHUNK = 1024 * 1024          # 1 MB 一块，进度与写入的平衡点
MAX_RETRY = 6                # 单个文件最多换链重试次数
CONNECT_TIMEOUT = 30
READ_TIMEOUT = 180           # 单块读取超时：慢速网络下也不能无限等
PART_SUFFIX = ".part"
MAX_WALK_DEPTH = 20
MAX_WALK_ITEMS = 10000

# Windows 文件名非法字符；云端文件名可能带 : * ? 之类
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5",
             "COM6", "COM7", "COM8", "COM9", "LPT1", "LPT2", "LPT3", "LPT4",
             "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"}


class DownloadError(RuntimeError):
    """下载失败（网络、权限、直链失效等）。"""


class _LinkExpired(DownloadError):
    """直链 401/403：夸克直链有分钟级时效，需要重新申请后再续传。"""


def _safe_local(path, *, directory=False):
    """检查落盘前的全部组件；不跟随链接、重解析点或多链接普通文件。"""
    path = Path(path).absolute()
    if any(part in ('.', '..') for part in path.parts):
        raise DownloadError('下载目标路径不安全')
    for candidate in (*reversed(path.parents), path):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        is_directory = candidate != path or directory
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & 0x400
                or (is_directory and not stat.S_ISDIR(info.st_mode))
                or (not is_directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
            raise DownloadError('下载目标包含不支持的链接或文件类型')
    return path


@contextmanager
def _open_part(path, mode):
    path = _safe_local(path)
    before = path.lstat() if path.exists() else None
    flags = os.O_WRONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    flags |= os.O_CREAT | os.O_EXCL if before is None else 0
    if mode == 'ab':
        flags |= os.O_APPEND
    descriptor = os.open(path, flags, 0o600)
    try:
        opened = os.fstat(descriptor)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or getattr(opened, 'st_file_attributes', 0) & 0x400
                or (before is not None and (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino))):
            raise DownloadError('下载断点在打开期间发生变化')
        _safe_local(path)
        if mode == 'wb':
            os.ftruncate(descriptor, 0)
        with os.fdopen(descriptor, mode) as handle:
            descriptor = None
            yield handle
    finally:
        if descriptor is not None:
            os.close(descriptor)


def safe_name(name: str) -> str:
    """把云端文件名洗成 Windows 能落盘的名字。"""
    cleaned = _BAD_CHARS.sub("_", str(name or "")).strip().rstrip(". ")
    if not cleaned:
        cleaned = "未命名"
    if cleaned.split(".")[0].upper() in _RESERVED:
        cleaned = "_" + cleaned
    return cleaned


def human_size(num: float) -> str:
    """1234567 → `1.2 MB`（界面与日志共用）。"""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024 or unit == "TB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def human_speed(bps: float) -> str:
    return f"{human_size(bps)}/s" if bps > 0 else "-"


@dataclass
class DownloadItem:
    """一个待下载的远端文件。

    `fid` 用于下载页内部；`download_id` 是取直链用的标识（百度必须用 fs_id，
    夸克 / 移动云盘与 fid 相同）。
    """

    fid: str
    name: str
    size: int = 0
    rel_dir: str = ""          # 云端相对目录（不含文件名），用于在本地复刻层级
    updated: str = ""
    download_id: str = ""

    @property
    def link_id(self) -> str:
        return self.download_id or self.fid

    @property
    def rel_path(self) -> str:
        return f"{self.rel_dir}/{self.name}" if self.rel_dir else self.name


@dataclass
class DownloadResult:
    ok: bool
    name: str
    local_path: str = ""
    size: int = 0
    message: str = ""
    skipped: bool = False
    seconds: float = 0.0

    def summary(self) -> str:
        if self.skipped:
            return f"{self.name}（已存在，跳过）"
        if self.ok:
            return f"{self.name} · {human_size(self.size)} · {self.seconds:.1f}s"
        return f"{self.name} 失败：{self.message}"


class Downloader:
    """一个任务一个实例；`stop_event` 置位后当前块结束即退出。"""

    def __init__(self, client: QuarkClient, local_root, on_progress=None,
                 on_log=None, stop_event=None, on_batch_progress=None):
        self.client = client
        self.local_root = Path(local_root)
        self.on_progress = on_progress
        self.on_log = on_log
        self.stop_event = stop_event
        self.on_batch_progress = on_batch_progress
        self._link_cache: dict[str, str] = {}
        self._download_deadline: float | None = None
        self._transferred_bytes = 0

    # ==================== 回调工具 ====================

    def _log(self, message: str) -> None:
        if self.on_log is not None:
            try:
                self.on_log(message)
            except Exception:  # noqa: BLE001 - 日志异常不能打断下载
                pass

    def _progress(self, name: str, done: int, total: int, speed: float = 0.0) -> None:
        if self.on_progress is not None:
            try:
                self.on_progress(name, done, total, speed)
            except Exception:  # noqa: BLE001
                pass

    def _stopped(self) -> bool:
        return self.stop_event is not None and self.stop_event.is_set()

    def _batch_progress(self, **payload) -> None:
        """批量状态独立于四参字节回调，兼容已有下载调用方。"""
        if self.on_batch_progress is not None:
            try:
                self.on_batch_progress(payload)
            except Exception:  # noqa: BLE001 - 展示回调不能中断下载
                pass

    # ==================== 远端遍历 ====================

    def walk(self, fid: str = "0", rel_dir: str = "", depth: int = 0,
             _visited: set[str] | None = None, _count: list[int] | None = None) -> list[DownloadItem]:
        """把云端目录递归展开成文件清单（保持相对目录层级）。"""
        if depth > MAX_WALK_DEPTH:
            raise DownloadError("云端目录层级超过安全上限")
        if _visited is None:
            _visited = set()
        if _count is None:
            _count = [0]
        key = str(fid)
        if key in _visited:
            raise DownloadError("云端目录存在循环引用")
        _visited.add(key)
        items: list[DownloadItem] = []
        try:
            listing = self.client.list_entries(fid)
        except Exception:
            raise DownloadError("列目录失败，请检查账户或网络后重试") from None
        if not isinstance(listing, list):
            raise DownloadError("云端目录响应格式不正确")
        for entry in listing:
            if self._stopped():
                break
            if not isinstance(entry, dict):
                raise DownloadError("云端目录响应格式不正确")
            name = entry.get("file_name")
            sub_fid = entry.get("fid")
            is_dir = entry.get("dir")
            size = entry.get("size")
            download_id = entry.get("download_id") or sub_fid
            updated = entry.get("updated_at", "")
            if (not isinstance(name, str) or not name.strip() or len(name) > 255
                    or any(ord(char) < 32 or ord(char) == 127 for char in name)
                    or "/" in name or chr(92) in name
                    or name in (".", "..")
                    or not isinstance(sub_fid, str) or not sub_fid.strip()
                    or len(sub_fid) > 4096
                    or any(ord(char) < 32 or ord(char) == 127 for char in sub_fid)
                    or type(is_dir) is not bool
                    or type(size) is not int or not 0 <= size <= MAX_FILE_BYTES
                    or not isinstance(download_id, str) or not download_id.strip()
                    or len(download_id) > 4096
                    or any(ord(char) < 32 or ord(char) == 127 for char in download_id)
                    or (updated not in (None, "") and type(updated) not in (int, str))
                    or (type(updated) is int and (updated < 0 or updated > 10 ** 13))
                    or (isinstance(updated, str) and len(updated) > 128)):
                raise DownloadError("云端目录响应格式不正确")
            _count[0] += 1
            if _count[0] > MAX_WALK_ITEMS:
                raise DownloadError("云端目录项目数量超过安全上限")
            if is_dir:
                child = f"{rel_dir}/{name}" if rel_dir else name
                items.extend(self.walk(sub_fid, child, depth + 1, _visited, _count))
                continue
            items.append(DownloadItem(
                fid=sub_fid, name=name, size=size, rel_dir=rel_dir,
                updated=str(updated or ""),
                download_id=download_id,
            ))
        return items

    # ==================== 直链 ====================

    def _link(self, item: DownloadItem, refresh: bool = False) -> str:
        key = item.link_id
        if not refresh and key in self._link_cache:
            return self._link_cache[key]
        try:
            links = self.client.download_links([key])
        except DownloadError:
            raise
        except Exception:
            raise DownloadError("申请下载直链失败，请检查账户或网络后重试") from None
        url = links.get(key, "") or next(iter(links.values()), "")
        if not url:
            raise DownloadError("未取到下载直链（可能需要在 Cookie 管理里重新登录）")
        self._link_cache[key] = url
        return url

    # ==================== 单个文件 ====================

    def _target(self, item: DownloadItem) -> Path:
        folder = self.local_root
        if item.rel_dir:
            for part in item.rel_dir.split("/"):
                folder = folder / safe_name(part)
        return folder / safe_name(item.name)

    def download_one(self, item: DownloadItem, overwrite: bool = False) -> DownloadResult:
        try:
            return self._download_one_checked(item, overwrite=overwrite)
        except DownloadError:
            raise
        except Exception:
            raise DownloadError('下载失败，请检查账户、网络或目标目录') from None

    def _download_one_checked(self, item: DownloadItem, overwrite: bool = False) -> DownloadResult:
        if (not isinstance(item, DownloadItem) or type(item.size) is not int
                or not 0 <= item.size <= MAX_FILE_BYTES
                or not isinstance(item.name, str) or not 0 < len(item.name) <= 2048
                or not isinstance(item.rel_dir, str) or len(item.rel_dir) > 8192):
            raise DownloadError('下载文件信息无效或超过安全上限')
        _safe_local(self.local_root, directory=True)
        target = self._target(item)
        part = target.with_name(target.name + PART_SUFFIX)
        _safe_local(target); _safe_local(part)
        target.parent.mkdir(parents=True, exist_ok=True)
        _safe_local(target); _safe_local(part)

        # 已下完且大小对得上 → 跳过（增量下载的核心）
        if target.exists() and not overwrite:
            if item.size <= 0 or target.stat().st_size == item.size:
                return DownloadResult(True, item.name, str(target),
                                      target.stat().st_size, "已存在", skipped=True)

        started = time.time()
        self._download_deadline = time.monotonic() + MAX_TRANSFER_SECONDS
        self._transferred_bytes = 0
        done = part.stat().st_size if part.exists() else 0
        if done > MAX_FILE_BYTES:
            raise DownloadError("下载断点超过单文件安全上限")
        if item.size and done > item.size:
            # .part 比远端还大：说明远端文件变小了，旧断点作废
            part.unlink(missing_ok=True)
            done = 0
        if done:
            self._log(f"从断点续传：{item.name}（已有 {human_size(done)}）")
        self._progress(item.name, done, item.size, 0.0)

        attempt = 0
        speed = 0.0
        last_error = ""
        while attempt <= MAX_RETRY:
            if self._stopped():
                raise DownloadError("已停止")
            try:
                # 重试从实际落盘断点继续，已存在字节不进入本次速度采样。
                done = part.stat().st_size if part.exists() else 0
                url = self._link(item, refresh=attempt > 0)
                done, speed = self._stream(url, part, item, done)
                break
            except _LinkExpired as exc:
                last_error = str(exc)
                attempt += 1
                self._link_cache.pop(item.link_id, None)
                if attempt > MAX_RETRY:
                    raise DownloadError(f"直链多次失效，重试 {MAX_RETRY} 次仍失败")
                self._log(f"直链失效，重新申请（第 {attempt} 次）：{item.name}")
                time.sleep(min(1.5 * attempt, 6))
            except DownloadError:
                raise
            except Exception:  # noqa: BLE001 - 不回显签名 URL / 远端正文
                attempt += 1
                if attempt > MAX_RETRY:
                    raise DownloadError(f"网络中断，重试 {MAX_RETRY} 次仍失败") from None
                self._log(f"连接中断，重试（第 {attempt} 次）：{item.name}")
                time.sleep(min(1.5 * attempt, 6))

        final_size = part.stat().st_size if part.exists() else 0
        if item.size and final_size != item.size:
            raise DownloadError(f"大小不符（期望 {human_size(item.size)}，"
                                f"实得 {human_size(final_size)}）")
        _safe_local(part); _safe_local(target)
        part.replace(target)
        self._progress(item.name, final_size, item.size or final_size, speed)
        return DownloadResult(True, item.name, str(target), final_size, "",
                              seconds=time.time() - started)

    def _stream(self, url: str, part: Path, item: DownloadItem,
                done: int) -> tuple[int, float]:
        """把直链内容写进 .part，返回 (总字节, 末速)。"""
        try:
            return self._stream_checked(url, part, item, done)
        except DownloadHTTPError as exc:
            if exc.retryable:
                raise OSError("受控下载连接中断") from None
            raise DownloadError(str(exc)) from None

    def _stream_checked(self, url: str, part: Path, item: DownloadItem,
                        done: int) -> tuple[int, float]:
        if done < 0 or done > MAX_FILE_BYTES:
            raise DownloadError("下载断点超过单文件安全上限")
        if hasattr(self.client, "headers_for_download"):
            headers = dict(self.client.headers_for_download(url))
        else:
            headers = dict(self.client.download_headers())
        if done:
            headers["Range"] = f"bytes={done}-"
        resp = open_download(
            url, headers, provider=getattr(self.client, "download_provider", ""),
            session=getattr(self.client, "session", None), cancelled=self._stopped,
            deadline=self._download_deadline)

        with resp:
            if resp.status_code == 416:
                matched = re.fullmatch(r"bytes \*/([0-9]{1,13})",
                                       resp.headers.get("content-range", ""))
                if not matched or not done or int(matched[1]) != done:
                    raise DownloadError("下载续传终点校验失败")
                return done, 0.0
            if resp.status_code in (401, 403):
                raise _LinkExpired(f"HTTP {resp.status_code}")
            if resp.status_code not in (200, 206):
                raise DownloadError(f"HTTP {resp.status_code}")

            mode = "ab"
            if resp.status_code == 200 and done:
                # 服务端不认 Range，只能从头下（会重下已下部分）
                self._log(f"服务端不支持续传，从头下载：{item.name}")
                done = 0
                mode = "wb"
            elif resp.status_code == 206:
                matched = re.fullmatch(r"bytes ([0-9]{1,13})-([0-9]{1,13})/([0-9]{1,13})",
                                       resp.headers.get("content-range", ""))
                if not matched:
                    raise DownloadError("下载续传响应缺少有效范围")
                start, end, remote_total = map(int, matched.groups())
                if (start != done or end < start or remote_total != end + 1
                        or remote_total > MAX_FILE_BYTES
                        or (resp.content_length is not None
                            and resp.content_length != end - start + 1)):
                    raise DownloadError("下载续传范围校验失败")
                mode = "ab"
            else:
                mode = "wb"
            if resp.status_code == 200 and resp.headers.get("content-range"):
                raise DownloadError("下载响应范围与状态不符")

            started = time.monotonic()
            base = done
            samples = deque([(started, done)])
            total = item.size or 0
            if not total:
                length = resp.headers.get("content-length")
                if length and length.isdigit():
                    total = base + int(length)
            speed = 0.0
            last_report = started
            self._progress(item.name, done, total, speed)
            with _open_part(part, mode) as handle:
                for chunk in resp.iter_content(CHUNK):
                    if not chunk:
                        continue
                    self._transferred_bytes += len(chunk)
                    if self._transferred_bytes > MAX_TRANSFER_BYTES:
                        raise DownloadError("下载累计传输超过任务安全上限")
                    if done + len(chunk) > MAX_FILE_BYTES:
                        raise DownloadError("下载超过单文件安全上限")
                    if resp.status_code == 206 and done + len(chunk) > end + 1:
                        raise DownloadError("下载响应超过续传范围")
                    handle.write(chunk)
                    done += len(chunk)
                    now = time.monotonic()
                    samples.append((now, done))
                    while len(samples) > 2 and samples[1][0] < now - 2.0:
                        samples.popleft()
                    elapsed = now - samples[0][0]
                    speed = (done - samples[0][1]) / elapsed if elapsed > 0 else 0.0
                    if now - last_report >= 0.1 or (total and done >= total):
                        self._progress(item.name, done, total, speed)
                        last_report = now
                    if self._stopped():
                        self._progress(item.name, done, total, 0.0)
                        raise DownloadError("已停止")
            if resp.status_code == 206 and done != end + 1:
                raise DownloadError("下载续传响应未完整接收")
            return done, speed

    # ==================== 批量 ====================

    def run(self, items: list[DownloadItem], overwrite: bool = False) -> list[DownloadResult]:
        results: list[DownloadResult] = []
        total = len(items)
        processed = 0
        self._batch_progress(phase="batch", processed_files=0, total_files=total)
        for index, item in enumerate(items, start=1):
            if self._stopped():
                self._log(f"已停止（完成 {index - 1}/{total}）")
                break
            self._batch_progress(phase="file_start", processed_files=processed,
                                 total_files=total, name=item.rel_path, size=item.size)
            self._log(f"[{index}/{total}] 开始：{item.rel_path}"
                      f"{' · ' + human_size(item.size) if item.size else ''}")
            try:
                result = self.download_one(item, overwrite=overwrite)
            except DownloadError as exc:
                result = DownloadResult(False, item.name, message=str(exc))
            except Exception:  # noqa: BLE001 - 不回显上游异常中的凭据或签名链接
                result = DownloadResult(False, item.name, message="下载失败，请检查账户、网络或目标目录")
            results.append(result)
            cancelled = self._stopped() and not result.ok
            if not cancelled:
                processed += 1
            self._batch_progress(phase="file_done", processed_files=processed,
                                 total_files=total, name=item.rel_path, size=result.size,
                                 ok=result.ok, skipped=result.skipped, cancelled=cancelled)
            self._log(result.summary())
        self._batch_progress(phase="done", processed_files=processed,
                             total_files=total, cancelled=self._stopped())
        return results
