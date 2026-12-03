"""L3 owner for bounded, identity-bound Douyin emoji selections.

Only opaque item IDs and safe display strings cross the Web boundary. Signed
resource URLs remain in immutable in-memory collections. No account, result,
selection or receipt is persisted. Output is an injected trusted L3 executor;
absence of its native output contract fails closed.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, replace
import hashlib
import re
import secrets
import threading
import time
import unicodedata

from . import douyin_emoji as emoji
from . import media_download_http as http

MAX_COLLECTIONS = 8
MAX_ITEMS = 2000
MAX_DOWNLOAD_ITEMS = 300
MAX_IMAGE_TOTAL = 64 * 1024 * 1024
MAX_ZIP_BYTES = 65 * 1024 * 1024
MAX_STATE_BYTES = 8 * 1024 * 1024
MAX_RECEIPTS = 128
TTL = 15 * 60
RECEIPT_TTL = 60 * 60
_ID = re.compile(r'[A-Za-z0-9_-]{24,80}\Z')
_REQUEST = re.compile(r'[A-Za-z0-9_-]{24,80}\Z')
_DEFAULT = object()
_PENDING = frozenset({'submitting', 'submitted', 'running', 'awaiting_job', 'unknown'})
_TERMINAL = frozenset({'done', 'error', 'cancelled'})


class _DownloadBudget:
    """Use a state-only checkpoint solely inside an admitted native scope.

    The scheduler has already reserved the ZIP's worst-case growth under its
    disk lock. Rewalking the disk for every ZIP seek/write adds no admission
    protection; the writer enforces the reserved growth before each write.
    Scope entry/exit and every boundary outside it retain full checkpoints.
    """
    def __init__(self, task, identity_check):
        self._task = task
        self._identity_check = identity_check
        self._reserved = False
        self._state_check = getattr(task, '_checkpoint_state', None)
        self.budget = http.Budget(cancelled=lambda: bool(task.cancel_requested),
            checkpoint=self._check, seconds=600, max_bytes=128 * 1024 * 1024,
            max_requests=2048, max_files=MAX_ITEMS)
        self.budget._emoji_output_phase = self._native_phase

    def _check(self):
        if self._reserved:
            self._state_check()
        else:
            self._task.checkpoint()
        self._identity_check()

    @contextmanager
    def _native_phase(self, task):
        # Only a server-owned scheduler task may supply this bound capability.
        if (task is not self._task or self._reserved
                or not callable(self._state_check)
                or getattr(self._state_check, '__self__', None) is not task):
            raise ValueError('表情 ZIP 缺少安全输出状态接口')
        self._reserved = True
        try:
            self.budget.check(effect=True)
            yield
        finally:
            self._reserved = False


def _payload(value, allowed, required=()):
    if (type(value) is not dict or any(type(key) is not str for key in value)
            or set(value) - set(allowed) or set(required) - set(value)):
        raise ValueError('表情操作字段无效，请刷新结果后重试')
    return value


def _identifier(value):
    if type(value) is not str or not _ID.fullmatch(value):
        raise ValueError('表情结果标识无效')
    return value


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError('表情操作序号或分页参数无效')
    return value


def _text(value, maximum):
    if type(value) is not str or len(value) > maximum:
        raise ValueError('表情显示文本结构已变化')
    return ''.join(ch for ch in value if not unicodedata.category(ch).startswith('C')).strip()


def _snapshot():
    from auth import cookie_identity_snapshot
    return cookie_identity_snapshot('douyin')


@dataclass(frozen=True)
class _Item:
    id: str
    key: str
    url: str
    name: str


@dataclass(frozen=True)
class _Collection:
    id: str
    revision: int
    identity: tuple
    expires: float
    items: tuple[_Item, ...]
    selected: frozenset[str]
    rooms: tuple[str, ...]
    describe: str
    member: bool

    @property
    def size(self):
        return 1024 + sum(256 + len(item.url.encode('utf-8'))
            + len(item.key.encode('utf-8')) + len(item.name.encode('utf-8'))
            for item in self.items) + sum(len(room) + 64 for room in self.rooms)


@dataclass(frozen=True)
class _Receipt:
    request_id: str
    collection_id: str
    revision: int
    identity: tuple
    selected: tuple[str, ...]
    expires: float
    state: str = 'submitting'
    job: str = ''


class DouyinEmojiWorkflow:
    def __init__(self, *, snapshot=None, fetcher=None, downloader=_DEFAULT, clock=None,
                 job_probe=None):
        self._snapshot = snapshot or _snapshot
        self._fetcher = fetcher or emoji.fetch_vip_emojis_controlled
        self._downloader = download_selected if downloader is _DEFAULT else downloader
        self._clock = clock or time.monotonic
        self._job_probe = job_probe
        self._lock = threading.RLock()
        self._fetch_slots = threading.BoundedSemaphore(2)
        self._collections = OrderedDict()
        self._receipts = OrderedDict()
        self._closed = False

    def _identity(self):
        with self._lock:
            self._open()
        try:
            snapshot = self._snapshot()
            cookie, token = snapshot.value, snapshot.token
            if (type(cookie) is not str or not cookie or len(cookie) > 16384
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in cookie)):
                raise ValueError
            cookie.encode('latin-1')
            # Store a detached identity fingerprint, never the credential value.
            identity = (token, hashlib.sha256(cookie.encode('latin-1')).digest())
        except Exception:
            raise ValueError('需要有效的抖音账户状态，当前表情操作已停止') from None
        return identity, cookie

    def _open(self):
        if self._closed:
            raise ValueError('表情会话已关闭，请重新打开页面')

    def _prune(self):
        now = self._clock()
        for key, value in tuple(self._collections.items()):
            if now >= value.expires:
                del self._collections[key]
        for key, value in tuple(self._receipts.items()):
            if now >= value.expires:
                del self._receipts[key]

    def _get(self, collection_id, identity, revision=None):
        self._open()
        self._prune()
        collection = self._collections.get(_identifier(collection_id))
        if collection is None:
            raise ValueError('表情结果已过期或已清空，请重新拉取')
        if collection.identity != identity:
            raise ValueError('账户状态已变化，请重新拉取表情')
        if revision is not None and collection.revision != _integer(revision, 1, 2**31 - 1):
            raise ValueError('表情结果已更新，请刷新列表后重试')
        return collection

    def _check_identity(self, expected, cancelled=None):
        if cancelled is not None and cancelled():
            raise http.MediaDownloadError('cancelled', '表情操作已取消')
        identity, _ = self._identity()
        if identity != expected:
            raise ValueError('账户状态已变化，当前表情操作已停止')

    def _view(self, collection, *, page=1, page_size=200):
        page = _integer(page, 1, 2000)
        page_size = _integer(page_size, 1, 200)
        pages = max(1, (len(collection.items) + page_size - 1) // page_size)
        if page > pages:
            raise ValueError('表情分页已变化，请返回第一页')
        start = (page - 1) * page_size
        return {'collection_id': collection.id, 'revision': collection.revision,
            'items': [{'id': item.id, 'name': item.name,
                       'selected': item.id in collection.selected}
                      for item in collection.items[start:start + page_size]],
            'total': len(collection.items), 'selected_count': len(collection.selected),
            'rooms': len(collection.rooms), 'page': page, 'pages': pages,
            'page_size': page_size, 'describe': collection.describe,
            'member': collection.member,
            'expires_in': max(0, int(collection.expires - self._clock())),
            'download_available': self._downloader is not None,
            'download_limit': MAX_DOWNLOAD_ITEMS}

    def fetch(self, payload, *, cancelled=None):
        payload = _payload(payload, {'room', 'collection_id', 'revision'}, {'room'})
        room = emoji.normalize_emoji_room(payload['room'])
        if ('collection_id' in payload) != ('revision' in payload):
            raise ValueError('追加拉取必须绑定已有表情结果与版本')
        identity, cookie = self._identity()
        with self._lock:
            self._open()
            self._prune()
            prior = self._get(payload['collection_id'], identity, payload['revision']) \
                if 'collection_id' in payload else None
            if prior is None and len(self._collections) >= MAX_COLLECTIONS:
                raise ValueError('表情结果数量达到上限，请先清空不用的结果')
        if not self._fetch_slots.acquire(blocking=False):
            raise ValueError('正在拉取表情，请稍后重试')
        try:
            budget = http.Budget(cancelled=cancelled, seconds=90, max_bytes=4 * 1024 * 1024,
                max_requests=8, max_files=512,
                checkpoint=lambda: self._check_identity(identity, cancelled))
            budget.check(effect=True)
            data = self._fetcher(room, cookie=cookie, budget=budget)
            budget.check(effect=True)
            if (type(data) is not dict or type(data.get('items')) is not list
                    or len(data['items']) > 512 or type(data.get('member')) is not bool):
                raise ValueError('表情拉取结果结构已变化')
            describe = _text(data.get('describe', ''), 512)
            entries = OrderedDict((item.key, item) for item in prior.items) if prior else OrderedDict()
            selected = set(prior.selected) if prior else set()
            added = 0
            for row in data['items']:
                budget.check(effect=True)
                if type(row) is not dict:
                    raise ValueError('表情拉取结果结构已变化')
                url = row.get('url')
                if type(url) is not str or len(url) > 4096:
                    raise ValueError('表情地址结构已变化')
                http.target(url, 'douyin')
                key = emoji.url_key(url)
                name = _text(row.get('name'), 256)[:24] or '会员表情'
                existing = entries.get(key)
                if existing:
                    # Refresh the signature but keep stable identity and selection.
                    entries[key] = replace(existing, url=url, name=name)
                else:
                    item = _Item(secrets.token_urlsafe(24), key, url, name)
                    entries[key] = item
                    selected.add(item.id)
                    added += 1
            if len(entries) > MAX_ITEMS:
                raise ValueError('累计表情超过 2000 个上限，请清空后分批拉取')
            rooms = prior.rooms if prior else ()
            if room not in rooms:
                if len(rooms) >= 128:
                    raise ValueError('累计直播间超过 128 个上限，请清空后重试')
                rooms += (room,)
            collection = _Collection(prior.id if prior else secrets.token_urlsafe(24),
                prior.revision + 1 if prior else 1, identity, self._clock() + TTL,
                tuple(entries.values()), frozenset(selected), rooms, describe, data['member'])
            self._check_identity(identity, cancelled)
            with self._lock:
                self._open()
                self._prune()
                if prior is not None and self._get(prior.id, identity, prior.revision) is not prior:
                    raise ValueError('表情结果已变化，请刷新后重试')
                if prior is None and len(self._collections) >= MAX_COLLECTIONS:
                    raise ValueError('表情结果数量达到上限，请先清空不用的结果')
                memory = sum(value.size for key, value in self._collections.items()
                             if key != collection.id) + collection.size
                if memory > MAX_STATE_BYTES:
                    raise ValueError('表情结果内存预算已满，请先清空不用的结果')
                self._collections[collection.id] = collection
                result = self._view(collection)
                result.update({'added': added, 'duplicates': len(data['items']) - added})
                return result
        except http.MediaDownloadError:
            raise
        except ValueError:
            raise
        except Exception:
            raise ValueError('表情拉取未完成，请稍后重新拉取') from None
        finally:
            cookie = ''
            self._fetch_slots.release()

    def query(self, payload):
        payload = _payload(payload, {'collection_id', 'revision', 'page', 'page_size'},
                           {'collection_id'})
        identity, _ = self._identity()
        with self._lock:
            collection = self._get(payload['collection_id'], identity, payload.get('revision'))
            return self._view(collection, page=payload.get('page', 1),
                              page_size=payload.get('page_size', 200))

    def select(self, payload):
        payload = _payload(payload, {'collection_id', 'revision', 'action', 'item_ids', 'selected', 'page'},
                           {'collection_id', 'revision', 'action'})
        action = payload['action']
        if type(action) is not str or action not in {'set', 'all', 'none'}:
            raise ValueError('表情选择操作无效')
        if action == 'set':
            ids, selected = payload.get('item_ids'), payload.get('selected')
            if (type(ids) is not list or not 0 < len(ids) <= 200 or type(selected) is not bool
                    or any(type(ident) is not str or not _ID.fullmatch(ident) for ident in ids)
                    or len(set(ids)) != len(ids)):
                raise ValueError('勾选表情标识无效')
        elif 'item_ids' in payload or 'selected' in payload:
            raise ValueError('全选操作不接受额外条目标识')
        identity, _ = self._identity()
        with self._lock:
            collection = self._get(payload['collection_id'], identity, payload['revision'])
            page = payload.get('page', 1)
            self._view(collection, page=page)
            known = {item.id for item in collection.items}
            if action == 'set' and not set(ids) <= known:
                raise ValueError('勾选条目不属于当前表情结果')
            chosen = known if action == 'all' else set() if action == 'none' else set(collection.selected)
            if action == 'set':
                chosen.update(ids) if selected else chosen.difference_update(ids)
            collection = replace(collection, revision=collection.revision + 1,
                                 selected=frozenset(chosen))
            self._collections[collection.id] = collection
            return self._view(collection, page=page)

    def clear(self, payload):
        payload = _payload(payload, {'collection_id', 'revision'}, {'collection_id', 'revision'})
        identity, _ = self._identity()
        with self._lock:
            collection = self._get(payload['collection_id'], identity, payload['revision'])
            self._refresh_receipts(collection.id)
            if any(value.collection_id == collection.id and value.state in _PENDING
                   for value in self._receipts.values()):
                raise ValueError('下载任务尚未结束或状态待确认，请先核对任务')
            del self._collections[collection.id]
        return {'cleared': True}

    @staticmethod
    def _receipt_view(receipt):
        result = {'request_id': receipt.request_id, 'state': receipt.state,
                  'total': len(receipt.selected)}
        if receipt.job:
            result['job'] = receipt.job
        return result

    def _refresh_receipt(self, receipt):
        """Only the trusted scheduler can certify a worker's final outcome.

        Worker return precedes quota/publication/cancellation gates. Its local
        outcome must therefore never release a collection for replay or clear.
        The probe returns plain state/active data; L3 does not depend on Job.
        """
        if receipt.state in _TERMINAL or not receipt.job or self._job_probe is None:
            return receipt
        state = 'unknown'
        try:
            observed = self._job_probe(receipt.job)
            if (type(observed) is dict and type(observed.get('active')) is bool
                    and type(observed.get('state')) is str):
                if observed['active']:
                    state = 'awaiting_job' if receipt.state == 'awaiting_job' else 'running'
                elif observed['state'] in _TERMINAL:
                    state = observed['state']
        except Exception:
            pass  # An unavailable scheduler cannot authorize a replay.
        receipt = replace(receipt, state=state)
        self._receipts[receipt.request_id] = receipt
        return receipt

    def _refresh_receipts(self, collection_id):
        for receipt in tuple(self._receipts.values()):
            if receipt.collection_id == collection_id:
                self._refresh_receipt(receipt)

    def request_state(self, payload):
        payload = _payload(payload, {'request_id'}, {'request_id'})
        request_id = payload['request_id']
        if type(request_id) is not str or not _REQUEST.fullmatch(request_id):
            raise ValueError('表情下载请求标识无效')
        identity, _ = self._identity()
        with self._lock:
            self._open()
            self._prune()
            receipt = self._receipts.get(request_id)
            if receipt is None:
                return {'request_id': request_id, 'state': 'unknown'}
            if receipt.identity != identity:
                raise ValueError('账户状态已变化，不能重接此前下载')
            return self._receipt_view(self._refresh_receipt(receipt))

    def start_download(self, payload, *, submit):
        payload = _payload(payload, {'collection_id', 'revision', 'request_id'},
                           {'collection_id', 'revision', 'request_id'})
        collection_id = _identifier(payload['collection_id'])
        revision = _integer(payload['revision'], 1, 2**31 - 1)
        request_id = payload['request_id']
        if type(request_id) is not str or not _REQUEST.fullmatch(request_id):
            raise ValueError('表情下载请求标识无效')
        identity, _ = self._identity()
        with self._lock:
            self._open()
            self._prune()
            receipt = self._receipts.get(request_id)
            if receipt is not None:
                if (receipt.identity != identity or receipt.collection_id != collection_id
                        or receipt.revision != revision):
                    raise ValueError('下载请求已绑定其他结果，请先查询原请求状态')
                return self._receipt_view(self._refresh_receipt(receipt))
            collection = self._get(collection_id, identity, revision)
            if self._downloader is None:
                raise ValueError('表情下载输出尚未接通，请保留勾选结果稍后重试')
            if not callable(submit) or not collection.selected:
                raise ValueError('请先勾选要下载的表情')
            if len(collection.selected) > MAX_DOWNLOAD_ITEMS:
                raise ValueError('每次最多下载 300 个表情，请减少勾选后分批下载')
            if len(self._receipts) >= MAX_RECEIPTS:
                raise ValueError('下载请求数量达到上限，请稍后重试')
            self._refresh_receipts(collection_id)
            if any(value.collection_id == collection_id and value.state in _PENDING
                   for value in self._receipts.values()):
                raise ValueError('该结果已有进行中或状态待确认的下载，请先重接原任务')
            items = tuple(item for item in collection.items if item.id in collection.selected)
            receipt = _Receipt(request_id, collection_id, revision, identity,
                tuple(item.id for item in items), self._clock() + RECEIPT_TTL)
            # Register before submit so a lost POST response cannot duplicate effects.
            self._receipts[request_id] = receipt

        def worker(task):
            controller = _DownloadBudget(task, lambda: self._check_identity(
                identity, lambda: bool(task.cancel_requested)))
            budget = controller.budget
            self._mark(request_id, 'running')
            try:
                budget.check(effect=True)
                # items is an immutable server-owned snapshot; room input is absent.
                result = self._downloader(items, task=task, budget=budget)
                budget.check(effect=True)
                if (type(result) is not dict or type(result.get('saved')) is not int
                        or type(result.get('failed')) is not int
                        or result['saved'] < 0 or result['failed'] < 0
                        or result['saved'] + result['failed'] != len(items)):
                    raise ValueError('表情下载结果未通过核对')
                return {'saved': result['saved'], 'failed': result['failed'], 'total': len(items),
                    'summary': '表情下载完成：成功 %d 个，失败 %d 个'
                               % (result['saved'], result['failed'])}
            except BaseException:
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
                current = self._receipts.get(request_id)
                return self._receipt_view(current) if current else {
                    'request_id': request_id, 'state': 'unknown'}
        with self._lock:
            current = self._receipts.get(request_id)
            if current is None:
                return {'request_id': request_id, 'state': 'unknown'}
            current = replace(current, job=job,
                state='submitted' if current.state == 'submitting' else current.state)
            self._receipts[request_id] = current
            return self._receipt_view(self._refresh_receipt(current))

    def _mark(self, request_id, state):
        with self._lock:
            receipt = self._receipts.get(request_id)
            if receipt is not None:
                self._receipts[request_id] = replace(receipt, state=state)

    def close(self):
        with self._lock:
            self._closed = True
            self._collections.clear()
            self._receipts.clear()


class _ZipOutput:
    """Write-before byte/seek/operation budgets around the native L5 owner."""
    def __init__(self, budget):
        self.failed = False
        self.published, self.receipts = {}, {}
        self.budget = budget
        self.position = self.high = self.written = self.operations = 0

    def checkpoint(self):
        if self.failed:
            raise ValueError('表情 ZIP 写入已停止，未提供不完整文件')
        self.budget.check(effect=True)

    def reject(self):
        self.failed = True
        raise ValueError('表情 ZIP 超过安全上限，未提供不完整文件')

    def step(self):
        self.checkpoint()
        self.operations += 1
        if self.operations > 8192:
            self.reject()


class _ZipWriter:
    def __init__(self, owner, native):
        self.owner, self.native = owner, native

    def write(self, data):
        owner = self.owner
        owner.step()
        if type(data) not in (bytes, bytearray, memoryview):
            owner.reject()
        size = len(data)
        if (size > 8 * 1024 * 1024 or owner.position + size > MAX_ZIP_BYTES
                or owner.written + size > 2 * MAX_ZIP_BYTES):
            owner.reject()
        count = self.native.write(data)
        if type(count) is not int or count != size:
            owner.reject()
        owner.position += size
        owner.high = max(owner.high, owner.position)
        owner.written += size
        owner.checkpoint()
        return count

    def tell(self):
        self.owner.step()
        position = self.native.tell()
        if position != self.owner.position:
            self.owner.reject()
        return position

    def seek(self, offset, whence=0):
        owner = self.owner
        owner.step()
        if type(offset) is not int or type(whence) is not int or whence not in (0, 1, 2):
            owner.reject()
        position = offset if whence == 0 else owner.position + offset if whence == 1 else owner.high + offset
        if not 0 <= position <= owner.high:
            owner.reject()
        actual = self.native.seek(offset, whence)
        if actual != position:
            owner.reject()
        owner.position = position
        return position

    def flush(self):
        self.owner.step()
        self.native.flush()
        self.owner.checkpoint()


def download_selected(items, *, task, budget):
    """Validated images -> one native sealed ZIP -> original-writer receipt.

    The immutable L3 selection is the only source. No room is refetched. Images
    stay in bounded memory; only a final server-named ZIP reaches job storage.
    """
    import json
    from pathlib import Path
    import zipfile
    from .native_export_file import NativeExportFile
    if (type(items) is not tuple or not 1 <= len(items) <= MAX_DOWNLOAD_ITEMS
            or any(type(item) is not _Item for item in items)):
        raise ValueError('每次最多下载 300 个表情，请分批下载')
    images, failed, used = [], 0, 0
    for index, item in enumerate(items, 1):
        budget.check(effect=True)
        try:
            body, extension = emoji.read_emoji_controlled(item.url, budget=budget)
        except http.MediaDownloadError as exc:
            if exc.code in {'cancelled', 'timeout', 'checkpoint', 'budget'}:
                raise
            failed += 1
        except ValueError:
            failed += 1
        else:
            if (type(body) is not bytes or not body or len(body) > 8 * 1024 * 1024
                    or extension not in {'.png', '.jpg', '.gif', '.webp'}):
                raise ValueError('表情图片未通过输出核对')
            used += len(body)
            if used > MAX_IMAGE_TOTAL:
                raise ValueError('所选表情累计超过 64 MiB，请减少勾选后分批下载')
            name = '%04d_%s%s' % (index, emoji._clean_name(item.name), extension)
            images.append((name, body))
        budget.check(effect=True)
        task.update('已核对 %d / %d 个表情' % (index, len(items)), index / len(items) * .85)
    if not images:
        raise ValueError('所选表情均未下载成功，请重新拉取结果后重试')
    manifest = json.dumps({'schema_version': 1, 'requested': len(items),
        'saved': len(images), 'failed': failed}, ensure_ascii=False).encode('utf-8')
    output = _ZipOutput(budget)
    archive = Path(task.workspace) / ('douyin-emoji-' + secrets.token_hex(16) + '.zip')
    native = None
    # Reserve before native side effects; stream wrapper enforces this bound
    # before each growth. Eight covers temporary/public names plus workspace.
    phase = getattr(budget, '_emoji_output_phase', None)
    controller = getattr(phase, '__self__', None)
    if (type(budget) is not http.Budget or not callable(phase)
            or type(controller) is not _DownloadBudget or controller.budget is not budget):
        raise ValueError('表情 ZIP 缺少安全输出预算')
    with task.native_output_scope(max_bytes=MAX_ZIP_BYTES, max_entries=8), phase(task):
        try:
            output.checkpoint()
            native = NativeExportFile(output, archive)
            stream = _ZipWriter(output, native)
            with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_STORED, allowZip64=False) as bundle:
                for name, body in images + [('summary.json', manifest)]:
                    output.checkpoint()
                    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_STORED
                    bundle.writestr(info, body)
            output.checkpoint()
            native.close()
            if (output.failed or output.published.get(archive) != output.high
                    or not 0 < output.high <= MAX_ZIP_BYTES or archive not in output.receipts):
                output.reject()
        except BaseException:
            output.failed = True
            raise
        finally:
            if native is not None and not native.closed:
                output.failed = True
                native.close()
    budget.check(effect=True)
    task.add_native_file(archive, output.receipts[archive])
    task.update('表情 ZIP 已生成', 1.)
    return {'saved': len(images), 'failed': failed}
