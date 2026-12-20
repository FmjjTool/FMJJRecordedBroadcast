# -*- coding: utf-8 -*-
"""CCTV 投屏取流服务：按需启动本地 worker，返回本机回环 HLS 地址。

安全边界：
- 只启动本包内固定文件，启动前校验 vendor/ysp-live.py 的 SHA-256；
- 子进程参数固定、无 shell、stdin 管道保活、stdout 有界读取、stderr 丢弃；
- 仅监听 127.0.0.1 随机端口，不读写用户 Cookie/账户数据；
- 设备状态写应用 config/cache/cctv_cast/，不进入下载目录或仓库。
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

_START_TIMEOUT = 25.0
_HEALTH_TIMEOUT = 30.0
_PLAYLIST_TIMEOUT = 25.0
_FAILURE_COOLDOWN = 5.0
_STREAM_PATH = re.compile(r"^/(?:cctv(?:[1-9]|1[0-7])|cctv5p)\.m3u8$")
_ALLOWED_SLUGS = frozenset(
    [f"cctv{i}" for i in range(1, 18)] + ["cctv5p"])


class CctvCastError(RuntimeError):
    """固定错误码，不携带上游地址、设备标识或原始异常文本。"""

    def __init__(self, code: str):
        self.code = code if code in {
            "input", "start", "timeout", "exited", "playlist", "cooldown"} else "start"
        super().__init__("CCTV 投屏取流不可用（%s）" % self.code)


def _http_get(url: str, timeout: float):
    import httpx
    with httpx.Client(trust_env=False, timeout=timeout, follow_redirects=False) as client:
        return client.get(url)


class CctvCastService:
    def __init__(self):
        self._lock = threading.RLock()
        self._proc = None
        self._reader = None
        self._port = 0
        self._ready = False
        self._last_failure = 0.0

    @staticmethod
    def _package_root() -> Path:
        return Path(__file__).resolve().parent

    @staticmethod
    def _data_dir() -> Path:
        from toolbox.config_manager import get_config_dir
        path = get_config_dir() / "cache" / "cctv_cast"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _verify_vendor(self) -> Path:
        root = self._package_root()
        meta = json.loads((root / "vendor" / "UPSTREAM.json").read_text(encoding="utf-8"))
        vendor = root / "vendor" / "ysp-live.py"
        digest = hashlib.sha256(vendor.read_bytes()).hexdigest()
        if not isinstance(meta, dict) or digest != meta.get("sha256"):
            raise CctvCastError("start")
        return vendor

    def _spawn(self):
        self._verify_vendor()
        root = self._package_root()
        data_dir = self._data_dir()
        flag = "--cctv-cast-worker"
        if getattr(sys, "frozen", False):
            argv = [sys.executable, flag, str(data_dir)]
        else:
            app_root = root.parents[2]
            main_py = app_root / "main.py"
            if not main_py.is_file():
                raise CctvCastError("start")
            argv = [sys.executable, "-B", str(main_py), flag, str(data_dir)]
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        startupinfo = None
        if os.name == "nt" and hasattr(subprocess, "STARTUPINFO"):
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
            startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        proc = subprocess.Popen(
            argv, cwd=str(root), env=env, shell=False,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            startupinfo=startupinfo,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        box: dict[str, int] = {}

        def drain():
            try:
                for line in proc.stdout:
                    text = line.strip()
                    if not text.startswith("{"):
                        continue
                    try:
                        obj = json.loads(text)
                    except ValueError:
                        continue
                    if obj.get("kind") == "listening" and obj.get("port"):
                        box["port"] = int(obj["port"])
            except Exception:  # noqa: BLE001 - 进程退出或管道关闭
                pass

        reader = threading.Thread(target=drain, name="cctv-cast-stdout", daemon=True)
        reader.start()
        deadline = time.monotonic() + _START_TIMEOUT
        while time.monotonic() < deadline:
            if box.get("port"):
                self._proc, self._reader, self._port = proc, reader, box["port"]
                self._ready = False
                return
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        self._stop_process(proc)
        raise CctvCastError("start")

    @staticmethod
    def _stop_process(proc):
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.wait(timeout=4)
        except Exception:  # noqa: BLE001
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:  # noqa: BLE001
            pass

    def _cleanup_locked(self):
        proc = self._proc
        self._proc = None
        self._reader = None
        self._port = 0
        self._ready = False
        self._stop_process(proc)

    def _ensure_ready_locked(self) -> str:
        if self._proc is not None and self._proc.poll() is not None:
            self._cleanup_locked()
        if self._proc is None:
            if time.monotonic() - self._last_failure < _FAILURE_COOLDOWN:
                raise CctvCastError("cooldown")
            try:
                self._spawn()
            except CctvCastError:
                self._last_failure = time.monotonic()
                raise
            except Exception:  # noqa: BLE001
                self._last_failure = time.monotonic()
                raise CctvCastError("start") from None
        base = "http://127.0.0.1:%d" % self._port
        if self._ready:
            return base
        deadline = time.monotonic() + _HEALTH_TIMEOUT
        while time.monotonic() < deadline:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                self._cleanup_locked()
                self._last_failure = time.monotonic()
                raise CctvCastError("exited")
            try:
                resp = _http_get(base + "/health", 2.0)
                if resp.status_code == 200 and '"ready":true' in resp.text.replace(" ", ""):
                    self._ready = True
                    return base
            except Exception:  # noqa: BLE001 - 启动中继续等待
                pass
            time.sleep(0.4)
        self._cleanup_locked()
        self._last_failure = time.monotonic()
        raise CctvCastError("timeout")

    def stream_url(self, slug: str) -> str:
        if slug not in _ALLOWED_SLUGS:
            raise CctvCastError("input")
        with self._lock:
            base = self._ensure_ready_locked()
        url = "%s/%s.m3u8" % (base, slug)
        try:
            resp = _http_get(url, _PLAYLIST_TIMEOUT)
        except Exception:  # noqa: BLE001
            raise CctvCastError("playlist") from None
        if resp.status_code != 200 or "#EXTM3U" not in resp.text:
            raise CctvCastError("playlist")
        return url

    def is_local_stream_url(self, url) -> bool:
        if not isinstance(url, str):
            return False
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return False
        with self._lock:
            current = self._port if self._proc is not None and self._proc.poll() is None else 0
        return bool(
            parts.scheme == "http" and parts.hostname == "127.0.0.1"
            and port == current and current > 0 and not parts.query and not parts.fragment
            and not parts.username and not parts.password
            and _STREAM_PATH.fullmatch(parts.path or ""))

    def close(self):
        with self._lock:
            self._cleanup_locked()


_SERVICE = CctvCastService()


def stream_url(slug: str) -> str:
    return _SERVICE.stream_url(slug)


def is_local_stream_url(url) -> bool:
    return _SERVICE.is_local_stream_url(url)


def close() -> None:
    _SERVICE.close()


atexit.register(close)
