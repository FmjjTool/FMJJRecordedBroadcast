"""Guest-only, fixed-route Bilibili public account-card transport.

Uses pinned public DNS and socket primitives only; never consults proxy, cookie,
browser or authentication state. Every failure poisons this invocation's budget.
"""
from __future__ import annotations

import ipaddress
import http.client
import math
import re
import socket
import ssl
import threading
import time

from music import complete_transport as transport

HOST = 'api.bilibili.com'
PATH = '/x/web-interface/card'
MAX_SECONDS = 15.0
MAX_BODY_BYTES = 2 * 1024 * 1024
_FAILURE = 'B站账号查询未能安全完成'
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_SLOTS = threading.BoundedSemaphore(2)
# Unknown close outcomes retain their owner and slot until this process exits.
_UNCERTAIN = []
_OWNER_LOCK = threading.Lock()
wire = transport.wire


class _Invocation:
    def __init__(self, budget):
        if not isinstance(budget, transport.Budget):
            raise transport.MetadataHTTPError('invalid_input', _FAILURE) from None
        self.budget = budget
        self.resources, self.watches = [], []
        self.cleanup_confirmed = False
        if (type(budget.deadline) not in (int, float)
                or not math.isfinite(budget.deadline)):
            self.fail('limited')
        self.deadline = min(budget.deadline, time.monotonic() + MAX_SECONDS)
        self.check()

    def fail(self, code):
        self.poison()
        raise transport.MetadataHTTPError(code, _FAILURE) from None

    def poison(self):
        with self.budget.lock:
            if not self.budget.failure:
                self.budget.failure = _FAILURE

    def check(self):
        try:
            self.budget.check()
        except transport.MetadataHTTPError as error:
            self.fail(error.code)
        if time.monotonic() >= self.deadline:
            self.fail('limited')

    def stopped(self):
        try:
            self.check()
            return False
        except transport.MetadataHTTPError:
            return True

    def charge(self, *, received=0, request=False):
        self.check()
        try:
            self.budget.charge(received=received, request=request)
        except transport.MetadataHTTPError as error:
            self.fail(error.code)
        if self.budget.requests > 4 or self.budget.received > 4 * 1024 * 1024:
            self.fail('limited')
        self.check()

    def close(self):
        failed = False
        for watch in self.watches:
            try:
                watch.stop()
            except BaseException:
                failed = True
        for resource in reversed(self.resources):
            try:
                resource.close()
            except BaseException:
                failed = True
        if failed:
            self.fail('cleanup')
        self.cleanup_confirmed = True


class _Watch:
    def __init__(self, sock, state, deadline):
        self.stopped = threading.Event()
        def watch():
            while not self.stopped.wait(min(.1, max(0, deadline - time.monotonic()))):
                if time.monotonic() >= deadline or state.stopped():
                    state.poison()
                    for operation in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
                        try:
                            operation()
                        except BaseException:
                            state.poison()
                    return
        self.thread = threading.Thread(target=watch, daemon=True, name='bili-account-limit')
        self.thread.start()

    def stop(self):
        self.stopped.set()
        self.thread.join(.5)
        if self.thread.is_alive():
            raise RuntimeError


class _HeaderReader:
    def __init__(self, stream, state):
        self.stream, self.state = stream, state
        self.remaining, self.lines, self.finished = 16384, 0, False
        self.framing_remaining = 16384

    def readline(self, limit=-1):
        self.state.check()
        if self.finished:
            line = self.stream.readline(min(self.framing_remaining + 1, limit) if limit >= 0
                                        else self.framing_remaining + 1)
            self.state.check()
            self.framing_remaining -= len(line)
            if self.framing_remaining < 0:
                self.state.fail('response_limited')
            return line
        line = self.stream.readline(min(self.remaining + 1, limit) if limit >= 0
                                    else self.remaining + 1)
        self.state.check()
        self.remaining -= len(line)
        self.lines += 1
        if self.remaining < 0 or self.lines > 66:
            self.state.fail('response_limited')
        if not line.endswith(b'\r\n'):
            self.state.fail('boundary')
        if self.lines > 1 and line != b'\r\n':
            name, separator, value = line[:-2].partition(b':')
            if (not separator or _TOKEN.fullmatch(name.decode('ascii')) is None
                    or any(c < 32 or c > 126 for c in value)):
                self.state.fail('boundary')
        if line == b'\r\n':
            self.finished = True
        return line

    def __getattr__(self, name):
        return getattr(self.stream, name)


class _Response(http.client.HTTPResponse):
    def __init__(self, *args, invocation, **kwargs):
        super().__init__(*args, **kwargs)
        self.fp = _HeaderReader(self.fp, invocation)
        self._invocation = invocation

    def _read_status(self):
        status = super()._read_status()
        if status[1] != 200:
            self._invocation.fail('unavailable')
        return status


class _Connection(wire._PinnedHTTPSConnection):
    def __init__(self, addresses, context, invocation):
        super().__init__(HOST, addresses,
                         min(5.0, max(.001, invocation.deadline - time.monotonic())),
                         context, invocation.stopped, invocation.deadline)
        self._invocation = invocation
        self.response_class = lambda *args, **kwargs: _Response(
            *args, invocation=invocation, **kwargs)

    def _watch(self, sock, deadline):
        previous = getattr(self, '_watcher', None)
        self.sock = self._download_socket = sock
        if previous is not None:
            previous.stop()
        watcher = _Watch(sock, self._invocation, deadline)
        self._watcher = watcher
        self._download_watch_stop = watcher.stopped
        self._invocation.watches.append(watcher)

    def connect(self):
        state = self._invocation
        state.check()
        family, address = self._addresses[0]
        raw = socket.socket(family, socket.SOCK_STREAM)
        state.resources.append(raw)
        connect_deadline = min(state.deadline, time.monotonic() + 5)
        self._watch(raw, connect_deadline)
        raw.settimeout(max(.001, connect_deadline - time.monotonic()))
        raw.connect((address, 443) if family == socket.AF_INET else (address, 443, 0, 0))
        state.check()
        if time.monotonic() >= connect_deadline:
            state.fail('limited')
        try:
            matches = ipaddress.ip_address(raw.getpeername()[0]) == ipaddress.ip_address(address)
        except (ValueError, TypeError, IndexError):
            matches = False
        if not matches:
            state.fail('boundary')
        secured = self._context.wrap_socket(raw, server_hostname=HOST,
                                            do_handshake_on_connect=False)
        state.resources.append(secured)
        state.check()
        if time.monotonic() >= connect_deadline:
            state.fail('limited')
        tls_deadline = min(state.deadline, time.monotonic() + 5)
        self._watch(secured, tls_deadline)
        secured.settimeout(max(.001, tls_deadline - time.monotonic()))
        secured.do_handshake()
        state.check()
        if time.monotonic() >= tls_deadline:
            state.fail('limited')
        self._watch(secured, state.deadline)


def _card_shape(content, state):
    document = transport.decode_json(content, state.check)
    if type(document.get('code')) is not int:
        state.fail('parse_changed')
    if document['code'] != 0:
        state.fail('unavailable')
    else:
        data = document.get('data')
        card = data.get('card') if type(data) is dict else None
        name = card.get('name') if type(card) is dict else None
        if (type(name) is not str or not name.strip() or len(name) > 120
                or any(ord(c) < 32 or ord(c) == 127 or c in '|\u0085\u2028\u2029'
                       for c in name)):
            state.fail('parse_changed')
        try:
            name.encode('utf-8')
        except UnicodeError:
            state.fail('parse_changed')
    state.check()


def fetch_card(mid, budget):
    """Return validated JSON bytes from this one exact public GET contract."""
    state = _Invocation(budget)
    acquired = False
    try:
        if (type(mid) not in (str, int)
                or re.fullmatch(r'[1-9][0-9]{0,19}', str(mid), re.ASCII) is None):
            state.fail('invalid_target')
        acquired = _SLOTS.acquire(blocking=False)
        if not acquired:
            state.fail('busy')
        path = PATH + '?mid=' + str(mid)
        state.charge(request=True)
        addresses = wire._addresses(HOST, state.stopped, state.deadline)
        state.check()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        if (not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED
                or context.minimum_version < ssl.TLSVersion.TLSv1_2
                or getattr(context, 'keylog_filename', None)):
            state.fail('boundary')
        state.check()
        connection = _Connection(addresses, context, state)
        state.resources.append(connection)
        connection.connect()
        state.check()
        connection.putrequest('GET', path, skip_accept_encoding=True)
        for name, value in {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json',
                'Referer': 'https://www.bilibili.com/', 'Accept-Encoding': 'identity',
                'Connection': 'close'}.items():
            state.check()
            connection.putheader(name, value)
        connection.endheaders()
        state.check()
        raw = connection.getresponse()
        state.resources.append(raw)
        state.check()
        pairs = raw.getheaders()
        if len(pairs) > 64 or sum(len(k) + len(v) + 4 for k, v in pairs) > 16384:
            state.fail('response_limited')
        seen = set()
        for name, value in pairs:
            key = name.lower()
            if (not _TOKEN.fullmatch(name)
                    or any(ord(c) < 32 or ord(c) > 126 for c in value)
                    or key in seen and key in {'content-type', 'content-encoding',
                            'content-length', 'transfer-encoding', 'location'}):
                state.fail('boundary')
            seen.add(key)
        if type(raw.status) is not int or raw.status != 200:
            state.fail('unavailable')
        response = wire.DownloadResponse(connection, raw, state.stopped, state.deadline)
        mime, separator, params = response.headers.get('content-type', '').partition(';')
        if (mime.strip().lower() not in {'application/json', 'text/json'}
                or separator and re.fullmatch(r'\s*charset\s*=\s*["\']?(?:utf-8|utf8)["\']?\s*',
                                              params, re.I) is None):
            state.fail('parse_changed')
        if response.content_length is not None and response.content_length > MAX_BODY_BYTES:
            state.fail('response_limited')
        content = bytearray()
        for chunk in response.iter_content(16384):
            state.charge(received=len(chunk))
            if len(chunk) > MAX_BODY_BYTES - len(content):
                state.fail('response_limited')
            content.extend(chunk)
        _card_shape(bytes(content), state)
    except transport.MetadataHTTPError as error:
        state.fail(error.code)
    except Exception:
        state.fail('boundary')
    finally:
        try:
            state.close()
        finally:
            if acquired:
                if state.cleanup_confirmed:
                    _SLOTS.release()
                else:
                    with _OWNER_LOCK:
                        _UNCERTAIN.append(state)
    state.check()
    return bytes(content)
