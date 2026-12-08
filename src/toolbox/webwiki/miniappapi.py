"""本地资料站 · 微信小程序后端（FastAPI）的本机生命周期。

只在 127.0.0.1:8010 监听，端口与小程序前端 `utils/request.js` 的 LOCAL_URL 一致：
前端启动时探测这个端口，探不到就会静默回退线上接口，所以「本地后端是否真的在跑」
必须由本模块负责，而不是交给前端猜。

隔离边界：
- 数据库、上传目录、同步快照都放在仓库自己的 `data/` 下，不碰线上数据；
- 小程序凭证与腾讯文档凭证显式置空，本地预览不读取也不使用真实凭据；
- 每次启动生成一次性 JWT 密钥，不落盘、不复用线上密钥。
"""

from __future__ import annotations

import secrets
import socket
import subprocess
import threading
import time
from pathlib import Path

import httpx

from toolbox.subprocess_guard import ProcessError, run as run_guarded

from . import config


class MiniappApiError(RuntimeError):
    """小程序后端未安装、端口被占用或启停失败。"""


def runtime_env(root: Path) -> dict:
    """小程序后端的隔离运行环境：数据、上传、快照都落在仓库自己的 data/ 下。

    明确置空小程序与腾讯文档凭证：本地实例不读取、也不使用真实凭据。
    """
    data = config.miniapp_api_data_dir(root)
    env = config.child_env()
    env.update({
        "DATABASE_URL": f"sqlite:///{(data / 'wxapi.db').as_posix()}",
        "UPLOAD_DIR": str(data / "uploads"),
        "SYNC_DIR": str(data / "snapshot"),
        "PUBLIC_BASE": f"http://127.0.0.1:{config.MINIAPP_API_PORT}",
        "WX_APPID": "", "WX_SECRET": "",
        "TENCENT_CLIENT_ID": "", "TENCENT_CLIENT_SECRET": "",
        "TENCENT_ACCESS_TOKEN": "", "TENCENT_OPEN_ID": "",
        "GALLERY_SEARCH_ENGINE": "",
    })
    return env


def _health(timeout: float = 1.2) -> bool:
    """只认本机回环，且必须是本服务自己的 /api/health 结构。"""
    try:
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            resp = client.get(
                f"http://127.0.0.1:{config.MINIAPP_API_PORT}/api/health")
            if resp.status_code != 200:
                return False
            body = resp.json()
            return isinstance(body, dict) and body.get("ok") is True
    except Exception:  # noqa: BLE001 - 探测失败即视为未就绪
        return False


def _port_taken(port: int, timeout: float = 0.5) -> bool:
    """端口上是否有任何程序在监听（不区分是不是本服务）。"""
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


class MiniappApiService:
    """管理小程序后端子进程；不接管任何已有监听。"""

    def __init__(self, root: Path | None = None):
        self.root = Path(root or config.root_dir())
        self.port = config.MINIAPP_API_PORT
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._error = ""
        self._lifecycle_lock = threading.RLock()

    # ---------- 状态 ----------

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    @property
    def running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    @property
    def healthy(self) -> bool:
        return _health()

    def status(self) -> dict:
        running = self.running
        return {
            "running": running,
            "healthy": self.healthy if running else False,
            "url": self.url,
            "port": self.port,
            "root": str(self.root),
            "python_ready": config.miniapp_api_python(self.root).is_file(),
            "repo_ready": (config.miniapp_api_dir(self.root) / "app" / "main.py").is_file(),
        }

    def set_root(self, root: Path):
        with self._lifecycle_lock:
            if self.running:
                raise MiniappApiError("小程序后端运行中，请先停止服务再更换目录")
            self.root = Path(root)

    # ---------- 启动 / 停止 ----------

    def start(self, log=print) -> str:
        with self._lifecycle_lock:
            return self._start(log)

    def _start(self, log) -> str:
        if self.running:
            if self._error:
                raise MiniappApiError("小程序后端不可用，请先停止服务后重试")
            return self.url

        api = config.miniapp_api_dir(self.root)
        if not (api / "app" / "main.py").is_file():
            raise MiniappApiError(
                "小程序后端代码不存在：请先拉取「微信小程序后端」仓库")
        python = config.miniapp_api_python(self.root)
        if not python.is_file():
            raise MiniappApiError(
                "小程序后端依赖尚未安装：请先点「安装依赖」")
        if self._thread is not None:
            raise MiniappApiError("已有小程序后端任务尚未收尾，未重复启动")
        if _health():
            raise MiniappApiError(
                f"端口 {self.port} 上已有服务在响应，未接管也未复用；"
                "请先手动结束后再启动，或确认它就是要用的本地后端")
        if _port_taken(self.port):
            raise MiniappApiError(
                f"端口 {self.port} 已被其它程序占用，未接管；"
                "请先释放该端口再启动小程序后端")

        data = config.miniapp_api_data_dir(self.root)
        uploads = data / "uploads"
        snapshot = data / "snapshot"
        try:
            for path in (data, uploads, snapshot):
                path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise MiniappApiError(f"小程序后端数据目录不可写：{exc}") from exc

        env = runtime_env(self.root)
        # 一次性随机密钥：不落盘，重启后旧 token 自然失效
        env["JWT_SECRET"] = secrets.token_hex(32)
        env["JWT_EXPIRE_DAYS"] = "1"
        cmd = [str(python), "-m", "uvicorn", "app.main:app",
               "--host", "127.0.0.1", "--port", str(self.port)]
        log(f"启动小程序后端：127.0.0.1:{self.port}")
        self._stop.clear()
        self._error = ""

        def serve():
            try:
                result = run_guarded(cmd, cwd=api, env=env, timeout=86400,
                                     cancel=self._stop.is_set,
                                     stderr=subprocess.STDOUT,
                                     max_output_bytes=4 * 1024 * 1024)
                self._error = ("小程序后端已退出" if result.returncode == 0
                               else f"小程序后端执行失败（退出码 {result.returncode}）")
            except ProcessError as exc:
                if exc.reason != "cancelled" or not self._stop.is_set():
                    self._error = str(exc)
            except Exception:  # noqa: BLE001 - 后台线程不能抛给界面
                self._error = "小程序后端执行失败"

        worker = threading.Thread(target=serve, daemon=True)
        self._thread = worker
        try:
            worker.start()
            # 首次启动要建表、补字段、写默认档案，给足时间
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                if not worker.is_alive() or self._error:
                    raise MiniappApiError(self._error or "小程序后端启动失败")
                if _health():
                    log("小程序后端已就绪")
                    return self.url
                if self._stop.wait(0.15):
                    raise MiniappApiError("小程序后端启动已取消")
            raise MiniappApiError("小程序后端启动超时（90 秒）")
        except Exception:
            self._stop_backend(log)
            raise

    def stop(self, log=print):
        with self._lifecycle_lock:
            self._stop_backend(log)

    def _stop_backend(self, log):
        worker = self._thread
        if worker is None:
            return
        self._stop.set()
        if worker.ident is not None:
            worker.join(timeout=15)
        if worker.is_alive():
            raise MiniappApiError("小程序后端尚未完成收尾，请稍后重试")
        self._thread = None
        log("小程序后端已停止" if not self._error else "小程序后端已结束，请检查服务状态")
