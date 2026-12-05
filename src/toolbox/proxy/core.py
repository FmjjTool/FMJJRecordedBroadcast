"""mihomo 内核进程管理与本地控制接口。

生命周期：页面/启动引导调用 start() → 生成受保护的独立运行快照 → 启动内核子进程
（纳入 Windows Job Object，主程序退出即整树结束）→ 轮询 /version 就绪。
停止时优先终止 Job Object，再兜底终止进程，确认后清理本次运行快照。

内核只监听 127.0.0.1 的混合端口与控制器端口，本程序通过进程环境变量使用它，
不改系统代理、不启用 TUN。
"""

from __future__ import annotations

import os
import re
import secrets
import socket
import threading
import time
import urllib.parse
from pathlib import Path

from . import environ, install, network, process, provider, settings, snapshot


class ProxyError(RuntimeError):
    """代理相关失败：message 可直接显示给用户。"""

    def __init__(self, message):
        super().__init__(message)
        self.__suppress_context__ = True


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    if type(port) is not int or not 1024 <= port <= 65535 or host != "127.0.0.1":
        return False
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.5)
            return probe.connect_ex((host, int(port))) != 0
    except OSError:
        return False


class MihomoCore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc = None
        self._job = None
        self._log = None
        self._version = ""
        self._group = ""
        self._cfg: dict | None = None
        self._uncertain = False
        self._reload_pending = False
        self._runtime: Path | None = None
        self._runtimes: list[Path] = []
        self._applied_revision: str | None = None
        self._apply_receipt = {"committed_revision": None, "applied_revision": None,
                               "apply_state": "not_running", "cleanup_state": "known_complete"}

    # ---------- 内核文件 ----------

    def candidates(self) -> list[Path]:
        cfg = settings.load()
        items: list[Path] = []
        if cfg.get("core_path"):
            items.append(Path(str(cfg["core_path"])))
        items.append(settings.bin_dir() / "mihomo.exe")
        root = Path(__file__).resolve().parents[3]
        items.append(root / "src" / "bin" / "mihomo.exe")
        items.append(root / "bin" / "mihomo.exe")
        local = os.environ.get("LOCALAPPDATA") or ""
        if local:
            base = Path(local)
            items += [
                base / "Programs" / "Clash Verge" / "verge-mihomo.exe",
                base / "Programs" / "Clash Verge" / "mihomo.exe",
                base / "io.github.clash-verge-rev.clash-verge-rev" / "verge-mihomo.exe",
                base / "Programs" / "clash-verge" / "verge-mihomo.exe",
            ]
        for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
            folder = os.environ.get(env_key)
            if folder:
                items.append(Path(folder) / "Clash Verge" / "verge-mihomo.exe")
        for name in ("mihomo", "verge-mihomo", "clash-meta"):
            found = _which(name)
            if found:
                items.append(found)
        return items

    def resolve_core(self) -> Path | None:
        # File existence, PATH, bundled and custom candidates are not trust.
        # Detection is read-only and shares the execution boundary's verifier.
        return install.installed()

    def _require_core(self, path: Path | None = None) -> Path:
        try:
            return install.require_verified_core(path)
        except Exception:
            raise ProxyError("代理内核未通过完整性校验，请到「全局设置 → 运行环境与组件」"
                             "重新安装固定版本") from None

    # ---------- 进程状态 ----------

    def _mark_unknown(self) -> None:
        self._uncertain = True
        self._applied_revision = None
        self._apply_receipt.update(applied_revision=None, apply_state="unknown",
                                   cleanup_state="blocked_unknown")
        self._apply_receipt.pop("acceptance", None)

    def is_running(self) -> bool:
        with self._lock:
            proc = self._proc
            try:
                return bool(proc is not None and proc.poll() is None)
            except BaseException as primary:
                self._mark_unknown()
                route_failure = None
                try:
                    environ.disable()
                except BaseException as failure:
                    route_failure = failure
                if not isinstance(primary, Exception):
                    raise
                if route_failure is not None and not isinstance(route_failure, Exception):
                    raise route_failure
                raise ProxyError("代理进程状态无法确认，请先停止本程序代理") from None

    def status(self) -> dict:
        with self._lock:
            core = self.resolve_core()
            running = self.is_running()
            proc = self._proc
            return {
                "running": running,
                "pid": proc.pid if running and proc is not None else 0,
                "version": self._version,
                "core_path": str(core) if core else "",
                "group": self._group,
                "proxy_url": environ.url(),
                "cleanup_incomplete": self._uncertain or self._reload_pending,
                "configuration_apply": dict(self._apply_receipt),
            }

    # ---------- 本地控制接口 ----------

    def _api(self, method: str, path: str, body: dict | None = None,
             params: dict | None = None, timeout: float = 4.0):
        with self._lock:
            if self._uncertain or self._reload_pending or not self.is_running() or self._cfg is None:
                raise ProxyError("本程序没有正在运行的受控代理，请先启动内核")
            allowed = False
            if method == "GET" and path in ("/version", "/proxies"):
                allowed = body is None and not params
            elif method == "GET" and path == "/group/" + urllib.parse.quote(self._group, safe="") + "/delay":
                allowed = (body is None and isinstance(params, dict)
                           and set(params) == {"url", "timeout"} and params["url"] == settings.DEFAULT_TEST_URL
                           and type(params["timeout"]) is int and 100 <= params["timeout"] <= 10000)
            elif method == "PUT" and path == "/proxies/" + urllib.parse.quote(self._group, safe=""):
                allowed = isinstance(body, dict) and set(body) == {"name"} and provider._name(body["name"]) and not params
            elif method == "PATCH" and path == "/configs":
                allowed = isinstance(body, dict) and set(body) == {"mode"} and body["mode"] in settings.MODES and not params
            elif method == "PUT" and path == "/configs":
                allowed = (bool(self._runtimes)
                           and body == {"force": True, "path": str(self._runtimes[-1])}
                           and params == {"force": "true"})
            if not allowed:
                raise ProxyError("代理控制操作或参数未通过安全校验，已停止操作")
            try:
                snapshot.require(self._runtimes[-1] if method == "PUT" and path == "/configs" else self._runtime)
            except BaseException as primary:
                self._mark_unknown()
                route_failure = None
                try:
                    environ.disable()
                except BaseException as failure:
                    route_failure = failure
                if not isinstance(primary, Exception):
                    raise
                if route_failure is not None and not isinstance(route_failure, Exception):
                    raise route_failure
                raise ProxyError("代理运行快照保护状态无法确认，请先停止本程序代理") from None
            if params:
                path += "?" + urllib.parse.urlencode(params)
            try:
                return network.controller(self._cfg["api_port"], self._cfg["secret"], method,
                                          path, body=body, timeout=timeout)
            except BaseException as exc:
                route_failure = None
                if getattr(exc, "cleanup_incomplete", False):
                    self._mark_unknown()
                    try:
                        environ.disable()
                    except BaseException as failure:
                        route_failure = failure
                if not isinstance(exc, Exception):
                    raise
                if route_failure is not None and not isinstance(route_failure, Exception):
                    raise route_failure
                if isinstance(exc, network.NetworkError):
                    raise ProxyError(str(exc)) from None
                raise

    def version(self, *, timeout: float = 2.0) -> str:
        info = self._api("GET", "/version", timeout=timeout)
        value = info.get("version")
        if value not in (install.CORE_VERSION, install.CORE_VERSION.removeprefix("v")):
            raise ProxyError("代理控制服务版本与受信任内核不符，已停止操作")
        self._version = value
        return self._version

    def proxies(self) -> dict:
        data = self._api("GET", "/proxies")
        proxies = data.get("proxies")
        if not isinstance(proxies, dict) or len(proxies) > 512:
            raise ProxyError("代理节点响应格式或数量不合法，已停止操作")
        result = {}
        for name, item in proxies.items():
            if not provider._name(name) or not isinstance(item, dict):
                raise ProxyError("代理节点响应格式不合法，已停止操作")
            kind, now, nodes = item.get("type", ""), item.get("now", ""), item.get("all", [])
            if (not isinstance(kind, str) or len(kind) > 32 or not isinstance(now, str)
                    or now and not provider._name(now) or not isinstance(nodes, list)
                    or len(nodes) > 256 or any(not provider._name(node) for node in nodes)):
                raise ProxyError("代理节点响应格式不合法，已停止操作")
            result[name] = {"type": kind, "now": now, "all": nodes}
        return result

    def group_name(self) -> str:
        if self._group:
            return self._group
        cfg = self._cfg or {}
        proxies = self.proxies()
        group = str(cfg.get("group") or "")
        if group and group in proxies:
            self._group = group
            return group
        for name, item in proxies.items():
            if isinstance(item, dict) and str(item.get("type", "")).lower() in (
                    "selector", "select"):
                self._group = name
                return name
        return ""

    def group_info(self) -> dict:
        group = self.group_name()
        if not group:
            return {"name": "", "now": "", "all": []}
        item = self.proxies().get(group) or {}
        nodes = [str(name) for name in (item.get("all") or [])]
        return {"name": group, "now": str(item.get("now") or ""), "all": nodes}

    def select(self, node: str) -> None:
        info = self.group_info()
        group = info["name"]
        if not group:
            raise ProxyError("没有可切换节点的策略组")
        if not provider._name(node) or node not in info["all"]:
            raise ProxyError("所选节点不属于当前策略组，已停止操作")
        self._api("PUT", "/proxies/" + urllib.parse.quote(group, safe=""),
                  body={"name": str(node)})

    def delay_all(self, timeout_ms: int = 5000) -> dict:
        if type(timeout_ms) is not int or not 100 <= timeout_ms <= 10000:
            raise ProxyError("测速时限需要在 100–10000 毫秒之间")
        group = self.group_name()
        if not group:
            raise ProxyError("没有可测速的策略组")
        data = self._api(
            "GET",
            "/group/" + urllib.parse.quote(group, safe="") + "/delay",
            params={"url": settings.DEFAULT_TEST_URL, "timeout": int(timeout_ms)},
            timeout=max(6.0, timeout_ms / 1000 + 3),
        )
        if len(data) > 256 or any(not provider._name(k) or type(v) is not int or not 0 <= v <= 30000
                                  for k, v in data.items()):
            raise ProxyError("代理测速响应格式不合法，已停止操作")
        return data

    def set_mode(self, mode: str, *, expected_revision=None) -> dict:
        if type(mode) is not str or mode not in settings.MODES:
            raise ProxyError("未知的代理模式")
        if expected_revision is not None and (type(expected_revision) is not str
                or not re.fullmatch(r"[a-f0-9]{32}", expected_revision)):
            raise ProxyError("代理配置版本不合法，已停止模式切换")
        with self._lock:
            if self._uncertain or self._reload_pending or not self.is_running() or self._cfg is None:
                raise ProxyError("本程序没有正在运行的受控代理，请先启动内核")
            receipt = {"committed_revision": expected_revision, "applied_revision": self._applied_revision,
                       "apply_state": "failed_before_send", "cleanup_state": "known_complete"}
            self._apply_receipt = receipt
            request_started = False
            try:
                with settings.hold_revision(expected_revision=expected_revision) as cfg:
                    receipt["committed_revision"] = cfg["_revision"]
                    if cfg["mode"] != mode:
                        raise ProxyError("代理模式已由另一操作更新，请重新读取后重试")
                    lease = self._proc
                    # _api can still refuse before network I/O. Once entered,
                    # failures are conservatively unknown and never retried.
                    request_started = True
                    self._api("PATCH", "/configs", body={"mode": mode})
                    if self._proc is not lease or not self.is_running():
                        raise ProxyError("代理模式回执与当前进程状态不一致，请先停止本程序代理")
                    # A mode-only PATCH proves neither provider nor port apply.
                    self._applied_revision = None
                    receipt.update(applied_revision=None, apply_state="partial",
                                   acceptance="controller_mode_patch")
            except BaseException as exc:
                self._uncertain = self._uncertain or bool(getattr(exc, "cleanup_incomplete", False))
                receipt["cleanup_state"] = "blocked_unknown" if self._uncertain else "known_complete"
                if request_started and receipt["apply_state"] != "partial":
                    self._reload_pending = True
                    self._applied_revision = None
                    receipt.update(apply_state="unknown", applied_revision=None)
                if not isinstance(exc, Exception):
                    raise
                raise ProxyError("代理模式切换未能安全确认，请重新读取操作状态；状态未确认时请先停止本程序代理") from None
            # A release failure must be recorded before any success is returned.
            return dict(receipt)

    def reload(self, *, expected_revision=None) -> dict:
        if expected_revision is not None and (type(expected_revision) is not str
                or not re.fullmatch(r"[a-f0-9]{32}", expected_revision)):
            raise ProxyError("代理配置版本不合法，已停止重载")
        with self._lock:
            if self._uncertain or self._reload_pending or not self.is_running() or self._cfg is None:
                raise ProxyError("本程序没有正在运行的受控代理，请先启动内核")
            receipt = {"committed_revision": expected_revision, "applied_revision": self._applied_revision,
                       "apply_state": "failed_before_send", "cleanup_state": "known_complete"}
            self._apply_receipt = receipt
            try:
                cfg = settings.load()
            except BaseException as exc:
                self._uncertain = self._uncertain or bool(getattr(exc, "cleanup_incomplete", False))
                receipt["cleanup_state"] = "blocked_unknown" if self._uncertain else "known_complete"
                if not isinstance(exc, Exception):
                    raise
                raise ProxyError("代理配置读取或保护失败，已停止重载") from None
            if expected_revision is not None and cfg["_revision"] != expected_revision:
                raise ProxyError("代理配置已由另一操作更新，请重新读取后重试")
            revision = cfg["_revision"]
            receipt["committed_revision"] = revision
            session_differs = any(cfg[key] != self._cfg[key] for key in ("api_port", "mixed_port"))
            for key in ("api_port", "mixed_port", "secret"):
                cfg[key] = self._cfg[key]
            try:
                path, group = self._build_runtime(cfg)
            except BaseException as exc:
                self._uncertain = self._uncertain or bool(getattr(exc, "cleanup_incomplete", False))
                receipt["cleanup_state"] = "blocked_unknown" if self._uncertain else "known_complete"
                raise
            lease = self._proc
            request_started = False
            accepted = False
            try:
                # Runtime construction is revision-pinned but intentionally
                # happens outside the owner gate. Reacquire the gate for CAS,
                # one controller send and all acceptance/retirement updates.
                with settings.hold_revision(expected_revision=revision) as current:
                    receipt["committed_revision"] = current["_revision"]
                    request_started = True
                    self._api("PUT", "/configs", body={"force": True, "path": str(path)},
                              params={"force": "true"})
                    if self._proc is not lease or not self.is_running():
                        raise ProxyError("代理重载回执与当前进程状态不一致，请先停止本程序代理")
                    previous, self._runtime = self._runtime, path
                    self._group = group
                    self._applied_revision = None if session_differs else revision
                    receipt.update(apply_state="partial" if session_differs else "applied",
                                   applied_revision=self._applied_revision, accepted_revision=revision,
                                   acceptance="controller_config_put",
                                   session_ports={key: cfg[key] for key in ("api_port", "mixed_port")})
                    accepted = True
                    if previous is not None:
                        self._release_runtime(previous)
            except BaseException as exc:
                if accepted:
                    # Keep the accepted runtime and receipt; cleanup or gate
                    # release uncertainty blocks further control operations.
                    self._uncertain = True
                    receipt["cleanup_state"] = "blocked_unknown"
                elif request_started:
                    # The controller may have applied a request whose response
                    # was lost. Retain both snapshots and never retry.
                    self._reload_pending = True
                    self._applied_revision = None
                    receipt.update(apply_state="unknown", applied_revision=None)
                    self._uncertain = self._uncertain or bool(getattr(exc, "cleanup_incomplete", False))
                    receipt["cleanup_state"] = "blocked_unknown" if self._uncertain else "known_complete"
                else:
                    # A stale revision or gate-entry failure is pre-send.
                    # Release only this candidate, retaining it if uncertain.
                    try:
                        self._release_runtime(path)
                    except BaseException as cleanup_failure:
                        self._mark_unknown()
                        if not isinstance(exc, Exception):
                            raise exc
                        if not isinstance(cleanup_failure, Exception):
                            raise cleanup_failure
                        raise ProxyError("代理候选快照清理状态无法确认，请先停止本程序代理") from None
                    self._uncertain = self._uncertain or bool(getattr(exc, "cleanup_incomplete", False))
                    receipt["cleanup_state"] = "blocked_unknown" if self._uncertain else "known_complete"
                if not isinstance(exc, Exception):
                    raise
                if accepted:
                    if isinstance(exc, ProxyError):
                        raise
                    raise ProxyError("代理重载已接受，但快照或配置保护清理状态未确认，请先停止本程序代理") from None
                if request_started:
                    if isinstance(exc, ProxyError):
                        raise
                    raise ProxyError("代理重载状态未能安全确认，请先停止本程序代理") from None
                if self._uncertain:
                    raise ProxyError("代理配置或候选快照保护状态未确认，请先停止本程序代理") from None
                if getattr(exc, "commit_state", None) == "conflict":
                    raise ProxyError("代理配置已由另一操作更新，请重新读取后重试") from None
                if isinstance(exc, ProxyError):
                    raise
                raise ProxyError("代理重载未能在发送前安全确认，已停止操作") from None
            return dict(receipt)

    def check_exit(self, timeout: float = 10.0) -> str:
        """通过本程序代理访问出口 IP，验证链路真的通了。"""
        with self._lock:
            if (self._uncertain or self._reload_pending or not self.is_running() or self._cfg is None or
                    environ.url() != f"http://127.0.0.1:{self._cfg['mixed_port']}"):
                raise ProxyError("受控程序代理未启用，请先打开开关")
            try:
                return network.exit_ip(self._cfg["mixed_port"], timeout=timeout)
            except BaseException as exc:
                route_failure = None
                if getattr(exc, "cleanup_incomplete", False):
                    self._mark_unknown()
                    try:
                        environ.disable()
                    except BaseException as failure:
                        route_failure = failure
                if not isinstance(exc, Exception):
                    raise
                if route_failure is not None and not isinstance(route_failure, Exception):
                    raise route_failure
                if isinstance(exc, network.NetworkError):
                    raise ProxyError(str(exc)) from None
                raise

    # ---------- 启停 ----------

    def start(self) -> dict:
        with self._lock:
            if self._uncertain or self._reload_pending:
                raise ProxyError("上次代理保护或重载状态未确认，已停止新的启动")
            if self.is_running():
                self.version()
                return self.status()
            if self._proc is not None:
                self._cleanup_process()
            # Enforce independently of resolve_core/status or the calling UI,
            # before settings/runtime/log creation. Never stop an existing core.
            core = self._require_core()
            cfg = settings.load()
            cfg["secret"] = secrets.token_hex(32)  # Fresh identity for this owned process only.
            if not port_free(cfg["mixed_port"]) or not port_free(cfg["api_port"]):
                raise ProxyError(
                    f"端口被占用：混合端口 {cfg['mixed_port']}、控制端口 {cfg['api_port']}，"
                    "请在页面里换一组端口后重试")
            runtime, group = self._build_runtime(cfg)
            proc = job = None
            failed_launch = None
            receipt = {"committed_revision": cfg["_revision"], "applied_revision": None,
                       "apply_state": "failed_before_send", "cleanup_state": "known_complete"}
            self._apply_receipt = receipt
            try:
                # Preparation is detached. Recheck its exact revision before
                # creating a child, then exclude cooperating configuration
                # writers through readiness and the success receipt.
                with settings.hold_revision(expected_revision=cfg["_revision"]):
                    core = self._require_core(core)
                    try:
                        proc, job = process.start(
                            [str(core), "-d", str(settings.proxy_dir()), "-f", str(runtime)],
                            cwd=str(settings.proxy_dir()),
                        )
                    except BaseException as failure:
                        # The configuration gate may replace an unknown-cleanup
                        # exception. Keep the exact launch owner before exit.
                        failed_launch = failure
                        self._uncertain = self._uncertain or bool(
                            getattr(failure, "cleanup_incomplete", False))
                        raise
                    self._proc, self._job = proc, job
                    self._runtime, self._group, self._cfg = runtime, group, dict(cfg)
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        if not self.is_running():
                            raise ProxyError("代理内核提前退出，请检查提供商配置后重试")
                        try:
                            self.version(timeout=min(2.0, max(.001, deadline-time.monotonic())))
                        except ProxyError:
                            if self._uncertain:
                                raise
                            time.sleep(0.3)
                            continue
                        try:
                            threading.Thread(target=self._watch, args=(proc,), name="proxy-owned", daemon=True).start()
                        except Exception:
                            raise ProxyError("代理监护任务未能启动，已停止本次内核") from None
                        self._applied_revision = cfg["_revision"]
                        receipt.update(applied_revision=self._applied_revision, apply_state="applied",
                                       acceptance="owned_launch_ready")
                        result = self.status()
                        if (self._proc is not proc or self._uncertain or self._reload_pending
                                or not result["running"] or result["pid"] != proc.pid):
                            raise ProxyError("代理内核就绪状态未确认，已停止本次启动")
                        break
                    else:
                        raise ProxyError("代理内核启动超时，请检查端口与提供商配置")
                # Gate release is part of success, not an exception after it.
                return result
            except BaseException as exc:
                self._close_log()
                self._uncertain = self._uncertain or bool(getattr(exc, "cleanup_incomplete", False))
                cleanup_error = None
                if proc is not None:
                    # Consume only this launch's Job once; an old retained
                    # snapshot is not owned by this failed start operation.
                    self._job = None
                    try:
                        process.stop(proc, job)
                    except BaseException as failure:
                        self._uncertain = True
                        cleanup_error = failure
                    else:
                        self._proc = None
                        self._cfg = None
                        self._group = ""
                        self._version = ""
                elif getattr(failed_launch, "cleanup_incomplete", False):
                    # The process boundary already consumed its Job and may
                    # have retained an exact owner. Never retry that cleanup.
                    self._proc = getattr(failed_launch, "proc", None)
                    self._runtime = runtime
                if not self._uncertain:
                    try:
                        self._release_runtime(runtime)
                    except BaseException as failure:
                        self._uncertain = True
                        cleanup_error = failure
                    else:
                        if self._runtime == runtime:
                            self._runtime = None
                self._applied_revision = None
                receipt.update(applied_revision=None,
                               apply_state="unknown" if self._uncertain else "failed_before_send",
                               cleanup_state="blocked_unknown" if self._uncertain else "known_complete")
                receipt.pop("acceptance", None)
                if failed_launch is not None and not isinstance(failed_launch, Exception):
                    raise failed_launch
                if not isinstance(exc, Exception):
                    raise
                if cleanup_error is not None and not isinstance(cleanup_error, Exception):
                    raise cleanup_error
                if self._uncertain:
                    raise ProxyError("代理启动或配置保护收尾状态未确认，已停止后续操作") from None
                if getattr(exc, "commit_state", None) == "conflict":
                    raise ProxyError("代理配置已由另一操作更新，请重新读取后重试") from None
                if isinstance(exc, (ProxyError, process.ProcessError)):
                    raise ProxyError(str(exc)) from None
                raise ProxyError("代理启动保护失败，已停止操作") from None

    def _watch(self, proc):
        wait_failure = None
        try:
            proc.wait()
        except BaseException as failure:
            wait_failure = failure
        with self._lock:
            if self._proc is proc:
                if wait_failure is not None:
                    self._mark_unknown()
                cleanup_failure = None
                try:
                    self.stop()
                except BaseException as failure:
                    cleanup_failure = failure
                if wait_failure is not None and not isinstance(wait_failure, Exception):
                    raise wait_failure
                if cleanup_failure is not None and not isinstance(cleanup_failure, Exception):
                    raise cleanup_failure
                # Ordinary monitor cleanup errors remain blocked and contain no child output.
            elif wait_failure is not None and not isinstance(wait_failure, Exception):
                raise wait_failure

    def stop(self) -> None:
        with self._lock:
            route_failure = cleanup_failure = None
            try:
                environ.disable()
            except BaseException as failure:
                route_failure = failure
                self._mark_unknown()
            try:
                self._cleanup_process()
            except BaseException as failure:
                cleanup_failure = failure
            if route_failure is not None:
                self._mark_unknown()
                if not isinstance(route_failure, Exception):
                    raise route_failure
                if cleanup_failure is not None and not isinstance(cleanup_failure, Exception):
                    raise cleanup_failure
                raise ProxyError("程序代理环境恢复未确认，已尝试回收受控进程并暂停后续操作") from None
            if cleanup_failure is not None:
                raise cleanup_failure
            if self._uncertain:
                raise ProxyError("代理进程树回收状态未确认，请检查本次操作状态")

    def _cleanup_process(self) -> None:
        proc, job = self._proc, self._job
        self._job = None  # A job handle is consumed at most once, including failures.
        try:
            process.stop(proc, job)
            if self._uncertain:
                # An exact process owner may still be reaped, but an unknown
                # snapshot cleanup must not be replayed or reported complete.
                raise ProxyError("代理清理状态仍未确认，已保留本次归属并停止快照清理")
            for path in list(reversed(self._runtimes)):
                self._release_runtime(path)
        except BaseException as exc:
            self._uncertain = True
            self._applied_revision = None
            self._apply_receipt.update(applied_revision=None, apply_state="unknown",
                                       cleanup_state="blocked_unknown")
            self._apply_receipt.pop("acceptance", None)
            route_failure = None
            try:
                environ.disable()
            except BaseException as failure:
                route_failure = failure
            if not isinstance(exc, Exception):
                raise
            if route_failure is not None and not isinstance(route_failure, Exception):
                raise route_failure
            if isinstance(exc, (process.ProcessError, ProxyError)):
                raise ProxyError(str(exc)) from None
            raise ProxyError("代理清理状态未确认，已停止后续操作") from None
        self._proc = None
        self._job = None
        self._version = ""
        self._cfg = None
        self._group = ""
        self._runtime = None
        self._reload_pending = False
        self._applied_revision = None
        self._apply_receipt = {"committed_revision": None, "applied_revision": None,
                               "apply_state": "not_running",
                               "cleanup_state": "blocked_unknown" if self._uncertain else "known_complete"}
        self._close_log()

    def _build_runtime(self, cfg):
        try:
            path, group = provider.build_runtime(cfg)
        except BaseException as exc:
            route_failure = None
            if getattr(exc, "cleanup_incomplete", False):
                self._mark_unknown()
                try:
                    environ.disable()
                except BaseException as failure:
                    route_failure = failure
            if not isinstance(exc, Exception):
                raise
            if route_failure is not None and not isinstance(route_failure, Exception):
                raise route_failure
            raise
        self._runtimes.append(path)
        return path, group

    def _release_runtime(self, path) -> None:
        try:
            snapshot.release(path)
        except snapshot.SnapshotError as exc:
            self._uncertain = True
            raise ProxyError(str(exc)) from None
        self._runtimes.remove(path)

    def _close_log(self) -> None:
        if self._log is not None:
            try:
                self._log.close()
            except Exception:
                pass
            self._log = None


def _which(name: str) -> Path | None:
    import shutil

    found = shutil.which(name)
    return Path(found) if found else None


core = MihomoCore()
