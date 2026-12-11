"""Model lifetimes and optional synthetic diagnostics, without Qt state.

Diagnostic success is display-only; normal model calls never depend on it.
"""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import hmac
import json
import secrets
import threading

from . import config
from .client import CancelledError, ChatClient, is_local_base_url, list_models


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


class _GuardedCancel:
    """Use existing retry/stream/native cancellation checks for revocation too.

    is_set returns a boolean rather than raising into a native monitor thread.
    The calling thread translates revocation back to its precise gate error.
    """

    def __init__(self, guard, cancel):
        self._guard = guard
        self._cancel = cancel

    def check(self):
        if self._cancel is not None and self._cancel.is_set():
            raise CancelledError("已停止")
        self._guard()

    def is_set(self):
        from .pipeline import PreflightError
        try:
            self.check()
        except (CancelledError, PreflightError):
            return True
        return False


class _GuardedClient:
    """Bind each request, internal retry and streamed response to one grant."""

    def __init__(self, client, guard, cancel):
        self._client = client
        self._guard = _GuardedCancel(guard, cancel).check

    @property
    def requests_made(self):
        return self._client.requests_made

    def _call(self, method, *args, **kwargs):
        cancel = _GuardedCancel(self._guard, kwargs.get("cancel"))
        cancel.check()
        kwargs["cancel"] = cancel
        try:
            result = method(*args, **kwargs)
        except CancelledError:
            cancel.check()
            raise
        cancel.check()
        return result

    def chat(self, *args, **kwargs):
        return self._call(self._client.chat, *args, **kwargs)

    def test_connection(self, *args, **kwargs):
        return self._call(self._client.test_connection, *args, **kwargs)


@contextmanager
def _guarded_session(settings, guard, *, cancel=None, progress=None):
    flag = _GuardedCancel(guard, cancel)
    flag.check()

    def loading(percent, message):
        flag.check()
        if progress:
            progress(percent, message)
        flag.check()

    try:
        with client_session(settings, cancel=flag, progress=loading) as remote:
            flag.check()
            yield _GuardedClient(remote, guard, cancel)
        # Do not publish a reply or test success before backend cleanup finishes.
        flag.check()
    except CancelledError:
        flag.check()
        raise


@contextmanager
def model_session(settings, *, cancel=None, progress=None, check_guard=None):
    """Open a normal model task with cancellation, not a diagnostic grant."""
    with _guarded_session(settings, check_guard or (lambda: None),
                          cancel=cancel, progress=progress) as remote:
        yield remote


def summarize(text, filename, settings, *, progress=None, cancel=None,
              folder="", check_guard=None):
    """Run the selected summary backend; optional testing is never required."""
    from . import pipeline
    pipeline._check_cancel(cancel)
    if check_guard is not None:
        check_guard()
    if settings.mode == "rule":
        result = pipeline.run_rule(text, filename, folder=folder)
        pipeline._check_cancel(cancel)
        return result

    def loading(_percent, message):
        if progress:
            progress("load", None, message)

    with model_session(settings, cancel=cancel, progress=loading,
                       check_guard=check_guard) as remote:
        extra = ({"max_tokens": settings.local["max_tokens"]}
                 if settings.mode == "local" else {})
        result = pipeline.run(text, filename, remote, progress=progress,
                              cancel=cancel, folder=folder, **extra)
    return result


class PreflightGate:
    """Owner-scoped diagnostic state; never a permission to use the model.

    The private fingerprint only rejects stale test results. It never controls
    normal summaries or follow-ups and is not persisted or displayed.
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
            raise PreflightError("当前配置没有有效测试结果；如需诊断可重新测试，不影响正式使用")

    def _snapshot_guard(self, settings, fingerprint, generation):
        from .pipeline import PreflightError

        def check():
            with self._lock:
                if generation != self._generation:
                    raise PreflightError("预检已失效，请重新完成测试消息预检")
                try:
                    current = self._snapshot(settings)
                except Exception:
                    current = None
                if (current is None or fingerprint is None
                        or not hmac.compare_digest(current, fingerprint)):
                    self.invalidate()
                    raise PreflightError("模型配置已变化，请重新完成测试消息预检")

        return check

    def guard(self, settings):
        """Capture one grant generation; re-preflight cannot revive old work."""
        with self._lock:
            self.require(settings)
            check = self._snapshot_guard(settings, self._fingerprint, self._generation)
        check()
        return check

    @contextmanager
    def model_session(self, settings, *, cancel=None, progress=None, check_guard=None):
        """Compatibility entry for normal use, independent of test results."""
        with model_session(settings, cancel=cancel, progress=progress,
                           check_guard=check_guard) as remote:
            yield remote

    def run(self, settings, *, progress=None, cancel=None):
        from . import pipeline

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
            check = self._snapshot_guard(settings, fingerprint, generation)

            def loading(_percent, _message):
                if progress:
                    progress(pipeline.PreflightEvent(
                        "connection", "模型连接", "running", "正在准备所选模型连接"))

            with _guarded_session(settings, check, cancel=cancel, progress=loading) as remote:
                extra = ({"max_tokens": settings.local["max_tokens"]}
                         if settings.mode == "local" else {})
                result = pipeline.run_preflight(remote, progress=progress,
                                                cancel=cancel, **extra)
            pipeline._check_cancel(cancel)
            with self._lock:
                check()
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
                  folder="", check_guard=None):
        """Compatibility entry; diagnostic status never controls execution."""
        return summarize(text, filename, settings, progress=progress, cancel=cancel,
                         folder=folder, check_guard=check_guard)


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
