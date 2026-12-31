"""校对结果和实际请求之间的一次性交接。只在本进程、当前调用中有效。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import threading
import time

from .. import table_scope
from ..protection_store import ProtectionError


# 仅传递本次写入的摘要，不在页面、日志、磁盘或 HTTP 请求中保存许可。
_current = ContextVar('tcdoc_reviewed_request', default=None)


def fingerprint(value):
    try:
        raw = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                         allow_nan=False).encode('utf-8')
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise ProtectionError('无法核对本次变更，请重新预览') from None
    return hashlib.sha256(raw).digest()


def connection(client):
    """只在服务端内存比较连接身份。认证内容和比对值都不进回执、页面或日志。"""
    auth = getattr(client, 'auth', None)
    identity = auth.headers() if auth is not None else None
    return fingerprint([client.doc_key, client.tab_id, client.file_id, identity])


def check_connection(client, expected):
    if connection(client) != expected:
        raise ProtectionError('本次校对的账号或文档连接已变化，请重新预览')


def image_info(name, mime, digest):
    return {'name': name, 'mime': mime, 'digest': digest}


def attachment(image):
    return image_info(image.upload_name, image.mime, image.digest)


def row_update(rid, values):
    return {'updateRecords': {'records': [{'recordID': rid, 'values': values}]}}


def row_add(values):
    return {'addRecords': {'records': [{'values': values}]}}


def row_delete(rid):
    return {'deleteRecords': {'recordIDs': [rid]}}


@dataclass(frozen=True)
class Review:
    """冻结用户看过的上下文。旧值、目标、字段、身份或勾选变化后必须重新准备。"""
    doc: str
    tab: str
    action: str
    basis: bytes
    selection: str
    expires: float

    def check(self, basis):
        if (time.monotonic() >= self.expires or self.basis != fingerprint(basis)
                or self.selection != table_scope.selection_revision(self.doc)):
            raise ProtectionError('校对结果已过期或内容、子表授权已变化，请重新预览')
        require_target(self.doc, self.tab, self.action)


def require_target(doc, tab, action):
    purpose = {'playlist': 'playlist', 'metrics': 'dashboard', 'schedule': 'dashboard'}.get(action, 'rows')
    try:
        table_scope.require_write(doc, tab, purpose)
    except table_scope.TableScopeError as exc:
        raise ProtectionError(str(exc)) from None
    if action in ('edit', 'delete') and tab not in ('ss_h2uh2s', 'ss_1xgstm'):
        raise ProtectionError('当前表不允许该行操作')
    if action == 'summary' and tab != 'ss_1xgstm' or action == 'cover' and tab != 'ss_h2uh2s':
        raise ProtectionError('回填目标与校对用途不一致')


def review(doc, tab, action, basis):
    if action not in {'add', 'cover', 'edit', 'delete', 'cloud', 'restore',
                      'summary', 'playlist', 'schedule', 'metrics'} or not basis:
        raise ProtectionError('缺少明确的校对动作和内容')
    require_target(doc, tab, action)
    return Review(doc, tab, action, fingerprint(basis), table_scope.selection_revision(doc),
                  time.monotonic() + 3600)


@contextmanager
def sending(client, checked: Review, basis, payload, *, image=False):
    """只给已核对的动作、连接和确切请求一次发送机会，异常退出也不复用。"""
    if not isinstance(checked, Review) or _current.get() is not None:
        raise ProtectionError('缺少有效校对结果或重复提交，请重新核对')
    checked.check(basis)
    if image:
        if checked.action not in ('add', 'cover') or set(payload) != {'name', 'mime', 'digest'}:
            raise ProtectionError('此校对操作不允许上传图片')
    else:
        key = {'add': 'addRecords', 'delete': 'deleteRecords', 'schedule': 'requests',
               'metrics': 'requests'}.get(checked.action, 'updateRecords')
        if set(payload) != {key}:
            raise ProtectionError('请求与校对操作不一致，请重新核对')
    pending = [client, checked.doc, checked.tab, image, fingerprint(payload), threading.get_ident()]
    token = _current.set(pending)
    try:
        yield
    finally:
        pending.clear()
        _current.reset(token)


def consume(client, doc, tab, payload, *, image=None):
    """在实际适配器内校验。独立调用写接口或复用已发送请求一律拒绝。"""
    pending = _current.get()
    if not pending or pending[0] is not client or pending[5] != threading.get_ident():
        raise ProtectionError('缺少本次校对与确认结果，已阻止写入')
    if image is not None:
        name, mime, data = image
        payload = image_info(name, mime, hashlib.sha256(data).hexdigest())
    expected = pending[1:5]
    pending.clear()
    if expected != [doc, tab, image is not None, fingerprint(payload)]:
        raise ProtectionError('实际请求与已校对的目标或内容不一致，已阻止写入')


class PendingReviews:
    """只在本进程持有预览凭据，按提交顺序原子消费。清理过期/被放弃的预览。"""

    def __init__(self, limit=64):
        self._lock = threading.Lock()
        self._pending = {}
        self._limit = limit

    def remember(self, key, checked, extra=None):
        with self._lock:
            now = time.monotonic()
            self._pending = {k: item for k, item in self._pending.items()
                             if item[0].expires > now}
            if key in self._pending:
                raise ProtectionError('校对身份重复，请重新准备')
            while len(self._pending) >= self._limit:
                self._pending.pop(next(iter(self._pending)))
            self._pending[key] = (checked, extra)

    def claim(self, key):
        if not isinstance(key, str) or not key:
            raise ProtectionError('缺少校对结果，请重新预览')
        with self._lock:
            item = self._pending.pop(key, None)
        if not item:
            raise ProtectionError('缺少校对结果、已过期或已提交，请重新预览')
        return item

    def inspect(self, key, basis):
        """只供只读列表复核使用，提交仍须独立审批并原子消费。"""
        with self._lock:
            item = self._pending.get(key)
        if not item:
            raise ProtectionError('列表已失效，请重新读取')
        checked, snapshot = item
        checked.check(basis)
        return snapshot

    def take(self, key, basis):
        checked, extra = self.claim(key)
        checked.check(basis)
        return checked, extra
