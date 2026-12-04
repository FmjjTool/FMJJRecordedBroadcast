"""Bounded in-memory single-song playback shared by desktop and thin WebUI.

No media URL, credential, filesystem or downloader escapes this service. A maximum
of two cached/preparing songs share the process; opaque handles expire in 15 min.
"""
from __future__ import annotations

from collections import OrderedDict
import io
import math
import re
import secrets
import threading
import time

MAX_BYTES = 64 * 1024**2
MAX_ITEMS = 2
TTL_SECONDS = 15 * 60
MAX_SECONDS = 120
_MAX_DURATION = 24 * 3600 * 1000
_MESSAGES = {
    'invalid_input': '播放歌曲参数无效，请重新选择歌曲',
    'auth_required': '平台未授权播放该歌曲',
    'rate_limited': '播放请求过于频繁，请稍后再试',
    'not_found': '该歌曲暂无可用音频',
    'parse_changed': '平台音频格式无法核实，请稍后重试',
    'network_error': '音频加载失败，请稍后重试',
    'blocked': '平台暂时拒绝播放该歌曲',
    'cancelled': '音频加载已取消',
    'resource_limit': '音频加载达到本次资源上限',
    'unsupported': '该来源暂不支持程序内播放',
    'expired': '播放缓存已过期，请重新加载歌曲',
    'busy': '已有音频正在加载，请稍后再试',
}
_lock = threading.RLock()
_cache = OrderedDict()
_preparing = 0


class MusicPlaybackError(ValueError):
    def __init__(self, code='invalid_input'):
        self.code = code if code in _MESSAGES else 'network_error'
        super().__init__(_MESSAGES[self.code])


def _text(value, maximum=1000):
    if value is None:
        return ''
    if (type(value) is not str or len(value) > maximum
            or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise MusicPlaybackError()
    return value.strip()


def _integer(value, maximum=_MAX_DURATION):
    if value is None:
        return 0
    if type(value) is str and re.fullmatch(r'[0-9]{1,20}', value):
        value = int(value)
    if type(value) is not int or not 0 <= value <= maximum:
        raise MusicPlaybackError()
    return value


def _identity(platform, value):
    if type(value) is int and platform in ('netease', 'kuwo'):
        value = str(value)
    if type(value) is not str:
        raise MusicPlaybackError()
    _text(value, 4096)
    patterns = {
        'qq': r'[A-Za-z0-9]{1,64}', 'netease': r'[1-9][0-9]{0,18}',
        'kuwo': r'[1-9][0-9]{0,19}', 'kugou': r'[a-fA-F0-9]{32}',
        'kugou_lite': r'[a-fA-F0-9]{32}',
        '5sing': r'(?:[a-fA-F0-9]{32}|(?:yc|fc|bz)/[1-9][0-9]{0,19})',
        'novelfm': r'(?:[A-Za-z0-9_-]{4,64}|https://[^\s]{1,2048})',
    }
    if platform not in patterns or not re.fullmatch(patterns[platform], value):
        raise MusicPlaybackError()
    if platform == 'netease' and int(value) > 2**63 - 1:
        raise MusicPlaybackError()
    return value.lower() if platform in ('kugou', 'kugou_lite') else value


def _artists(value):
    if type(value) is str or value is None:
        return _text(value)
    if type(value) is not list or len(value) > 30:
        raise MusicPlaybackError()
    result = []
    for item in value:
        if type(item) is not dict or len(item) > 30:
            raise MusicPlaybackError()
        result.append(_text(item.get('name'), 120))
    return _text(' / '.join(result))


def _normalize(song):
    if type(song) is not dict or len(song) > 150:
        raise MusicPlaybackError()
    native = song.get('_song')
    if native is not None and (type(native) is not dict or len(native) > 150):
        raise MusicPlaybackError()
    row = native if native is not None else song
    platform = _text(row.get('platform') or song.get('platform') or song.get('_platform') or 'netease', 20)
    identity = _identity(platform, row.get('song_id', row.get('id', song.get('id'))))
    name = _text(row.get('name') or row.get('song_name') or song.get('name'))
    artist = _artists(row.get('artist') or row.get('singer') or row.get('artists') or song.get('artists') or row.get('ar'))
    duration = _integer(row.get('duration', row.get('dt')))
    # SongInfo is the only legacy source whose duration unit is seconds.
    if native is not None or ('song_name' in row and 'song_id' in row and 'name' not in row):
        duration = _integer(duration, _MAX_DURATION // 1000) * 1000
    files = row.get('files', [])
    if files is None:
        files = []
    if type(files) is not list or len(files) > 50:
        raise MusicPlaybackError()
    clean_files = []
    for item in files:
        if type(item) is not dict or len(item) > 30:
            raise MusicPlaybackError()
        clean_files.append({
            'quality': _text(item.get('quality'), 120), 'extension': _text(item.get('extension'), 20),
            'url': _text(item.get('url'), 8192), 'size': _integer(item.get('size'), 2**40),
            'bitrate': _integer(item.get('bitrate'), 10**8), 'sr': _integer(item.get('sr'), 10**7),
        })
    extra = row.get('extra', {})
    if extra is None:
        extra = {}
    if type(extra) is not dict or len(extra) > 200:
        raise MusicPlaybackError()
    clean_extra = {}
    # Only protocol identity fields needed by the new adapter cross this boundary.
    for key in ('media_mid', 'strMediaMid', 'album_audio_id', 'AlbumAudioID',
                'sqhash', 'SQFileHash', 'SQHash', 'sq_hash', '320hash',
                'HQFileHash', 'HQHash', 'hqhash', 'hash_320', 'hash', 'FileHash',
                'Hash', 'novelfm_share_url'):
        if key in extra:
            value = extra[key]
            if type(value) is int and key in ('album_audio_id', 'AlbumAudioID'):
                value = str(value)
            clean_extra[key] = _text(value, 4096)
    if 'file' in extra:
        file_info = extra['file']
        if type(file_info) is not dict or len(file_info) > 100:
            raise MusicPlaybackError()
        clean_extra['file'] = {'media_mid': _text(file_info.get('media_mid'), 64)}
    album_id = row.get('album_id') or ''
    if type(album_id) is int:
        album_id = str(album_id)
    album_id = _text(album_id, 64)
    if album_id and not re.fullmatch(r'[A-Za-z0-9_-]+', album_id):
        raise MusicPlaybackError()
    return {
        'platform': platform, 'song_id': identity, 'name': name or '未知歌曲', 'artist': artist,
        'duration': duration, 'album_id': album_id, 'files': clean_files, 'extra': clean_extra,
        'play_url': _text(row.get('play_url'), 8192), 'url': _text(row.get('url'), 4096),
        'mode': _text(row.get('mode'), 20),
        'preview_begin': _integer(row.get('preview_begin')),
        'preview_end': _integer(row.get('preview_end')),
    }


def _cancelled(cancel):
    if cancel is None:
        return False
    try:
        return bool(cancel() if callable(cancel) else cancel.is_set())
    except Exception:
        return True


def _check(cancel):
    if _cancelled(cancel):
        raise MusicPlaybackError('cancelled')


class _Budget:
    def __init__(self, cancel):
        self.cancel = cancel
        self.deadline = time.monotonic() + MAX_SECONDS

    def check(self):
        _check(self.cancel)
        if time.monotonic() >= self.deadline:
            raise MusicPlaybackError('resource_limit')

    def stopped(self):
        try:
            self.check()
            return False
        except MusicPlaybackError:
            return True


def _expire():
    now = time.monotonic()
    for key, item in tuple(_cache.items()):
        if now - item['created'] >= TTL_SECONDS:
            del _cache[key]


def _handle(value):
    if type(value) is not str or not re.fullmatch(r'mp_[A-Za-z0-9_-]{32}', value):
        raise MusicPlaybackError()
    return value


def _adapter(platform):
    from music.playback_adapter import PlaybackAdapter
    if platform != 'netease':
        return PlaybackAdapter()
    # The same enabled main-account identity used by song downloads. Never
    # read legacy files, use the playlist account, or persist response tickets.
    try:
        from auth import cookie_identity_snapshot
        snapshot = cookie_identity_snapshot('netease')
    except Exception:
        raise MusicPlaybackError('auth_required') from None

    def check_identity():
        try:
            current = cookie_identity_snapshot('netease')
            if current.token != snapshot.token or current.value != snapshot.value:
                raise ValueError
        except Exception:
            raise MusicPlaybackError('auth_required') from None

    return PlaybackAdapter(netease_cookie=snapshot.value, identity_check=check_identity)


def _inspect(content):
    if type(content) is not bytes or not 32 <= len(content) <= MAX_BYTES:
        raise MusicPlaybackError('resource_limit' if isinstance(content, bytes) and len(content) > MAX_BYTES else 'parse_changed')
    try:
        import mutagen
        audio = mutagen.File(io.BytesIO(content))
        mimes = {'MP3': 'audio/mpeg', 'FLAC': 'audio/flac', 'MP4': 'audio/mp4',
                 'OggVorbis': 'audio/ogg', 'OggOpus': 'audio/ogg', 'WAVE': 'audio/wav',
                 'AAC': 'audio/aac', 'ASF': 'audio/x-ms-wma', 'MonkeysAudio': 'audio/ape'}
        mime = mimes.get(type(audio).__name__)
        seconds = float(audio.info.length)
        if mime is None or not math.isfinite(seconds) or not 0 < seconds <= _MAX_DURATION / 1000:
            raise ValueError
        return mime, max(1, round(seconds * 1000))
    except Exception:
        raise MusicPlaybackError('parse_changed') from None


def prepare_playback(song, *, cancel=None, progress=None):
    """Resolve/fetch one song and retain verified bytes behind an opaque handle."""
    global _preparing
    value = _normalize(song)
    if (cancel is not None and not callable(cancel) and not callable(getattr(cancel, 'is_set', None))) or (progress is not None and not callable(progress)):
        raise MusicPlaybackError()
    budget = _Budget(cancel)
    budget.check()
    with _lock:
        _expire()
        if _preparing >= MAX_ITEMS:
            raise MusicPlaybackError('busy')
        while len(_cache) + _preparing >= MAX_ITEMS:
            _cache.popitem(last=False)
        _preparing += 1
    reserved = True
    try:
        def report(done, total):
            budget.check()
            if (type(done) is not int or not 0 <= done <= MAX_BYTES
                    or total is not None and (type(total) is not int or not 0 <= total <= MAX_BYTES)):
                raise MusicPlaybackError('resource_limit')
            if progress is not None:
                progress(done, total or 0)
        report(0, 0)
        provider = _adapter(value['platform'])
        resolved = provider.resolve(value, cancel=budget.stopped)
        budget.check()
        if type(resolved) is not dict or type(resolved.get('url')) is not str or type(resolved.get('is_preview', False)) is not bool:
            raise MusicPlaybackError('parse_changed')
        content = provider.fetch_audio(resolved['url'], value['platform'],
                                       cancel=budget.stopped, progress=report)
        budget.check()
        mime, duration = _inspect(content)
        budget.check()
        expected = value['duration']
        preview = resolved.get('is_preview', False) or value['preview_end'] > value['preview_begin'] >= 0
        preview = preview or (expected > 0 and duration + 5000 < expected * .9)
        identity = 'mp_' + secrets.token_urlsafe(24)
        dto = {'playback_id': identity, 'name': value['name'], 'artist': value['artist'],
               'mime': mime, 'is_preview': bool(preview), 'duration': duration}
        budget.check()
        with _lock:
            check_identity = getattr(provider, 'check_identity', None)
            if check_identity is not None:
                check_identity()
            budget.check()
            _preparing -= 1
            reserved = False
            _cache[identity] = {'created': time.monotonic(), 'content': content, 'mime': mime}
        return dto
    except MusicPlaybackError:
        raise
    except Exception as error:
        budget.check()
        raise MusicPlaybackError(getattr(error, 'code', 'network_error')) from None
    finally:
        with _lock:
            if reserved:
                _preparing -= 1


def read_playback(playback_id):
    """Read only a live, process-owned handle; no caller-supplied URL/path."""
    identity = _handle(playback_id)
    with _lock:
        _expire()
        item = _cache.get(identity)
        if item is None:
            raise MusicPlaybackError('expired')
        return item['content'], item['mime']


def release_playback(playback_id):
    """Idempotently release a syntactically valid handle."""
    identity = _handle(playback_id)
    with _lock:
        _expire()
        _cache.pop(identity, None)
