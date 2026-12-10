"""One client lifetime per summary/test, shared by desktop and WebUI."""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import hmac
import json
import secrets
import threading

from . import config
from .client import ChatClient, is_local_base_url, list_models


@contextmanager
def client_session(settings: config.Settings, cancel=None, progress=None):
    """Open the explicitly selected backend; never install or silently fall back."""
    if settings.mode == "local":
        from .optional_runtime import LocalSession

        with LocalSession(settings.local, cancel=cancel, progress=progress) as client:
            yield client
        return
    if settings.mode != "ai":
        raise ValueError("本地规则模式不需要连接模型")
    allow_empty = is_local_base_url(settings.base_url)
    api_key = config.load_api_key()
    if not api_key and not allow_empty:
        raise ValueError("请先保存模型接口的 API Key")
    if not settings.model:
        raise ValueError("请填写模型名称")
    yield ChatClient(settings.base_url, api_key, settings.model,
                     allow_empty_key=allow_empty,
                     api_format=settings.api_format)


class PreflightGate:
    """One owner-scoped, in-memory grant; never persist keys or test success.

    Changes revoke rather than cache grants for old settings. The keyed digest
    includes the current secret without retaining it, and is never displayed.
    The lock protects invalidation and completion races, not network calls.
    """

    def __init__(self):
        self._salt = secrets.token_bytes(32)
        self._lock = threading.RLock()
        self._fingerprint = None
        self._generation = 0
        self._probing = False

    def _snapshot(self, settings):
        if settings.mode == "ai":
            values = ["ai", settings.base_url.strip(), settings.api_format,
                      settings.model.strip(), config.load_api_key()]
        elif settings.mode == "local":
            values = ["local", config.normalize_options(settings.local)]
        else:
            return None
        payload = json.dumps(values, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hmac.new(self._salt, payload, sha256).digest()

    def invalidate(self):
        with self._lock:
            self._generation += 1
            self._fingerprint = None

    def is_ready(self, settings) -> bool:
        with self._lock:
            if self._fingerprint is None:
                return False
            try:
                current = self._snapshot(settings)
            except Exception:
                current = None
            if current is None or not hmac.compare_digest(current, self._fingerprint):
                self.invalidate()
                return False
            return True

    def require(self, settings):
        from .pipeline import PreflightError
        if not self.is_ready(settings):
            raise PreflightError("当前模型配置尚未通过逐层预检，请先完成测试消息预检")

    def run(self, settings, *, progress=None, cancel=None):
        from . import pipeline
        from .client import CancelledError

        with self._lock:
            if self._probing:
                raise pipeline.PreflightError("逐层预检正在进行中，请等待或停止后重试")
            self.invalidate()
            generation = self._generation
            self._probing = True
        try:
            pipeline._check_cancel(cancel)
            fingerprint = self._snapshot(settings)
            if fingerprint is None:
                raise pipeline.PreflightError("本地规则模式无需模型预检")

            def loading(_percent, _message):
                pipeline._check_cancel(cancel)
                if progress:
                    progress(pipeline.PreflightEvent(
                        "connection", "模型连接", "running", "正在准备所选模型连接"))

            with client_session(settings, cancel=cancel, progress=loading) as remote:
                # Check again after opening a backend, before any model request.
                if self._snapshot(settings) != fingerprint:
                    raise pipeline.PreflightError("模型配置在测试期间变化，请重新预检")
                extra = ({"max_tokens": settings.local["max_tokens"]}
                         if settings.mode == "local" else {})
                result = pipeline.run_preflight(remote, progress=progress,
                                                cancel=cancel, **extra)
            # Cleanup failures and late cancellation must never publish a grant.
            pipeline._check_cancel(cancel)
            with self._lock:
                if generation != self._generation or self._snapshot(settings) != fingerprint:
                    raise pipeline.PreflightError("模型配置在测试期间变化，请重新预检")
                self._fingerprint = fingerprint
            return result
        except (CancelledError, pipeline.PreflightError):
            self.invalidate()
            raise
        except Exception as error:
            self.invalidate()
            raise pipeline.PreflightError(pipeline.preflight_error(error)) from None
        finally:
            with self._lock:
                self._probing = False

    def summarize(self, text, filename, settings, *, progress=None, cancel=None,
                  folder=""):
        """Guard the actual model execution, even when called without a page."""
        from . import pipeline
        pipeline._check_cancel(cancel)
        if settings.mode == "rule":
            return pipeline.run_rule(text, filename, folder=folder)
        self.require(settings)
        with client_session(settings, cancel=cancel, progress=(
                lambda percent, message: progress("load", None, message)
                if progress else None)) as remote:
            self.require(settings)
            extra = ({"max_tokens": settings.local["max_tokens"]}
                     if settings.mode == "local" else {})
            return pipeline.run(text, filename, remote, progress=progress,
                                cancel=cancel, folder=folder, **extra)


def fetch_models(base_url: str, api_format: str, api_key: str = "", cancel=None) -> dict:
    """Fetch provider model IDs using a typed or already-saved key, without saving it."""
    base_url = str(base_url or "").strip()
    selected_format = str(api_format or "").strip()
    key = str(api_key or "").strip()
    if not key:
        key = config.load_api_key()
    if not key and not is_local_base_url(base_url):
        raise ValueError("请先填写或保存模型接口的 API Key")
    return list_models(base_url, key, selected_format, cancel=cancel)
