"""L3 batch-rename capabilities and recovery receipts.

Rules run in the existing read-only preview worker. This owner binds the
validated names to native no-follow identities, bounded content hashes and a
complete bounded namespace observation. Mutations reuse recording_file_store;
each no-clobber move is recorded separately. A batch is never a transaction.
Plans and undo receipts are process-local and never touch application state.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import copy
import json
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import stat
import threading
import time

from .media_file_guard import valid_name, validate_relative_paths
from .recording_file_store import recording_directory, RecordingPartialError

MAX_ITEMS = 2000
MAX_DEPTH = 32
MAX_FILE_BYTES = 8 * 1024**3
MAX_TOTAL_BYTES = 32 * 1024**3
MAX_SECONDS = 120
PLAN_TTL = 300
RECEIPT_TTL = 86400
MAX_STATES = 32
MAX_STATE_BYTES = 32 * 1024 * 1024
MAX_DTO_BYTES = 8 * 1024 * 1024 - 128
_STATE_DIRS = {'config', 'configs', 'settings', 'auth', 'credentials',
               'profile', 'profiles', 'login', 'session', 'sessions',
               'cookie', 'cookies', 'token', 'tokens', 'account', 'accounts',
               '.git', '.codex', '.ssh', 'logs'}
_STATE_FILES = {'cookie.txt', 'cookies.txt', 'cookies.json', 'cookie.json',
                'config.json', 'storage_state.json', 'tcdoc_state.json',
                'accounts.json', 'accounts.txt', 'credentials.json', 'token.json'}
_TEMP_PREFIX = '.fmjj-batch-'
_LOCK = threading.RLock()
_PLANS = {}
_RECEIPTS = {}
_BUSY = set()
_PREVIEW_SLOTS = threading.BoundedSemaphore(2)


@contextmanager
def preview_slot():
    if not _PREVIEW_SLOTS.acquire(blocking=False):
        raise ValueError('批量改名预览正在处理，请稍后重试')
    try:
        yield
    finally:
        _PREVIEW_SLOTS.release()


class BatchCancelled(ValueError):
    pass


class Budget:
    def __init__(self, cancel=None):
        self.deadline = time.monotonic() + MAX_SECONDS
        self.cancel = cancel
        self.bytes = 0

    def check(self):
        if self.cancel is not None:
            try:
                cancelled = bool(self.cancel())
            except Exception:
                cancelled = True
            if cancelled:
                raise BatchCancelled('批量改名已取消；请核对操作回执')
        if time.monotonic() >= self.deadline:
            raise ValueError('批量改名超过时间预算，请缩小范围并重新预览')

    def hash(self, owner, name, expected):
        self.check()
        size = expected['size']
        self.bytes += size
        if size > MAX_FILE_BYTES or self.bytes > MAX_TOTAL_BYTES:
            raise ValueError('文件内容校验超过大小预算，请缩小处理范围')
        return owner.hash(name, max_bytes=MAX_FILE_BYTES, expected=expected,
                          check=self.check)


def _root(path):
    if (type(path) is not str or not 1 <= len(path) <= 16000
            or path != path.strip() or not re.match(r'^[A-Za-z]:[\\/]', path)
            or path.startswith(('\\\\', '//')) or '\x00' in path):
        raise ValueError('请选择本地 NTFS 文件夹')
    parsed = PureWindowsPath(path)
    parts = parsed.parts[1:]
    if (not parts or len(parts) > MAX_DEPTH
            or any(not valid_name(part) or part.casefold() in _STATE_DIRS
                   or part.casefold() in _STATE_FILES for part in parts)):
        raise ValueError('此目录不允许用于批量改名')
    return os.path.normpath(path)


def _rel(value, *, internal=False):
    value = validate_relative_paths([value], MAX_ITEMS)[0]
    if (len(value.split('/')) > MAX_DEPTH
            or '[已隐藏敏感信息]' in value or '[已隐藏链接]' in value
            or any(part.casefold() in _STATE_DIRS
                   or part.casefold() in _STATE_FILES
                   or (part.startswith('.fmjj-') and not internal)
                   for part in value.split('/'))):
        raise ValueError('选区包含受保护目录、状态文件或内部恢复项')
    return value


def _meta(snapshot):
    return {key: copy.deepcopy(snapshot[key])
            for key in ('identity', 'size', 'mtime_ns')}


def _same(expected, actual):
    if set(expected) != set(actual):
        return False
    for rel, left in expected.items():
        right = actual[rel]
        if left['kind'] != right['kind']:
            return False
        if left['kind'] == 'dir':
            if (left['snapshot']['identity'] != right['snapshot']['identity']
                    or left.get('names') != right.get('names')):
                return False
        elif left['snapshot'] != right['snapshot']:
            return False
    return True


def capture(path, options, *, budget=None, hashes=False, internal=False):
    """Bounded read-only no-follow observation; never resolves user links.

    With directory renames selected, inspect their complete subtrees even when
    the rule selection itself is nonrecursive. Unknown/linked/over-budget
    entries reject the whole observation rather than becoming a truncated plan.
    """
    root = _root(path)
    with recording_directory(root) as anchor:
        result = _capture(root, options, budget=budget, hashes=hashes, internal=internal)
        if result['entries']['']['snapshot']['identity'] != anchor.root_identity:
            raise ValueError('工作根目录身份已变化，请重新预览')
        return result


def _capture(root, options, *, budget=None, hashes=False, internal=False):
    budget = budget or Budget()
    entries, files, folders = {}, [], []
    descend = options['recursive'] or options['dir_rename']
    pending = [('', True)]
    count = 0
    while pending:
        budget.check()
        folder, selected = pending.pop()
        with recording_directory(root, folder) as owner:
            names = owner.names(MAX_ITEMS)
            # The shared owner hides its own transient lifetime locks. A
            # preview owns none: refuse hidden/spoofed entries rather than
            # accidentally treating an uninspected subtree as complete.
            with os.scandir(owner.path) as raw_entries:
                raw_names = []
                for raw_entry in raw_entries:
                    raw_names.append(raw_entry.name)
                    if len(raw_names) > MAX_ITEMS:
                        raise ValueError('目录条目超过完整扫描预算')
            if set(raw_names) != set(names):
                raise ValueError('目录存在活动锁或内部条目，请结束其他操作后重新预览')
            snapshot = owner.directory_snapshot()
            previous = entries.get(folder)
            if previous and previous['snapshot']['identity'] != snapshot['identity']:
                raise ValueError('目录在扫描时变化，请重新预览')
            entries[folder] = {'kind': 'dir', 'snapshot': _meta(snapshot), 'names': names}
            next_dirs = []
            for name in names:
                budget.check()
                rel = _rel(folder + '/' + name if folder else name, internal=internal)
                count += 1
                if count > MAX_ITEMS:
                    raise ValueError('完整扫描超过 2000 个条目，请缩小处理范围')
                # lstat is classification only. Every accepted object is then
                # opened by the native identity/no-follow owner below.
                try:
                    info = os.stat(Path(root).joinpath(*rel.split('/')), follow_symlinks=False)
                except OSError:
                    raise ValueError('目录在扫描时变化，请重新预览') from None
                if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                    raise ValueError('处理范围包含链接或重解析点')
                if stat.S_ISDIR(info.st_mode):
                    with recording_directory(root, rel) as child:
                        item = {'kind': 'dir', 'snapshot': _meta(child.directory_snapshot()),
                                'names': None}
                    entries[rel] = item
                    visible = selected and not name.startswith('.')
                    choose = options['dir_rename'] and (not folder or options['recursive'] and visible)
                    if choose:
                        folders.append(rel)
                    if descend:
                        next_dirs.append((rel, visible and options['recursive']))
                elif stat.S_ISREG(info.st_mode):
                    snapshot = owner.snapshot(name)
                    if hashes:
                        digest = budget.hash(owner, name, snapshot)
                        snapshot = {**_meta(snapshot), 'sha256': digest}
                    entries[rel] = {'kind': 'file', 'snapshot': snapshot}
                    if selected and (not folder or options['recursive']):
                        from .webui_rename_batch import _EXT_GROUPS
                        allowed = _EXT_GROUPS.get(options['filter'])
                        if not allowed or Path(name).suffix.lower() in allowed:
                            files.append(rel)
                else:
                    raise ValueError('处理范围包含不支持的文件类型')
            # Check every direct directory observation while handles are held.
            if owner.names(MAX_ITEMS) != names:
                raise ValueError('目录在扫描时变化，请重新预览')
            pending.extend(reversed(next_dirs))
    selection = files + folders
    return {'root': root, 'entries': entries, 'selection': selection}


def _json_size(value, maximum=MAX_STATE_BYTES):
    total = 0
    try:
        for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False).iterencode(value):
            total += len(chunk.encode('utf8'))
            if total > maximum:
                raise ValueError('批量改名状态超过大小预算，请缩小范围')
    except (UnicodeError, OverflowError, RecursionError):
        raise ValueError('批量改名状态格式无效') from None
    return total


def public(value, *, unchanged=False):
    from .output_privacy import json_bytes, public_payload
    result = public_payload(value)
    if unchanged and result != value:
        raise ValueError('选区包含不能安全展示的内容，已拒绝生成执行计划')
    _json_size(result, MAX_DTO_BYTES)
    json_bytes(result)
    return result


def _prune():
    now = time.monotonic()
    for key, value in list(_PLANS.items()):
        if value['expires'] <= now:
            del _PLANS[key]
    for key, value in list(_RECEIPTS.items()):
        if value['expires'] <= now and not value.get('running'):
            del _RECEIPTS[key]


def _reserve_plan(plan):
    _json_size(plan)
    with _LOCK:
        _prune()
        # A debounced form can issue many previews. Keep only the newest
        # capability for this exact root/action; older views must re-preview.
        identity = plan['entries']['']['snapshot']['identity']
        for key, previous in list(_PLANS.items()):
            if (previous['action'] == plan['action']
                    and previous['entries']['']['snapshot']['identity'] == identity):
                del _PLANS[key]
        if (len(_PLANS) >= MAX_STATES or
                sum(_json_size(p) for p in _PLANS.values()) + _json_size(plan) > MAX_STATE_BYTES):
            raise ValueError('执行计划容量已满，请稍后重新预览')
        plan_id = secrets.token_hex(32)
        _PLANS[plan_id] = copy.deepcopy(plan)
    return plan_id


def bind_preview(path, options, result, *, cancel=None):
    budget = Budget(cancel)
    observed = capture(path, options, budget=budget, hashes=True)
    entries = observed['entries']
    if (result['truncated'] or len(result['rows']) != len(observed['selection'])
            or result['total'] != len(result['rows'])):
        raise ValueError('预览选区不完整，请重新预览')
    rows = []
    for index, (row, rel) in enumerate(zip(result['rows'], observed['selection']), 1):
        budget.check()
        if (row['rel'].replace('\\', '/') != rel or row['index'] != index
                or row['old'] != rel.rsplit('/', 1)[-1]
                or row['kind'] != entries[rel]['kind']
                or row['size'] != (entries[rel]['snapshot']['size'] if row['kind'] == 'file' else 0)):
            raise ValueError('文件在预览期间变化或不能安全展示，请重新预览')
        name = row['new']
        _rel(name)
        if '/' in name or '\\' in name or not valid_name(name):
            raise ValueError('规则生成了无效文件名，请修改规则后重新预览')
        rows.append({'index': index, 'old': rel, 'current': rel, 'leaf': name,
                     'kind': row['kind'], 'changed': name != row['old'], 'uncertain': False})
    selected = {row['old']: row for row in rows}
    occupied = set(entries) - {row['old'] for row in rows if row['changed']}
    destinations = set()
    for row in rows:
        if not row['changed']:
            continue
        parent = row['old'].rpartition('/')[0]
        target = (parent + '/' if parent else '') + row['leaf']
        key = target.casefold()
        if key in destinations or any(key == existing.casefold() for existing in occupied):
            raise ValueError('目标已存在或预览重名；未生成执行计划')
        destinations.add(key)
    for row in rows:
        parts = row['old'].split('/')
        final = []
        for index, part in enumerate(parts):
            ancestor = selected.get('/'.join(parts[:index + 1]))
            final.append(ancestor['leaf'] if ancestor else part)
        row['final'] = _rel('/'.join(final))
    changed = sum(row['changed'] for row in rows)
    result = {**result, 'plan_id': '', 'expires_in': PLAN_TTL if changed else 0,
              'ready': bool(changed)}
    public(result, unchanged=True)
    if changed:
        plan = {'action': 'rename', 'root': observed['root'], 'options': options,
                'entries': entries, 'rows': rows, 'expires': time.monotonic() + PLAN_TTL}
        plan_id = _reserve_plan(plan)
        result['plan_id'] = plan_id
        try:
            return public(result, unchanged=True)
        except Exception:
            with _LOCK:
                _PLANS.pop(plan_id, None)
            raise
    return public(result, unchanged=True)


def _capability(payload, field, *, confirmation=False):
    keys = {field, 'confirmed'} if confirmation else {field}
    if (type(payload) is not dict or set(payload) != keys
            or type(payload.get(field)) is not str
            or not re.fullmatch('[0-9a-f]{64}', payload[field])
            or confirmation and payload.get('confirmed') is not True):
        raise ValueError('执行凭据或确认格式无效，请重新预览')
    return payload[field]


def _move_state(state, old, new, *, snapshot=None, uncertain=False, index=0, record=True):
    entries = state['entries']
    source = entries[old]
    kind = source['kind']
    parent, _, old_name = old.rpartition('/')
    new_parent, _, new_name = new.rpartition('/')
    if parent != new_parent or new in entries:
        raise ValueError('执行步骤不符合已确认计划')
    changed = {}
    for rel in list(entries):
        if rel == old or kind == 'dir' and rel.startswith(old + '/'):
            changed[new + rel[len(old):]] = entries.pop(rel)
    entries.update(changed)
    if snapshot is not None and kind == 'file':
        entries[new]['snapshot'] = copy.deepcopy(snapshot)
    names = entries[parent]['names']
    names[names.index(old_name)] = new_name
    names.sort(key=lambda value: (value.casefold(), value))
    for row in state['rows']:
        if row['current'] == old or kind == 'dir' and row['current'].startswith(old + '/'):
            row['current'] = new + row['current'][len(old):]
            row['uncertain'] = row['uncertain'] or uncertain
    if record:
        state['steps'].append({'old': old, 'new': new, 'kind': kind, 'index': index})


def _verify_names(owner, state, folder):
    expected = state['entries'][folder]
    if (owner.root_identity != state['entries']['']['snapshot']['identity']
            or owner.directory_snapshot()['identity'] != expected['snapshot']['identity']
            or owner.names(MAX_ITEMS) != expected['names']):
        raise ValueError('目录内容或身份已变化，已停止后续改名')


def _rename_one(state, old, new, owner, budget, *, folder_owner=None, index=0):
    budget.check()
    entry = state['entries'][old]
    source, target = old.rsplit('/', 1)[-1], new.rsplit('/', 1)[-1]
    snapshot = None
    try:
        if entry['kind'] == 'file':
            # The file was explicitly hashed with a cancellable budget while
            # this same no-write/no-delete handle remained held. Do not invoke
            # an additional unbudgeted implicit hash in rename().
            snapshot = owner.rename(source, target, _meta(entry['snapshot']))
            snapshot = {**_meta(snapshot), 'sha256': entry['snapshot']['sha256']}
        else:
            if folder_owner.directory_snapshot()['identity'] != entry['snapshot']['identity']:
                raise ValueError('待改名目录身份已变化')
            folder_owner.rename_folder(target)
        _move_state(state, old, new, snapshot=snapshot, index=index)
    except RecordingPartialError:
        # Native owner explicitly reports that its no-clobber move happened,
        # but verification failed. Preserve that actual location and stop.
        _move_state(state, old, new, uncertain=True, index=index)
        raise ValueError('部分改名已发生但未核验；请保留并检查回执') from None


def _group(state, group, budget):
    parent = group[0]['current'].rpartition('/')[0]
    if any(row['kind'] == 'dir' for row in group):
        _verify(state, budget)
    with ExitStack() as stack:
        owner = stack.enter_context(recording_directory(state['root'], parent, write=True))
        _verify_names(owner, state, parent)
        dirs = {}
        for row in group:
            budget.check()
            current = row['current']
            entry = state['entries'][current]
            if row['kind'] == 'file':
                budget.hash(owner, current.rsplit('/', 1)[-1], entry['snapshot'])
            else:
                child = stack.enter_context(recording_directory(state['root'], current,
                                              write=True, rename_folder=True))
                _verify_names(child, state, current)
                dirs[row['index']] = child
        # Every changed sibling is staged first, allowing file / directory
        # cycles and case-only changes without overwrite or clobber.
        for row in group:
            budget.check()
            temporary = _TEMP_PREFIX + secrets.token_hex(16) + '.tmp'
            target = (parent + '/' if parent else '') + temporary
            _rename_one(state, row['current'], target, owner, budget,
                        folder_owner=dirs.get(row['index']), index=row['index'])
        for row in group:
            target = (parent + '/' if parent else '') + row['leaf']
            _rename_one(state, row['current'], target, owner, budget,
                        folder_owner=dirs.get(row['index']), index=row['index'])


def _reason(exc):
    if isinstance(exc, BatchCancelled):
        return 'cancelled'
    # Native and privacy details are deliberately not copied into the API.
    return 'state_changed_or_unavailable'


def _receipt(state):
    rows = []
    for row in state['rows']:
        current = row['current']
        if row['uncertain']:
            status = 'uncertain'
        elif any(part.startswith(_TEMP_PREFIX) for part in current.split('/')):
            status = 'temporary'
        elif current != row['old']:
            status = ('restored' if state['action'] == 'undo' and current == row['final']
                      else 'renamed')
        elif state['action'] == 'undo' and current == row['final']:
            status = 'restored'
        elif row['changed']:
            status = 'pending'
        else:
            status = 'unchanged'
        rows.append({'index': row['index'], 'old': row['old'], 'new': current,
                     'kind': row['kind'], 'state': status})
    return {'ok': state['status'] == 'completed', 'receipt_id': state['receipt_id'],
            'action': state['action'], 'status': state['status'], 'total': len(rows),
            'renamed': sum(row['state'] == 'renamed' for row in rows),
            'remaining': sum(row['state'] in {'pending', 'temporary', 'uncertain'} for row in rows),
            'failed': copy.deepcopy(state['failed']), 'rows': rows,
            'undo_available': bool(state['steps']) and not state.get('undo_consumed', False),
            'note': ('回执和撤销在本次服务进程内保留最多 24 小时；执行按步骤完成，'
                     '不会覆盖已有目标。临时名或未核验项请保留，撤销前须再次预览和确认。')}


def receipt(payload):
    key = _capability(payload, 'receipt_id')
    with _LOCK:
        _prune()
        state = _RECEIPTS.get(key)
        if state is None or state.get('running'):
            raise ValueError('回执不存在、已到期或操作尚未完成')
        result = _receipt(state)
    return public(result)


def recent_receipts():
    """Allow recovery discovery after a lost execute response, without roots."""
    with _LOCK:
        _prune()
        result = [{'receipt_id': key, 'action': value['action'],
                   'status': 'running' if value.get('running') else value['status'],
                   'total': len(value['rows']),
                   'undo_available': bool(value['steps']) and not value.get('undo_consumed', False)}
                  for key, value in reversed(list(_RECEIPTS.items()))]
    return public(result)


def _consume(payload, action):
    key = _capability(payload, 'plan_id', confirmation=True)
    with _LOCK:
        _prune()
        plan = _PLANS.pop(key, None)
        if plan is None or plan['action'] != action:
            raise ValueError('计划不存在、已使用或已到期，请重新预览')
        root_key = tuple(plan['entries']['']['snapshot']['identity'])
        if root_key in _BUSY:
            raise ValueError('此目录已有批量操作，请结束后重新预览')
        if len(_BUSY) >= 2:
            raise ValueError('批量改名执行并发已满，请稍后重新预览')
        reserved = 4 * _json_size(plan)
        if (len(_RECEIPTS) >= MAX_STATES or
                sum(value.get('reserved_bytes', _json_size(value)) for value in _RECEIPTS.values())
                + reserved > MAX_STATE_BYTES):
            raise ValueError('回执容量已满；为保留恢复信息，未开始改名')
        receipt_id = secrets.token_hex(32)
        state = {**plan, 'receipt_id': receipt_id, 'steps': [], 'failed': [],
                 'running': True, 'status': 'pending', 'expires': time.monotonic() + RECEIPT_TTL,
                 'reserved_bytes': reserved}
        if action == 'undo':
            original = _RECEIPTS.get(plan['source_receipt'])
            if original is None or original.get('undo_consumed'):
                raise ValueError('撤销回执已使用或已到期，请重新核对')
            original['undo_consumed'] = True
        _BUSY.add(root_key)
        _RECEIPTS[receipt_id] = state
    return state, root_key


def _verify(state, budget):
    current = capture(state['root'], state['options'], budget=budget, hashes=True, internal=True)
    if not _same(state['entries'], current['entries']):
        raise ValueError('文件、内容或目录已变化，请重新预览')


def _perform(state, action, budget):
    """Keep the confirmed root name pinned for every mutation and postcheck."""
    with recording_directory(state['root']) as root_owner:
        if root_owner.root_identity != state['entries']['']['snapshot']['identity']:
            raise ValueError('工作根目录身份已变化，请重新预览')
        _verify(state, budget)
        if action == 'rename':
            groups = {}
            for row in state['rows']:
                if row['changed']:
                    parent = row['current'].rpartition('/')[0]
                    groups.setdefault(parent, []).append(row)
            for parent in sorted(groups, key=lambda value: (-value.count('/') - bool(value), value.casefold())):
                state['active_index'] = groups[parent][0]['index']
                _group(state, groups[parent], budget)
        else:
            for step in reversed(state['undo_steps']):
                budget.check()
                state['active_index'] = step['index']
                old, new = step['new'], step['old']
                parent = old.rpartition('/')[0]
                if step['kind'] == 'dir':
                    _verify(state, budget)
                with ExitStack() as stack:
                    owner = stack.enter_context(recording_directory(state['root'], parent, write=True))
                    _verify_names(owner, state, parent)
                    child = None
                    if step['kind'] == 'file':
                        budget.hash(owner, old.rsplit('/', 1)[-1], state['entries'][old]['snapshot'])
                    else:
                        child = stack.enter_context(recording_directory(state['root'], old,
                                                    write=True, rename_folder=True))
                        _verify_names(child, state, old)
                    _rename_one(state, old, new, owner, budget, folder_owner=child, index=step['index'])
        _verify(state, budget)


def _run(payload, action, cancel=None):
    state, root_key = _consume(payload, action)
    budget = Budget(cancel)
    try:
        public(_receipt(state), unchanged=True)
        _perform(state, action, budget)
        state['status'] = 'completed'
        if action == 'undo':
            for row in state['rows']:
                row['uncertain'] = False
            # This undo's own receipt can safely reverse a partial undo; after
            # a complete undo no second toggle is offered.
            state['undo_consumed'] = True
    except Exception as exc:
        state['status'] = ('cancelled' if isinstance(exc, BatchCancelled)
                           else 'partial' if state['steps'] else 'rejected')
        state['failed'].append({'index': state.get('active_index', 0), 'reason': _reason(exc)})
    finally:
        with _LOCK:
            state['running'] = False
            state.pop('reserved_bytes', None)
            if action == 'undo' and not state['steps']:
                original = _RECEIPTS.get(state['source_receipt'])
                if original is not None:
                    original['undo_consumed'] = False
            _BUSY.discard(root_key)
    return public(_receipt(state))


def execute(payload, *, cancel=None):
    return _run(payload, 'rename', cancel)


def undo_preview(payload, *, cancel=None):
    with preview_slot():
        return _undo_preview(payload, cancel=cancel)


def _undo_preview(payload, *, cancel=None):
    key = _capability(payload, 'receipt_id')
    with _LOCK:
        _prune()
        source = _RECEIPTS.get(key)
        if (source is None or source.get('running') or source.get('undo_consumed')
                or not source['steps']):
            raise ValueError('此回执没有可用的撤销步骤，或已经撤销')
        source = copy.deepcopy(source)
    budget = Budget(cancel)
    _verify(source, budget)
    rows = [{'index': row['index'], 'old': row['current'], 'new': row['old'], 'kind': row['kind']}
            for row in source['rows'] if row['current'] != row['old'] or row['uncertain']]
    plan = {'action': 'undo', 'root': source['root'], 'options': source['options'],
            'entries': source['entries'],
            'rows': [{**row, 'old': row['current'], 'final': row['old'],
                      'changed': row['current'] != row['old'], 'uncertain': False}
                     for row in source['rows']],
            'source_receipt': key, 'undo_steps': source['steps'],
            'expires': time.monotonic() + PLAN_TTL}
    result = {'plan_id': '', 'expires_in': PLAN_TTL, 'ready': bool(rows),
              'rows': rows, 'total': len(rows), 'note': '仅撤销本回执实际完成的步骤；文件漂移或目标占用时拒绝，须再次确认。'}
    public(result, unchanged=True)
    if not rows:
        result['expires_in'] = 0
        return public(result, unchanged=True)
    plan_id = _reserve_plan(plan)
    result['plan_id'] = plan_id
    try:
        return public(result, unchanged=True)
    except Exception:
        with _LOCK:
            _PLANS.pop(plan_id, None)
        raise


def undo_execute(payload, *, cancel=None):
    return _run(payload, 'undo', cancel)
