"""Douyin chat stickers. Only fresh IM results may supply a signed CDN URL.

The local source retains the public sticker identity, never the request query.
One export owns the download budget. Only validated relative file names are
attached to the viewer messages, including old matching rows in the same chat.
"""

from __future__ import annotations

import hashlib
import re
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from toolbox import media_download_http as http
from toolbox.chat_export_common import ChatExportError, begin_stage
from toolbox.chat_export_douyin_source import (
    SOURCE, STICKER_FILE, decode_body, is_recalled, is_visible,
)
from toolbox.native_media_directory import locked_directory
from toolbox.tcdoc.image_probe import ImageProbeError, probe_session

STICKER_TYPES = (500, 501, 507, 508, 510, 514, 515, 516, 520)
_TYPE_CODES = {str(value) for value in STICKER_TYPES}
_MAX_BYTES = 8 * 1024 * 1024
_MAX_FILES = 2000
_MIME = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp', 'image/gif': '.gif'}
_CDN = re.compile(r'p[0-9]{1,3}(?:-[a-z0-9]{1,15}){0,4}-sign\.douyinpic\.com')
_QUERY = {'x-signature', 'x-expires', 'biz_tag', 'from', 'lk3s', 'l', 's', 'sc', 'se'}


def sticker_body(source: dict) -> dict:
    """Only inspect the primary message. Never download media from a quote."""
    if not isinstance(source, dict):
        return {}
    raw = source.get('content_json') or source.get('content')
    envelope_type = str(source.get('type_code') or '')
    if (envelope_type != '5' and isinstance(raw, str)
            and not any(k in raw for k in ('url', 'emoji', 'sticker'))):
        return {}
    body = decode_body(raw)
    if not isinstance(body, dict) or not is_visible(body) or is_recalled(body):
        return {}
    code = str(body.get('aweType') or body.get('awe_type') or envelope_type)
    nested = decode_body(body.get('sticker') or body.get('emoji'))
    if isinstance(nested, dict) and nested:
        return body if is_visible(nested) and not is_recalled(nested) else {}
    if code in _TYPE_CODES or (envelope_type == '5' and (body.get('url') or body.get('sticker_type'))):
        return body
    return {}


def missing_sticker(message: dict) -> bool:
    if message.get('pics') or message.get('text') == '[消息不可见]' or is_recalled(message):
        return False
    source = message.get(SOURCE)
    if not source:
        return message.get('text') == '[表情]'
    return bool(sticker_body(source))


def has_sticker_url(raw: dict) -> bool:
    return bool(_signed_resource(sticker_body(raw))[0])


def _local_sticker(message: dict) -> str:
    pics = message.get('pics')
    if (isinstance(pics, list) and len(pics) == 1 and isinstance(pics[0], str)
            and STICKER_FILE.fullmatch(pics[0])):
        return pics[0]
    return ''


def _signed_path(url: str) -> str:
    # Only the CDN's own image query is accepted. Do not relax the general
    # media URL filter or pass signed URLs to the viewer or account client.
    if type(url) is not str or len(url) > 4096 or not url.isascii() or not url.isprintable():
        return ''
    try:
        parts = urlsplit(url)
        if (parts.scheme != 'https' or not _CDN.fullmatch(parts.netloc) or '#' in url
                or not re.fullmatch(r'/[A-Za-z0-9._/~!-]{1,1024}', parts.path)
                or '..' in parts.path or not re.fullmatch(r'[a-zA-Z0-9_~%+./=&-]+', parts.query)):
            return ''
        pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=16)
        values = dict(pairs)
        if (len(values) != len(pairs) or not values.keys() <= _QUERY
                or not values.get('x-signature') or not re.fullmatch('[0-9]{9,12}', values.get('x-expires', ''))
                or any(not re.fullmatch(r'[0-9a-zA-Z_+/. =~-]{0,512}', v) for v in values.values())):
            return ''
    except ValueError:
        return ''
    return parts.path


def _signed_resource(body: dict) -> tuple[str, str]:
    nested = decode_body(body.get('sticker') or body.get('emoji'))
    nested = nested if isinstance(nested, dict) else {}
    for resource in (body.get('url'), nested.get('url'), nested, body.get('resource_url'), body.get('light_url')):
        if not isinstance(resource, dict) or not is_visible(resource) or is_recalled(resource):
            continue
        urls = resource.get('url_list') or resource.get('urlList')
        if isinstance(urls, list):
            for url in urls[:8]:
                if path := _signed_path(url):
                    return path, url
    return '', ''


def _identity(body: dict) -> tuple[str, str] | None:
    resource = body.get('url')
    if not isinstance(resource, dict) or not is_visible(resource) or is_recalled(resource):
        return None
    uri = resource.get('uri')
    image_id = str(body.get('image_id') or '')
    if (isinstance(uri, str) and re.fullmatch(r'[a-zA-Z0-9._/~!-]{5,512}', uri)
            and re.fullmatch(r'[a-zA-Z0-9._~-]{1,180}', image_id)):
        return uri, image_id
    return None


class StickerBatch:
    def __init__(self):
        self._urls: dict[str, str] = {}
        self._targets: dict[str, list[dict]] = {}
        self._lost: set[str] = set()
        self.missing = 0
        self.saved = 0

    def pending(self, recent: list[dict], out_dir: Path, replay) -> set[str]:
        """Request only enough recent IDs to fill this batch. Missing local
        files can be acquired again without discarding a previous attachment.
        """
        files = {value for m in recent if (value := _local_sticker(m))}
        if files:
            try:
                with locked_directory(Path(out_dir).absolute() / 'stickers') as directory:
                    self._lost.update(p for p in files if not directory.check(Path(p).name, missing_ok=True))
            except FileNotFoundError:
                self._lost.update(files)
            except (OSError, ValueError):
                # No verified directory, so do not treat its files as missing.
                pass
        pending, identities = set(), set()
        for message in reversed(recent):
            if len(pending) + len(self._urls) >= _MAX_FILES:
                break
            if not message.get('id') or is_recalled(message):
                continue
            if (_local_sticker(message) not in self._lost
                    and not (missing_sticker(message) and missing_sticker(replay(message)))):
                continue
            # A single fresh delivery can restore every occurrence with the
            # same URI and image ID. The newest ID requires the fewest pages.
            key = _identity(sticker_body(message.get(SOURCE)))
            if key:
                if key in identities:
                    continue
                identities.add(key)
            pending.add(str(message['id']))
        return pending

    def collect(self, messages: list[dict], fetched: dict[str, dict], hidden: set[str]) -> None:
        # Index within this conversation only. Image IDs alone can collide.
        paths = {}
        waiting = []
        for message in reversed(messages):
            if ((not missing_sticker(message) and _local_sticker(message) not in self._lost)
                    or not is_visible(message) or is_recalled(message)):
                continue
            self.missing += 1
            mid = str(message.get('id') or '')
            if mid in hidden:
                continue
            local = sticker_body(message.get(SOURCE))
            key = _identity(local)
            raw = fetched.get(mid)
            if raw is None:
                if key:
                    waiting.append((key, message))
                continue
            if not is_visible(raw, envelope=True) or is_recalled(raw):
                continue
            body = sticker_body(raw)
            path, url = _signed_resource(body)
            if not path or (path not in self._urls and len(self._urls) >= _MAX_FILES):
                continue
            if key and _identity(body) != key:
                continue
            if key and path.partition('~')[0].endswith('/' + key[0]):
                if paths.setdefault(key, path) != path:
                    paths[key] = ''
            self._urls.setdefault(path, url)
            self._targets.setdefault(path, []).append(message)
        for key, message in waiting:
            if path := paths.get(key):
                self._targets[path].append(message)

    def download(self, out_dir, should_stop, check_identity, log, progress):
        if not self.missing:
            return
        stage = '下载消息表情包'
        begin_stage(log, progress, stage)
        total = len(self._urls)
        downloaded = reused = 0
        if total:
            log(f'待获取 {total} 张不同的表情图，优先处理最近消息')
        else:
            log('本次读取的消息中没有可用于补图的表情地址，已保留原消息')
        budget = http.Budget(cancelled=should_stop, checkpoint=check_identity, seconds=900,
                             max_bytes=256 * 1024 * 1024, max_requests=4096, max_files=_MAX_FILES)
        try:
            with ExitStack() as stack, ExitStack() as decoder:
                directory = probe = None
                failures = 0
                for index, (path, url) in enumerate(self._urls.items(), 1):
                    budget.check(effect=True)
                    if directory is None:
                        directory = stack.enter_context(locked_directory(Path(out_dir).absolute() / 'stickers', create=True))
                    if probe is None:
                        probe = decoder.enter_context(probe_session())
                    try:
                        relative, cached = _save(directory, url, budget, probe)
                    except http.MediaDownloadError as exc:
                        if exc.code not in ('size', 'empty', 'network'):
                            raise
                        relative = ''
                    except ImageProbeError as exc:
                        if exc.reason not in ('decode', 'format', 'dimensions', 'frames', 'pixels', 'size'):
                            raise
                        # Release the failed worker's slot before decoding the next image.
                        decoder.close()
                        probe = None
                        relative = ''
                    if relative:
                        failures = 0
                        reused += int(cached)
                        downloaded += int(not cached)
                        for message in self._targets[path]:
                            message['pics'] = [relative]
                            self.saved += 1
                            self.missing -= 1
                    else:
                        failures += 1
                    if index == total or index % 5 == 0:
                        progress(index, total, stage)
                    if failures >= 3:
                        log('表情图片连续获取失败，本轮已停止下载表情包')
                        break
        except http.MediaDownloadError as exc:
            if exc.code in ('cancelled', 'checkpoint'):
                raise ChatExportError('cancelled' if exc.code == 'cancelled' else 'identity') from None
            if exc.code in ('budget', 'timeout'):
                log('已达到本轮表情下载上限，剩余图片可下次增量补全')
            else:
                log('表情图片地址失效或请求被拒绝，本轮已停止下载表情包')
        except (OSError, ValueError):
            log('表情图片或本地保存目录校验失败，本轮已停止下载表情包')
        finally:
            self._urls.clear()
            self._targets.clear()
        if total == _MAX_FILES and downloaded + reused == total and self.missing:
            log(f'本轮已处理 {total} 张表情图，剩余图片可下次增量补全')
        log(f'表情包：下载 {downloaded} 张，复用本地 {reused} 张，补齐 {self.saved} 条消息，仍有 {self.missing} 条缺图')


def _save(directory, url, budget, probe) -> tuple[str, bool]:
    path = _signed_path(url)
    if not path:
        return '', False
    stem = hashlib.sha256(path.encode('ascii')).hexdigest()
    # Cached images must also be regular files and pass full-frame validation.
    cached = False
    for mime, ext in _MIME.items():
        name = stem + ext
        if directory.check(name, missing_ok=True):
            with directory.file(name) as stream:
                data = stream.read(_MAX_BYTES + 1)
            cached = True
            break
    else:
        budget.consume(files=1)
        with http.open_response(url, 'douyin', budget) as response:
            mime = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
            if mime not in _MIME and mime != 'application/octet-stream':
                return '', False
            data = b''.join(response.chunks(maximum=_MAX_BYTES))
    budget.check(effect=True)
    if not 0 < len(data) <= _MAX_BYTES:
        return '', False
    info = probe.probe(data, max_bytes=_MAX_BYTES, max_pixels=16_000_000, max_side=4096,
                       max_frames=256, max_total_pixels=64_000_000, timeout=10, check=budget.check)
    actual = info.get('mime')
    if actual not in _MIME or mime not in (actual, 'application/octet-stream'):
        return '', False
    name = stem + _MIME[actual]
    budget.check(effect=True)
    if not cached:
        directory.publish_bytes(name, data, _MAX_BYTES)
    return 'stickers/' + name, cached
