"""提供商配置：本地 YAML 或订阅链接 → 生成内核可用的 runtime.yaml。

仅接收经过有界解析的静态节点、手动策略组和基础规则。HTTPS 订阅由程序
校验公网 DNS 并固定连接，禁止重定向；不再交给内核自行下载外部资源。
未验证的 provider/规则包/插件/额外监听直接拒绝，节点地址固定后才写快照。
"""

from __future__ import annotations

import copy
import ipaddress
import re
import time
from pathlib import Path

import yaml

from . import configuration, network, settings, snapshot, storage, vault

_MAX_BYTES = 8 * 1024 * 1024
_MAX_NODES = 256
_MAX_GROUPS = 64
_MAX_RULES = 4096
_TOP_KEYS = {"proxies", "proxy-groups", "rules", "mixed-port", "port", "socks-port",
             "redir-port", "tproxy-port", "allow-lan", "bind-address", "mode", "log-level",
             "external-controller", "secret", "tun", "ipv6"}
_NODE_KEYS = {"name", "type", "server", "port", "password", "username", "uuid", "cipher",
              "alterId", "udp", "tls", "servername", "sni", "alpn", "network", "ws-opts",
              "http-opts", "h2-opts", "grpc-opts", "reality-opts", "client-fingerprint",
              "packet-encoding", "flow", "tfo", "udp-over-tcp", "skip-cert-verify"}
_OPTIONS = {"ws-opts": {"path", "headers", "max-early-data", "early-data-header-name",
                         "v2ray-http-upgrade", "v2ray-http-upgrade-fast-open"},
            "http-opts": {"method", "path", "headers"},
            "h2-opts": {"host", "path"}, "grpc-opts": {"grpc-service-name"},
            "reality-opts": {"public-key", "short-id"}}


class ProviderError(RuntimeError):
    """提供商不可用：文案直接面向用户，不含凭据与内部路径。"""

    def __init__(self, message, *, cleanup_incomplete=False):
        super().__init__(message)
        self.cleanup_incomplete = cleanup_incomplete
        self.__suppress_context__ = True


def _name(value):
    return (isinstance(value, str) and 0 < len(value) <= 128 and value == value.strip()
            and not re.search(r"[\x00-\x1f\x7f,]", value))


def _tree(value, depth=0):
    if depth > 8:
        raise ProviderError("提供商配置嵌套过深，已停止操作")
    if isinstance(value, dict):
        if len(value) > 64 or any(not isinstance(k, str) or not k or len(k) > 128
                                or re.search(r"[\x00-\x1f\x7f]", k) for k in value):
            raise ProviderError("提供商配置字段不合法，已停止操作")
        for item in value.values():
            _tree(item, depth + 1)
    elif isinstance(value, list):
        if len(value) > 64:
            raise ProviderError("提供商配置列表超过上限，已停止操作")
        for item in value:
            _tree(item, depth + 1)
    elif isinstance(value, str):
        if len(value) > 4096 or re.search(r"[\x00-\x1f\x7f]", value):
            raise ProviderError("提供商配置文字不合法，已停止操作")
    elif value is not None and type(value) not in (bool, int):
        raise ProviderError("提供商配置值不合法，已停止操作")


def _validate(data):
    """Build a reviewed static subset, never pass arbitrary core configuration."""
    if not isinstance(data, dict) or set(data) - _TOP_KEYS:
        raise ProviderError("配置含未通过安全验证的字段；仅支持静态节点、手动策略组和基础规则")
    nodes, groups, rules = data.get("proxies", []), data.get("proxy-groups", []), data.get("rules", [])
    if (not isinstance(nodes, list) or not 1 <= len(nodes) <= _MAX_NODES
            or not isinstance(groups, list) or len(groups) > _MAX_GROUPS
            or not isinstance(rules, list) or len(rules) > _MAX_RULES):
        raise ProviderError("提供商节点、策略组或规则数量不合法，已停止操作")
    names = {"DIRECT", "REJECT", settings.GROUP_NAME}
    seen = set()
    for node in nodes:
        if (not isinstance(node, dict) or set(node) - _NODE_KEYS
                or not _name(node.get("name")) or node["name"] in names | seen
                or node.get("type") not in ("ss", "vmess", "vless", "trojan", "http", "socks5")
                or type(node.get("port")) is not int or not 1 <= node["port"] <= 65535
                or node.get("skip-cert-verify", False) is not False):
            raise ProviderError("节点类型、参数或证书校验设置未通过安全验证，已停止操作")
        try:
            network.host_name(node.get("server"))
        except network.NetworkError:
            raise ProviderError("节点服务器必须是公网地址，已停止操作") from None
        _tree(node)
        for key, allowed in _OPTIONS.items():
            if key in node and (not isinstance(node[key], dict) or set(node[key]) - allowed):
                raise ProviderError("节点传输参数未通过安全验证，已停止操作")
        for key in ("udp", "tls", "tfo", "udp-over-tcp"):
            if key in node and type(node[key]) is not bool:
                raise ProviderError("节点开关参数不合法，已停止操作")
        seen.add(node["name"])
    group_names = set()
    for group in groups:
        if (not isinstance(group, dict) or set(group) - {"name", "type", "proxies"}
                or not _name(group.get("name")) or group["name"] in seen | {"DIRECT", "REJECT"} | group_names
                or group.get("type") not in ("select", "selector")
                or not isinstance(group.get("proxies"), list)
                or not 1 <= len(group["proxies"]) <= _MAX_NODES):
            raise ProviderError("仅支持有界的手动节点策略组，已停止操作")
        group_names.add(group["name"])
    # Limit dependencies to nodes/builtins, so cyclic or recursive groups cannot run.
    for group in groups:
        if any(not isinstance(name, str) or name not in seen | {"DIRECT", "REJECT"}
               for name in group["proxies"]):
            raise ProviderError("策略组包含未验证节点或嵌套策略组，已停止操作")
    targets = seen | group_names | {"DIRECT", "REJECT", settings.GROUP_NAME}
    for rule in rules:
        if not isinstance(rule, str) or len(rule) > 1024 or re.search(r"[\x00-\x20\x7f]", rule):
            raise ProviderError("代理规则格式不合法，已停止操作")
        parts = rule.split(",")
        if parts[0] == "MATCH":
            valid = len(parts) == 2 and parts[1] in targets
        else:
            valid = (len(parts) in (3, 4) and parts[0] in
                     {"DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD", "IP-CIDR", "IP-CIDR6"}
                     and parts[2] in targets and (len(parts) == 3 or
                         parts[0] in {"IP-CIDR", "IP-CIDR6"} and parts[3] == "no-resolve"))
            if valid and parts[0] in {"IP-CIDR", "IP-CIDR6"}:
                try:
                    ipaddress.ip_network(parts[1], strict=False)
                except ValueError:
                    valid = False
            elif valid:
                valid = bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,253}", parts[1]))
        if not valid:
            raise ProviderError("规则含未验证的外部数据或规则类型，已停止操作")
    return copy.deepcopy({"proxies": nodes, "proxy-groups": groups, "rules": rules})


class _Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ProviderError("配置包含重复或不合法字段，已停止操作")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def _parse(raw):
    if not isinstance(raw, bytes) or len(raw) > _MAX_BYTES:
        raise ProviderError("配置超过 8MB，已停止操作")
    try:
        text = raw.decode("utf-8-sig")
        depth = count = 0
        for event in yaml.parse(text, Loader=_Loader):
            count += 1
            if count > 100000 or isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
                raise ProviderError("配置含引用或过多内容，已停止操作")
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                depth += 1
                if depth > 16:
                    raise ProviderError("配置嵌套过深，已停止操作")
            elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth -= 1
        return _validate(yaml.load(text, Loader=_Loader))
    except ProviderError:
        raise
    except Exception:
        raise ProviderError("配置格式无法安全识别，请检查 YAML 后重试") from None


def _load_yaml(path: Path) -> dict:
    try:
        return _parse(storage.read(path, _MAX_BYTES))
    except (storage.StorageError, FileNotFoundError) as exc:
        raise ProviderError("配置文件无法安全读取，请重新选择文件",
                            cleanup_incomplete=bool(getattr(exc, "cleanup_incomplete", False))) from None


def _load_provider(bundle=None) -> dict:
    """Decode the member already captured with its committed settings revision."""
    try:
        bundle = configuration.read_bundle() if bundle is None else bundle
        if bundle.provider is None:
            raise ProviderError("还没有导入本地配置，请重新选择 YAML 文件")
        return _parse(vault.unseal(bundle.provider, "provider"))
    except (storage.StorageError, vault.VaultError) as exc:
        raise ProviderError(str(exc), cleanup_incomplete=bool(getattr(exc, "cleanup_incomplete", False))) from None
    except FileNotFoundError:
        raise ProviderError("还没有导入本地配置，请重新选择 YAML 文件") from None


def analyze(data: dict) -> dict:
    """统计节点/策略组/提供商数量；全是空则视为无节点。"""
    proxies = [item for item in (data.get("proxies") or [])
               if isinstance(item, dict) and item.get("name")]
    groups = [item for item in (data.get("proxy-groups") or [])
              if isinstance(item, dict) and item.get("name")]
    providers = data.get("proxy-providers") or {}
    if not isinstance(providers, dict):
        providers = {}
    return {
        "nodes": len(proxies),
        "groups": len(groups),
        "providers": len(providers),
        "has_nodes": bool(proxies or providers),
    }


def _selector_group(data: dict) -> str:
    """复用配置里已有的 Selector 组（规则可能正指向它），没有就建一个包全部节点。"""
    groups = data.get("proxy-groups") or []
    for group in groups:
        if not isinstance(group, dict):
            continue
        if str(group.get("type") or "").lower() in ("select", "selector"):
            name = str(group.get("name") or "")
            if name:
                return name
    proxies = [str(item.get("name")) for item in (data.get("proxies") or [])
               if isinstance(item, dict) and item.get("name")]
    providers = list((data.get("proxy-providers") or {}).keys())
    if not proxies and not providers:
        raise ProviderError("配置里没有可用节点（proxies / proxy-providers 都为空）")
    group = {"name": settings.GROUP_NAME, "type": "select"}
    if proxies:
        group["proxies"] = proxies
    if providers:
        group["use"] = [str(name) for name in providers]
    groups = [group] + [g for g in groups if isinstance(g, dict)]
    data["proxy-groups"] = groups
    if not data.get("rules"):
        data["rules"] = [f"MATCH,{settings.GROUP_NAME}"]
    return settings.GROUP_NAME


def _subscription_config(cfg: dict) -> tuple[dict, str]:
    try:
        data = _parse(network.fetch_subscription(cfg.get("provider_url")))
    except network.NetworkError as exc:
        raise ProviderError("提供商网络请求未能安全完成，请检查网络或配置后重试",
                            cleanup_incomplete=bool(getattr(exc, "cleanup_incomplete", False))) from None
    return data, _selector_group(data)


def _local_config(cfg: dict, bundle) -> tuple[dict, str]:
    data = _load_provider(bundle)
    info = analyze(data)
    if not info["has_nodes"]:
        raise ProviderError("配置里没有可用节点（proxies / proxy-providers 都为空）")
    return data, _selector_group(data)


def build_runtime(cfg: dict | None = None) -> tuple[Path, str]:
    """Create a private immutable snapshot; owner must snapshot.release(path)."""
    supplied = cfg
    try:
        if supplied is not None and (type(supplied) is not dict or not supplied.get("_revision")):
            raise ProviderError("运行配置必须携带读取时的版本，请重新读取后重试")
        bundle = configuration.read_bundle(expected_revision=None if supplied is None else supplied["_revision"])
    except storage.StorageError as exc:
        error = ProviderError(str(exc))
        error.cleanup_incomplete = bool(getattr(exc, "cleanup_incomplete", False))
        raise error from None
    cfg = dict(bundle.settings)
    if supplied is not None:
        # Only the owned process's session identity/listeners may override this
        # captured bundle. Provider/mode always come from the committed record.
        for key in ("api_port", "mixed_port", "secret"):
            cfg[key] = supplied[key]
    if (cfg.get("mode") not in settings.MODES or type(cfg.get("mixed_port")) is not int
            or type(cfg.get("api_port")) is not int
            or not 1024 <= cfg["mixed_port"] <= 65535 or not 1024 <= cfg["api_port"] <= 65535
            or cfg["mixed_port"] == cfg["api_port"]
            or not isinstance(cfg.get("secret"), str) or not re.fullmatch(r"[a-f0-9]{64}", cfg["secret"])):
        raise ProviderError("代理运行参数不合法，已停止操作")
    if str(cfg.get("provider_kind")) == "url":
        data, group = _subscription_config(cfg)
    else:
        data, group = _local_config(cfg, bundle)
    if not data["rules"]:
        data["rules"] = [f"MATCH,{group}"]

    # Pin node DNS once, before handing the static snapshot to the core.
    deadline = time.monotonic() + 15
    for node in data["proxies"]:
        original = node["server"]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProviderError("节点地址校验超过总时限，已停止操作")
        try:
            node["server"] = network.public_ip(original, timeout=min(5.0, remaining))
        except network.NetworkError as exc:
            raise ProviderError("节点地址无法安全校验，已停止操作",
                                cleanup_incomplete=bool(getattr(exc, "cleanup_incomplete", False))) from None
        if time.monotonic() >= deadline:
            raise ProviderError("节点地址校验超过总时限，已停止操作")
        if node["server"] != original:
            if node["type"] == "trojan":
                node.setdefault("sni", original)
            elif node.get("tls"):
                node.setdefault("servername", original)
    # No providers, rulesets, DNS listeners, scripts, plugins or geodata downloads.
    for key in ("port", "socks-port", "redir-port", "tproxy-port"):
        data.pop(key, None)
    tun = data.get("tun")
    tun = dict(tun) if isinstance(tun, dict) else {}
    tun["enable"] = False
    data["tun"] = tun
    data["mixed-port"] = int(cfg["mixed_port"])
    data["allow-lan"] = False
    data["bind-address"] = "127.0.0.1"
    data["mode"] = str(cfg.get("mode") or "rule")
    data["log-level"] = "silent"
    data["geo-auto-update"] = False
    data["find-process-mode"] = "off"
    data["profile"] = {"store-selected": False, "store-fake-ip": False}
    data["external-controller"] = f"127.0.0.1:{int(cfg['api_port'])}"
    data["secret"] = str(cfg["secret"])
    data.setdefault("ipv6", False)

    raw = yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode("utf-8")
    if time.monotonic() >= deadline:
        raise ProviderError("节点地址校验超过总时限，已停止操作")
    try:
        path = snapshot.create(raw)
    except snapshot.SnapshotError as exc:
        error = ProviderError(str(exc))
        error.cleanup_incomplete = exc.cleanup_incomplete
        raise error from None
    return path, group


def import_local(source: str | Path, cfg: dict | None = None, *, expected_revision=None) -> dict:
    """Validate/seal before atomically publishing one immutable member reference.

    cfg is a legacy caller hint, never a whole-object write. Explicit CAS uses
    expected_revision. The selected source and the legacy provider stay untouched.
    """
    src = Path(source)
    if src.suffix.lower() not in (".yaml", ".yml", ".txt"):
        raise ProviderError("请选择 YAML 配置文件（.yaml / .yml）")
    try:
        src = storage.checked(src)
        if src.is_relative_to(settings.proxy_dir()):
            raise ProviderError("请选择代理目录之外的原始 YAML 文件；不会覆盖所选源文件")
    except storage.StorageError as exc:
        raise ProviderError("配置文件路径无法安全读取，请重新选择原始 YAML 文件",
                            cleanup_incomplete=bool(getattr(exc, "cleanup_incomplete", False))) from None
    data = _load_yaml(src)
    info = analyze(data)
    if not info["has_nodes"]:
        raise ProviderError("配置里没有可用节点（proxies / proxy-providers 都为空）")
    try:
        sealed = vault.seal(yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode("utf-8"), "provider")
    except vault.VaultError as exc:
        raise ProviderError("提供商配置无法安全加密，未提交配置",
                            cleanup_incomplete=bool(getattr(exc, "cleanup_incomplete", False))) from None
    committed = configuration.commit_provider({"provider_kind": "file", "provider_url": ""},
                                               sealed=sealed, expected_revision=expected_revision)
    info.update(configuration.commit_receipt(committed))
    return info


def set_subscription(url: str, cfg: dict | None = None, *, expected_revision=None) -> dict:
    try:
        url = network.https_url(url)
    except network.NetworkError as exc:
        raise ProviderError(str(exc)) from None
    committed = configuration.commit_provider({"provider_kind": "url", "provider_url": url},
                                               expected_revision=expected_revision)
    return {"kind": "url", "ready": True, **configuration.commit_receipt(committed)}


def summary(cfg: dict | None = None) -> dict:
    """页面顶部的提供商概要；失败只返回可读状态，不抛给 UI。"""
    try:
        if cfg is not None and not cfg.get("_revision"):
            raise storage.StorageError("配置版本缺失，请重新读取")
        bundle = configuration.read_bundle(expected_revision=None if cfg is None else cfg["_revision"])
        cfg = bundle.settings
    except storage.StorageError as exc:
        return {"kind": "file", "ready": False, "path": "", "text": str(exc)}
    kind = str(cfg.get("provider_kind") or "file")
    if kind == "url":
        try:
            network.https_url(cfg.get("provider_url"))
        except network.NetworkError:
            return {"kind": "url", "ready": False, "text": "订阅链接未通过安全校验，请重新填写"}
        return {"kind": "url", "ready": True, "text": "已配置 HTTPS 订阅；启动或重新加载时验证内容"}
    path = settings.settings_path()
    try:
        info = analyze(_load_provider(bundle))
    except ProviderError as exc:
        return {"kind": "file", "ready": False, "path": str(path), "text": str(exc)}
    parts = []
    if info["nodes"]:
        parts.append(f"{info['nodes']} 个节点")
    if info["groups"]:
        parts.append(f"{info['groups']} 个策略组")
    if info["providers"]:
        parts.append(f"{info['providers']} 个提供商")
    return {"kind": "file", "ready": info["has_nodes"], "path": str(path),
            "text": "本地配置：" + ("、".join(parts) if parts else "空")}
