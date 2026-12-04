"""Validate owned download temporaries before their exclusive publication.

The caller must retain its native temporary owner and all ancestor pins until
validation and publication finish, with every writer closed.  This module adds
a read handle denying writes/deletion for the entire validation.  Images are
decoded only in the existing owned image worker; videos are parsed only by the
selected trusted FFprobe with fixed local demuxers and protocols.  Video packet
and container checks do not establish that every compressed frame decodes.
Synchronous filesystem/process-creation calls cannot be forcibly preempted.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import threading
import time

from .media_download_http import Budget, MediaDownloadError, MAX_FILE_BYTES
from .native_media_directory import locked_directory

MAX_IMAGE_BYTES = 128 * 1024 * 1024
MAX_SIDE = 32768
MAX_PIXELS = 80_000_000
MAX_FRAMES = 256
MAX_TOTAL_PIXELS = 256_000_000
MAX_PROBE_BYTES = 1024 * 1024
MAX_VALIDATE_SECONDS = 30.
MAX_DURATION = 7 * 24 * 3600
_IMAGES = {'.jpg': 'JPEG', '.jpeg': 'JPEG', '.png': 'PNG', '.gif': 'GIF',
           '.webp': 'WEBP', '.heic': 'HEIF', '.heif': 'HEIF'}
_VIDEOS = {'.mp4': 'mov', '.mov': 'mov', '.webm': 'matroska'}
_MESSAGE = '媒体完整性校验未通过，未完成文件未发布'
_IMAGE_SLOTS = threading.BoundedSemaphore(2)


def _reject(code='format'):
    raise MediaDownloadError(code, _MESSAGE) from None


def _check(budget, deadline):
    budget.check(effect=True)
    if time.monotonic() >= deadline:
        _reject('timeout')


def _seconds(budget, deadline):
    _check(budget, deadline)
    return min(MAX_VALIDATE_SECONDS, deadline - time.monotonic())


@contextmanager
def _image_slot(budget):
    # Admission precedes compressed-body allocation, not just child creation.
    # Waiters use the shared download deadline; each admitted validation then
    # receives at most 30 seconds, including any other feature's worker use.
    while not _IMAGE_SLOTS.acquire(timeout=.05):
        budget.check(effect=True)
    try:
        budget.check(effect=True)
        yield
    finally:
        _IMAGE_SLOTS.release()


def _image_validate(data, **kwargs):
    from .tcdoc.image_probe import validate_image
    return validate_image(data, **kwargs)


def _probe_executable():
    from .utils import find_ffprobe_exe
    return find_ffprobe_exe(strict=True)


def _run_probe(command, **kwargs):
    from .media_process import run_media
    return run_media(command, probe=True, **kwargs)


def _identity(stream):
    info = os.fstat(stream.fileno())
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _image(stream, extension, budget, deadline, size):
    if size > MAX_IMAGE_BYTES:
        _reject('size')
    body = bytearray()
    while len(body) < size:
        _check(budget, deadline)
        block = stream.read(min(64 * 1024, size - len(body)))
        if not block:
            _reject()
        body.extend(block)
    if stream.read(1):
        _reject()
    _check(budget, deadline)
    data = bytes(body)
    del body
    while True:
        _check(budget, deadline)
        try:
            result = _image_validate(data, max_bytes=MAX_IMAGE_BYTES,
                max_side=MAX_SIDE, max_pixels=MAX_PIXELS, max_frames=MAX_FRAMES,
                max_total_pixels=MAX_TOTAL_PIXELS, allowed_formats=(_IMAGES[extension],),
                timeout=_seconds(budget, deadline), check=lambda: _check(budget, deadline))
            break
        except Exception as exc:
            from .tcdoc.image_probe import ImageProbeError
            if not isinstance(exc, ImageProbeError) or exc.reason != 'busy':
                raise
            _check(budget, deadline)
            time.sleep(min(.05, max(0., deadline-time.monotonic())))
    if (type(result) is not dict or result.get('format') != _IMAGES[extension]
            or any(type(result.get(key)) is not int
                   for key in ('width', 'height', 'frames', 'pixels'))
            or not 0 < min(result['width'], result['height'])
                <= max(result['width'], result['height']) <= MAX_SIDE
            or result['width'] * result['height'] > MAX_PIXELS
            or not 0 < result['frames'] <= MAX_FRAMES
            or not max(result['width'] * result['height'], result['frames'])
                <= result['pixels'] <= MAX_TOTAL_PIXELS):
        _reject()
    return {key: result[key] for key in ('format', 'width', 'height', 'frames', 'pixels')}


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _document(data):
    if type(data) is not bytes or not 0 < len(data) <= MAX_PROBE_BYTES:
        _reject()
    result = json.loads(data.decode('utf-8'), object_pairs_hook=_pairs,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    stack, nodes = [(result, 0)], 0
    while stack:
        value, depth = stack.pop()
        nodes += 1
        if nodes > 20000 or depth > 12:
            _reject()
        if type(value) is dict:
            if len(value) > 128 or any(type(key) is not str or len(key) > 128 for key in value):
                _reject()
            stack.extend((child, depth + 1) for child in value.values())
        elif type(value) is list:
            if len(value) > 128:
                _reject()
            stack.extend((child, depth + 1) for child in value)
        elif type(value) is str:
            if len(value) > 8192:
                _reject()
        elif value is not None and type(value) not in (int, float, bool):
            _reject()
        elif type(value) is float and not math.isfinite(value):
            _reject()
    return result


def _number(value, minimum, maximum):
    if (type(value) not in (str, int, float) or type(value) is str
            and re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]{1,12})?', value) is None):
        _reject()
    number = float(value)
    if not math.isfinite(number) or not minimum <= number <= maximum:
        _reject()
    return number


def _integer(value, minimum, maximum):
    if type(value) is str and re.fullmatch(r'[0-9]{1,12}', value):
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        _reject()
    return value


def _video_schema(result, extension, size):
    if (type(result) is not dict or set(result) - {'format', 'streams', 'programs', 'stream_groups'}
            or any(result.get(key, []) != [] for key in ('programs', 'stream_groups'))
            or type(result.get('format')) is not dict
            or type(result.get('streams')) is not list or not 0 < len(result['streams']) <= 64):
        _reject()
    container = result['format']
    names = container.get('format_name')
    if type(names) is not str:
        _reject()
    names = set(names.split(','))
    allowed = {'matroska', 'webm'} if extension == '.webm' else {'mov', 'mp4', 'm4a', '3gp', '3g2', 'mj2'}
    if not names or not names <= allowed or not names & ({'webm'} if extension == '.webm' else {'mov', 'mp4'}):
        _reject()
    duration = _number(container.get('duration'), 0.000001, MAX_DURATION)
    if _integer(container.get('size'), 1, MAX_FILE_BYTES) != size:
        _reject()
    videos, seen = [], set()
    for stream in result['streams']:
        if type(stream) is not dict:
            _reject()
        index = _integer(stream.get('index'), 0, 65535)
        if index in seen:
            _reject()
        seen.add(index)
        kind, codec = stream.get('codec_type'), stream.get('codec_name')
        if (kind not in {'video', 'audio', 'subtitle', 'data', 'attachment'}
                or type(codec) is not str or re.fullmatch(r'[a-z0-9_]{1,64}', codec) is None
                or codec in {'unknown', 'none'}):
            _reject()
        if stream.get('duration') not in (None, 'N/A'):
            _number(stream['duration'], 0, MAX_DURATION)
        if kind == 'video':
            width, height = (_integer(stream.get(key), 1, MAX_SIDE) for key in ('width', 'height'))
            if width * height > MAX_PIXELS:
                _reject()
            disposition = stream.get('disposition', {})
            if (type(disposition) is not dict or set(disposition) - {'attached_pic'}
                    or type(disposition.get('attached_pic', 0)) is not int
                    or disposition.get('attached_pic', 0) not in (0, 1)):
                _reject()
            _integer(stream.get('nb_read_packets'), 1, 1_000_000_000)
            if not disposition.get('attached_pic', 0):
                rate = stream.get('r_frame_rate')
                if type(rate) is not str or re.fullmatch(r'[0-9]{1,9}/[1-9][0-9]{0,8}', rate) is None:
                    _reject()
                numerator, denominator = map(int, rate.split('/'))
                if not 0 < numerator / denominator <= 1000:
                    _reject()
                if extension == '.webm' and codec not in {'vp8', 'vp9', 'av1'}:
                    _reject()
                videos.append((width, height))
        elif kind == 'audio':
            _integer(stream.get('channels'), 1, 64)
            _integer(stream.get('sample_rate'), 1, 768000)
            if extension == '.webm' and codec not in {'opus', 'vorbis'}:
                _reject()
    if not videos:
        _reject()
    return {'format': extension[1:].upper(),
            'duration': duration, 'streams': len(seen), 'videos': len(videos),
            'width': videos[0][0], 'height': videos[0][1]}


def _video(path, extension, budget, deadline, size):
    try:
        executable = _probe_executable()
    except Exception:
        _check(budget, deadline)
        _reject('dependency')
    if type(executable) is not str or not executable:
        _reject('dependency')
    command = [executable, '-v', 'error', '-max_alloc', '67108864',
        '-f', _VIDEOS[extension], '-probesize', '8388608', '-analyzeduration', '5000000',
        '-max_streams', '64']
    if extension != '.webm':
        command.extend(['-enable_drefs', '0', '-use_absolute_path', '0'])
    command.extend(['-count_packets', '-show_entries',
        'format=format_name,duration,size:stream=index,codec_name,codec_type,width,height,'
        'duration,nb_read_packets,sample_rate,channels,r_frame_rate:stream_disposition=attached_pic',
        '-of', 'json', str(path)])
    failure = []
    def cancelled():
        try:
            _check(budget, deadline)
            return False
        except MediaDownloadError as exc:
            if not failure:
                failure.append(exc)
            return True
    try:
        process = _run_probe(command, timeout=_seconds(budget, deadline),
            capture_output=True, cancel=cancelled, max_output_bytes=MAX_PROBE_BYTES)
    finally:
        if failure:
            raise failure[0]
    _check(budget, deadline)
    if (type(process.returncode) is not int or process.returncode != 0
            or type(process.stderr) is not bytes or process.stderr
            or type(process.stdout) is not bytes):
        _reject()
    return _video_schema(_document(process.stdout), extension, size)


def validate_download(path, extension, budget):
    """Return bounded metadata or a fixed MediaDownloadError; never publish.

    ``path`` is an owned native temporary already pinned by the caller.  Only
    complete image/video outputs are supported; DASH .m4s remains private
    intermediate data and is validated after its caller's completed MP4 merge.
    """
    if (type(budget) is not Budget or type(extension) is not str
            or extension not in _IMAGES and extension not in _VIDEOS):
        _reject('input')
    budget.check(effect=True)
    deadline = budget.deadline
    try:
        if not isinstance(path, (str, Path)):
            _reject('input')
        destination = Path(path)
        if not destination.is_absolute() or '..' in destination.parts:
            _reject('input')
        with locked_directory(destination.parent) as directory, directory.file(destination.name) as stream:
            before = _identity(stream)
            size = before[2]
            if not 0 < size <= MAX_FILE_BYTES:
                _reject('size')
            if extension in _IMAGES:
                with _image_slot(budget):
                    deadline = min(budget.deadline, time.monotonic() + MAX_VALIDATE_SECONDS)
                    result = _image(stream, extension, budget, deadline, size)
            else:
                deadline = min(budget.deadline, time.monotonic() + MAX_VALIDATE_SECONDS)
                result = _video(destination, extension, budget, deadline, size)
            _check(budget, deadline)
            if _identity(stream) != before:
                _reject()
            return result
    except MediaDownloadError:
        raise
    except Exception as exc:
        _check(budget, deadline)
        if getattr(exc, 'reason', None) == 'missing_dependency' or isinstance(exc, ImportError):
            _reject('dependency')
        _reject()
