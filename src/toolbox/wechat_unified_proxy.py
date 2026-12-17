"""L4 shared listener for explicitly enabled reading and video observers.

One CONNECT listener dispatches the three exact hosts. Disabled hosts and other
public HTTPS destinations remain opaque; native network state belongs to the
shared worker, not this object. No request, response or credential is persisted.
"""
from __future__ import annotations

import socket
import threading

from toolbox.wechat_capture_proxy import (
    CaptureProxyError, _CaptureServer, _CaptureHandler, _RequestObserver,
    _connect_host, _DIAGNOSTIC_STAGES as _READING_STAGES,
)
from toolbox.wechat_video_proxy import VideoCaptureProxy, _VideoHandler
from toolbox.wechat_video_protocol import DIAGNOSTIC_STAGES as _VIDEO_STAGES
from toolbox.wechat_unified_native import READING_HOST, VIDEO_HOST, LITEAPP_HOST

DIAGNOSTIC_STAGES = frozenset(_READING_STAGES | _VIDEO_STAGES)


class _UnifiedHandler(_CaptureHandler):
    _video_request = staticmethod(_VideoHandler._video_request)

    def handle(self):
        owner, client, upstream = self.server.owner, self.request, None
        intercepted_host = None
        owner._track(client)
        owner._record_stage('proxy_connections')
        try:
            client.settimeout(8)
            raw = bytearray()
            while not raw.endswith(b'\r\n\r\n'):
                if owner._stopping.is_set() or len(raw) >= 32768:
                    return
                piece = client.recv(1)
                if not piece:
                    return
                raw.extend(piece)
            method, authority, version = bytes(raw).split(b'\r\n', 1)[0].decode('ascii').split(' ')
            host = _connect_host(authority)
            if method != 'CONNECT' or host is None or version not in ('HTTP/1.0', 'HTTP/1.1'):
                client.sendall(b'HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n')
                return
            owner._record_stage('connect_requests')
            intercept = owner._mode_enabled(host)
            if host == READING_HOST:
                owner._record_stage('wechat_connects')
            elif host in (VIDEO_HOST, LITEAPP_HOST):
                owner._record_stage('video_connects')
            for address in owner._resolve_public(host)[:4]:
                if owner._stopping.is_set():
                    return
                try:
                    upstream = owner._socket_factory((address, 443), timeout=5)
                    owner._track(upstream)
                    break
                except OSError:
                    continue
            if upstream is None:
                return
            if intercept:
                old = upstream
                upstream = owner._upstream_context.wrap_socket(old, server_hostname=host)
                owner._replace(old, upstream)
                owner._record_stage('upstream_tls')
                if upstream.selected_alpn_protocol() not in (None, 'http/1.1'):
                    return
            client.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            if not intercept:
                return self._relay(owner, client, upstream, None)
            old = client
            client = owner._server_context.wrap_socket(old, server_side=True)
            owner._replace(old, client)
            owner._record_stage('client_tls')
            if client.selected_alpn_protocol() not in (None, 'http/1.1'):
                return
            if not owner._register_intercept(host, client, upstream):
                return
            intercepted_host = host
            if host in (VIDEO_HOST, LITEAPP_HOST):
                return self._video_request(owner, client, upstream)
            observer = _RequestObserver(
                owner._capture_reading,
                lambda: owner._record_stage('http_requests'),
                lambda: owner._record_stage('observer_disabled'))
            self._relay(owner, client, upstream, observer)
        except Exception:
            owner._record_stage('proxy_errors')
        finally:
            if intercepted_host is not None:
                owner._unregister_intercept(intercepted_host, client, upstream)
            for connection in (client, upstream):
                if connection is not None:
                    owner._untrack(connection)
                    try:
                        connection.close()
                    except OSError:
                        pass


class UnifiedCaptureProxy(VideoCaptureProxy):
    """Modes share one private callback, listener and bounded socket pool."""

    def __init__(self, *, server_context, on_capture, on_reading,
                 reading_enabled=False, video_enabled=False, **kwargs):
        self._mode_lock = threading.RLock()
        self._reading_enabled = self._video_enabled = False
        self._intercepts = {READING_HOST: set(), VIDEO_HOST: set(), LITEAPP_HOST: set()}
        self._video_callback, self._reading_callback = on_capture, on_reading
        super().__init__(server_context=server_context, on_capture=self._capture_video, **kwargs)
        self.set_modes(reading_enabled=reading_enabled, video_enabled=video_enabled)

    def set_modes(self, *, reading_enabled: bool, video_enabled: bool):
        if type(reading_enabled) is not bool or type(video_enabled) is not bool:
            raise ValueError('Invalid capture mode')
        closing = []
        with self._mode_lock:
            for host, was_enabled, enabled in (
                    (READING_HOST, self._reading_enabled, reading_enabled),
                    (VIDEO_HOST, self._video_enabled, video_enabled),
                    (LITEAPP_HOST, self._video_enabled, video_enabled)):
                if was_enabled and not enabled:
                    closing.extend(self._intercepts[host])
                    self._intercepts[host].clear()
            self._reading_enabled, self._video_enabled = reading_enabled, video_enabled
        # An already decrypted connection cannot become an opaque TLS tunnel.
        # Close only that mode's intercepted sockets; subsequent connections tunnel.
        for connection in closing:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                connection.close()
            except OSError:
                pass

    def _mode_enabled(self, host):
        with self._mode_lock:
            return ((host == READING_HOST and self._reading_enabled)
                    or (host in (VIDEO_HOST, LITEAPP_HOST) and self._video_enabled))

    def _register_intercept(self, host, *connections):
        with self._mode_lock:
            if not self._mode_enabled(host):
                return False
            self._intercepts[host].update(connections)
            return True

    def _unregister_intercept(self, host, *connections):
        with self._mode_lock:
            self._intercepts[host].difference_update(connections)

    def _capture_reading(self, value):
        with self._mode_lock:
            if self._reading_enabled:
                self._reading_callback(value)

    def _capture_video(self, value):
        with self._mode_lock:
            if self._video_enabled:
                self._video_callback(value)

    def _record_stage(self, stage):
        if stage in DIAGNOSTIC_STAGES and self._on_diagnostic is not None:
            try:
                self._on_diagnostic(stage)
            except Exception:
                pass

    def start(self):
        if self._server is not None or self._stopping.is_set():
            raise CaptureProxyError()
        self._server = _CaptureServer(self)
        self._server.RequestHandlerClass = _UnifiedHandler
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={'poll_interval': 0.1}, daemon=True,
                                        name='wechat-unified-proxy')
        try:
            self._thread.start()
        except Exception:
            self._server.server_close()
            raise CaptureProxyError() from None
        return self
