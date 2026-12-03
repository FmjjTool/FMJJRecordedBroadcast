"""Credential-free, bounded legacy body-cache reads and pure view projection.

Local I/O runs only in the fixed schema-2 native worker. A cache stamp describes
the canonical document and selected final pages/assets, not an account binding
or an atomic relationship with the optional Markdown snapshot.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time

MAX_ASSET_BYTES = 20 * 1024 * 1024
MAX_ASSET_CHUNK = 2 * 1024 * 1024
MAX_TRANSFER_BYTES = 64 * 1024 * 1024
MAX_RESULT_BYTES = 24 * 1024 * 1024
_EXT_MIMES = {'jpg': 'image/jpeg', 'png': 'image/png', 'gif': 'image/gif',
              'webp': 'image/webp', 'bmp': 'image/bmp', 'avif': 'image/avif'}
_HEX = re.compile(r'[0-9a-f]{64}\Z')
_KEY = re.compile(r'[A-Za-z0-9_-]{1,256}\Z')
_IMAGE_FIELDS = {'key', 'name', 'asset_id', 'ext', 'status', 'error', 'width', 'height'}
_CACHE_FIELDS = {'document', 'doc_key', 'name', 'pages', 'text', 'images',
                 'last', 'cache_stamp', 'snapshot'}
_CHUNK_FIELDS = {'cache_stamp', 'page_id', 'image_key', 'asset_id', 'mime', 'sha256',
                 'total_bytes', 'offset', 'next_offset', 'data_base64', 'complete'}


def _reject(reason='protocol'):
    from .local_access import LocalAccessError
    raise LocalAccessError(reason) from None


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _key(value):
    return type(value) is str and _KEY.fullmatch(value) is not None


def _hex(value):
    return type(value) is str and _HEX.fullmatch(value) is not None


def _limits():
    from . import body_preview
    return body_preview


def _guarded(function, *args, **kwargs):
    from .local_access import LocalAccessError
    try:
        return function(*args, **kwargs)
    except LocalAccessError:
        raise
    except (ValueError, RuntimeError, UnicodeError, RecursionError, OverflowError, TypeError, KeyError):
        _reject()


def _snapshot_name(value):
    if type(value) is not str or len(value) > 1024:
        _reject()
    if value and (not value.startswith('正文存档/') or not value.endswith('.md')
            or any(c in value[5:] for c in '/\\:')
            or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        _reject()


def _wire_pages(doc, pages):
    limits = _limits()
    owner = _guarded(limits.pages_from_owner, doc, pages)
    result = []
    for page in owner:
        images = []
        for image in page['images']:
            asset, ext = '', ''
            if image['status'] == 'downloaded':
                filename = image['path'].rsplit('/', 1)[1]
                asset, ext = filename.split('.')
            images.append({name: image[name] for name in
                           ('key', 'name', 'status', 'error', 'width', 'height')}
                          | {'asset_id': asset, 'ext': ext})
        result.append({name: page[name] for name in limits._PAGE_FIELDS - {'images'}}
                      | {'images': images})
    return result


def _owner_pages(doc, pages):
    limits = _limits()
    if type(pages) is not list or len(pages) > limits.MAX_PAGES:
        _reject('resources')
    result, count = [], 0
    for page in pages:
        if type(page) is not dict or set(page) != limits._PAGE_FIELDS:
            _reject()
        entries = page['images']
        if type(entries) is not list or len(entries) > 200:
            _reject('resources')
        count += len(entries)
        if count > limits.MAX_IMAGES or not _key(page['id']):
            _reject('resources')
        images = []
        for image in entries:
            if type(image) is not dict or set(image) != _IMAGE_FIELDS:
                _reject()
            asset, ext, path = image['asset_id'], image['ext'], ''
            if image['status'] == 'downloaded':
                if not _hex(asset) or type(ext) is not str or ext not in _EXT_MIMES:
                    _reject()
                path = ('正文图片/' + hashlib.sha256(doc['key'].encode('ascii')).hexdigest()
                        + '/' + hashlib.sha256(page['id'].encode('ascii')).hexdigest()
                        + '/' + asset + '.' + ext)
            elif asset != '' or ext != '':
                _reject()
            images.append({name: image[name] for name in
                           ('key', 'name', 'status', 'error', 'width', 'height')} | {'path': path})
        result.append({name: page[name] for name in limits._PAGE_FIELDS - {'images'}}
                      | {'images': images})
    _guarded(limits._pages, doc, result)
    return result


def _selection_stamp(doc, pages):
    digest = hashlib.sha256()
    for chunk in json.JSONEncoder(ensure_ascii=True, allow_nan=False, sort_keys=True,
            separators=(',', ':')).iterencode({'document': doc, 'pages': pages}):
        digest.update(chunk.encode('ascii'))
    return digest.hexdigest()


def _joined(pages):
    limits = _limits()
    chunks, size = [], 0
    for index, page in enumerate(pages, 1):
        chunk = (f"━━━━━━━━ {index}. {page['title'] or f'第 {index} 篇'} ━━━━━━━━\n"
                 + (page['error'] or page['text'] or '（空白页）'))
        size += _guarded(limits.text_bytes, chunk, limits.MAX_MERGED_BYTES, multiline=True)
        size += 2 if chunks else 0
        if size > limits.MAX_MERGED_BYTES:
            _reject('resources')
        chunks.append(chunk)
    return '\n\n'.join(chunks)


def _counts(pages):
    total = downloaded = uncaptured = 0
    for page in pages:
        total += len(page['images'])
        downloaded += sum(image['status'] == 'downloaded' for image in page['images'])
        uncaptured += not page['images_captured']
    return {'total': total, 'downloaded': downloaded, 'failed': total - downloaded,
            'uncaptured': uncaptured}


def from_owner(doc, pages, *, name=None, snapshot=''):
    """Pure projection for an already validated online DTO or legacy reader.

    This function performs no owner calls, configuration reads or identity
    lookup. Online callers must check their original receipt before and after.
    """
    limits = _limits()
    _guarded(limits.validate_doc, doc)
    wire = _wire_pages(doc, pages)
    value = {'document': dict(doc), 'doc_key': doc['key'], 'name': doc['name'] if name is None else name,
             'pages': wire, 'text': _joined(wire), 'images': _counts(wire),
             'last': max((page['fetched_at'] for page in wire), default=''),
             'cache_stamp': _selection_stamp(doc, wire), 'snapshot': snapshot}
    validate_cache(doc['key'], value)
    return value


def validate_cache(doc_key, value):
    from .local_access import bounded_tree
    limits = _limits()
    bounded_tree(value, max_nodes=limits.MAX_NODES)
    if type(value) is not dict or set(value) != _CACHE_FIELDS:
        _reject()
    doc = value['document']
    _guarded(limits.validate_doc, doc)
    if not _key(doc_key) or value['doc_key'] != doc_key or doc['key'] != doc_key:
        _reject()
    owner = _owner_pages(doc, value['pages'])
    size = _guarded(limits._pages, doc, owner)
    size += _guarded(limits.text_bytes, value['text'], limits.MAX_MERGED_BYTES, multiline=True)
    size += _guarded(limits.text_bytes, value['name'], 2048)
    if (len(value['name']) > 512 or size > limits.MAX_TEXT_BYTES
            or value['text'] != _joined(value['pages']) or not _hex(value['cache_stamp'])
            or value['cache_stamp'] != _selection_stamp(doc, value['pages'])
            or value['last'] != max((page['fetched_at'] for page in value['pages']), default='')
            or type(value['images']) is not dict or value['images'] != _counts(value['pages'])
            or any(type(part) is not int for part in value['images'].values())):
        _reject()
    _snapshot_name(value['snapshot'])
    return value


def validate_chunk(selector, options, value):
    if type(value) is not dict or set(value) != _CHUNK_FIELDS:
        _reject()
    if (value['cache_stamp'] != options['expected_stamp'] or not _hex(value['cache_stamp'])
            or value['page_id'] != selector['page_id'] or value['image_key'] != selector['image_key']
            or not _hex(value['asset_id']) or value['sha256'] != value['asset_id']
            or type(value['mime']) is not str or value['mime'] not in _EXT_MIMES.values()
            or not _integer(value['total_bytes'], 1, MAX_ASSET_BYTES)
            or not _integer(value['offset'], 0, value['total_bytes'])
            or value['offset'] != options['offset']
            or type(value['data_base64']) is not str
            or len(value['data_base64']) > 4 * ((options['limit'] + 2) // 3)):
        _reject()
    try:
        data = base64.b64decode(value['data_base64'], validate=True)
    except (ValueError, UnicodeError):
        _reject()
    if (base64.b64encode(data).decode('ascii') != value['data_base64']
            or len(data) != min(options['limit'], value['total_bytes'] - value['offset'])
            or type(value['next_offset']) is not int
            or value['next_offset'] != value['offset'] + len(data)
            or type(value['complete']) is not bool
            or value['complete'] != (value['next_offset'] == value['total_bytes'])):
        _reject()
    return value


def read(doc_key, *, check=None, timeout=60.0):
    from . import local_access
    return local_access.call('local_body_cache', {'doc_key': doc_key}, {},
                             check=check, timeout=timeout)['result']


def read_asset(doc_key, page_id, image_key, *, expected_stamp, batch):
    """Assemble chunks under the original preview's deadline/transfer budget."""
    from . import local_access
    batch.check()
    selector = {'doc_key': doc_key, 'page_id': page_id, 'image_key': image_key}
    offset, result, selected = 0, bytearray(), None
    while True:
        batch.check()
        remaining = batch.deadline - time.monotonic()
        if remaining <= 0:
            batch.cancel()
            batch.check()
            _reject('timeout')
        value = local_access.call('local_body_asset_chunk', selector,
            {'expected_stamp': expected_stamp, 'offset': offset, 'limit': MAX_ASSET_CHUNK},
            check=batch.check, timeout=min(60.0, remaining))['result']
        batch.check()
        current = tuple(value[name] for name in ('cache_stamp', 'asset_id', 'mime', 'total_bytes'))
        if selected is not None and selected != current:
            _reject('changed')
        selected = current
        data = base64.b64decode(value['data_base64'], validate=True)
        # PreviewBatch owns this counter too; starting another chunk never
        # replenishes it. DeliveryBatch additionally shares its transfer cap.
        batch.body_transferred += len(data)
        if batch.body_transferred > MAX_TRANSFER_BYTES:
            batch.cancel()
            batch.check()
        consume = getattr(batch, 'consume', None)
        if callable(consume):
            consume(len(data))
        if len(result) + len(data) > MAX_ASSET_BYTES:
            _reject('resources')
        result.extend(data)
        offset = value['next_offset']
        if value['complete']:
            break
        if not data:
            _reject()
    batch.check()
    if len(result) != selected[3] or hashlib.sha256(result).hexdigest() != selected[1]:
        _reject('changed')
    return bytes(result)
