"""微信开发者工具启动适配：经官方本地 HTTP 服务打开工程，不执行命令行包装。

Windows 官方 CLI 入口是 `<安装路径>/cli.bat`（批处理包装 Electron 主程序），
并非独立可执行文件；直接执行批处理会引入可被任意改写的命令内容。这里改用
工具自带的本地 HTTP 服务（设置 → 安全设置 → 服务端口）：只向 127.0.0.1 发起
一次带 URL 编码工程路径的 GET 请求，不启动外部进程、不上传代码、不触碰登录态。

端口记录在 `User Data/<安装哈希>/Default/.ide`（早期版本为 `User Data/Default/.ide`），
文件为空表示工具未运行或未开启服务端口。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.parse import quote

import httpx

_PORT_MIN = 1024
_PORT_MAX = 65535
_HTTP_TIMEOUT = 6.0
_CONNECT_TIMEOUT = 2.0
_MAX_BODY_BYTES = 64 * 1024
_NOT_RUNNING = (
    "微信开发者工具的本地服务不可用：请先打开开发者工具，并在"
    "「设置 → 安全设置」开启服务端口后重试；也可在工具中手动导入工程。")


class DevToolsError(RuntimeError):
    """微信开发者工具未就绪或本地工程无法打开。"""


def _user_data_roots() -> list[Path]:
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        return []
    root = Path(base)
    return [root / "微信开发者工具" / "User Data",
            root / "微信web开发者工具" / "User Data"]


def _port_files() -> list[Path]:
    """只在已知用户数据目录下按固定层级找 `.ide`，不递归遍历。"""
    files: list[Path] = []
    for root in _user_data_roots():
        files.append(root / "Default" / ".ide")
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_dir():
                files.append(child / "Default" / ".ide")
    return files


def _service_port() -> int | None:
    for path in _port_files():
        try:
            raw = path.read_text(encoding="utf-8", errors="strict").strip()
        except (OSError, UnicodeError):
            continue
        if not re.fullmatch(r"[0-9]{1,5}", raw):
            continue
        value = int(raw)
        if _PORT_MIN <= value <= _PORT_MAX:
            return value
    return None


def _http_get(url: str) -> tuple[int, str]:
    with httpx.Client(
            trust_env=False,  # 本地服务不走系统代理
            timeout=httpx.Timeout(_HTTP_TIMEOUT, connect=_CONNECT_TIMEOUT),
            follow_redirects=False) as client:
        response = client.get(url, headers={"Accept": "application/json"})
    body = response.content[:_MAX_BODY_BYTES] if response.content else b""
    return response.status_code, body.decode("utf-8", "replace")


def _accepted(body: str) -> bool:
    """部分版本返回纯文本，返回 JSON 时以 code == 0 为成功。"""
    try:
        data = json.loads(body)
    except ValueError:
        return True
    if isinstance(data, dict) and isinstance(data.get("code"), int):
        return data["code"] == 0
    return True


def _request(project: Path, port: int, transport, endpoints, *, action: str) -> str:
    base = f"http://127.0.0.1:{int(port)}"
    encoded = quote(str(project), safe="")
    for path, field in endpoints:
        url = f"{base}{path}?{field}={encoded}"
        try:
            status, body = transport(url)
        except DevToolsError:
            raise
        except Exception:
            raise DevToolsError(_NOT_RUNNING) from None
        if status == 200:
            if not _accepted(body):
                raise DevToolsError(
                    f"开发者工具未能{action}，请检查服务端口与工程路径后重试。")
            return url
        if status != 404:
            break
    raise DevToolsError(
        f"开发者工具未能{action}（本地服务拒绝请求），请手动处理。")


_OPEN_ENDPOINTS = (("/v2/open", "project"), ("/open", "projectpath"))
_CLOSE_ENDPOINTS = (("/v2/close", "project"), ("/close", "projectpath"))


def _checked_project(project_dir) -> Path:
    try:
        project = Path(project_dir).expanduser().resolve()
    except (OSError, ValueError, TypeError):
        raise DevToolsError("小程序工程路径无效，请先更新「微信小程序主程序」仓库。") from None
    config_path = project / "project.config.json"
    if not project.is_dir() or not config_path.is_file():
        raise DevToolsError(
            "小程序工程尚未同步到资料站目录，请先更新「微信小程序主程序」仓库。")
    try:
        with config_path.open("r", encoding="utf-8-sig") as source:
            payload = source.read(1024 * 1024 + 1)
        if len(payload) > 1024 * 1024:
            raise ValueError
        project_config = json.loads(payload)
    except (OSError, ValueError):
        raise DevToolsError("小程序工程配置无法读取，请检查本地项目文件后重试。") from None
    if not isinstance(project_config, dict) or project_config.get("compileType") != "miniprogram":
        raise DevToolsError("所选目录不是有效的微信小程序工程。")
    return project


def service_port() -> int | None:
    """当前可用的开发者工具本地服务端口；None 表示未运行或未开启服务端口。"""
    return _service_port()


def open_project(project_dir: str | Path, *, port: int | None = None,
                 transport=None) -> str:
    """请微信开发者工具打开已同步的小程序工程。

    只打开本地工程，不构建发布包、不上传代码，也不操作账户登录状态。
    """
    project = _checked_project(project_dir)
    chosen = _service_port() if port is None else int(port)
    if chosen is None:
        raise DevToolsError(_NOT_RUNNING)
    _request(project, chosen, transport or _http_get, _OPEN_ENDPOINTS, action="打开工程")
    return "已请求微信开发者工具打开小程序工程（未上传或发布）"


def close_project(project_dir: str | Path, *, port: int | None = None,
                  transport=None) -> str:
    """请开发者工具关闭该工程窗口。

    只关闭项目窗口，不退出工具进程、不改工程文件；工具已关闭时由调用方按
    「不是失败」处理。
    """
    project = _checked_project(project_dir)
    chosen = _service_port() if port is None else int(port)
    if chosen is None:
        raise DevToolsError(_NOT_RUNNING)
    _request(project, chosen, transport or _http_get, _CLOSE_ENDPOINTS, action="关闭工程窗口")
    return "已请求微信开发者工具关闭该小程序工程窗口（工具本身未退出）"
