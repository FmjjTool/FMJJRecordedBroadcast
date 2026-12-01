"""程序内代理设置（唯一写入方：config/proxy/settings.json）。

schema v2：普通字段仍为 JSON，订阅链接是当前 Windows 用户 DPAPI 密文；
会话密钥不写入本设置，内核所需明文运行快照仍由 provider 派生。
提供商由 provider 唯一写入加密文件。
主数据不自动清理，不自动迁移含秘密的 v1 文件；非秘密 v1 只读兼容。
备份仅导出既有普通字段并过滤订阅字段；这些文件不进仓库或安装包。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from toolbox.config_manager import get_config_dir_readonly as get_config_dir
from . import network, storage, vault

SCHEMA_VERSION = 2
DEFAULT_MIXED_PORT = 7897
DEFAULT_API_PORT = 9097
DEFAULT_TEST_URL = "https://www.gstatic.com/generate_204"
GROUP_NAME = "程序代理"
MODES = ("rule", "global", "direct")
MODE_LABELS = {"rule": "规则", "global": "全局", "direct": "直连"}

# 提供商来源：file=用户自己写的本地 YAML；url=提供商订阅链接
PROVIDER_KINDS = ("file", "url")


def proxy_dir() -> Path:
    return storage.checked(get_config_dir() / "proxy", directory=True)


def bin_dir() -> Path:
    path = proxy_dir() / "bin"
    return storage.checked(path, directory=True)


def providers_dir() -> Path:
    path = proxy_dir() / "providers"
    return storage.checked(path, directory=True)


def settings_path() -> Path:
    return proxy_dir() / "settings.json"


def runtime_path() -> Path:
    return proxy_dir() / "runtime.yaml"


def provider_path() -> Path:
    return proxy_dir() / "provider.yaml"


def log_path() -> Path:
    return proxy_dir() / "mihomo.log"


def defaults() -> dict:
    return {
        "version": SCHEMA_VERSION,
        "enabled": False,          # 程序级代理是否启用（影响进程环境变量）
        "core_path": "",           # 手动指定的内核文件；空=自动探测
        "core_mirror": "",         # 内核下载加速前缀，{url} 占位；空=用内置镜像表
        "mixed_port": DEFAULT_MIXED_PORT,
        "api_port": DEFAULT_API_PORT,
        "mode": "rule",
        "provider_kind": "file",
        "provider_url": "",
        "group": GROUP_NAME,
        "secret": "",
        "updated_at": "",
    }


def _to_port(value, fallback: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return fallback
    if isinstance(value, str) and not re.fullmatch(r"[0-9]{1,5}", value):
        return fallback
    try:
        port = int(value)
    except (TypeError, ValueError):
        return fallback
    return port if 1024 <= port <= 65535 else fallback


def normalize(raw: dict | None) -> dict:
    """把磁盘内容收敛成合法设置：端口越界回默认，未知模式回规则。"""
    data = defaults()
    if isinstance(raw, dict):
        data.update({k: v for k, v in raw.items() if k in data})
    data["version"] = SCHEMA_VERSION
    data["enabled"] = data.get("enabled") is True
    data["mixed_port"] = _to_port(data.get("mixed_port"), DEFAULT_MIXED_PORT)
    data["api_port"] = _to_port(data.get("api_port"), DEFAULT_API_PORT)
    if data["api_port"] == data["mixed_port"]:
        data["api_port"] = DEFAULT_API_PORT if data["mixed_port"] != DEFAULT_API_PORT else DEFAULT_API_PORT + 1
    if str(data.get("mode")) not in MODES:
        data["mode"] = "rule"
    if str(data.get("provider_kind")) not in PROVIDER_KINDS:
        data["provider_kind"] = "file"
    data["core_path"] = str(data.get("core_path") or "")
    data["core_mirror"] = str(data.get("core_mirror") or "")
    data["provider_url"] = str(data.get("provider_url") or "")
    data["group"] = str(data.get("group") or GROUP_NAME)
    data["secret"] = str(data.get("secret") or "")
    return data


def load() -> dict:
    path = settings_path()
    raw = None
    try:
        raw = json.loads(storage.read(path, 65536), object_pairs_hook=_pairs,
                         parse_constant=_bad_constant)
        if (type(raw) is not dict or type(raw.get("version", 1)) is not int
                or raw.get("version", 1) not in (1, SCHEMA_VERSION)
                or type(raw.get("provider_url", "")) is not str
                or raw.get("secret", "") != ""):
            raise storage.StorageError("代理设置版本或保护格式不受支持，请保留旧文件后重新配置")
        if raw.get("provider_url"):
            if raw.get("version", 1) != SCHEMA_VERSION:
                raise storage.StorageError(vault.LEGACY_MESSAGE)
            raw["provider_url"] = network.https_url(vault.unseal(
                raw["provider_url"].encode("ascii"), "subscription").decode("utf-8"))
    except FileNotFoundError:
        pass
    except (vault.VaultError, storage.StorageError) as exc:
        raise storage.StorageError(str(exc)) from None
    except Exception:
        raise storage.StorageError("代理设置无法安全读取，请保留原文件并检查后重试") from None
    # Detection must not create config or persist a control-session secret.
    return normalize(raw)


def save(data: dict) -> dict:
    try:
        if type(data) is not dict or any(key in data and type(data[key]) is not str
                for key in ("core_path", "core_mirror", "provider_url", "group", "secret", "updated_at")):
            raise storage.StorageError("代理设置字段不合法，已停止保存")
        data = normalize(data)
        public = dict(data)
        public.pop("secret", None)  # A running controller identity is never a stored preference.
        if data["provider_url"]:
            data["provider_url"] = network.https_url(data["provider_url"])
            public["provider_url"] = vault.seal(
                data["provider_url"].encode("utf-8"), "subscription").decode("ascii")
        payload = json.dumps(public, ensure_ascii=False, indent=1, allow_nan=False).encode("utf-8")
    except (storage.StorageError, vault.VaultError) as exc:
        raise storage.StorageError(str(exc)) from None
    except Exception:
        raise storage.StorageError("代理设置无法安全保存，原文件保持不变") from None
    storage.write(settings_path(), payload, 65536)
    return data


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _bad_constant(_value):
    raise ValueError


def update(**changes) -> dict:
    data = load()
    data.update(changes)
    return save(data)
