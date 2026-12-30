"""本机 SnowLuma OneBot HTTP 接口：生成 QQ 群资料分享链接。

- 只调用 SnowLuma 的 ``get_group_share_link``，参数 ``need_short_url=false``，
  取完整的 ``qun.qq.com/universal-share/share`` 群资料分享链接。
- 只读 SnowLuma 自己 ``config/onebot_*.json`` 中仅监听本机回环地址的
  ``httpServers`` 配置；访问令牌只在本次 HTTP 请求的内存中使用，不写日志、
  不进入异常消息，也不保存到本软件配置。
- 返回的链接必须通过 ``platforms.fan_groups.qq_share_url`` 的严格校验且群号
  与请求一致，否则拒绝返回。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import requests

_MAX_RESPONSE = 64 * 1024
_MAX_CONFIG = 256 * 1024
_TIMEOUT = (3.05, 25.0)
_GROUP_NO = re.compile(r"^[0-9]{5,12}$")
_SAFE_PATH = re.compile(r"^/[A-Za-z0-9._~\-/]*$")
_HOST_ALIASES = {
    "127.0.0.1": "127.0.0.1",
    "localhost": "127.0.0.1",
    "0.0.0.0": "127.0.0.1",
    "::1": "[::1]",
    "::": "[::1]",
}


class SnowLumaError(ValueError):
    """SnowLuma 调用失败；消息面向用户且不含令牌或分享链接。"""


class SnowLumaUnavailable(SnowLumaError):
    """服务未找到、未启动、鉴权失败或 QQ 未连接，整批应停止。"""


class SnowLumaGroupError(SnowLumaError):
    """SnowLuma 已响应但该群没有生成可用分享链接。"""


def _load_config(path: Path) -> dict | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as stream:
            raw = stream.read(_MAX_CONFIG + 1)
        if len(raw) > _MAX_CONFIG:
            return None
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _normalize_path(value) -> str | None:
    if value is None:
        return "/"
    if type(value) is not str or not 1 <= len(value) <= 200:
        return None
    if not _SAFE_PATH.fullmatch(value) or "//" in value or ".." in value.split("/"):
        return None
    if any(part in (".", "..") for part in value.split("/")):
        return None
    return value


def _http_servers(root: Path) -> list[tuple[str, str]]:
    """从 SnowLuma 配置中取出可用的本机 OneBot HTTP 适配器 (base_url, token)。"""
    config_dir = Path(root) / "config"
    try:
        files = sorted(config_dir.glob("onebot_*.json"), key=lambda item: item.name.lower())[:32]
    except OSError:
        return []
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for path in files:
        data = _load_config(path)
        if not data:
            continue
        networks = data.get("networks")
        if not isinstance(networks, dict):
            continue
        servers = networks.get("httpServers")
        if not isinstance(servers, list):
            continue
        for item in servers[:16]:
            if not isinstance(item, dict):
                continue
            host = item.get("host")
            port = item.get("port")
            token = item.get("accessToken")
            connect_host = _HOST_ALIASES.get(host.lower()) if type(host) is str else None
            if connect_host is None:
                continue
            if type(port) is not int or isinstance(port, bool) or not 1 <= port <= 65535:
                continue
            if (type(token) is not str or not 8 <= len(token) <= 512
                    or any(ord(ch) <= 32 or ord(ch) == 127 for ch in token)):
                continue
            path_value = _normalize_path(item.get("path"))
            if path_value is None:
                continue
            base = f"http://{connect_host}:{port}{path_value}"
            try:
                parsed = urlsplit(base)
                if parsed.hostname not in ("127.0.0.1", "::1"):
                    continue
            except ValueError:
                continue
            key = (base, token)
            if key in seen:
                continue
            seen.add(key)
            out.append(key)
    return out


def _parse_response(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise SnowLumaUnavailable("SnowLuma 返回的内容无法解析") from None
    if not isinstance(data, dict):
        raise SnowLumaUnavailable("SnowLuma 返回的内容格式无效")
    return data


def _call(base: str, token: str, group_no: str, timeout) -> str:
    payload = {
        "action": "get_group_share_link",
        "params": {"group_id": int(group_no), "need_short_url": False},
    }
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.post(base, json=payload, headers=headers, timeout=timeout,
                              allow_redirects=False, stream=True) as response:
                status = response.status_code
                if status in (401, 403):
                    raise SnowLumaUnavailable(
                        "SnowLuma 接口鉴权失败：OneBot 访问令牌与当前配置不一致，请核对 SnowLuma 配置")
                if status >= 300 and status < 400:
                    raise SnowLumaUnavailable("SnowLuma 接口返回了重定向，已拒绝跟随")
                if status != 200:
                    raise SnowLumaUnavailable(f"SnowLuma 接口返回 HTTP {status}")
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if content_type != "application/json":
                    raise SnowLumaUnavailable("SnowLuma 接口返回的内容类型无效")
                chunks: list[bytes] = []
                size = 0
                for chunk in response.iter_content(4096):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > _MAX_RESPONSE:
                        raise SnowLumaUnavailable("SnowLuma 返回内容超过大小限制")
                    chunks.append(chunk)
                raw = b"".join(chunks)
    except SnowLumaError:
        raise
    except requests.Timeout:
        raise SnowLumaUnavailable("调用 SnowLuma 超时，请检查 SnowLuma 是否正常运行并已连接 QQ") from None
    except requests.ConnectionError:
        raise SnowLumaUnavailable(
            "未能连接本机 SnowLuma 的 OneBot HTTP 服务，请确认 SnowLuma 已启动并启用 HTTP 服务") from None
    except requests.RequestException:
        raise SnowLumaUnavailable("调用本机 SnowLuma 接口失败") from None

    data = _parse_response(raw)
    if data.get("status") != "ok" or data.get("retcode") != 0:
        wording = str(data.get("wording") or "").lower()
        if any(key in wording for key in (
                "not connected", "offline", "not logged", "logged out",
                "未连接", "离线", "未登录", "登录已失效")):
            raise SnowLumaUnavailable("SnowLuma 当前未连接 QQ 账号，请先在 SnowLuma 中登录并连接 QQ")
        raise SnowLumaGroupError("SnowLuma 未能为该群生成分享链接（当前 QQ 账号可能未加入该群或无权查看）")
    payload_data = data.get("data")
    url = payload_data.get("url") if isinstance(payload_data, dict) else None
    if type(url) is not str or not 0 < len(url) <= 8192:
        raise SnowLumaGroupError("SnowLuma 返回的分享链接为空或格式无效")
    return url


def http_adapter_count(root: Path | str) -> int:
    """测试/诊断用：可用的本机 OneBot HTTP 适配器数量（不发起请求）。"""
    return len(_http_servers(Path(root)))


def get_group_share_link(group_no: str, *, root: Path | str,
                         timeout=_TIMEOUT) -> str:
    """调用 SnowLuma 为 ``group_no`` 生成完整群资料分享链接并严格校验。"""
    from platforms import fan_groups as fg

    if type(group_no) is not str or not _GROUP_NO.fullmatch(group_no):
        raise ValueError("请输入 5–12 位 QQ 群号")
    servers = _http_servers(Path(root))
    if not servers:
        raise SnowLumaUnavailable(
            "SnowLuma 未配置可用的 OneBot HTTP 服务（需要仅监听本机的 HTTP 适配器与访问令牌）")
    group_errors: list[SnowLumaError] = []
    unavailable: SnowLumaUnavailable | None = None
    for base, token in servers[:8]:
        try:
            url = _call(base, token, group_no, timeout)
        except SnowLumaUnavailable as exc:
            unavailable = exc
            continue
        except SnowLumaGroupError as exc:
            group_errors.append(exc)
            continue
        try:
            normalized = fg.qq_share_url(url)
            if fg.extract_qq_group_no(normalized) != group_no:
                raise ValueError
        except ValueError:
            group_errors.append(SnowLumaGroupError(
                "SnowLuma 返回的分享链接校验失败（群号不符或链接格式无效），已拒绝使用"))
            continue
        return normalized
    if group_errors and unavailable is None:
        raise group_errors[0]
    if group_errors:
        raise group_errors[0]
    raise unavailable or SnowLumaUnavailable("SnowLuma 未能生成分享链接")
