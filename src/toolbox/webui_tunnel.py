"""WebUI 公网隧道管理（L3）：客户端检测与隧道启停。

- Cloudflare 快速隧道：临时 HTTPS 公网地址，无需账号（子进程）。
- Tailscale：私有网络；`tailscale up` 为一次性命令（可能需要浏览器登录），
  停止只清除本软件显示状态，不执行 `tailscale down`，避免影响用户的系统
  级 Tailscale 连接。
- frp：读取用户配置的 frpc 配置文件启动子进程；公网地址由用户在 frp
  服务器侧配置。

只停本模块启动的进程；不写 config 以外的数据目录。
"""

from __future__ import annotations

import ipaddress
import json
import os
import shutil
import subprocess
import threading

from toolbox.config_manager import get_app_root, load_convert_config, save_convert_config
from toolbox.subprocess_guard import ProcessError, run as run_guarded

TUNNELS = {
    "cloudflare": {"name": "Cloudflare 快速隧道", "exe": "cloudflared",
                   "note": "临时公网 HTTPS 地址，无需账号"},
    "tailscale": {"name": "Tailscale", "exe": "tailscale",
                  "note": "设备组私有网络，需要登录；WebUI 需允许局域网"},
    "frp": {"name": "frp", "exe": "frpc",
            "note": "自建服务器中转，需要 frpc 配置文件"},
}
_PUBLIC_TUNNEL_ERROR = (
    "公网隧道缺少可验证的 HTTPS 强制策略，已拒绝启动；请使用原生 TLS 入口")
_TAILSCALE_ENV_NAMES = frozenset({
    "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PROGRAMDATA", "LOCALAPPDATA",
})


class WebUITunnel:
    def __init__(self):
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._mode = ""
        self._public_url = ""
        self._last_error = ""

    def detect(self) -> dict:
        return {key: _find_exe(item["exe"]) for key, item in TUNNELS.items()}

    def config(self) -> dict:
        cfg = load_convert_config()
        mode = str(cfg.get("webui_tunnel") or "none")
        if mode not in TUNNELS:
            mode = "none"
        return {"mode": mode,
                "frp_config": str(cfg.get("webui_tunnel_frp_config") or ""),
                "frp_public_url": str(
                    cfg.get("webui_tunnel_frp_public_url") or "")}

    def save_config(self, mode: str | None = None,
                    frp_config: str | None = None,
                    frp_public_url: str | None = None) -> dict:
        cfg = load_convert_config()
        if mode is not None:
            cfg["webui_tunnel"] = str(mode)
        if frp_config is not None:
            cfg["webui_tunnel_frp_config"] = str(frp_config)
        if frp_public_url is not None:
            cfg["webui_tunnel_frp_public_url"] = str(frp_public_url)
        save_convert_config(cfg)
        return self.config()

    def status(self) -> dict:
        self._refresh_proc()
        mode = self._mode
        running = self._proc is not None
        if mode == "tailscale":
            running = _tailscale_running(_find_exe("tailscale"))
        return {"running": bool(running), "mode": mode,
                "public_url": self._public_url,
                "clients": self.detect(),
                "error": self._last_error}

    def start(self, mode: str, local_port: int) -> dict:
        if mode in ("cloudflare", "frp"):
            # A displayed https:// URL and untrusted forwarding headers cannot
            # prove that the edge refuses HTTP before receiving credentials.
            # Do not spawn a public relay until that policy can be enforced.
            raise ValueError(_PUBLIC_TUNNEL_ERROR)
        with self._lock:
            current = self.status()
            if current["running"]:
                return current
            if mode == "cloudflare":
                return self._start_cloudflare(local_port)
            if mode == "tailscale":
                return self._start_tailscale(local_port)
            if mode == "frp":
                return self._start_frp(local_port)
            raise ValueError("未知的隧道类型")

    def stop(self) -> dict:
        with self._lock:
            if self._mode == "tailscale":
                self._mode = ""
                self._public_url = ""
                self._last_error = ""
                return {"stopped": False,
                        "message": "Tailscale 为系统服务，未执行关闭；"
                                   "如需断开请在系统中操作"}
            proc = self._proc
            if proc is None:
                return {"stopped": False, "message": "隧道未运行"}
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
            self._proc = None
            self._mode = ""
            self._public_url = ""
            self._last_error = ""
            return {"stopped": True}

    def _refresh_proc(self) -> None:
        if self._proc is not None and self._proc.poll() is not None:
            self._last_error = (
                f"隧道进程已退出（代码 {self._proc.returncode}），"
                "详见 logs/webui_tunnel.log")
            self._proc = None
            self._public_url = ""

    def _start_cloudflare(self, local_port: int) -> dict:
        # Keep the denial at the execution method as well as the public entry.
        raise ValueError(_PUBLIC_TUNNEL_ERROR)

    def _start_tailscale(self, local_port: int) -> dict:
        _validate_port(local_port)
        exe = _find_exe("tailscale")
        if not exe:
            raise ValueError("未检测到 Tailscale，请先在全局设置安装")
        try:
            run_guarded(
                [exe, "up"], timeout=60, text=True, errors="strict",
                env=_tailscale_env(), check=True, max_output_bytes=64 * 1024)
        except (ProcessError, OSError, UnicodeError):
            self._last_error = "Tailscale 启动未完成，请检查系统客户端状态后重试"
            raise RuntimeError(self._last_error) from None
        self._mode = "tailscale"
        self._last_error = ""
        ip = _tailscale_ip(exe)
        self._public_url = f"http://{ip}:{local_port}" if ip else ""
        return self.status()

    def _start_frp(self, local_port: int) -> dict:
        raise ValueError(_PUBLIC_TUNNEL_ERROR)


def _validate_port(port: int) -> None:
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("WebUI 端口无效")


def _find_exe(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    root = get_app_root()
    for folder in (root, root / "bin", root / "tools"):
        candidate = folder / (name + ".exe" if os.name == "nt" else name)
        if candidate.is_file():
            return str(candidate)
    return ""


def _tailscale_running(exe: str) -> bool:
    if not exe:
        return False
    try:
        result = run_guarded(
            [exe, "status", "--json"], timeout=10, text=True, errors="strict",
            env=_tailscale_env(), check=True, max_output_bytes=1024 * 1024)
        payload = json.loads(result.stdout or "{}")
        return (isinstance(payload, dict)
                and type(payload.get("BackendState")) is str
                and payload["BackendState"] == "Running")
    except (ProcessError, OSError, UnicodeError, ValueError, TypeError, RecursionError):
        return False


def _tailscale_ip(exe: str) -> str:
    if not exe:
        return ""
    try:
        result = run_guarded(
            [exe, "ip", "-4"], timeout=10, text=True, errors="strict",
            env=_tailscale_env(), check=True, max_output_bytes=4096)
        if type(result.stdout) is not str:
            return ""
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if len(lines) != 1:
            return ""
        address = ipaddress.IPv4Address(lines[0])
        if address not in ipaddress.IPv4Network("100.64.0.0/10"):
            return ""
        if (address.is_loopback or address.is_unspecified or address.is_multicast
                or address.is_link_local or address.is_reserved):
            return ""
        return address.compressed
    except (ProcessError, OSError, UnicodeError, ValueError, TypeError):
        return ""
    return ""


def _tailscale_env() -> dict[str, str]:
    """Do not give an optional system client the host's arbitrary secrets."""
    return {key: value for key, value in os.environ.items()
            if key.upper() in _TAILSCALE_ENV_NAMES}


_tunnel: WebUITunnel | None = None


def get_tunnel() -> WebUITunnel:
    global _tunnel
    if _tunnel is None:
        _tunnel = WebUITunnel()
    return _tunnel
