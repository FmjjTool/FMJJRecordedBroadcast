"""NetEase native playback resolver using a fixed safe requester.

No login, cookie store, media download or fallback is accessed here. The
public EAPI encryption helper is reused; its legacy HTTP client is never called.
"""
from __future__ import annotations

import json
import re
import secrets
from urllib.parse import urlsplit, urlunsplit

_URL = 'https://interface3.music.163.com/eapi/song/enhance/player/url/v1'


def resolve_netease(song, *, cancel=None, adapter=None, cookie=''):
    from .playback_adapter import PlaybackAdapter, PlaybackError
    if type(song) is not dict or song.get('platform') != 'netease':
        raise PlaybackError('invalid_input')
    identity = song.get('song_id')
    if (type(identity) is not str or not re.fullmatch(r'[1-9][0-9]{0,18}', identity)
            or int(identity) > 2**63 - 1):
        raise PlaybackError('invalid_input')
    try:
        from netease.music_api import APIConstants, CryptoUtils
        header = dict(APIConstants.DEFAULT_CONFIG)
        header['requestId'] = str(secrets.randbelow(10_000_000) + 20_000_000)
        payload = {'ids': [int(identity)], 'level': 'standard', 'encodeType': 'mp3', 'e_r': False,
                   'header': json.dumps(header)}
        encrypted = CryptoUtils.encrypt_params(_URL, payload)
    except Exception:
        raise PlaybackError('unsupported') from None
    provider = adapter if adapter is not None else PlaybackAdapter()
    request = {'body': {'params': encrypted}, 'cancel': cancel}
    if cookie:
        request['netease_cookie'] = cookie
    result = provider.request_json('POST', _URL, **request)
    if type(result) is not dict or type(result.get('code')) is not int:
        raise PlaybackError('parse_changed')
    if result['code'] in (301, 302, 401, 403):
        raise PlaybackError('auth_required')
    if result['code'] == 429:
        raise PlaybackError('rate_limited')
    if result['code'] != 200:
        raise PlaybackError('blocked')
    rows = result.get('data')
    if type(rows) is not list or len(rows) != 1 or type(rows[0]) is not dict or len(rows[0]) > 100:
        raise PlaybackError('parse_changed')
    row = rows[0]
    returned = row.get('id')
    if type(returned) not in (str, int) or str(returned) != identity:
        raise PlaybackError('parse_changed')
    code = row.get('code', 200)
    if type(code) is not int:
        raise PlaybackError('parse_changed')
    if code in (301, 302, 401, 403):
        raise PlaybackError('auth_required')
    if code in (404, 410):
        raise PlaybackError('not_found')
    if code == 429:
        raise PlaybackError('rate_limited')
    url = row.get('url')
    if url is None or url == '':
        fee = row.get('fee', 0)
        if type(fee) is not int or fee not in (0, 1, 4, 8):
            raise PlaybackError('parse_changed')
        raise PlaybackError('auth_required' if fee else 'not_found')
    if code != 200:
        raise PlaybackError('blocked')
    try:
        if (type(url) is not str or len(url) > 8192 or chr(92) in url
                or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
            raise ValueError
        parts = urlsplit(url)
        host = parts.hostname or ''
        if (parts.scheme not in ('https', 'http') or parts.username is not None or parts.password is not None
                or parts.fragment or parts.netloc.endswith(':') or parts.port not in (None, 443 if parts.scheme == 'https' else 80)
                or not (host == 'music.126.net' or host.endswith('.music.126.net'))
                or not host.isascii() or not re.fullmatch(r'[a-z0-9.-]+', host)
                or any(not label or len(label) > 63 or label.startswith('-') or label.endswith('-') for label in host.split('.'))):
            raise ValueError
        url = urlunsplit(('https', host, parts.path, parts.query, ''))
    except Exception:
        raise PlaybackError('parse_changed') from None
    trial = row.get('freeTrialInfo')
    if trial is not None and type(trial) is not dict:
        raise PlaybackError('parse_changed')
    return {'url': url, 'is_preview': bool(trial), 'duration': song.get('duration', 0)}
