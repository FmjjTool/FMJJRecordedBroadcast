# -*- coding: utf-8 -*-
"""直播总结 · 配置与 API Key 本机加密存储。

普通设置写进 `config.json` 的 `convert` 段（与项目其他模块一致）；
API Key 单独写 `config/livestream_summary.json`，用 MachineGuid 派生密钥加密，
与 Cookie 存储完全隔离，不读取、不改写任何已有登录凭据。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from toolbox.config_manager import (
    get_config_dir, load_convert_config, save_convert_config,
)
from toolbox.durable_io import atomic_write_json
from .local_options import defaults as local_defaults, normalize_options

CFG_BASE_URL = "livestream_summary_base_url"
CFG_API_FORMAT = "livestream_summary_api_format"
CFG_MODEL = "livestream_summary_model"
CFG_CHUNK_CHARS = "livestream_summary_chunk_chars"
CFG_OUTPUT_DIR = "livestream_summary_output_dir"
CFG_MODE = "livestream_summary_mode"
CFG_LOCAL = "livestream_summary_local"

API_FORMAT_CHAT_COMPLETIONS = "chat_completions"
API_FORMAT_RESPONSES = "responses"
API_FORMAT_ANTHROPIC_MESSAGES = "anthropic_messages"
API_FORMATS = {
    API_FORMAT_CHAT_COMPLETIONS: "OpenAI Chat Completions",
    API_FORMAT_RESPONSES: "OpenAI Responses API",
    API_FORMAT_ANTHROPIC_MESSAGES: "Anthropic Messages API",
}
DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_BASE_URLS = {
    API_FORMAT_CHAT_COMPLETIONS: DEFAULT_BASE_URL,
    API_FORMAT_RESPONSES: DEFAULT_BASE_URL,
    API_FORMAT_ANTHROPIC_MESSAGES: "https://api.anthropic.com",
}
DEFAULT_CHUNK_CHARS = 6000
MODES = {"ai": "模型接口", "local": "本地模型（CPU / GPU）", "rule": "本地规则保底"}


@dataclass
class Settings:
    base_url: str = DEFAULT_BASE_URL
    api_format: str = API_FORMAT_CHAT_COMPLETIONS
    model: str = ""
    chunk_chars: int = DEFAULT_CHUNK_CHARS
    output_dir: str = ""
    mode: str = "ai"
    local: dict = field(default_factory=local_defaults)


def load_settings() -> Settings:
    cfg = load_convert_config()
    base_url = str(cfg.get(CFG_BASE_URL) or DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
    api_format = str(cfg.get(CFG_API_FORMAT) or "").strip()
    if api_format not in API_FORMATS:
        # Older settings relied on the endpoint suffix to select Responses.
        api_format = (API_FORMAT_RESPONSES
                      if base_url.lower().rstrip("/").endswith("/responses")
                      else API_FORMAT_CHAT_COMPLETIONS)
    try:
        chunk_chars = int(cfg.get(CFG_CHUNK_CHARS) or DEFAULT_CHUNK_CHARS)
    except (TypeError, ValueError):
        chunk_chars = DEFAULT_CHUNK_CHARS
    mode = str(cfg.get(CFG_MODE) or "ai").strip()
    return Settings(
        base_url=base_url,
        api_format=api_format,
        model=str(cfg.get(CFG_MODEL) or "").strip(),
        chunk_chars=max(2000, min(20000, chunk_chars)),
        output_dir=str(cfg.get(CFG_OUTPUT_DIR) or "").strip(),
        mode=mode if mode in MODES else "ai",
        local=normalize_options(cfg.get(CFG_LOCAL), strict=False),
    )


def save_settings(settings: Settings) -> None:
    local = normalize_options(settings.local)
    cfg = load_convert_config()
    cfg[CFG_BASE_URL] = settings.base_url.strip() or DEFAULT_BASE_URL
    cfg[CFG_API_FORMAT] = (settings.api_format
                           if settings.api_format in API_FORMATS
                           else API_FORMAT_CHAT_COMPLETIONS)
    cfg[CFG_MODEL] = settings.model.strip()
    cfg[CFG_CHUNK_CHARS] = max(2000, min(20000, int(settings.chunk_chars)))
    cfg[CFG_OUTPUT_DIR] = settings.output_dir.strip()
    cfg[CFG_MODE] = settings.mode if settings.mode in MODES else "ai"
    cfg[CFG_LOCAL] = local
    # The shared legacy writer may swallow I/O errors. Confirm only this
    # feature's keys without changing shared/core configuration behavior.
    keys = (CFG_BASE_URL, CFG_API_FORMAT, CFG_MODEL, CFG_CHUNK_CHARS,
            CFG_OUTPUT_DIR, CFG_MODE, CFG_LOCAL)
    try:
        save_convert_config(cfg)
        persisted = load_convert_config()
        if any(persisted.get(key) != cfg[key] for key in keys):
            raise ValueError("Settings not persisted")
    except Exception:
        raise StorageError("普通设置未确认保存，请检查存储后重试") from None


# ==================== API Key（本机加密，独立于 Cookie） ====================

class EncryptionError(RuntimeError):
    """安全保存不可用；错误文案不包含密钥或底层异常。"""


class StorageError(OSError):
    """存储拒绝或写入失败；不暴露路径、密钥与底层异常。"""


_MAX_STORE_BYTES = 1024 * 1024


def secret_path() -> Path:
    return get_config_dir() / "livestream_summary.json"


def _machine_seed() -> str:
    """本机标识；取不到时退回网卡节点号，与 webwiki 统计密码方案一致。"""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Cryptography") as key:
            value, _ = winreg.QueryValueEx(key, "MachineGuid")
            if value:
                return str(value)
    except Exception:  # noqa: BLE001 - 非 Windows / 无权限
        pass
    try:
        import uuid

        node = uuid.getnode()
        if node:
            return f"node-{node}"
    except Exception:  # noqa: BLE001
        pass
    return "local-default"


def _fernet_key() -> bytes:
    """独立盐值：与 Cookie 加密、站点统计密码互不影响。"""
    seed = f"fmjj-livestream-summary-v1:{_machine_seed()}".encode("utf-8")
    return base64.urlsafe_b64encode(hashlib.sha256(seed).digest())


def _encrypt(text: str) -> str:
    if not text:
        return ""
    try:
        from cryptography.fernet import Fernet

        return "enc:" + Fernet(_fernet_key()).encrypt(text.encode("utf-8")).decode("ascii")
    except Exception:  # noqa: BLE001 - 安全依赖或加密失败时拒绝保存
        raise EncryptionError(
            "安全保存失败：本机加密不可用，请检查依赖后重试") from None


def _decrypt(text: str) -> str:
    if not text:
        return ""
    if not text.startswith("enc:"):
        return text
    try:
        from cryptography.fernet import Fernet

        return Fernet(_fernet_key()).decrypt(text[4:].encode("ascii")).decode("utf-8")
    except Exception:  # noqa: BLE001 - 换机 / 重装后密钥不匹配
        return ""


def load_api_key() -> str:
    try:
        data = json.loads(secret_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    return _decrypt(str(data.get("api_key") or ""))


def has_api_key() -> bool:
    return bool(load_api_key())


def _validate_store(path: Path, *, verify_encrypted: bool = True) -> None:
    for candidate in (path, *path.parents):
        if candidate.is_symlink() or getattr(os.path, "isjunction", lambda _p: False)(candidate):
            raise ValueError("Unsafe storage path")
    if not path.exists():
        return
    if not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("Unsafe storage file")
    with path.open("rb") as stream:
        raw = stream.read(_MAX_STORE_BYTES + 1)
    if len(raw) > _MAX_STORE_BYTES:
        raise ValueError("Storage limit exceeded")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("api_key"), str):
        raise ValueError("Invalid storage data")
    if verify_encrypted and data["api_key"].startswith("enc:") and not _decrypt(data["api_key"]):
        raise ValueError("Unreadable encrypted data")


def _store_payload(payload: dict) -> None:
    try:
        if len(json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")) > _MAX_STORE_BYTES:
            raise ValueError("Storage limit exceeded")
        path = secret_path()
        _validate_store(path)
        atomic_write_json(path, payload)
    except Exception:  # noqa: BLE001 - 失败不泄露路径、密钥或底层异常
        raise StorageError(
            "安全保存失败：存储不可用或已有数据异常，请检查后重试") from None


def save_api_key(api_key: str) -> bool:
    """加密保存 API Key；失败抛 EncryptionError，传空串等于清除。"""
    api_key = str(api_key or "").strip()
    if not api_key:
        try:
            path = secret_path()
            _validate_store(path, verify_encrypted=False)
            path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001 - 清除失败不能伪报成功或泄露数据
            raise StorageError(
                "清除失败：存储不可用或已有数据异常，请检查后重试") from None
        return True
    encrypted = _encrypt(api_key)
    payload = {
        "api_key": encrypted,
        "encrypted": encrypted.startswith("enc:"),
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    _store_payload(payload)
    return bool(payload["encrypted"])
