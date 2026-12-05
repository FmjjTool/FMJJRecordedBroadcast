"""Proxy configuration primary owner: settings.json schema 3 is the only commit.

Readers use load/read_bundle; writers use patch/save/commit_provider. The commit
references immutable DPAPI provider members in providers/config-<random>.sealed.
Legacy v1/v2 and provider.yaml are read-only compatibility inputs, never migrated
or removed automatically. A settings change only upgrades the record explicitly
being edited. Members are primary, excluded from exports, retained under a hard
32-entry/64-MiB budget; only failed-operation owned members can be discarded.
No historical runtime or account stores are accessed. This provides one atomic
publication point, not power-loss erasure or a transaction with the core.
Lock order: core RLock -> this owner's RLock/native gate -> runtime snapshots.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import json
import secrets
import threading
import re
from pathlib import Path

from toolbox.config_manager import get_config_dir_readonly as get_config_dir
from . import network, storage, vault
from .configuration_gate import acquire

SCHEMA_VERSION = 3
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


_lock = threading.RLock()
_blocked = set()
_LIMIT = 65536
_EMPTY = "absent"
_MEMBER = re.compile(r"config-[a-f0-9]{32}\.sealed")
_PUBLIC = frozenset(defaults()) - {"version", "secret"}
_UNCHANGED = object()


class ConfigurationError(storage.StorageError):
    def __init__(self, message, *, commit_state="not_committed", committed_revision=None,
                 cleanup_incomplete=False):
        super().__init__(message)
        self.commit_state = commit_state
        self.committed_revision = committed_revision
        self.cleanup_incomplete = cleanup_incomplete


@dataclass(frozen=True)
class Bundle:
    """Detached values captured under one gate, never reread by runtime builders."""
    revision: str
    settings: dict
    provider: bytes | None


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _bad_constant(_value):
    raise ValueError


@contextmanager
def _gate(*, create=False):
    root = proxy_dir()
    key = str(root).casefold()
    lease = {"committed_revision": None}
    with _lock:
        if key in _blocked:
            raise ConfigurationError("代理配置提交或清理状态未确认，已停止后续操作",
                                     commit_state="unknown", cleanup_incomplete=True)
        primary = None
        try:
            with acquire(root, create=create):
                try:
                    yield lease
                except BaseException as exc:
                    primary = exc
                    raise
        except BaseException as exc:
            unknown = (getattr(exc, "cleanup_incomplete", False)
                       or getattr(primary, "cleanup_incomplete", False)
                       or primary is not None and exc is not primary)
            if unknown:
                _blocked.add(key)
            fatal = next((error for error in (primary, exc)
                          if error is not None and not isinstance(error, Exception)), None)
            if fatal is not None:
                if unknown:
                    fatal.cleanup_incomplete = True
                fatal.commit_state = ("committed" if lease["committed_revision"]
                                      else getattr(fatal, "commit_state", "unknown" if unknown else "not_committed"))
                fatal.committed_revision = lease["committed_revision"] or getattr(fatal, "committed_revision", None)
                raise fatal from None
            if unknown:
                raise ConfigurationError("代理配置保护释放状态未确认，已停止后续操作",
                    commit_state="committed" if lease["committed_revision"] else getattr(exc, "commit_state", "unknown"),
                    committed_revision=lease["committed_revision"] or getattr(exc, "committed_revision", None),
                    cleanup_incomplete=True) from None
            raise


def _current():
    try:
        encoded = storage.read(settings_path(), _LIMIT)
    except FileNotFoundError:
        return {**defaults(), "_revision": _EMPTY}, {"kind": "legacy"}, None
    try:
        raw = json.loads(encoded, object_pairs_hook=_pairs, parse_constant=_bad_constant)
        if (type(raw) is not dict or type(raw.get("version", 1)) is not int
                or raw.get("version", 1) not in (1, 2, SCHEMA_VERSION)
                or type(raw.get("provider_url", "")) is not str or raw.get("secret", "") != ""):
            raise ValueError
        version = raw.get("version", 1)
        if version == SCHEMA_VERSION:
            if (set(raw) != _PUBLIC | {"version", "revision", "provider_member"}
                    or type(raw["revision"]) is not str or not re.fullmatch(r"[a-f0-9]{32}", raw["revision"])):
                raise ValueError
            reference = raw["provider_member"]
            _reference(reference)
            if raw["provider_kind"] == "url" and reference is not None:
                raise ValueError
            revision = raw["revision"]
        else:
            reference = {"kind": "legacy"}
            revision = "legacy-" + hashlib.sha256(encoded).hexdigest()
        if raw.get("provider_url"):
            if version == 1:
                raise ConfigurationError(vault.LEGACY_MESSAGE)
            raw["provider_url"] = network.https_url(vault.unseal(
                raw["provider_url"].encode("ascii"), "subscription").decode("utf-8"))
        if version == SCHEMA_VERSION:
            _validate({key: raw[key] for key in _PUBLIC})
        data = normalize(raw)
        data["_revision"] = revision
        return data, reference, encoded
    except ConfigurationError:
        raise
    except (vault.VaultError, network.NetworkError) as exc:
        raise ConfigurationError(str(exc), cleanup_incomplete=getattr(exc, "cleanup_incomplete", False)) from None
    except Exception:
        raise ConfigurationError("代理设置版本或保护格式无法安全读取，请保留原文件并检查后重试") from None


def _reference(value):
    if value is None or value == {"kind": "legacy"}:
        return
    if (type(value) is not dict or set(value) != {"name", "size", "sha256"}
            or type(value["name"]) is not str or not _MEMBER.fullmatch(value["name"])
            or type(value["size"]) is not int or not 0 < value["size"] <= vault.sealed_limit("provider")
            or type(value["sha256"]) is not str or not re.fullmatch(r"[a-f0-9]{64}", value["sha256"])):
        raise ConfigurationError("代理配置成员引用不合法，已停止操作")


def _validate(changes):
    if type(changes) is not dict or set(changes) - _PUBLIC:
        raise ConfigurationError("代理设置字段不合法，已停止保存")
    for key, value in changes.items():
        if key == "enabled":
            valid = type(value) is bool
        elif key in ("api_port", "mixed_port"):
            valid = type(value) is int and 1024 <= value <= 65535
        else:
            valid = type(value) is str and len(value) <= (4096 if key == "provider_url" else 1024)
            valid = valid and not re.search(r"[\x00-\x1f\x7f]", value)
        if not valid or key == "mode" and value not in MODES or key == "provider_kind" and value not in PROVIDER_KINDS:
            raise ConfigurationError("代理设置字段不合法，已停止保存")
    if changes.get("provider_url"):
        try:
            network.https_url(changes["provider_url"])
        except network.NetworkError as exc:
            raise ConfigurationError(str(exc)) from None


def _cas(cfg, expected_revision):
    if expected_revision is not None and (type(expected_revision) is not str or cfg["_revision"] != expected_revision):
        raise ConfigurationError("代理配置已由另一操作更新，请重新读取后再提交", commit_state="conflict")


def load() -> dict:
    """Read settings only; never creates a directory, upgrades or reads provider."""
    with _gate():
        return _current()[0]


@contextmanager
def hold_revision(*, expected_revision=None):
    """Keep cooperating owner writers out through the caller's control send."""
    with _gate():
        cfg = _current()[0]
        _cas(cfg, expected_revision)
        yield dict(cfg)


def read_bundle(*, expected_revision=None) -> Bundle:
    with _gate():
        cfg, reference, _ = _current()
        _cas(cfg, expected_revision)
        data = None
        if cfg["provider_kind"] == "file":
            if reference is None:
                raise ConfigurationError("还没有导入本地配置，请重新选择 YAML 文件")
            path = provider_path() if reference == {"kind": "legacy"} else providers_dir() / reference["name"]
            try:
                data = storage.read(path, vault.sealed_limit("provider"))
            except FileNotFoundError:
                raise ConfigurationError("还没有导入本地配置，请重新选择 YAML 文件") from None
            if reference != {"kind": "legacy"} and (len(data) != reference["size"]
                    or hashlib.sha256(data).hexdigest() != reference["sha256"]):
                raise ConfigurationError("代理配置成员完整性校验失败，已停止操作")
        return Bundle(cfg["_revision"], dict(cfg), data)


def _payload(cfg, reference, revision):
    public = {key: cfg[key] for key in _PUBLIC}
    if public["provider_url"]:
        public["provider_url"] = vault.seal(public["provider_url"].encode("utf-8"), "subscription").decode("ascii")
    public.update(version=SCHEMA_VERSION, revision=revision, provider_member=reference)
    data = json.dumps(public, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(data) > _LIMIT:
        raise ConfigurationError("代理设置超过大小上限，已停止保存")
    return data


def _commit(changes, *, expected_revision=None, provider=_UNCHANGED, replace=False):
    _validate(changes)
    with _gate(create=True) as lease, ExitStack() as members:
        cfg, reference, before = _current()
        if replace and expected_revision is None and cfg["_revision"] != _EMPTY:
            raise ConfigurationError("完整保存必须携带读取时的配置版本，已停止覆盖", commit_state="conflict")
        _cas(cfg, expected_revision)
        cfg.update(changes)
        if cfg["api_port"] == cfg["mixed_port"]:
            raise ConfigurationError("混合端口与控制端口不能相同")
        if cfg["provider_kind"] == "url":
            if not cfg["provider_url"]:
                raise ConfigurationError("HTTPS 订阅链接不能为空")
            reference = None
        elif cfg["provider_url"]:
            raise ConfigurationError("本地配置不能同时引用订阅链接")
        member = None
        revision = secrets.token_hex(16)
        if provider is not _UNCHANGED:
            if type(provider) is not bytes or not 0 < len(provider) <= vault.sealed_limit("provider"):
                raise ConfigurationError("代理配置成员大小不合法，已停止保存")
            reference = {"name": "config-" + secrets.token_hex(16) + ".sealed",
                         "size": len(provider), "sha256": hashlib.sha256(provider).hexdigest()}
        # All serialization/sealing completes before creating the immutable member.
        payload = _payload(cfg, reference, revision)
        try:
            if provider is not _UNCHANGED:
                storage.member_budget(providers_dir(), len(provider))
                member = members.enter_context(storage.lease_member(
                    providers_dir() / reference["name"], provider, vault.sealed_limit("provider")))
            # This is the sole publication point. No two-file rollback exists.
            storage.write(settings_path(), payload, _LIMIT)
            if storage.read(settings_path(), _LIMIT) != payload:
                raise ConfigurationError("代理配置提交回读不一致", commit_state="unknown")
            if member is not None:
                storage.verify_member(member, vault.sealed_limit("provider"))
        except BaseException as exc:
            failures = [exc]
            try:
                observed = storage.read(settings_path(), _LIMIT)
            except FileNotFoundError:
                observed = None
            except BaseException as cleanup:
                failures.append(cleanup)
                observed = _UNCHANGED
            if observed == payload and not getattr(exc, "cleanup_incomplete", False):
                try:
                    if member is not None:
                        storage.verify_member(member, vault.sealed_limit("provider"))
                except BaseException as cleanup:
                    failures.append(cleanup)
                    observed = _UNCHANGED
                else:
                    # A replace can succeed even when its caller loses the receipt.
                    cfg["_revision"] = revision
                    lease["committed_revision"] = revision
                    if not isinstance(exc, Exception):
                        exc.commit_state = "committed"
                        exc.committed_revision = revision
                        raise
                    return dict(cfg)
            if observed != before or getattr(exc, "cleanup_incomplete", False):
                _blocked.add(str(proxy_dir()).casefold())
                fatal = next((error for error in failures if not isinstance(error, Exception)), None)
                if fatal is not None:
                    fatal.cleanup_incomplete = True
                    fatal.commit_state = "unknown"
                    fatal.committed_revision = revision if observed == payload else None
                    raise fatal from None
                raise ConfigurationError("代理配置提交状态未确认，已保留本次成员并阻止后续写入",
                    commit_state="unknown", committed_revision=revision if observed == payload else None,
                    cleanup_incomplete=True) from None
            if member is not None:
                try:
                    storage.discard_member(member)
                except BaseException as cleanup:
                    _blocked.add(str(proxy_dir()).casefold())
                    fatal = next((error for error in (*failures, cleanup) if not isinstance(error, Exception)), None)
                    if fatal is not None:
                        fatal.cleanup_incomplete = True
                        fatal.commit_state = "not_committed"
                        fatal.committed_revision = None
                        raise fatal from None
                    raise ConfigurationError("代理配置未提交，但本次成员清理状态未确认",
                                             cleanup_incomplete=True) from None
            if not isinstance(exc, Exception):
                raise
            raise ConfigurationError("代理配置未提交，原提交记录保持不变") from None
        cfg["_revision"] = revision
        lease["committed_revision"] = revision
        return dict(cfg)


def save(data: dict) -> dict:
    if type(data) is not dict or data.get("secret", "") != "" or set(data) - (_PUBLIC | {"version", "secret", "_revision"}):
        raise ConfigurationError("代理设置字段不合法，已停止保存")
    return _commit({key: data[key] for key in _PUBLIC if key in data},
                   expected_revision=data.get("_revision"), replace=True)


def update(**changes) -> dict:
    return _commit(changes)


def commit_provider(changes, *, sealed=None, expected_revision=None) -> dict:
    if type(changes) is not dict or set(changes) != {"provider_kind", "provider_url"}:
        raise ConfigurationError("提供商配置操作不合法")
    if sealed is not None and changes["provider_kind"] != "file":
        raise ConfigurationError("提供商配置操作不合法")
    return _commit(changes, expected_revision=expected_revision,
                   provider=sealed if sealed is not None else _UNCHANGED)


def commit_receipt(cfg):
    return {"committed_revision": cfg["_revision"], "commit_state": "committed",
            "applied_revision": None, "apply_state": "not_requested", "cleanup_state": "known_complete"}
