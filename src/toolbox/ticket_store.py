"""Ticket-derived cache/export owner, schema 1; no credential storage access.

The existing shared native owner pins every directory/file and publishes with
no replacement or recoverable backup. Existing caches are never migrated.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack, nullcontext
import hashlib
import json
from pathlib import Path
import re
import secrets

from . import config_manager
from .convert_cache_store import config_readonly_session_probe
from .media_file_guard import locked_directory, valid_name
from .recording_file_store import recording_directory
from .output_privacy import json_bytes, public_payload
from .ticket_http import decode_json

MAX_FILE = 8 * 1024**2
MAX_ENTRIES = 4096


def public_data(value):
    """Bound before cloning; remove machine paths and sensitive transport data."""
    nodes = [0]
    def walk(item, depth=0):
        nodes[0] += 1
        if nodes[0] > 8000 or depth > 16: raise ValueError('票务详情超过节点预算')
        kind = type(item)
        if kind is str:
            if len(item) > 262144: raise ValueError('票务字段超过长度预算')
            if re.search(r'(?:[A-Za-z]:[\\/]|\\\\[^\\ ]+\\|file:)', item, re.I):
                return '[本地路径已隐藏]'
            return item
        if item is None or kind in (bool, int): return item
        if kind is float:
            import math
            if not math.isfinite(item): raise ValueError('票务数值无效')
            return item
        if kind is list:
            if len(item) > 300: raise ValueError('票务列表超过条目预算')
            return [walk(child, depth + 1) for child in item]
        if kind is dict:
            if len(item) > 128: raise ValueError('票务对象超过字段预算')
            result = {}
            for key, child in item.items():
                if type(key) is not str or len(key) > 128: raise ValueError('票务字段名无效')
                cleaned = walk(child, depth + 1)
                if not key.startswith('本地'):
                    result[key] = cleaned
            return result
        raise ValueError('票务字段类型无效')
    result = public_payload(walk(value))
    if len(json_bytes(result)) > 512 * 1024: raise ValueError('单场票务详情超过大小预算')
    return result


def _identity(native, handle):
    info, _ = native.info(handle)
    return [int(info.volume), int(info.index_high), int(info.index_low)]


class TicketStore:
    def __init__(self, owner, binding, write):
        self.owner, self.binding, self.write = owner, binding, write
        self.path = owner.path

    def cache(self):
        if self.owner.snapshot('_latest.json', missing_ok=True) is None:
            return {'schema': 1, 'kind': 'ticket_latest', 'events': []}
        value = decode_json(self.owner.read('_latest.json', MAX_FILE), max_bytes=MAX_FILE)
        if (type(value) is not dict or value.get('schema') != 1 or value.get('kind') != 'ticket_latest'
                or type(value.get('events')) is not list or len(value['events']) > 300
                or any(type(row) is not dict for row in value['events'])):
            raise ValueError('票务缓存结构无效，已保留原文件')
        return value

    def save_cache(self, payload):
        if not self.write: raise ValueError('票务缓存会话只读')
        data = json_bytes(payload)
        if len(data) > MAX_FILE: raise ValueError('票务缓存超过大小预算')
        self.owner.names(MAX_ENTRIES)
        previous = self.owner.snapshot('_latest.json', missing_ok=True)
        # Existing bytes are validated before a recoverable replacement.
        if previous is not None: self.cache()
        return self.owner.backup_replace('_latest.json', data, previous)

    def publish(self, name, data):
        if not self.write or not valid_name(name) or type(data) is not bytes or len(data) > MAX_FILE:
            raise ValueError('票务导出文件格式或大小无效')
        # Count existing entries before allocating another output/backup.
        self.owner.names(MAX_ENTRIES)
        return self.owner.backup_replace(name, data, None)

    @contextmanager
    def folder(self, name, group=None):
        if not self.write or not valid_name(name): raise ValueError('票务图片目录无效')
        if group is not None and not valid_name(group): raise ValueError('票务场次目录无效')
        self.owner.names(MAX_ENTRIES)
        target = self.path / (group or '') / name
        with locked_directory(target, create=True) as guard:
            with recording_directory(guard.path, write=True) as owner:
                yield TicketStore(owner, self.binding, True)

    def outputs(self):
        rows = []
        for name in self.owner.names(MAX_ENTRIES):
            if name.startswith('.') or name == '_backups':
                continue
            try:
                snap = self.owner.snapshot(name)
            except Exception:
                # Keep legacy event folders visible, but never recurse/follow links.
                with locked_directory(self.path / name): pass
                rows.append({'name': name, 'images': None, 'mtime': ''})
            else:
                if not re.fullmatch(r'票务导出_.*\.json', name): continue
                rows.append({'name': name, 'bytes': snap['size'], 'mtime': ''})
            if len(rows) >= 200: break
        return rows


@contextmanager
def session(*, write=False, expected=None, base=None):
    if type(write) is not bool: raise ValueError('票务文件会话无效')
    with ExitStack() as stack:
        if base is None:
            document = stack.enter_context(config_manager.open_config_readonly_snapshot(config_readonly_session_probe))
            root = document.get('export_dir') or str(config_manager.get_app_root() / 'download')
            if type(root) is not str: raise ValueError('票务导出根目录无效')
            config_hash = hashlib.sha256(json.dumps(document, ensure_ascii=False, sort_keys=True,
                                                      allow_nan=False).encode()).hexdigest()
            export = stack.enter_context(locked_directory(root, create=write))
            base = config_manager.export_category_path("tickets", root)
        else:
            config_hash = ''
        guard = stack.enter_context(locked_directory(base, create=write))
        owner = stack.enter_context(recording_directory(guard.path, write=write))
        binding = {'configuration': config_hash, 'directory': _identity(guard.native, guard.handle),
                   'location': hashlib.sha256(str(guard.path).casefold().encode('utf-8')).hexdigest()}
        if expected is not None and binding != expected:
            raise ValueError('票务来源或导出目录已变化，请重新解析')
        yield TicketStore(owner, binding, write)


def save_latest(rows, *, base=None):
    from datetime import datetime
    if type(rows) is not list or len(rows) > 300:
        raise ValueError('票务缓存超过条目预算')
    payload = {'schema': 1, 'kind': 'ticket_latest',
               'saved_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'events': rows}
    with session(write=True, base=base) as store:
        store.save_cache(payload)
        return str(store.path / '_latest.json')


def image_bytes(content):
    from io import BytesIO
    from PIL import Image
    if type(content) is not bytes or not 0 < len(content) <= MAX_FILE:
        raise ValueError('票务图片超过大小预算')
    try:
        with Image.open(BytesIO(content)) as image:
            width, height = image.size
            if (not 0 < width <= 8192 or not 0 < height <= 8192 or width * height > 20000000
                    or getattr(image, 'n_frames', 1) != 1):
                raise ValueError
            image.load()
            clean = image.convert('RGB')
            result = BytesIO()
            try: clean.save(result, format='JPEG', quality=92)
            finally: clean.close()
        data = result.getvalue()
        if len(data) > MAX_FILE: raise ValueError
        return data
    except Exception:
        raise ValueError('票务图片无法安全解码') from None


class TicketAssetFailure(ValueError):
    def __init__(self, assets):
        super().__init__('票务图片或旁车未能安全完成，请核对回执')
        self.assets = assets


def event_folder_name(metadata):
    """演出场次目录名：标题_演出ID（兼容嵌套 data 与扁平元数据）。"""
    data = metadata.get('data') if isinstance(metadata, dict) and isinstance(metadata.get('data'), dict) else metadata
    if not isinstance(data, dict):
        data = {}
    from .utils import sanitize_filename
    title = sanitize_filename(str(data.get('标题') or '').strip(), 40, '未命名场次', collapse_ws=False)
    event_id = str(data.get('演出ID') or '').strip()
    if event_id:
        return f'{title}_{event_id}'
    platform = sanitize_filename(str(data.get('平台') or '').strip(), 12, '', collapse_ws=False)
    return f'{title}_{platform}' if platform else title


def download_assets(groups, *, base=None, expected=None, check=None, store=None, metadata=None):
    from . import ticket_http as http
    if type(groups) is not dict or len(groups) > 6:
        raise ValueError('票务图片列表无效')
    total = sum(len(urls) for urls in groups.values() if type(urls) is list)
    if total > 80 or any(type(urls) is not list for urls in groups.values()):
        raise ValueError('票务图片数量超过预算')
    folder = 'ticket_' + secrets.token_hex(16)
    group_name = event_folder_name(metadata) if metadata is not None else ''
    relative_folder = f'{group_name}/{folder}' if group_name else folder
    result = {'folder': relative_folder, 'groups': {}, 'saved': 0, 'failed': 0}
    try:
        with (nullcontext(store) if store is not None else session(write=True, expected=expected, base=base)) as active:
            if not isinstance(active, TicketStore) or not active.write:
                raise ValueError('票务图片会话无效')
            with active.folder(folder, group_name or None) as destination:
                for group, urls in groups.items():
                    if type(group) is not str or not re.fullmatch(r'[a-z]{1,12}', group):
                        raise ValueError('票务图片分组无效')
                    result['groups'][group] = []
                    for index, url in enumerate(urls, 1):
                        if check: check()
                        http.check()
                        try:
                            if type(url) is not str: raise ValueError
                            if url.startswith('//'): url = 'https:' + url
                            response = http.get(url, image=True)
                            kind = response.headers.get('content-type', '').partition(';')[0].lower()
                            if kind not in {'image/jpeg', 'image/png', 'image/webp', 'image/bmp', 'image/gif'}:
                                raise ValueError
                            data = image_bytes(response.content)
                        except http.TicketCancelled: raise
                        except Exception:
                            http.check()
                            result['failed'] += 1
                            continue
                        if check: check()
                        http.check()
                        http.reserve_output(len(data))
                        name = f'{group}_{index:03d}.jpg'
                        try:
                            destination.publish(name, data)
                        except Exception as exc:
                            result['uncertain'] = {'name': name, 'requires_check': True}
                            raise TicketAssetFailure(result) from None
                        result['groups'][group].append(relative_folder + '/' + name)
                        result['saved'] += 1
                if metadata is not None:
                    data = json_bytes({'schema': 1, 'kind': 'ticket_event',
                                       'data': public_data(metadata), 'assets': result['groups']})
                    http.reserve_output(len(data))
                    destination.publish('event.json', data)
    except http.TicketCancelled as exc:
        exc.assets = result
        raise
    except TicketAssetFailure:
        raise
    except Exception:
        raise TicketAssetFailure(result) from None
    return result
