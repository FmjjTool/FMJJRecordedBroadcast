# -*- coding: utf-8 -*-
"""弹幕榜单头像本地缓存：渲染前预取，渲染阶段只读本地文件。

安全边界（与 security-baseline 对齐）：

- 只接受 https，且主机必须在平台图床白名单内；重定向逐跳同样核对；
- 单张上限 512 KB、连接/读取超时 8 秒、单次预取张数与总时长有上限；
- 落盘前先做有界解码校验，坏图/超限图不写缓存，下次重新尝试；
- 缓存名按 URL 的 SHA-256 摘要，写入走临时文件 + 原子替换，不覆盖其它文件；
- 任何失败都返回 None（调用方回退「首字圆形」），不抛异常、不重试风暴。
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from .recording_file_guard import locked_directory
from .recording_sidecar_output import ReadOnlyRecordingDirectory, locked_recording_directory

_HOSTS = ("douyinpic.com", "byteimg.com", "douyin.com", "bytedance.com",
          "hdslb.com", "bilibili.com", "bilivideo.com")
_MAX_BYTES = 512 * 1024
_MAX_PIXELS = 4 * 1024 * 1024
_TIMEOUT = 8.0
_MAX_REDIRECTS = 2
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")


def checked_url(url) -> Optional[str]:
    """只放行 https + 平台图床主机 + 默认端口，其余一律拒绝。"""
    if type(url) is not str or not 0 < len(url) <= 512:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname or port not in (None, 443):
        return None
    if (parts.username is not None or parts.password is not None or "\\" in url
            or not parts.netloc.isascii()
            or any(not ch.isprintable() or ch.isspace() for ch in url)):
        return None
    if not parts.path.strip("/"):
        return None
    host = parts.hostname.lower().rstrip(".")
    if not any(host == domain or host.endswith("." + domain) for domain in _HOSTS):
        return None
    return url


def recordable_url(url) -> str:
    """录制文件只保留白名单图床公开路径，不写入查询参数或片段。"""
    if not checked_url(url):
        return ""
    return urlsplit(url)._replace(query="", fragment="").geturl()


def _key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]


def cache_dir(*, create=True) -> Path:
    from .config_manager import get_config_dir, get_config_dir_readonly
    root = get_config_dir() if create else get_config_dir_readonly()
    directory = root / "cache" / "avatar"
    if create:
        guard = ReadOnlyRecordingDirectory(directory, create=True)
        if not guard.open() or not guard.close():
            raise OSError("头像缓存目录不可用")
    return directory


def lookup(url) -> Optional[Path]:
    """查本地缓存（不发网络请求）。"""
    url = checked_url(url)
    if not url:
        return None
    try:
        candidate = cache_dir(create=False) / (_key(url) + ".img")
        with locked_recording_directory(candidate.parent) as folder, folder.file(candidate.name) as pinned:
            if 0 < pinned.size <= _MAX_BYTES:
                return candidate
    except OSError:
        return None
    return None


def _cancelled(cancel) -> bool:
    return bool(cancel is not None
                and (cancel.is_set() if hasattr(cancel, "is_set") else cancel()))


def _referer(url: str) -> str:
    return "https://live.bilibili.com/" if "hdslb" in url or "bilivideo" in url \
        else "https://live.douyin.com/"


def _download(url: str, cancel) -> Optional[bytes]:
    import httpx
    data = bytearray()
    target = url
    try:
        with httpx.Client(timeout=httpx.Timeout(_TIMEOUT), follow_redirects=False, trust_env=False) as client:
            for _hop in range(_MAX_REDIRECTS + 1):
                if _cancelled(cancel):
                    return None
                client.cookies.clear()
                with client.stream("GET", target,
                                   headers={"User-Agent": _UA, "Accept-Encoding": "identity",
                                            "Referer": _referer(target)}) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        following = checked_url(response.headers.get("location") or "")
                        if not following:
                            return None
                        target = following
                        continue
                    mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    if (response.status_code != 200
                            or not (mime.startswith("image/") or mime == "application/octet-stream")
                            or response.headers.get("content-encoding", "identity").lower() != "identity"):
                        return None
                    for chunk in response.iter_bytes(64 * 1024):
                        if _cancelled(cancel) or len(data) + len(chunk) > _MAX_BYTES:
                            return None
                        data.extend(chunk)
                    return bytes(data) if data else None
    except Exception:
        return None
    return None


def fetch(url, *, cancel=None) -> Optional[Path]:
    """下载一张头像到本地缓存并返回路径；失败返回 None。"""
    url = checked_url(url)
    if not url or _cancelled(cancel):
        return None
    cached = lookup(url)
    if cached is not None:
        return cached
    raw = _download(url, cancel)
    if not raw:
        return None
    try:
        from archive_safety import decode_image
        with decode_image(raw, max_bytes=_MAX_BYTES, max_pixels=_MAX_PIXELS) as image:
            if min(image.size) < 16:
                return None
    except Exception:
        return None
    if _cancelled(cancel):
        return None
    try:
        directory = cache_dir()
        key = _key(url)
        target = directory / (key + ".img")
        with locked_directory(directory) as guard:
            temporary = guard.stage(raw, key)
            if not temporary or _cancelled(cancel):
                return None
            guard.publish(temporary, str(target))
        return target
    except OSError:
        return None


def prepare(urls, *, cancel=None, limit=8, deadline=None) -> dict:
    """批量预取（有张数与时间预算），返回 {url: 本地路径}。"""
    def stopped():
        return _cancelled(cancel) or (deadline is not None and time.monotonic() >= deadline)

    result = {}
    ordered, seen = [], set()
    for url in urls or ():
        if url not in seen:
            seen.add(url)
            ordered.append(url)
    for url in ordered[:max(0, min(8, int(limit)))]:
        if stopped():
            break
        path = fetch(url, cancel=stopped)
        if path is not None:
            result[url] = path
    return result
