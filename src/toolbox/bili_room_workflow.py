"""Qt-free owner for bounded Bilibili live-room resource snapshots.

The browser sees only opaque IDs and display text. Source URLs, account epoch,
immutable selections and download receipts remain in memory under this owner.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, replace
import hashlib
import json
import re
import secrets
import threading
import time
import unicodedata

from . import media_download_http as http
from .output_privacy import PrivacyError, clean_text, json_bytes, public_payload

MAX_COLLECTIONS = 8
MAX_ITEMS = 2005
MAX_DOWNLOAD_ITEMS = 300
MAX_STATE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_TOTAL = 64 * 1024 * 1024
MAX_ZIP_BYTES = 65 * 1024 * 1024
MAX_RECEIPTS = 128
MAX_PUBLIC_BYTES = 256 * 1024
TTL = 15 * 60
RECEIPT_TTL = 60 * 60
_ID = re.compile(r'[A-Za-z0-9_-]{24,80}\Z')
_PENDING = frozenset({'submitting', 'submitted', 'running', 'awaiting_job', 'unknown'})
_FINAL = frozenset({'done', 'error', 'cancelled'})
_DEFAULT = object()


def _fields(value, allowed, required=()):
    if (type(value) is not dict or any(type(key) is not str for key in value)
            or set(value) - set(allowed) or set(required) - set(value)):
        raise ValueError('直播间资源操作字段无效')
    return value


def _id(value):
    if type(value) is not str or not _ID.fullmatch(value):
        raise ValueError('直播间资源标识无效')
    return value


def _number(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError('直播间资源版本或分页参数无效')
    return value


def _display(value, maximum=400):
    if type(value) is not str or not value or len(value) > maximum:
        raise ValueError('直播间资源显示字段已变化')
    return clean_text(''.join(ch for ch in value if not unicodedata.category(ch).startswith('C')).strip()) or '资源'


def _public(value):
    """Clean the final DTO and inspect assembled JSON before it leaves L3."""
    try:
        result = public_payload(value)
        if result != value:
            raise PrivacyError('changed room DTO')
        encoded = json_bytes(result)
        final = json.loads(encoded)
        if len(encoded) > MAX_PUBLIC_BYTES or final != value:
            raise PrivacyError('changed or bounded room DTO')
        return final
    except (PrivacyError, UnicodeError, json.JSONDecodeError):
        raise ValueError('直播间资源结果未通过隐私与大小核对') from None


def _snapshot():
    from auth import cookie_identity_snapshot
    return cookie_identity_snapshot('bilibili')


@dataclass(frozen=True)
class _Resource:
    id: str
    path: str
    url: str
    section: str


@dataclass(frozen=True)
class _Room:
    id: str
    revision: int
    identity: tuple
    expires: float
    room: str
    title: str
    items: tuple[_Resource, ...]
    selected: frozenset[str]
    public_state: str
    emotes_state: str
    notes: tuple[str, ...]

    @property
    def size(self):
        return 2048 + sum(256 + len(item.path.encode('utf-8'))
                          + len(item.url.encode('utf-8')) for item in self.items)


@dataclass(frozen=True)
class _Request:
    id: str
    collection: str
    revision: int
    identity: tuple
    selected: tuple[str, ...]
    expires: float
    state: str = 'submitting'
    job: str = ''


class BiliRoomWorkflow:
    def __init__(self, *, snapshot=None, collector=None, downloader=_DEFAULT,
                 job_probe=None, clock=None):
        from bili.api import collect_room_controlled
        self._snapshot = snapshot or _snapshot
        self._collector = collector or collect_room_controlled
        self._downloader = download_selected if downloader is _DEFAULT else downloader
        self._probe = job_probe
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._slots = threading.BoundedSemaphore(2)
        self._rooms, self._requests = OrderedDict(), OrderedDict()
        self._closed = False

    def _open(self):
        if self._closed:
            raise ValueError('直播间资源会话已关闭，请重新打开页面')

    def _identity(self):
        with self._lock:
            self._open()
        try:
            snapshot = self._snapshot()
            cookie = snapshot.value
            if (type(cookie) is not str or len(cookie) > 16384
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in cookie)):
                raise ValueError
            raw = cookie.encode('latin-1')
            token = repr(snapshot.token).encode('utf-8')
            if len(token) > 8192:
                raise ValueError
            identity = (hashlib.sha256(token).digest(), hashlib.sha256(raw).digest())
            return identity, cookie
        except Exception:
            raise ValueError('当前账户状态不可安全读取，直播间资源操作已停止') from None

    def _check_identity(self, expected, cancelled=None):
        if cancelled and cancelled():
            raise http.MediaDownloadError('cancelled', '直播间资源操作已取消')
        identity, _ = self._identity()
        if identity != expected:
            raise ValueError('账户状态已变化，请重新抓取直播间资源')

    def _prune(self):
        now = self._clock()
        for key, room in tuple(self._rooms.items()):
            if room.expires <= now:
                del self._rooms[key]
        # An unconfirmed submission must not silently expire into permission
        # to replay effects. Capacity pressure fails closed instead.
        for key, request in tuple(self._requests.items()):
            if request.state in _FINAL and request.expires <= now:
                del self._requests[key]

    def _get(self, ident, identity, revision=None):
        self._open()
        self._prune()
        room = self._rooms.get(_id(ident))
        if room is None:
            raise ValueError('直播间资源已过期或清空，请重新抓取')
        if room.identity != identity:
            raise ValueError('账户状态已变化，请重新抓取直播间资源')
        if revision is not None and room.revision != _number(revision, 1, 2**31 - 1):
            raise ValueError('直播间资源已更新，请刷新列表后重试')
        return room

    def _view(self, room, page=1, page_size=100):
        page = _number(page, 1, MAX_ITEMS)
        page_size = _number(page_size, 1, 100)
        pages = max(1, (len(room.items) + page_size - 1) // page_size)
        if page > pages:
            raise ValueError('直播间资源分页已变化，请返回第一页')
        offset = (page - 1) * page_size
        return _public({'collection_id': room.id, 'revision': room.revision,
            'room': room.room, 'title': room.title,
            'items': [{'id': item.id, 'name': item.path, 'section': item.section,
                       'selected': item.id in room.selected}
                      for item in room.items[offset:offset + page_size]],
            'total': len(room.items), 'selected_count': len(room.selected),
            'page': page, 'pages': pages, 'page_size': page_size,
            'segments': {'public': room.public_state, 'emotes': room.emotes_state},
            'notes': list(room.notes), 'download_limit': MAX_DOWNLOAD_ITEMS,
            'download_available': self._downloader is not None,
            'expires_in': max(0, int(room.expires - self._clock()))})

    def fetch(self, payload, *, cancelled=None):
        payload = _fields(payload, {'room', 'collection_id', 'revision'}, {'room'})
        from bili.api import normalize_room_controlled
        room_input = normalize_room_controlled(payload['room'])
        if ('collection_id' in payload) != ('revision' in payload):
            raise ValueError('重新抓取必须绑定当前结果与版本')
        identity, cookie = self._identity()
        with self._lock:
            self._open()
            self._prune()
            prior = self._get(payload['collection_id'], identity, payload['revision']) \
                if 'collection_id' in payload else None
            if prior:
                self._assert_idle(prior.id)
            elif len(self._rooms) >= MAX_COLLECTIONS:
                raise ValueError('直播间结果数量达到上限，请先清空不用的结果')
        if not self._slots.acquire(blocking=False):
            raise ValueError('正在抓取直播间资源，请稍后重试')
        try:
            budget = http.Budget(cancelled=cancelled, seconds=90, max_bytes=8 * 1024 * 1024,
                max_requests=4, max_files=1,
                checkpoint=lambda: self._check_identity(identity, cancelled))
            try:
                data = self._collector(room_input, cookie=cookie, budget=budget)
            except http.MediaDownloadError:
                raise
            except Exception:
                raise ValueError('直播间资源抓取未完成，请稍后重试') from None
            budget.check(effect=True)
            if (type(data) is not dict or type(data.get('files')) is not list
                    or len(data['files']) > MAX_ITEMS or type(data.get('preview_urls')) is not list
                    or type(data.get('notes')) is not list or len(data['notes']) > 8
                    or type(data.get('segments')) is not dict
                    or set(data['segments']) != {'public', 'emotes'}):
                raise ValueError('直播间资源清单结构已变化')
            canonical = normalize_room_controlled(data.get('room_id'))
            if data['segments']['public'] not in {'ok', 'empty', 'partial'} \
                    or data['segments']['emotes'] not in {'ok', 'empty', 'error', 'auth_required'}:
                raise ValueError('直播间资源分段状态已变化')
            if len(data['preview_urls']) > 5 or any(type(url) is not str for url in data['preview_urls']):
                raise ValueError('直播间公共图片清单已变化')
            previews = set(data['preview_urls'])
            items, seen = [], set()
            for row in data['files']:
                budget.check(effect=True)
                if type(row) is not dict or set(row) != {'path', 'url'}:
                    raise ValueError('直播间资源条目结构已变化')
                url = row['url']
                if type(url) is not str or len(url) > 4096 or url in seen:
                    raise ValueError('直播间资源地址或去重结果已变化')
                http.target(url, 'bilibili')
                seen.add(url)
                path = _display(row['path'])
                if '\\' in path or path.startswith('/') or any(part in {'', '.', '..'} for part in path.split('/')):
                    raise ValueError('直播间资源目录结构已变化')
                items.append(_Resource(secrets.token_urlsafe(24), path, url,
                                       'public' if url in previews else 'emotes'))
            if not previews <= seen:
                raise ValueError('直播间公共图片来源未通过核对')
            room = _Room(prior.id if prior else secrets.token_urlsafe(24),
                prior.revision + 1 if prior else 1, identity, self._clock() + TTL,
                canonical, _display(data.get('title'), 200), tuple(items),
                frozenset(item.id for item in items), data['segments']['public'],
                data['segments']['emotes'], tuple(_display(note, 1000) for note in data['notes']))
            self._check_identity(identity, cancelled)
            with self._lock:
                self._open()
                self._prune()
                if prior:
                    if self._get(prior.id, identity, prior.revision) is not prior:
                        raise ValueError('直播间资源已变化，请重新抓取')
                    self._assert_idle(prior.id)
                elif len(self._rooms) >= MAX_COLLECTIONS:
                    raise ValueError('直播间结果数量达到上限，请先清空不用的结果')
                if room.size + sum(value.size for key, value in self._rooms.items()
                                   if key != room.id) > MAX_STATE_BYTES:
                    raise ValueError('直播间结果内存预算已满，请先清空不用的结果')
                result = self._view(room)
                self._rooms[room.id] = room
                return result
        except (ValueError, http.MediaDownloadError):
            raise
        except Exception:
            raise ValueError('直播间资源抓取未完成，请稍后重试') from None
        finally:
            cookie = ''
            self._slots.release()

    def query(self, payload):
        payload = _fields(payload, {'collection_id', 'revision', 'page', 'page_size'}, {'collection_id'})
        identity, _ = self._identity()
        with self._lock:
            return self._view(self._get(payload['collection_id'], identity, payload.get('revision')),
                              payload.get('page', 1), payload.get('page_size', 100))

    def select(self, payload):
        payload = _fields(payload, {'collection_id', 'revision', 'action', 'item_ids', 'selected', 'page'},
                          {'collection_id', 'revision', 'action'})
        action = payload['action']
        if type(action) is not str or action not in {'set', 'all', 'none'}:
            raise ValueError('直播间资源选择操作无效')
        ids, checked = payload.get('item_ids'), payload.get('selected')
        if action == 'set':
            if (type(ids) is not list or not 1 <= len(ids) <= 100 or type(checked) is not bool
                    or any(type(value) is not str or not _ID.fullmatch(value) for value in ids)
                    or len(set(ids)) != len(ids)):
                raise ValueError('直播间资源勾选标识无效')
        elif 'item_ids' in payload or 'selected' in payload:
            raise ValueError('全选操作不接受额外条目字段')
        identity, _ = self._identity()
        with self._lock:
            room = self._get(payload['collection_id'], identity, payload['revision'])
            page = payload.get('page', 1)
            self._view(room, page)
            known = {item.id for item in room.items}
            if action == 'set' and not set(ids) <= known:
                raise ValueError('勾选条目不属于当前直播间结果')
            selected = known if action == 'all' else set() if action == 'none' else set(room.selected)
            if action == 'set':
                selected.update(ids) if checked else selected.difference_update(ids)
            room = replace(room, revision=room.revision + 1, selected=frozenset(selected))
            result = self._view(room, page)
            self._rooms[room.id] = room
            return result

    def _reconcile(self, request):
        if request.state in _FINAL or not request.job or self._probe is None:
            return request
        state = 'unknown'
        try:
            observed = self._probe(request.job)
            if (type(observed) is dict and type(observed.get('active')) is bool
                    and type(observed.get('state')) is str):
                if observed['active']:
                    state = 'awaiting_job' if request.state == 'awaiting_job' else 'running'
                elif observed['state'] in _FINAL:
                    state = observed['state']
        except Exception:
            pass
        request = replace(request, state=state)
        self._requests[request.id] = request
        return request

    def _assert_idle(self, collection):
        for request in tuple(self._requests.values()):
            if request.collection == collection and self._reconcile(request).state in _PENDING:
                raise ValueError('该结果的下载仍在进行或状态待核实，请先核对原任务')

    def clear(self, payload):
        payload = _fields(payload, {'collection_id', 'revision'}, {'collection_id', 'revision'})
        identity, _ = self._identity()
        with self._lock:
            room = self._get(payload['collection_id'], identity, payload['revision'])
            self._assert_idle(room.id)
            del self._rooms[room.id]
        return _public({'cleared': True})

    @staticmethod
    def _request_view(request):
        result = {'request_id': request.id, 'state': request.state, 'total': len(request.selected)}
        if request.job:
            result['job'] = request.job
        return _public(result)

    def request_state(self, payload):
        payload = _fields(payload, {'request_id'}, {'request_id'})
        request_id = _id(payload['request_id'])
        identity, _ = self._identity()
        with self._lock:
            self._open()
            self._prune()
            request = self._requests.get(request_id)
            if request is None:
                return _public({'request_id': request_id, 'state': 'unknown'})
            if request.identity != identity:
                raise ValueError('账户状态已变化，不能重接此前直播间资源下载')
            return self._request_view(self._reconcile(request))

    def start_download(self, payload, *, submit):
        payload = _fields(payload, {'collection_id', 'revision', 'request_id'},
                          {'collection_id', 'revision', 'request_id'})
        collection, revision = _id(payload['collection_id']), _number(payload['revision'], 1, 2**31 - 1)
        request_id = _id(payload['request_id'])
        identity, _ = self._identity()
        with self._lock:
            self._open()
            self._prune()
            request = self._requests.get(request_id)
            if request is not None:
                if (request.collection != collection or request.revision != revision
                        or request.identity != identity):
                    raise ValueError('下载请求已绑定其他结果，请核对原请求')
                return self._request_view(self._reconcile(request))
            room = self._get(collection, identity, revision)
            if self._downloader is None or not callable(submit):
                raise ValueError('直播间资源下载输出尚未接通')
            if not 1 <= len(room.selected) <= MAX_DOWNLOAD_ITEMS:
                raise ValueError('请勾选 1 至 300 个资源后分批下载')
            self._assert_idle(collection)
            if len(self._requests) >= MAX_RECEIPTS:
                raise ValueError('下载请求数量达到上限，请稍后重试')
            items = tuple(item for item in room.items if item.id in room.selected)
            request = _Request(request_id, collection, revision, identity,
                tuple(item.id for item in items), self._clock() + RECEIPT_TTL)
            self._requests[request_id] = request

        def worker(task):
            controller = _RoomBudget(task, lambda: self._check_identity(
                identity, lambda: bool(task.cancel_requested)))
            self._mark(request_id, 'running')
            try:
                controller.budget.check(effect=True)
                result = self._downloader(items, task=task, budget=controller.budget)
                controller.budget.check(effect=True)
                if (type(result) is not dict or type(result.get('saved')) is not int
                        or type(result.get('failed')) is not int or result['saved'] < 1
                        or result['failed'] < 0 or result['saved'] + result['failed'] != len(items)):
                    raise ValueError('直播间资源下载结果未通过核对')
                return {'saved': result['saved'], 'failed': result['failed'], 'total': len(items),
                        'summary': '直播间资源已完成：成功 %d 个，失败 %d 个'
                                   % (result['saved'], result['failed'])}
            except BaseException:
                # Transport cancellation is a bounded ValueError. Let the
                # trusted task checkpoint certify JobCancelled to its owner.
                if task.cancel_requested:
                    task.checkpoint()
                raise
            finally:
                self._mark(request_id, 'awaiting_job')
        try:
            job = submit(worker)
            if type(job) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', job):
                raise ValueError
        except BaseException:
            self._mark(request_id, 'unknown')
            with self._lock:
                current = self._requests.get(request_id)
                return self._request_view(current) if current else _public({'request_id': request_id, 'state': 'unknown'})
        with self._lock:
            current = self._requests.get(request_id)
            if current is None:
                return _public({'request_id': request_id, 'state': 'unknown'})
            current = replace(current, job=job,
                state='submitted' if current.state == 'submitting' else current.state)
            self._requests[request_id] = current
            return self._request_view(self._reconcile(current))

    def _mark(self, ident, state):
        with self._lock:
            request = self._requests.get(ident)
            if request:
                self._requests[ident] = replace(request, state=state)

    def close(self):
        with self._lock:
            self._closed = True
            self._rooms.clear()
            self._requests.clear()


class _RoomBudget:
    """Compose the exact transport Budget with the reserved native scope."""
    def __init__(self, task, check_identity):
        self.task, self.check_identity, self.reserved = task, check_identity, False
        self.state_check = getattr(task, '_checkpoint_state', None)
        self.budget = http.Budget(cancelled=lambda: bool(task.cancel_requested),
            checkpoint=self.check, seconds=600, max_bytes=128 * 1024 * 1024,
            max_requests=1200, max_files=MAX_DOWNLOAD_ITEMS)
        self.budget._bili_room_output_phase = self.output_phase

    def check(self):
        self.state_check() if self.reserved else self.task.checkpoint()
        self.check_identity()

    @contextmanager
    def output_phase(self, task):
        if (task is not self.task or self.reserved or not callable(self.state_check)
                or getattr(self.state_check, '__self__', None) is not task):
            raise ValueError('直播间 ZIP 缺少安全输出状态接口')
        self.reserved = True
        try:
            self.budget.check(effect=True)
            yield
        finally:
            self.reserved = False


def read_room_image(url, *, budget, validator=None):
    """Anonymous CDN bytes, MIME/magic agreement and isolated frame validation."""
    from .image_safety import image_validate
    validator = image_validate if validator is None else validator
    formats = {'image/jpeg': ('JPEG', '.jpg'), 'image/png': ('PNG', '.png'),
               'image/gif': ('GIF', '.gif'), 'image/webp': ('WEBP', '.webp')}
    budget.check(effect=True)
    budget.consume(files=1)
    with http.open_response(url, 'bilibili', budget) as response:
        mime = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        if mime not in formats:
            raise ValueError('直播间图片响应类型不受支持')
        body = b''.join(response.chunks(maximum=8 * 1024 * 1024))
    expected, extension = formats[mime]
    magic = ('.png' if body.startswith(b'\x89PNG\r\n\x1a\n') else
             '.jpg' if body.startswith(b'\xff\xd8\xff') else
             '.gif' if body[:6] in {b'GIF87a', b'GIF89a'} else
             '.webp' if body.startswith(b'RIFF') and body[8:12] == b'WEBP' else '')
    if magic != extension:
        raise ValueError('直播间图片类型与内容不一致')
    result = validator(body, max_bytes=8 * 1024 * 1024, max_pixels=16_000_000,
        max_side=4096, max_frames=128, max_total_pixels=64_000_000,
        allowed_formats=('JPEG', 'PNG', 'GIF', 'WEBP'), timeout=10.,
        check=lambda: budget.check(effect=True))
    if type(result) is not dict or result.get('format') != expected:
        raise ValueError('直播间图片未通过安全验证')
    budget.check(effect=True)
    return body, extension


class _ArchiveOwner:
    def __init__(self, budget):
        self.budget, self.failed = budget, False
        self.published, self.receipts = {}, {}
        self.position = self.high = self.written = self.operations = 0

    def checkpoint(self):
        if self.failed:
            raise ValueError('直播间 ZIP 写入已停止')
        self.budget.check(effect=True)

    def reject(self):
        self.failed = True
        raise ValueError('直播间 ZIP 超过安全上限，未提供不完整文件')

    def operation(self):
        self.checkpoint()
        self.operations += 1
        if self.operations > 8192:
            self.reject()


class _ArchiveStream:
    def __init__(self, owner, native):
        self.owner, self.native = owner, native

    def write(self, body):
        owner = self.owner
        owner.operation()
        if type(body) not in (bytes, bytearray, memoryview):
            owner.reject()
        size = len(body)
        if (size > 8 * 1024 * 1024 or owner.position + size > MAX_ZIP_BYTES
                or owner.written + size > 2 * MAX_ZIP_BYTES):
            owner.reject()
        count = self.native.write(body)
        if type(count) is not int or count != size:
            owner.reject()
        owner.position += count
        owner.high = max(owner.position, owner.high)
        owner.written += count
        owner.checkpoint()
        return count

    def tell(self):
        self.owner.operation()
        value = self.native.tell()
        if value != self.owner.position:
            self.owner.reject()
        return value

    def seek(self, offset, whence=0):
        owner = self.owner
        owner.operation()
        if type(offset) is not int or type(whence) is not int or whence not in (0, 1, 2):
            owner.reject()
        value = offset if whence == 0 else owner.position + offset if whence == 1 else owner.high + offset
        if not 0 <= value <= owner.high or self.native.seek(offset, whence) != value:
            owner.reject()
        owner.position = value
        return value

    def flush(self):
        self.owner.operation()
        self.native.flush()
        self.owner.checkpoint()


def _zip_name(index, path, extension):
    parts = []
    for part in path.split('/')[:3]:
        part = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', '_', part).strip(' .')[:100] or '资源'
        # A numeric prefix also makes Windows reserved device stems harmless.
        parts.append('%04d_%s' % (index, part))
    return '/'.join(parts) + extension


def download_selected(items, *, task, budget):
    from pathlib import Path
    import zipfile
    from .native_export_file import NativeExportFile
    if (type(items) is not tuple or not 1 <= len(items) <= MAX_DOWNLOAD_ITEMS
            or any(type(item) is not _Resource for item in items)):
        raise ValueError('直播间资源选择快照无效')
    images, failed, used = [], 0, 0
    for index, item in enumerate(items, 1):
        budget.check(effect=True)
        try:
            body, extension = read_room_image(item.url, budget=budget)
        except http.MediaDownloadError as error:
            if error.code in {'cancelled', 'timeout', 'checkpoint', 'budget'}:
                raise
            failed += 1
        except ValueError:
            failed += 1
        else:
            if type(body) is not bytes or not body or extension not in {'.jpg', '.png', '.gif', '.webp'}:
                raise ValueError('直播间图片未通过输出核对')
            used += len(body)
            if len(body) > 8 * 1024 * 1024 or used > MAX_IMAGE_TOTAL:
                raise ValueError('所选资源累计超过 64 MiB，请减少勾选后分批下载')
            images.append((_zip_name(index, item.path, extension), body))
        task.update('已核对 %d / %d 个直播间资源' % (index, len(items)), index / len(items) * .85)
    if not images:
        raise ValueError('所选资源均未下载成功，请重新抓取后重试')
    summary = json_bytes({'schema_version': 1, 'requested': len(items),
        'saved': len(images), 'failed': failed})
    phase = getattr(budget, '_bili_room_output_phase', None)
    controller = getattr(phase, '__self__', None)
    if (type(budget) is not http.Budget or type(controller) is not _RoomBudget
            or controller.budget is not budget or not callable(phase)):
        raise ValueError('直播间 ZIP 缺少安全输出预算')
    owner = _ArchiveOwner(budget)
    archive = Path(task.workspace) / ('bili-room-' + secrets.token_hex(16) + '.zip')
    native = None
    with task.native_output_scope(max_bytes=MAX_ZIP_BYTES, max_entries=8), phase(task):
        try:
            owner.checkpoint()
            native = NativeExportFile(owner, archive)
            with zipfile.ZipFile(_ArchiveStream(owner, native), 'w',
                    compression=zipfile.ZIP_STORED, allowZip64=False) as bundle:
                for name, body in images + [('summary.json', summary)]:
                    owner.checkpoint()
                    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_STORED
                    bundle.writestr(info, body)
            native.close()
            if (owner.failed or owner.published.get(archive) != owner.high
                    or not 0 < owner.high <= MAX_ZIP_BYTES or archive not in owner.receipts):
                owner.reject()
        except BaseException:
            owner.failed = True
            raise
        finally:
            if native is not None and not native.closed:
                owner.failed = True
                native.close()
    budget.check(effect=True)
    task.add_native_file(archive, owner.receipts[archive])
    task.update('直播间资源 ZIP 已生成', 1.)
    return {'saved': len(images), 'failed': failed}
