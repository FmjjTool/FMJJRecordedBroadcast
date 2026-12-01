"""录制桥共用边界：公开回执白名单与当前用户的短期通道密钥封装。

不读取账户存储；名称/备注只做展示脱敏，动作回执由本地固定模板生成。
描述文件 v4 的 token 是 Windows 当前用户 DPAPI 密文，绑定版本/端口/进程；请求须携带单调时钟期限，
不兼容旧版通道文件或无期限的请求；
缺少安全存储能力时拒绝启用控制桥，不降级保存明文。
"""
from __future__ import annotations

import base64
import json
import os
import re
import unicodedata
from urllib.parse import unquote

DESCRIPTOR_VERSION = 4
DEADLINE_HEADER = "X-Bridge-Deadline-Ns"
MAX_CALL_TIMEOUT = 30.0
_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,128}\Z")
_ROOM = re.compile(r"[A-Za-z0-9_.:-]{1,256}\Z")
_ROOM_SECRET_LABEL = re.compile(
    r"(?:^|:)(?:cookie|(?:access[_.-]?|refresh[_.-]?)?token|authorization|bearer|"
    r"password|passwd|secret|session|signature|credential|csrf|xsrf|api[_.-]?key|"
    r"sessdata|bili_jct|sign|auth|key|sid|skey|ak|sk|st):", re.IGNORECASE)
_HIDDEN = "[已隐藏敏感内容]"
_SENSITIVE = re.compile(
    r"cookie|token|authorization|bearer|password|passwd|secret|session|"
    r"signature|credential|csrf|xsrf|api[ _-]?key|sessdata|bili_jct|"
    r"签名|密钥|口令|令牌|凭据|https?://|file:|[a-z]:[\\/]|\\\\|"
    r"/(?:home|users|tmp|var|etc|appdata)/|"
    r"\b(?:sign|auth|key|sid|skey|ak|sk|st)\s*[:=]|"
    r"[A-Za-z0-9_+/=-]{32,}", re.IGNORECASE)
_MESSAGES = {
    "start_record": "已开始录制", "stop_record": "已请求停止录制",
    "start_monitor": "已开启监控", "stop_monitor": "已关闭监控",
    "add_anchor": "已添加主播", "import_anchors": "已导入主播",
}


def checked_room(value: str, *, empty: bool = False, secrets=()) -> str:
    if (type(value) is not str or (not value and not empty) or
            (value and (_ROOM.fullmatch(value) is None or
                        _ROOM_SECRET_LABEL.search(value) is not None)) or
            any(secret and secret in value for secret in secrets)):
        raise ValueError("录制房间号无效")
    return value


def _display_text(value, secrets) -> str:
    if type(value) is not str:
        raise ValueError("录制状态格式无效")
    if len(value) > 2048 or any(unicodedata.category(c).startswith("C") for c in value):
        return _HIDDEN
    decoded = unicodedata.normalize("NFKC", value)
    for _ in range(2):
        decoded = unicodedata.normalize("NFKC", unquote(decoded))
    if (any(unicodedata.category(c).startswith("C") for c in decoded) or
            re.search(r"%[0-9a-f]{2}", decoded, re.IGNORECASE) or
            _SENSITIVE.search(decoded) or any(
            secret and (secret in value or secret in decoded) for secret in secrets)):
        return _HIDDEN
    return value


def public_status(value: dict, *, secrets=()) -> dict:
    from toolbox.live_record import PLATFORMS

    if (type(value) is not dict or type(value.get("open")) is not bool or
            type(value.get("platforms")) is not list or len(value["platforms"]) > len(PLATFORMS)):
        raise ValueError("录制状态格式无效")
    platforms, seen = [], set()
    for entry in value["platforms"]:
        if type(entry) is not dict:
            raise ValueError("录制状态格式无效")
        key, anchors = entry.get("key"), entry.get("anchors")
        if (type(key) is not str or key not in PLATFORMS or key in seen or
                type(anchors) is not list or len(anchors) > 10000):
            raise ValueError("录制状态格式无效")
        seen.add(key)
        rows = []
        for anchor in anchors:
            if type(anchor) is not dict:
                raise ValueError("录制状态格式无效")
            row = {"room": checked_room(anchor.get("room"), empty=True, secrets=secrets),
                   "name": _display_text(anchor.get("name", ""), secrets),
                   "remark": _display_text(anchor.get("remark", ""), secrets)}
            for flag in ("monitoring", "recording", "want_record"):
                flag_value = anchor.get(flag, False)
                if type(flag_value) is not bool:
                    raise ValueError("录制状态格式无效")
                row[flag] = flag_value
            rows.append(row)
        platforms.append({"key": key, "name": PLATFORMS[key]["name"], "anchors": rows})
    opened = value["open"]
    result = {"open": opened, "platforms": platforms}
    if "note" in value:
        result["note"] = ("" if opened or value["note"] == "" else
                          "录制窗口未打开；显示已保存的配置状态。")
    return result


def public_action(value: dict, action: str) -> dict:
    if (action not in _MESSAGES or type(value) is not dict or
            type(value.get("ok")) is not bool):
        raise ValueError("录制回执格式无效")
    if not value["ok"]:
        execution = value.get("execution")
        if execution == "not_started":
            return {"ok": False, "execution": "not_started",
                    "message": "桌面请求已取消，操作未执行"}
        if execution == "unknown":
            return {"ok": False, "execution": "unknown",
                    "message": "桌面请求未完成；操作可能已执行，请先核对状态"}
        return {"ok": False, "message": "桌面录制操作未完成，请检查桌面状态"}
    result = {"ok": True, "message": _MESSAGES[action]}
    if action == "import_anchors":
        for key in ("added", "skipped"):
            count = value.get(key)
            if type(count) is not int or not 0 <= count <= 1000:
                raise ValueError("录制回执格式无效")
            result[key] = count
        added, skipped = result["added"], result["skipped"]
        if added < 1 or added + skipped > 1000:
            raise ValueError("录制回执格式无效")
        result["message"] = "新增 %d 个房间%s" % (
            added, ("，跳过 %d" % skipped) if skipped else "")
    return result


def _dpapi(data: bytes, *, decrypt: bool) -> bytes:
    if os.name != "nt" or not data or len(data) > 3072:
        raise ValueError("当前环境无法安全读取或保存录制通道信息")
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    def blob(raw):
        buffer = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
        return buffer, Blob(len(raw), buffer)

    _buffer, source = blob(data)
    _entropy_buffer, entropy = blob(b"FMJJ-desktop-record-bridge-v2")
    output = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    operation.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    try:
        if not operation(ctypes.byref(source), None, ctypes.byref(entropy),
                         None, None, 1, ctypes.byref(output)):
            raise ValueError("录制通道信息安全校验失败")
        if not 0 < output.size <= 3072:
            raise ValueError("录制通道信息安全校验失败")
        return ctypes.string_at(output.data, output.size)
    finally:
        if output.data:
            kernel.LocalFree(output.data)


def _descriptor_context(port: int, pid: int) -> None:
    if (type(port) is not int or not 1 <= port <= 65535 or
            type(pid) is not int or not 1 <= pid <= 0xffffffff):
        raise ValueError("录制通道信息无效")


def seal_token(token: str, *, port: int, pid: int) -> str:
    _descriptor_context(port, pid)
    if type(token) is not str or _TOKEN.fullmatch(token) is None:
        raise ValueError("录制通道信息无效")
    payload = json.dumps({"version": DESCRIPTOR_VERSION, "port": port,
                          "pid": pid, "token": token}, separators=(",", ":")).encode("ascii")
    return "dpapi:v1:" + base64.b64encode(_dpapi(payload, decrypt=False)).decode("ascii")


def unseal_token(value: str, *, port: int, pid: int) -> str:
    _descriptor_context(port, pid)
    if type(value) is not str or not value.startswith("dpapi:v1:") or len(value) > 4096:
        raise ValueError("录制通道信息无效")

    def pairs(items):
        result = {}
        for key, child in items:
            if key in result:
                raise ValueError("录制通道信息无效")
            result[key] = child
        return result

    try:
        raw = base64.b64decode(value[9:], validate=True)
        payload = json.loads(_dpapi(raw, decrypt=True).decode("ascii"),
                             object_pairs_hook=pairs)
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("录制通道信息无效") from None
    if (type(payload) is not dict or
            set(payload) != {"version", "port", "pid", "token"} or
            type(payload["version"]) is not int or payload["version"] != DESCRIPTOR_VERSION or
            type(payload["port"]) is not int or payload["port"] != port or
            type(payload["pid"]) is not int or payload["pid"] != pid or
            type(payload["token"]) is not str or _TOKEN.fullmatch(payload["token"]) is None):
        raise ValueError("录制通道信息无效")
    return payload["token"]
