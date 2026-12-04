"""Bounded HTTP presentation of a server-bound, seekable L3 media lease.

No paths or files are accepted here. The application service supplies an
opener bound to one prepared capability; every HTTP request closes its lease.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import re
import socket
import threading
import time

_log = logging.getLogger(__name__)
_MIMES = frozenset({'video/mp4', 'video/webm', 'video/quicktime',
    'video/x-matroska', 'video/x-msvideo', 'video/x-flv', 'video/mp2t'})
_RANGE = re.compile(r'bytes=([0-9]{0,20})-([0-9]{0,20})')
_MAX_BYTES = 8 * 1024**3
_CHUNK = 64 * 1024
_MAX_SECONDS = 15.0
_MAX_WRITES = 1024 * 1024


class RangeNotSatisfiable(ValueError):
    pass


def selected_range(value, size):
    """Return status, offset, length for exactly one bounded byte range."""
    if type(size) is not int or not 0 < size <= _MAX_BYTES:
        raise ValueError('invalid media size')
    if value is None:
        return 200, 0, size
    if type(value) is not str or not 0 < len(value) <= 128:
        raise RangeNotSatisfiable()
    match = _RANGE.fullmatch(value.strip())
    if match is None:
        raise RangeNotSatisfiable()
    first, last = match.groups()
    if not first and not last:
        raise RangeNotSatisfiable()
    if first:
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
        if start >= size or start > end:
            raise RangeNotSatisfiable()
    else:
        suffix = int(last)
        if suffix <= 0:
            raise RangeNotSatisfiable()
        start, end = max(0, size - suffix), size - 1
    return 206, start, end - start + 1


@dataclass(frozen=True)
class ControlledMediaResponse:
    """Internal response, minted from immutable service-owned metadata."""
    size: int
    content_type: str
    open_range: object


def send_controlled_media(handler, response):
    """Send GET or HEAD through a lease, retaining uncertain close state.

    Cooperative native calls are checked before and after. A separate timer
    closes the socket at the request deadline, including a blocked write; it
    cannot interrupt synchronous native IO. No retry or alternate file open.
    """
    lease = timer = None
    active = expired = False
    timer_started = have_timeout = headers_started = failed = False
    original_timeout = deadline = None
    guard = threading.Lock()
    connection = handler.connection
    status = 409
    writes = 0

    def expire():
        nonlocal expired
        with guard:
            if active:
                expired = True
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def budget():
        lease.check()
        remaining = deadline - time.monotonic()
        with guard:
            stopped = expired
        if stopped or remaining <= 0:
            raise OSError('media deadline')
        connection.settimeout(min(_MAX_SECONDS, remaining))

    def read_chunk(remaining):
        budget()
        expected = min(_CHUNK, remaining)
        data = lease.read(expected)
        budget()
        if type(data) is not bytes or len(data) != expected:
            raise OSError('media length')
        return data

    def write_all(data):
        nonlocal writes
        view, offset = memoryview(data), 0
        while offset < len(view):
            budget()
            writes += 1
            if writes > _MAX_WRITES:
                raise OSError('media write limit')
            count = handler.wfile.write(view[offset:])
            if type(count) is not int or not 0 < count <= len(view) - offset:
                raise OSError('media write')
            offset += count
            budget()

    try:
        if (type(response) is not ControlledMediaResponse
                or type(response.size) is not int or not 0 < response.size <= _MAX_BYTES
                or type(response.content_type) is not str or response.content_type not in _MIMES
                or not callable(response.open_range) or handler.command not in ('GET', 'HEAD')):
            raise ValueError('media response')
        head = handler.command == 'HEAD'
        # HTTP Range only applies to GET. HEAD authenticates and validates the
        # same capability, advertises the complete size, and has no body.
        values = handler.headers.get_all('Range', [])
        if head:
            code, offset, length = 200, 0, response.size
        else:
            try:
                if len(values) > 1:
                    raise RangeNotSatisfiable()
                code, offset, length = selected_range(values[0] if values else None, response.size)
            except RangeNotSatisfiable:
                code, offset, length = 416, 0, 1
        original_timeout = connection.gettimeout()
        have_timeout = True
        lease = response.open_range(offset, 1 if head or code == 416 else length)
        deadline = lease.deadline
        if (type(lease.size) is not int or lease.size != response.size
                or type(lease.content_type) is not str or lease.content_type != response.content_type
                or type(lease.length) is not int or lease.length != (1 if head or code == 416 else length)
                or type(deadline) not in (int, float) or not math.isfinite(deadline)
                or not 0 < deadline - time.monotonic() <= _MAX_SECONDS):
            raise ValueError('media metadata')
        budget()
        timer = threading.Timer(max(0.001, deadline - time.monotonic()), expire)
        timer.daemon = True
        with guard:
            active = True
        timer.start()
        timer_started = True
        first = None if head or code == 416 else read_chunk(length)
        headers = {'Accept-Ranges': 'bytes'}
        if code == 206:
            headers['Content-Range'] = f'bytes {offset}-{offset + length - 1}/{response.size}'
        elif code == 416:
            headers['Content-Range'] = f'bytes */{response.size}'
        budget()
        headers_started = True
        handler._headers(code, response.content_type, 0 if code == 416 else length, headers)
        budget()
        if not head and code != 416:
            write_all(first)
            remaining = length - len(first)
            while remaining:
                data = read_chunk(remaining)
                write_all(data)
                remaining -= len(data)
            lease.verify_end()
        budget()
        handler.wfile.flush()
        budget()
    except Exception as error:
        failed = True
        _log.error('WebUI media stream rejected; error_type=%s', type(error).__name__)
    finally:
        with guard:
            active = False
            failed = failed or expired
        if timer is not None:
            try:
                timer.cancel()
                if timer_started:
                    timer.join(timeout=1)
            except BaseException:
                failed = True
        if lease is not None:
            try:
                closed = lease.close() is True
            except BaseException:
                closed = False
            if not closed:
                failed = True
                _log.error('WebUI media stream close failed; error_type=MediaCloseError')
        if deadline is not None and type(deadline) in (int, float):
            failed = failed or time.monotonic() >= deadline
        if have_timeout:
            try:
                connection.settimeout(original_timeout)
            except OSError:
                failed = True
    if failed:
        handler.close_connection = True
        if not headers_started:
            # A fixed empty error also obeys HEAD and cannot leak source data.
            handler._headers(status, 'text/plain; charset=utf-8', 0)
