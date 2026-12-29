"""Bounded, cookie-free downloads of playable Douyin chat video attachments.

Only ordinary MP4 resources are supported. Encrypted, restricted and recalled
resources are left unavailable; keys and temporary URLs never enter storage.
This module alone writes derived videos/<hash>.mp4 attachments under the chat
platform root. Schema v1 keeps the existing message.video relative path; the
SQLite owner remains chat_export_store. Files are retained until user cleanup.
"""
from __future__ import annotations

import hashlib
import re
import tempfile
from pathlib import Path

from toolbox.chat_export_common import ChatExportError, begin_stage, check_host, ensure_within
from toolbox.chat_export_douyin_source import (
    SOURCE, contains_private_text, decode_body, is_recalled, is_visible,
)
from .chat_export_http import SafeHTTP

VIDEO_SUFFIXES = ('douyinvod.com', 'bytecdn.cn', 'douyin.com', 'snssdk.com')
MAX_VIDEO_BYTES = 128 * 1024 * 1024
MAX_BATCH_BYTES = 512 * 1024 * 1024
MAX_VIDEOS = 100
VIDEO_FILE = re.compile(r'videos/[0-9a-f]{64}[.]mp4')
VID = re.compile(r'[0-9A-Za-z_-]{1,128}')


def _url(value) -> str:
    if not isinstance(value, str):
        return ''
    value = value.strip()
    if value.startswith('//'):
        value = 'https:' + value
    elif value.startswith('http://'):
        value = 'https://' + value[7:]
    if chr(92) in value:
        return ''
    try:
        check_host(value, suffixes=VIDEO_SUFFIXES)
    except ChatExportError:
        return ''
    return value


def video_resource(message: dict, *, envelope: bool = False) -> dict:
    """Read a bounded visible attachment; never descend into quoted media."""
    if not is_visible(message, envelope=envelope) or is_recalled(message):
        return {}
    body = decode_body(message.get('content_json') or message.get('content'))
    if not isinstance(body, dict) or not is_visible(body) or is_recalled(body):
        return {}
    video = body.get('video')
    if not isinstance(video, dict) or not is_visible(video) or is_recalled(video):
        return {}
    # This path does not request or decode encrypted/private playback formats.
    if any(video.get(k) or body.get(k) for k in (
            'skey', 'tkey', 'key', 'secret_key', 'encryption_key', 'encrypted', 'is_encrypted')):
        return {'unsupported': True}
    urls = []
    for resource in (video, video.get('play_addr'), video.get('download_addr'),
                     video.get('play_url'), video.get('download_url')):
        if isinstance(resource, str):
            candidates = [resource]
        elif isinstance(resource, dict) and is_visible(resource) and not is_recalled(resource):
            candidates = []
            for key in ('url_list', 'urlList', 'urls'):
                values = resource.get(key)
                if isinstance(values, list):
                    candidates.extend(values[:8])
            candidates.extend([resource.get('url')])
        else:
            continue
        for candidate in candidates:
            value = _url(candidate)
            if value and value not in urls:
                urls.append(value)
    vid = video.get('vid')
    return {'vid': vid if isinstance(vid, str) and VID.fullmatch(vid) else '', 'urls': urls[:8]}


def public_video_url(message: dict) -> str:
    return next((u for u in video_resource(message, envelope='server_id' in message).get('urls', [])
                 if not contains_private_text(u)), '')


def _valid_mp4(path: Path) -> bool:
    """Check bounded ISO BMFF boxes and require an actual video track."""
    try:
        size = path.stat().st_size
        if not 24 <= size <= MAX_VIDEO_BYTES:
            return False
        with path.open('rb') as stream:
            head = stream.read(12)
            if head[4:8] != b'ftyp':
                return False
            boxes = 0
            has_video = has_data = False
            def walk(start, end, depth=0):
                nonlocal boxes, has_video, has_data
                if depth > 5:
                    raise ValueError()
                while start < end:
                    boxes += 1
                    if boxes > 4096 or end - start < 8:
                        raise ValueError()
                    stream.seek(start)
                    raw = stream.read(8)
                    length, kind = int.from_bytes(raw[:4], 'big'), raw[4:]
                    header = 8
                    if length == 1:
                        length = int.from_bytes(stream.read(8), 'big')
                        header = 16
                    elif length == 0:
                        length = end - start
                    if length < header or start + length > end:
                        raise ValueError()
                    if kind in (b'moov', b'trak', b'mdia'):
                        walk(start + header, start + length, depth + 1)
                    elif kind == b'hdlr' and depth == 3 and length >= header + 12:
                        stream.seek(start + header + 8)
                        has_video |= stream.read(4) == b'vide'
                    elif kind == b'mdat' and depth == 0:
                        has_data |= length > header
                    start += length
            walk(0, size)
            return has_video and has_data
    except (OSError, ValueError, OverflowError):
        return False


def local_video(message: dict, out_dir: Path) -> bool:
    value = message.get('video')
    if not isinstance(value, str) or not VIDEO_FILE.fullmatch(value):
        return False
    try:
        return _valid_mp4(ensure_within(out_dir, out_dir / value))
    except ChatExportError:
        return False


def is_video_message(message: dict) -> bool:
    if not is_visible(message) or is_recalled(message):
        return False
    source = message.get(SOURCE)
    resource = video_resource(source) if isinstance(source, dict) else {}
    # Exclude call invitations and shared public video cards.
    return bool(re.match(r'^\[视频(?: |\])', str(message.get('text') or ''))
                or resource or _url(message.get('video')))


def missing_video(message: dict, out_dir: Path) -> bool:
    return is_video_message(message) and not local_video(message, out_dir)


class VideoBatch:
    def __init__(self):
        self.jobs = []
        self.saved = self.missing = self.unsupported = 0

    def collect(self, messages, fetched, out_dir):
        for message in reversed(messages):
            if not missing_video(message, out_dir):
                continue
            msg_id = str(message.get('id') or '')
            raw = fetched.get(msg_id)
            source = raw if raw is not None else message.get(SOURCE, {})
            resource = video_resource(source, envelope=raw is not None)
            if not resource and raw is None and (url := _url(message.get('video'))):
                resource = {'urls': [url], 'vid': ''}
            self.jobs.append((message, resource))

    def download(self, out_dir, resolver, *, should_stop=None, identity_check=None, log, progress):
        if not self.jobs:
            return
        begin_stage(log, progress, '下载消息视频')
        out_dir = Path(out_dir)
        directory = ensure_within(out_dir, out_dir / 'videos')
        cache = {}
        attempted = 0
        with SafeHTTP(suffixes=VIDEO_SUFFIXES, max_bytes=MAX_BATCH_BYTES, max_seconds=15 * 60,
                      should_stop=should_stop, identity_check=identity_check) as http:
            for index, (message, resource) in enumerate(self.jobs, 1):
                http.check()
                # Discard signed legacy links even when the request fails.
                previous = str(message.get('video') or '')
                message['video'] = previous if _url(previous) and not contains_private_text(previous) else ''
                if resource.get('unsupported'):
                    self.unsupported += 1
                    self.missing += 1
                    continue
                urls, vid = resource.get('urls', []), resource.get('vid', '')
                msg_id = str(message.get('id') or '')
                identity = ('vid:' + vid if vid else 'message:' + msg_id
                            if urls and VID.fullmatch(msg_id) else '')
                if not identity:
                    self.missing += 1
                    continue
                if identity not in cache and attempted < MAX_VIDEOS:
                    attempted += 1
                    relative = 'videos/' + hashlib.sha256(identity.encode('utf-8')).hexdigest() + '.mp4'
                    target = ensure_within(out_dir, out_dir / relative)
                    cache[identity] = ''
                    try:
                        if _valid_mp4(target):
                            cache[identity] = relative
                        elif not target.exists():
                            if not urls and vid:
                                urls = resolver(vid)
                            # The first validated URL is used once. Failures are
                            # visible and are retried only on a new user update.
                            url = next((u for u in urls if _url(u)), '')
                            if url:
                                directory.mkdir(parents=True, exist_ok=True)
                                with tempfile.TemporaryDirectory(prefix='.video-', dir=directory) as temp:
                                    staging = Path(temp) / 'video.mp4'
                                    http.download(url, staging, base_dir=out_dir, max_bytes=MAX_VIDEO_BYTES)
                                    if not _valid_mp4(staging):
                                        raise ChatExportError('parse')
                                    http.check()
                                    staging.replace(target)
                                cache[identity] = relative
                    except ChatExportError as exc:
                        if exc.code in ('cancelled', 'identity', 'limit', 'auth', 'rate', 'blocked'):
                            raise
                        self.unsupported += exc.code == 'unsupported'
                    except OSError:
                        pass
                if cache.get(identity):
                    message['video'] = cache[identity]
                    self.saved += 1
                else:
                    self.missing += 1
                progress(index, len(self.jobs), '下载消息视频')
        progress(len(self.jobs), len(self.jobs), '下载消息视频')
        log(f'消息视频：已保存 {self.saved} 条，未取得 {self.missing} 条'
            + (f'（其中 {self.unsupported} 条为当前不支持的加密资源）' if self.unsupported else ''))
