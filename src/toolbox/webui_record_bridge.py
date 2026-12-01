"""WebUI 侧录制控制桥客户端（L3）：读取桌面桥信息并调用本机通道。

桥信息由桌面程序写在 `logs/webui_desktop_bridge.json` v4（随机端口 +
绑定版本/端口/进程的当前 Windows 用户 DPAPI 密文，仅读当前会话）。使用 `http.client` 直连
127.0.0.1，避免 urllib 代理/环境差异；
浏览器不直接接触桥令牌。
"""

from __future__ import annotations

import http.client
import io
import json
import math
import os
import re
import stat
import time
from pathlib import Path

from toolbox.config_manager import get_app_root
from toolbox.live_record_bridge_contract import (DEADLINE_HEADER, DESCRIPTOR_VERSION,
                                                MAX_CALL_TIMEOUT, public_action,
                                                public_status, unseal_token)

BRIDGE_FILE = "webui_desktop_bridge.json"
ACTIONS = ("start_record", "stop_record", "start_monitor", "stop_monitor",
           "add_anchor", "import_anchors")
_MAX_INFO_BYTES = 4096
_MAX_BODY = 256 * 1024
_MAX_RESPONSE = 2 * 1024 * 1024
_MAX_DEPTH = 32
_MAX_REQUEST_NODES = 10000
_MAX_RESPONSE_NODES = 50000
_UNAVAILABLE = "桌面控制通道不可用，请检查桌面状态"
_ACTION_FAILED = "桌面控制通道请求未完成；操作可能已执行，请先核对状态"


def _json_payload(value, limit: int, max_nodes: int) -> tuple[dict, bytes]:
    """Copy exact JSON values within structural and pre-encoding budgets."""
    remaining = [max_nodes, limit]
    active = set()

    def visit(item, depth):
        remaining[0] -= 1
        if depth > _MAX_DEPTH or remaining[0] < 0:
            raise ValueError("invalid bridge data")
        kind = type(item)
        if kind is str:
            if len(item) > remaining[1]:
                raise ValueError("invalid bridge data")
            size = len(item.encode("utf-8"))
            result = item
        elif item is None or kind is bool:
            size, result = (5 if item is False else 4), item
        elif kind is int:
            if item.bit_length() > 4096:
                raise ValueError("invalid bridge data")
            size, result = len(str(item)), item
        elif kind is float:
            if not math.isfinite(item):
                raise ValueError("invalid bridge data")
            size, result = len(str(item)), item
        elif kind is dict or kind is list:
            identity = id(item)
            minimum = len(item) * (2 if kind is dict else 1)
            if identity in active or minimum > remaining[0]:
                raise ValueError("invalid bridge data")
            remaining[1] -= 2
            if remaining[1] < 0:
                raise ValueError("invalid bridge data")
            active.add(identity)
            try:
                if kind is list:
                    return [visit(child, depth + 1) for child in item]
                result = {}
                for key, child in item.items():
                    if type(key) is not str:
                        raise ValueError("invalid bridge data")
                    result[visit(key, depth + 1)] = visit(child, depth + 1)
                return result
            finally:
                active.remove(identity)
        else:
            raise ValueError("invalid bridge data")
        remaining[1] -= size
        if remaining[1] < 0:
            raise ValueError("invalid bridge data")
        return result

    if type(value) is not dict:
        raise ValueError("invalid bridge data")
    copied = visit(value, 1)
    raw = json.dumps(copied, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(raw) > limit:
        raise ValueError("invalid bridge data")
    return copied, raw


def _decode_json(raw: bytes, limit: int, nodes: int) -> dict:
    if not raw or len(raw) > limit:
        raise ValueError("invalid bridge data")
    depth = separators = 0
    quoted = escaped = False
    for char in raw:
        if quoted:
            if escaped:
                escaped = False
            elif char == 92:
                escaped = True
            elif char == 34:
                quoted = False
        elif char == 34:
            quoted = True
        elif char in (91, 123):
            depth += 1
            if depth > _MAX_DEPTH:
                raise ValueError("invalid bridge data")
        elif char in (93, 125):
            depth -= 1
        elif char in (44, 58):
            separators += 1
            if separators > nodes:
                raise ValueError("invalid bridge data")

    def pairs(items):
        result = {}
        for key, child in items:
            if key in result:
                raise ValueError("invalid bridge data")
            result[key] = child
        return result

    def integer(text):
        if len(text.lstrip("-")) > 1234:
            raise ValueError("invalid bridge data")
        value = int(text)
        if value.bit_length() > 4096:
            raise ValueError("invalid bridge data")
        return value

    def number(text):
        value = float(text)
        if not math.isfinite(value):
            raise ValueError("invalid bridge data")
        return value

    def invalid(_text):
        raise ValueError("invalid bridge data")

    value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
                       parse_int=integer, parse_float=number, parse_constant=invalid)
    return _json_payload(value, limit, nodes)[0]


def _connection_info(port, token) -> None:
    if (type(port) is not int or not 1 <= port <= 65535 or
            type(token) is not str or
            re.fullmatch(r"[A-Za-z0-9_-]{16,128}", token) is None):
        raise ValueError("录制控制通道参数无效")


def bridge_info() -> dict | None:
    try:
        path = Path(get_app_root()) / "logs" / BRIDGE_FILE
        for candidate in reversed((path, *path.parents)):
            info = candidate.lstat()
            if (stat.S_ISLNK(info.st_mode) or
                    getattr(info, "st_file_attributes", 0) &
                    getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        with path.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            if ((info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino) or
                    not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or
                    getattr(opened, "st_file_attributes", 0) &
                    getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400) or
                    opened.st_size > _MAX_INFO_BYTES):
                return None
            raw = handle.read(_MAX_INFO_BYTES + 1)
        data = _decode_json(raw, _MAX_INFO_BYTES, 64)
        if (set(data) != {"version", "port", "token", "pid"} or
                type(data.get("version")) is not int or data["version"] != DESCRIPTOR_VERSION):
            return None
        if type(data["pid"]) is not int or not 1 <= data["pid"] <= 0xffffffff:
            return None
        port = data["port"]
        token = unseal_token(data["token"], port=port, pid=data["pid"])
        _connection_info(port, token)
        return {"port": port, "token": token}
    except Exception:
        return None


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("bridge deadline exceeded")
    return remaining


class _DeadlineReader(io.RawIOBase):
    def __init__(self, raw, sock, deadline):
        super().__init__()
        self._raw, self._sock, self._deadline = raw, sock, deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        self._sock.settimeout(_remaining(self._deadline))
        return self._raw.readinto(buffer)

    def close(self):
        try:
            self._raw.close()
        finally:
            super().close()


class _DeadlineSocket:
    def __init__(self, sock, deadline):
        self._sock, self._deadline = sock, deadline

    def __getattr__(self, name):
        return getattr(self._sock, name)

    def sendall(self, data):
        self._sock.settimeout(_remaining(self._deadline))
        return self._sock.sendall(data)

    def makefile(self, mode):
        if mode != "rb":
            raise ValueError("invalid bridge stream")
        return io.BufferedReader(_DeadlineReader(
            self._sock.makefile("rb", buffering=0), self._sock, self._deadline))


def _request(port: int, method: str, path: str, token: str,
             body: dict | None = None, timeout: float = 6.0) -> dict:
    _connection_info(port, token)
    if (type(timeout) not in (int, float) or not 0 < timeout <= MAX_CALL_TIMEOUT or
            not math.isfinite(timeout) or type(method) is not str or
            type(path) is not str or (method, path) not in
            (("GET", "/status"), ("POST", "/action")) or
            (method == "GET" and body is not None) or
            (method == "POST" and type(body) is not dict)):
        raise ValueError("录制控制通道参数无效")
    headers = {"X-Bridge-Token": token}
    payload = None
    if body is not None:
        try:
            payload = _json_payload(body, _MAX_BODY, _MAX_REQUEST_NODES)[1]
        except Exception:
            raise ValueError("录制控制通道参数无效") from None
        headers["Content-Type"] = "application/json"
    # Python's Windows monotonic clock is shared between processes. Forward the
    # original absolute deadline, so transport/body/Qt queues cannot renew it.
    deadline_ns = time.monotonic_ns() + int(timeout * 1_000_000_000)
    deadline = deadline_ns / 1_000_000_000
    headers[DEADLINE_HEADER] = str(deadline_ns)
    connection = None
    response = None
    try:
        connection = http.client.HTTPConnection("127.0.0.1", port,
                                                timeout=_remaining(deadline))
        connection.connect()
        connection.sock = _DeadlineSocket(connection.sock, deadline)
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("invalid bridge response")
        lengths = response.headers.get_all("Content-Length", [])
        types = response.headers.get_all("Content-Type", [])
        encodings = response.headers.get_all("Content-Encoding", [])
        if (len(lengths) != 1 or re.fullmatch(r"[0-9]{1,10}", lengths[0]) is None or
                int(lengths[0]) > _MAX_RESPONSE or len(types) != 1 or
                re.fullmatch(r'application/json(?:;\s*charset=(?:utf-8|"utf-8"))?',
                             types[0].strip(), re.IGNORECASE) is None or
                response.headers.get("Transfer-Encoding") is not None or
                len(encodings) > 1 or
                (encodings and encodings[0].strip().lower() != "identity")):
            raise ValueError("invalid bridge response")
        remaining = int(lengths[0])
        chunks = []
        while remaining:
            _remaining(deadline)
            chunk = response.read1(min(64 * 1024, remaining))
            if not chunk:
                raise ValueError("incomplete bridge response")
            chunks.append(chunk)
            remaining -= len(chunk)
        _remaining(deadline)
        data = _decode_json(b"".join(chunks), _MAX_RESPONSE, _MAX_RESPONSE_NODES)
        _remaining(deadline)
        return data
    except Exception:
        raise ValueError(_ACTION_FAILED if method == "POST" else _UNAVAILABLE) from None
    finally:
        for resource in (response, connection):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    pass


def status() -> dict:
    info = bridge_info()
    if info is None:
        return {"connected": False, "platforms": [],
                "error": "桌面程序未运行或录制控制桥未启动"}
    try:
        data = _request(info["port"], "GET", "/status", info["token"])
        data = public_status(data, secrets=(info["token"],))
        data["connected"] = True
        return data
    except Exception:
        return {"connected": False, "platforms": [],
                "error": _UNAVAILABLE}


def action(platform: str, room: str, name: str,
           extra: dict | None = None) -> dict:
    if type(name) is not str or name not in ACTIONS:
        raise ValueError("不支持的操作")
    if (type(platform) is not str or not platform or len(platform) > 64 or
            type(room) is not str or len(room) > 2048 or
            any(ord(char) < 32 for char in platform + room) or
            (extra is not None and type(extra) is not dict)):
        raise ValueError("录制控制参数无效")
    info = bridge_info()
    if info is None:
        raise ValueError("桌面程序未运行，无法控制录制")
    try:
        result = _request(info["port"], "POST", "/action", info["token"],
                          body={"platform": platform, "room": room,
                                "action": name, "extra": extra or {}},
                          timeout=25)
        return public_action(result, name)
    except Exception:
        raise ValueError(_ACTION_FAILED) from None
