"""程序内代理：内置 mihomo 内核 + 用户自备提供商。

对外只暴露 enable / disable / bootstrap / shutdown 与少量只读查询；
提供商内容、端口、密钥都落在 config/proxy/。

生效范围只是本程序：启用时设置进程级代理解释环境变量，退出时恢复；
不改 Windows 系统代理，也不启用 TUN。其他模块要判断是否需要显式代理时，
读 program_proxy_url() 即可（requests / httpx / git 默认会读环境变量）。
"""

from __future__ import annotations

import logging
import threading

from . import environ, install, provider, settings
from .core import ProxyError, core
from .configuration import ConfigurationError, commit_receipt
from .install import download_core
from .provider import ProviderError

__all__ = [
    "ProxyError", "ProviderError", "core", "environ", "install", "provider",
    "settings", "bootstrap", "enable", "disable", "shutdown",
    "program_proxy_url", "download_core",
]

_log = logging.getLogger(__name__)
_shutdown_epoch = 0


def _unknown() -> None:
    core._uncertain = True
    core._applied_revision = None
    receipt = getattr(core, "_apply_receipt", None)
    if isinstance(receipt, dict):
        receipt.update(applied_revision=None, apply_state="unknown", cleanup_state="blocked_unknown")
        receipt.pop("acceptance", None)


def _receipt(action, *, status=None, committed=None, failure=None, cleanup_failed=False, cleanup=None):
    result = {"action": action, "commit_state": "not_requested", "committed_revision": None,
              "applied_revision": None, "apply_state": "not_requested",
              "cleanup_state": "known_complete"}
    if committed is not None:
        result.update(commit_receipt(committed))
    elif isinstance(failure, ConfigurationError) or getattr(failure, "commit_state", None) is not None:
        # Configuration preserves fatal identity and attaches the same owner receipt.
        result.update(commit_state=failure.commit_state,
                      committed_revision=getattr(failure, "committed_revision", None))
    cleanup_failed = cleanup_failed or bool(getattr(failure, "cleanup_incomplete", False))
    applied = getattr(core, "_apply_receipt", None)
    if not isinstance(applied, dict) and isinstance(status, dict):
        applied = status.get("configuration_apply")
    if isinstance(applied, dict):
        result["applied_revision"] = applied.get("applied_revision")
        # Saving the enabled switch is not evidence that a new runtime was applied.
        result["apply_state"] = applied.get("apply_state", "unknown")
        if applied.get("cleanup_state") != "known_complete":
            cleanup_failed = True
    if cleanup_failed or getattr(core, "_uncertain", False) or getattr(core, "_reload_pending", False):
        result.update(applied_revision=None, apply_state="unknown", cleanup_state="blocked_unknown")
    try:
        result["route_state"] = "enabled" if environ.is_enabled() else "disabled"
    except BaseException as route_failure:
        _unknown()
        result.update(route_state="unknown", applied_revision=None, apply_state="unknown",
                      cleanup_state="blocked_unknown")
        if cleanup is not None:
            # Observing a failure receipt must not replace an earlier fatal owner failure.
            cleanup.append(route_failure)
        elif not isinstance(route_failure, Exception):
            raise
    return result


def _raise_failure(primary, receipt, cleanup=()):
    # Preserve fatal identity; ordinary cleanup must never mask the first failure.
    failure = primary
    if isinstance(primary, Exception):
        failure = next((item for item in cleanup if not isinstance(item, Exception)), primary)
    if isinstance(failure, Exception) and not isinstance(failure, (ProxyError, ProviderError, ConfigurationError)):
        failure = ProxyError("程序代理操作未能安全完成，请核对当前状态")
    failure.service_receipt = dict(receipt)
    raise failure from None


def program_proxy_url() -> str:
    """本程序当前使用的代理地址；未启用返回空串。"""
    return environ.url()


def enable() -> dict:
    """启动内核并让本程序请求走它；失败抛 ProxyError/ProviderError。"""
    with core._lock:
        already_running, already_enabled = core.is_running(), environ.is_enabled()
        status = committed = None
        try:
            status = core.start()
            if core._cfg is None or not core.is_running():
                raise ProxyError("代理内核未就绪，请重试")
            url = environ.enable(core._cfg["mixed_port"])
            committed = settings.update(enabled=True)
            receipt = _receipt("enable", status=status, committed=committed)
            return {**status, **receipt, "service_receipt": receipt, "proxy_url": url}
        except BaseException as primary:
            cleanup = []
            if not already_enabled:
                try:
                    environ.disable()
                except BaseException as failure:
                    cleanup.append(failure)
            if not already_running:
                try:
                    core.stop()
                except BaseException as failure:
                    cleanup.append(failure)
            if cleanup:
                _unknown()
            receipt = _receipt("enable", status=status, committed=committed, failure=primary,
                               cleanup_failed=bool(cleanup), cleanup=cleanup)
            _raise_failure(primary, receipt, cleanup)


def disable() -> dict:
    """关闭程序代理并停止内核（幂等）。"""
    with core._lock:
        cleanup = []
        try:
            environ.disable()
        except BaseException as failure:
            cleanup.append(failure)
            _unknown()
        try:
            core.stop()
        except BaseException as failure:
            cleanup.append(failure)
        if cleanup:
            _unknown()
            receipt = _receipt("disable", failure=cleanup[0], cleanup_failed=True, cleanup=cleanup)
            _raise_failure(cleanup[0], receipt, cleanup[1:])
        try:
            committed = settings.update(enabled=False)
        except BaseException as failure:
            cleanup = []
            receipt = _receipt("disable", failure=failure, cleanup=cleanup)
            _raise_failure(failure, receipt, cleanup)
        try:
            receipt = _receipt("disable", committed=committed)
            status = core.status()
        except BaseException as failure:
            _unknown()
            cleanup = []
            receipt = _receipt("disable", committed=committed, failure=failure,
                               cleanup_failed=True, cleanup=cleanup)
            _raise_failure(failure, receipt, cleanup)
        return {**status, **receipt, "service_receipt": receipt}


def bootstrap() -> None:
    """启动时若上次是启用状态，在后台恢复内核与代理，不阻塞界面。"""
    with core._lock:
        epoch = _shutdown_epoch
        try:
            cfg = settings.load()
        except Exception:  # 配置损坏不应阻止主程序启动
            _log.warning("代理设置读取失败，未恢复程序代理")
            return
        if not cfg.get("enabled"):
            return

    def work():
        try:
            with core._lock:
                if epoch != _shutdown_epoch:
                    return
                enable()
                _log.info("程序代理已恢复：%s", environ.url())
        except Exception:
            _log.warning("程序代理恢复失败，请检查组件与提供商配置")

    threading.Thread(target=work, name="proxy-bootstrap", daemon=True).start()


def shutdown() -> None:
    """退出收尾：停内核、恢复环境变量。"""
    global _shutdown_epoch
    with core._lock:
        _shutdown_epoch += 1
        failures = []
        try:
            environ.disable()
        except BaseException as failure:
            failures.append(failure)
            _unknown()
        try:
            core.stop()
        except BaseException as failure:
            failures.append(failure)
        if failures:
            _unknown()
            fatal = next((failure for failure in failures if not isinstance(failure, Exception)), None)
            if fatal is not None:
                raise fatal
            _log.warning("程序代理收尾未完成，请检查受控子任务状态")
