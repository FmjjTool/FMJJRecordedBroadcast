"""Bounded HTTP client and media store for chat export adapters.

Security boundary: HTTPS only, explicit host allowlist, no redirects, TLS
verification on, per-response byte caps, total request/time budgets, and the
platform cookie is attached only to the platform API hosts.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

import httpx

from toolbox.chat_export_common import ChatExportError, check_host, ensure_within, image_stem

MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_MEDIA_BYTES = 40 * 1024 * 1024
MAX_REQUESTS = 6000
MAX_TOTAL_BYTES = 384 * 1024 * 1024
MAX_SECONDS = 25 * 60

_JSON_CONTENT_TYPES = ("application/json", "text/plain", "text/javascript")


class SafeHTTP:
    def __init__(self, cookie: str = "", *, hosts=(), suffixes=(), cookie_hosts=(),
                 should_stop=None, identity_check=None,
                 timeout: float = 25.0, max_requests: int = MAX_REQUESTS,
                 max_bytes: int = MAX_TOTAL_BYTES, max_seconds: int = MAX_SECONDS):
        if (type(cookie) is not str or len(cookie) > 32768
                or any(ord(c) < 32 or ord(c) > 126 for c in cookie)):
            raise ChatExportError("input")
        self.cookie = cookie
        self.hosts = tuple(hosts)
        self.suffixes = tuple(suffixes)
        self.cookie_hosts = {host.lower() for host in cookie_hosts}
        self.should_stop = should_stop
        self.identity_check = identity_check
        self.timeout = httpx.Timeout(timeout, connect=10.0)
        self.max_requests = max_requests
        self.max_bytes = max_bytes
        self.deadline = time.monotonic() + max_seconds
        self.requests = 0
        self.received = 0
        self.client = httpx.Client(follow_redirects=False, verify=True, timeout=self.timeout,
                                   trust_env=False,
                                   headers={"Accept-Encoding": "identity"})

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.cookie = ""
        self.client.close()

    def check(self):
        if self.should_stop and self.should_stop():
            raise ChatExportError("cancelled")
        if time.monotonic() >= self.deadline:
            raise ChatExportError("limit", detail="操作超过单轮时限")
        if self.identity_check:
            try:
                same = bool(self.identity_check())
            except Exception:
                same = False
            if not same:
                raise ChatExportError("identity")

    def validate_url(self, url: str) -> str:
        host = check_host(url, hosts=self.hosts, suffixes=self.suffixes)
        return host

    def _headers(self, host: str, headers: dict | None, *, json_request: bool):
        result = {
            "Accept-Encoding": "identity",
            "Accept": "application/json, text/plain, */*" if json_request else "*/*",
        }
        if headers:
            for key, value in headers.items():
                if key.lower() in {"cookie", "host", "content-length", "connection"}:
                    continue
                result[str(key)] = str(value)
        if self.cookie and host in self.cookie_hosts:
            result["Cookie"] = self.cookie
        return result

    def _request(self, url: str, *, params=None, headers=None, stream: bool = False,
                 method: str = "GET", content: bytes | None = None):
        if method not in ("GET", "POST") or (content is not None and
                (type(content) is not bytes or len(content) > 1024 * 1024)):
            raise ChatExportError("input")
        self.check()
        host = self.validate_url(url)
        if self.requests >= self.max_requests:
            raise ChatExportError("limit", detail="请求次数已达上限")
        self.requests += 1
        self.client.cookies.clear()
        request_headers = self._headers(host, headers, json_request=not stream)
        try:
            request = self.client.build_request(method, url, params=params,
                                                headers=request_headers, content=content)
            response = self.client.send(request, stream=stream)
        except httpx.TimeoutException:
            raise ChatExportError("network", detail="请求超时") from None
        except httpx.HTTPError as exc:
            raise ChatExportError("network", detail=f"连接失败（{type(exc).__name__}）") from None
        if 300 <= response.status_code < 400:
            response.close()
            raise ChatExportError("blocked", detail="请求被重定向，已停止")
        if response.status_code in (401, 403):
            response.close()
            raise ChatExportError("auth")
        if response.status_code == 429:
            response.close()
            raise ChatExportError("rate")
        if response.status_code in (412, 418, 451):
            response.close()
            raise ChatExportError("blocked")
        if response.status_code >= 500:
            response.close()
            raise ChatExportError("network", detail=f"服务返回 {response.status_code}")
        if response.status_code != 200:
            response.close()
            raise ChatExportError("parse", detail=f"服务返回 {response.status_code}")
        return response

    def post_bytes(self, url: str, content: bytes, *, headers=None,
                   content_types=("application/x-protobuf", "application/octet-stream"),
                   max_bytes: int = MAX_JSON_BYTES) -> bytes:
        """Bounded binary/form POST with the same host, identity and TLS boundary."""
        response = self._request(url, method="POST", content=content, headers=headers, stream=True)
        try:
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type not in content_types:
                raise ChatExportError("parse")
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise ChatExportError("limit")
            chunks, size = [], 0
            for chunk in response.iter_bytes(64 * 1024):
                self.check()
                size += len(chunk)
                self.received += len(chunk)
                if size > max_bytes or self.received > self.max_bytes:
                    raise ChatExportError("limit")
                chunks.append(chunk)
            self.check()
            return b"".join(chunks)
        except httpx.HTTPError as exc:
            raise ChatExportError("network", detail=f"读取响应失败（{type(exc).__name__}）") from None
        finally:
            response.close()

    def get_json(self, url: str, *, params=None, headers=None, stage: str = "", max_bytes: int = MAX_JSON_BYTES):
        response = self._request(url, params=params, headers=headers, stream=True)
        try:
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type and not any(t in content_type for t in _JSON_CONTENT_TYPES):
                raise ChatExportError("parse", stage=stage)
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise ChatExportError("limit", stage=stage)
            chunks = []
            size = 0
            for chunk in response.iter_bytes(64 * 1024):
                self.check()
                size += len(chunk)
                self.received += len(chunk)
                if size > max_bytes or self.received > self.max_bytes:
                    raise ChatExportError("limit", stage=stage)
                chunks.append(chunk)
            body = b"".join(chunks)
        except ChatExportError:
            raise
        except httpx.HTTPError as exc:
            raise ChatExportError("network", detail=f"读取响应失败（{type(exc).__name__}）") from None
        finally:
            response.close()
        try:
            value = json.loads(body.decode("utf-8-sig"))
        except (ValueError, UnicodeError):
            raise ChatExportError("parse", stage=stage) from None
        return value

    def download(self, url: str, target: Path, *, base_dir: Path, max_bytes: int = MAX_MEDIA_BYTES,
                 headers=None, timeout: float = 45.0) -> bool:
        """Download one media file atomically; caller has already selected target path."""
        target = ensure_within(base_dir, target)
        if target.exists():
            return True
        response = self._request(url, headers=headers, stream=True)
        temporary = None
        try:
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type and (content_type.startswith("text/") or "json" in content_type
                                 or "xml" in content_type or "svg" in content_type):
                raise ChatExportError("parse", detail="媒体响应不是有效文件")
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise ChatExportError("limit")
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix="." + target.name + "-", suffix=".tmp", dir=target.parent)
            size = 0
            with os.fdopen(fd, "wb") as stream:
                for chunk in response.iter_bytes(64 * 1024):
                    self.check()
                    size += len(chunk)
                    self.received += len(chunk)
                    if size > max_bytes or self.received > self.max_bytes:
                        raise ChatExportError("limit")
                    stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            if size == 0:
                raise ChatExportError("parse", detail="媒体文件为空")
            os.replace(temporary, target)
            temporary = None
            return True
        except ChatExportError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise ChatExportError("network", detail=f"下载失败（{type(exc).__name__}）") from None
        finally:
            response.close()
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass



_IMAGE_EXT_BY_TYPE = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/heic": "heic",
    "image/heif": "heif",
}

_AUDIO_EXT_BY_TYPE = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/aac": "aac",
    "audio/amr": "amr",
    "audio/ogg": "ogg",
}


def _extension_for(content_type: str, fallback: str) -> str:
    content_type = (content_type or "").split(";", 1)[0].strip().lower()
    return _IMAGE_EXT_BY_TYPE.get(content_type) or _AUDIO_EXT_BY_TYPE.get(content_type) or fallback




class MediaStore:
    """Download media beneath one export directory; failed items keep their remote URL."""

    def __init__(self, http: SafeHTTP, out_dir: Path, *, headers: dict | None = None, warn=None):
        self.http = http
        self.out_dir = Path(out_dir)
        self.headers = headers or {}
        self.warn = warn
        self.cache: dict[str, str] = {}

    def existing(self, stem: str, extensions: tuple[str, ...]) -> str:
        for ext in extensions:
            relative = f"{stem}.{ext}"
            if (self.out_dir / relative).is_file():
                return relative
        return ""

    def _download_with_exts(self, url: str, stem: str, extensions: tuple[str, ...], *,
                            timeout: float = 45.0) -> str:
        if not url or not isinstance(url, str):
            return ""
        if url.startswith("//"):
            url = "https:" + url
        if not url.startswith(("http://", "https://")):
            return ""
        cache_key = url
        if cache_key in self.cache:
            return self.cache[cache_key]
        existing = self.existing(stem, extensions)
        if existing:
            self.cache[cache_key] = existing
            return existing
        try:
            self.http.check()
            self.http.validate_url(url)
            content_type = ""
            # Single streaming request: inspect headers, then choose the final extension.
            response = self.http._request(url, headers=self.headers, stream=True)
            temp_path = None
            try:
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if content_type and (content_type.startswith("text/") or "json" in content_type
                                     or "xml" in content_type or "svg" in content_type):
                    return ""
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > MAX_MEDIA_BYTES:
                    raise ChatExportError("limit")
                ext = _extension_for(content_type, extensions[0])
                target = ensure_within(self.out_dir, self.out_dir / f"{stem}.{ext}")
                if target.exists():
                    result = f"{stem}.{ext}"
                    self.cache[cache_key] = result
                    return result
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, temp_name = tempfile.mkstemp(prefix="." + target.name + "-", suffix=".tmp", dir=target.parent)
                temp_path = Path(temp_name)
                size = 0
                with os.fdopen(fd, "wb") as stream:
                    for chunk in response.iter_bytes(64 * 1024):
                        self.http.check()
                        size += len(chunk)
                        self.http.received += len(chunk)
                        if size > MAX_MEDIA_BYTES or self.http.received > self.http.max_bytes:
                            raise ChatExportError("limit")
                        stream.write(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
                if size == 0:
                    return ""
                os.replace(temp_path, target)
                temp_path = None
                result = f"{stem}.{ext}"
                self.cache[cache_key] = result
                return result
            finally:
                response.close()
                if temp_path is not None and temp_path.exists():
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass
        except ChatExportError as exc:
            if exc.code in ("cancelled", "identity", "limit", "auth"):
                raise
            if self.warn:
                self.warn(f"媒体下载失败，保留在线链接（{exc.public_message()}）")
            return ""
        except Exception:
            if self.warn:
                self.warn("媒体下载失败，保留在线链接")
            return ""

    def download(self, url: str, stem: str, extensions=("jpg", "png", "gif", "webp"), *,
                 timeout: float = 45.0) -> str:
        return self._download_with_exts(url, stem, tuple(extensions), timeout=timeout)

    def image(self, url: str, folder: str = "images") -> str:
        if not url:
            return ""
        return self.download(url, f"{folder}/{image_stem(url)}")


def cookie_pairs(cookie: str) -> list[tuple[str, str]]:
    if type(cookie) is not str or len(cookie) > 32768 or any(ord(c) < 32 or ord(c) > 126 for c in cookie):
        raise ChatExportError("input")
    pairs = []
    for part in cookie.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if not name or any(ch in name for ch in " \t\r\n=\"',;"):
            continue
        pairs.append((name, value))
    return pairs
