# -*- coding: utf-8 -*-
"""本机大模型（Ollama）检测与模型下载。

只使用 Ollama 的本地 HTTP API，不静默安装、不修改系统服务：
- `/api/tags` 检测服务与已安装模型；
- `/api/pull` 流式下载模型并回报进度，可取消。

未安装 Ollama 时由页面给出官网入口与安装命令，用户自行安装。
"""

from __future__ import annotations

import json
import math
import threading
from typing import Callable

import requests

OLLAMA_BASE = "http://127.0.0.1:11434"
CHAT_BASE = OLLAMA_BASE + "/v1"
INSTALL_URL = "https://ollama.com/download"
INSTALL_COMMAND = "winget install Ollama.Ollama"

# Keep local service responses bounded even though Ollama runs on loopback.  A
# local HTTP listener can still return malformed or unexpectedly large bodies.
_TAGS_RESPONSE_LIMIT = 1024 * 1024
_ERROR_RESPONSE_LIMIT = 16 * 1024
_PULL_LINE_LIMIT = 64 * 1024
_PULL_RESPONSE_LIMIT = 16 * 1024 * 1024
_STREAM_CHUNK_SIZE = 4096
_REQUEST_CONNECT_TIMEOUT = 5.0
_REQUEST_READ_TIMEOUT = 5.0

# 推荐模型：体积为约数，实际以下载页为准
RECOMMENDED_MODELS = (
    {"name": "qwen2.5:7b", "label": "通义千问 2.5 7B", "size": "约 4.7 GB",
     "note": "中文总结首选，建议 8GB 以上内存"},
    {"name": "qwen2.5:3b", "label": "通义千问 2.5 3B", "size": "约 1.9 GB",
     "note": "配置较低时使用"},
    {"name": "glm4:9b", "label": "智谱 GLM-4 9B", "size": "约 5.5 GB",
     "note": "中文长文理解"},
    {"name": "llama3.1:8b", "label": "Llama 3.1 8B", "size": "约 4.9 GB",
     "note": "通用模型，中文略弱于千问"},
)


class LocalModelError(RuntimeError):
    """本机模型服务错误。"""


class LocalModelCancelled(RuntimeError):
    """用户停止下载。"""


def chat_base_url() -> str:
    return CHAT_BASE


def format_size(num: int | float) -> str:
    try:
        value = float(num)
    except (TypeError, ValueError):
        return "-"
    if value <= 0:
        return "-"
    gb = value / (1024 ** 3)
    if gb >= 1:
        return f"{gb:.1f} GB"
    return f"{value / (1024 ** 2):.0f} MB"


def _checked_model_name(model: str) -> str:
    if not isinstance(model, str):
        raise LocalModelError("模型名称格式无效")
    value = model.strip()
    if not value:
        raise LocalModelError("没有指定模型名称")
    if len(value) > 512 or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise LocalModelError("模型名称格式无效")
    return value


def _checked_timeout(timeout: float) -> float:
    if isinstance(timeout, bool):
        raise LocalModelError("请求超时设置无效")
    try:
        value = float(timeout)
    except (TypeError, ValueError, OverflowError):
        raise LocalModelError("请求超时设置无效") from None
    if not math.isfinite(value) or value <= 0 or value > 30:
        raise LocalModelError("请求超时设置超出允许范围")
    return value


def _validate_content_length(response, max_bytes: int) -> None:
    headers = getattr(response, "headers", None) or {}
    raw_length = headers.get("Content-Length")
    if raw_length is None:
        return
    try:
        length = int(raw_length)
    except (TypeError, ValueError, OverflowError):
        raise LocalModelError("本机模型服务响应长度无效") from None
    if length < 0:
        raise LocalModelError("本机模型服务响应长度无效")
    if length > max_bytes:
        raise LocalModelError("本机模型服务响应超过大小限制")


def _read_bounded(response, max_bytes: int) -> bytes:
    _validate_content_length(response, max_bytes)
    body = bytearray()
    for chunk in response.iter_content(chunk_size=_STREAM_CHUNK_SIZE):
        if not chunk:
            continue
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        if not isinstance(chunk, (bytes, bytearray)):
            raise LocalModelError("本机模型服务响应格式无效")
        if len(body) + len(chunk) > max_bytes:
            raise LocalModelError("本机模型服务响应超过大小限制")
        body.extend(chunk)
    return bytes(body)


def _error_detail(response) -> str:
    try:
        body = _read_bounded(response, _ERROR_RESPONSE_LIMIT)
    except LocalModelError:
        return "响应正文超过限制或格式无效"
    except requests.RequestException:
        return ""
    return "服务端错误正文已省略" if body else ""


def _http_error(response, operation: str) -> LocalModelError:
    status = getattr(response, "status_code", 0)
    detail = _error_detail(response)
    suffix = f" {detail}" if detail else ""
    return LocalModelError(f"{operation}失败：HTTP {status}{suffix}")


def _cancelled(cancel: threading.Event | None) -> bool:
    return cancel is not None and cancel.is_set()


def _iter_bounded_lines(response, cancel: threading.Event | None):
    _validate_content_length(response, _PULL_RESPONSE_LIMIT)
    pending = bytearray()
    total = 0
    iterator = iter(response.iter_content(chunk_size=_STREAM_CHUNK_SIZE))
    while True:
        if _cancelled(cancel):
            raise LocalModelCancelled("已停止下载")
        try:
            chunk = next(iterator)
        except StopIteration:
            break
        if _cancelled(cancel):
            raise LocalModelCancelled("已停止下载")
        if not chunk:
            continue
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        if not isinstance(chunk, (bytes, bytearray)):
            raise LocalModelError("模型下载响应格式无效")
        total += len(chunk)
        if total > _PULL_RESPONSE_LIMIT:
            raise LocalModelError("模型下载响应超过大小限制")
        pending.extend(chunk)
        while True:
            newline = pending.find(b"\n")
            if newline < 0:
                if len(pending) > _PULL_LINE_LIMIT:
                    raise LocalModelError("模型下载响应行超过大小限制")
                break
            if newline > _PULL_LINE_LIMIT:
                raise LocalModelError("模型下载响应行超过大小限制")
            line = bytes(pending[:newline]).rstrip(b"\r")
            del pending[:newline + 1]
            yield line
    if pending:
        if len(pending) > _PULL_LINE_LIMIT:
            raise LocalModelError("模型下载响应行超过大小限制")
        yield bytes(pending).rstrip(b"\r")


def is_running(timeout: float = 2.0) -> bool:
    try:
        with requests.get(
            f"{OLLAMA_BASE}/api/tags", timeout=_checked_timeout(timeout),
            stream=True, allow_redirects=False,
        ) as response:
            return response.status_code == 200
    except requests.RequestException:
        return False


def list_models(timeout: float = 5.0) -> list[dict]:
    """返回已安装模型：[{name, size}]。"""
    try:
        with requests.get(
            f"{OLLAMA_BASE}/api/tags", timeout=_checked_timeout(timeout),
            stream=True, allow_redirects=False,
        ) as response:
            if response.status_code < 200 or response.status_code >= 300:
                raise _http_error(response, "读取模型列表")
            raw = _read_bounded(response, _TAGS_RESPONSE_LIMIT)
        payload = json.loads(raw.decode("utf-8"))
    except LocalModelError:
        raise
    except (requests.RequestException, UnicodeDecodeError, ValueError) as exc:
        raise LocalModelError("无法读取本机 Ollama 模型列表") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("models", []), list):
        raise LocalModelError("本机 Ollama 模型列表格式无效")
    result = []
    for item in payload.get("models", []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("model") or "").strip()
        if not name:
            continue
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        result.append({"name": name, "size": size})
    result.sort(key=lambda row: row["name"])
    return result


def delete_model(model: str) -> None:
    """删除本机 Ollama 模型。"""
    model = _checked_model_name(model)
    try:
        with requests.delete(
            f"{OLLAMA_BASE}/api/delete",
            json={"model": model},
            timeout=(_REQUEST_CONNECT_TIMEOUT, _REQUEST_READ_TIMEOUT),
            stream=True, allow_redirects=False,
        ) as response:
            if response.status_code < 200 or response.status_code >= 300:
                raise _http_error(response, "删除")
    except LocalModelError:
        raise
    except requests.RequestException:
        raise LocalModelError("删除请求失败") from None


def parse_pull_event(line: str) -> dict:
    """解析 Ollama /api/pull 的一行 NDJSON，返回 percent / message / done / error。"""
    try:
        payload = json.loads(line)
    except (TypeError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    error = payload.get("error")
    if error:
        return {"error": "本机模型服务返回下载错误"}
    raw_status = payload.get("status")
    if not isinstance(raw_status, str):
        return {}
    status = "".join(ch for ch in raw_status if ch >= " ").strip()[:200]
    if not status:
        return {}
    completed = payload.get("completed")
    total = payload.get("total")
    percent = 0
    try:
        if float(total or 0) > 0:
            percent = int(float(completed or 0) * 100 / float(total))
    except (TypeError, ValueError, OverflowError):
        percent = 0
    message = status
    if percent:
        message = f"{status} {format_size(completed or 0)} / {format_size(total or 0)}"
    return {
        "percent": max(0, min(100, percent)),
        "message": message,
        "done": status == "success",
    }


def pull_model(model: str, progress: Callable[[int, str], None] | None = None,
               cancel: threading.Event | None = None) -> None:
    """下载（拉取）模型；通过 progress(percent, message) 回报进度。"""
    model = _checked_model_name(model)
    progress = progress or (lambda _p, _m: None)
    last_percent = 0
    if _cancelled(cancel):
        raise LocalModelCancelled("已停止下载")
    try:
        with requests.post(
            f"{OLLAMA_BASE}/api/pull",
            json={"model": model, "stream": True},
            stream=True, allow_redirects=False,
            timeout=(_REQUEST_CONNECT_TIMEOUT, _REQUEST_READ_TIMEOUT),
        ) as response:
            if response.status_code < 200 or response.status_code >= 300:
                raise _http_error(response, "下载")
            completed = False
            for raw in _iter_bounded_lines(response, cancel):
                if _cancelled(cancel):
                    raise LocalModelCancelled("已停止下载")
                if not raw:
                    continue
                try:
                    line = raw.decode("utf-8")
                except UnicodeDecodeError:
                    raise LocalModelError("模型下载响应格式无效") from None
                event = parse_pull_event(line)
                if not event:
                    raise LocalModelError("模型下载响应格式无效")
                if event.get("error"):
                    raise LocalModelError(f"下载失败：{event['error']}")
                percent = max(last_percent, int(event.get("percent") or 0))
                last_percent = percent
                progress(percent, str(event.get("message") or ""))
                if event.get("done"):
                    completed = True
                    break
            if not completed:
                raise LocalModelError("模型下载流在成功完成前结束")
    except LocalModelCancelled:
        raise
    except LocalModelError:
        raise
    except requests.RequestException:
        if _cancelled(cancel):
            raise LocalModelCancelled("已停止下载") from None
        raise LocalModelError("模型下载请求失败") from None
