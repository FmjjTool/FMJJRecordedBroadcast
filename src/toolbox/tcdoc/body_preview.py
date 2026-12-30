"""One bounded online body-preview use case; archive remains the only writer.

The DTO is not an account proof or a multi-file transaction receipt. A stopped
worker may have committed local data; unknown cancellation counts stay unknown.
Offline cache and image reads are deliberately separate existing use cases.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

MAX_PAGES = 2000
MAX_PAGE_BYTES = 1024 * 1024
MAX_PAGE_TEXT_BYTES = 4 * 1024 * 1024
MAX_MERGED_BYTES = 4 * 1024 * 1024
MAX_TEXT_BYTES = 8 * 1024 * 1024
MAX_PAGE_HTML_BYTES = 1024 * 1024
MAX_HTML_BYTES = 8 * 1024 * 1024
MAX_IMAGE_JSON_BYTES = 512 * 1024
MAX_IMAGE_JSON_TOTAL = 2 * 1024 * 1024
MAX_IMAGES = 2000
MAX_NODES = 100_000
MAX_RESULT_BYTES = 24 * 1024 * 1024
MAX_STATUS_ENCODED = 4 * 1024 * 1024
CANCEL_SECONDS = 2.0
_KINDS = frozenset(('aio', 'doc', 'slide', 'form', 'pdf', 'mind'))
_KEY = re.compile(r'[A-Za-z0-9_-]{1,256}\Z')
_HEX = re.compile(r'[0-9a-f]{64}\Z')
_INVALID_TEXT = re.compile(r'[\x00-\x1f\x7f\ud800-\udfff]')
_INVALID_MULTILINE_TEXT = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]')
_PAGE_ERROR = '页面未能完成读取，已保留旧存档，可重新抓取'
_IMAGE_ERRORS = frozenset(('', '本次下载失败，保留已有图片', '图片为空或超过 20MB',
    '不支持的图片格式', '图片尺寸过大', '图片损坏或格式不支持', '图片校验超时',
    '非受支持的腾讯图床地址', '图片重定向次数过多', '图片重定向地址缺失',
    '返回内容不是图片', '图片超过 20MB', '图片下载超时', '图片网络请求失败',
    '页面内图片读取失败', '页面内图片数据无效', '已达到单页图片采集限额',
    '图片缓存校验失败', '图片保存失败'))
_FIELDS = {'schema', 'doc_key', 'outcome', 'title', 'text', 'pages', 'cache_stamp',
           'archive', 'saved_pages', 'preservation'}
_PAGE_FIELDS = {'id', 'title', 'level', 'order', 'text', 'html', 'error',
                'fetched_at', 'images_captured', 'images'}
_IMAGE_FIELDS = {'key', 'name', 'path', 'status', 'error', 'width', 'height'}
_COUNTS = {'pages', 'chars', 'added', 'updated', 'removed', 'skipped'}
_ARCHIVE_FIELDS = _COUNTS | {'complete', 'snapshot_saved', 'version_saved', 'error', 'artifact'}
_RECEIPT_SEAL = object()


def _receipt_digest(doc, value):
    """Hash the already bounded DTO without retaining another full encoding."""
    validate_result(doc, value)
    digest = hashlib.sha256()
    for chunk in json.JSONEncoder(ensure_ascii=True, allow_nan=False, sort_keys=True,
            separators=(',', ':')).iterencode(value):
        digest.update(chunk.encode('ascii'))
    return digest.digest()


class _Receipt(dict):
    """Parent-only publication receipt; identity never enters the wire DTO."""
    __slots__ = ('_scope', '_doc', '_snapshot', '_seal')

    def __init__(self, seal, result, scope, doc):
        from . import http_api
        if (seal is not _RECEIPT_SEAL or type(scope) is not http_api.JobIdentityScope
                or http_api._JOB_IDENTITY.get() is not scope):
            _fail('session')
        scope.check()
        validate_doc(doc)
        snapshot = _receipt_digest(doc, result)
        super().__init__(result)
        object.__setattr__(self, '_scope', scope)
        object.__setattr__(self, '_doc', tuple(doc[name] for name in ('key', 'name', 'url', 'kind')))
        object.__setattr__(self, '_snapshot', snapshot)
        object.__setattr__(self, '_seal', seal)
        scope.check()

    def __setattr__(self, name, value):
        raise AttributeError('正文采集回执不可修改')


def _receipt(result, scope, doc):
    return _Receipt(_RECEIPT_SEAL, result, scope, doc)


def check_result(result, doc=None):
    """Recheck the original identity after asynchronous delivery, never rebind."""
    from . import http_api
    if type(result) is not _Receipt or result._seal is not _RECEIPT_SEAL:
        raise http_api.SessionStopped('正文采集回执校验失败，任务已停止') from None
    scope = result._scope
    try:
        scope.check()
        frozen = dict(zip(('key', 'name', 'url', 'kind'), result._doc))
        if doc is not None and doc != frozen:
            scope.stop()
        if _receipt_digest(frozen, dict(result)) != result._snapshot:
            scope.stop()
        scope.check()
    except Exception:
        scope.stop()


def export_texts(result, doc, entries, *, check=None):
    """Export a sealed preview under its original identity and effect leases."""
    from . import http_api, text_exports
    check_result(result, doc)
    if check is not None and not callable(check):
        raise text_exports.TextExportError('导出检查参数无效')

    def checkpoint():
        check_result(result, doc)
        if check is not None:
            check()
        check_result(result, doc)

    # Reuse the exact parent receipt scope. No new identity or worker budget is
    # created, and storage_guard.effect can now acquire that scope's lease at
    # every mkdir/temp/write/flush/atomic publication boundary.
    paths = primary = None
    try:
        with http_api.job_identity_scope(result._scope):
            try:
                checkpoint()
                paths = text_exports.export_texts(entries, check=checkpoint)
            except BaseException as exc:
                primary = exc
                raise
        return paths
    except BaseException as exc:
        # job_identity_scope may replace SessionStopped while retiring its
        # scope. Keep the sink/checkpoint's actual failure and progress intact.
        if primary is not None:
            raise primary from None
        # A scope-exit rejection can occur after the sink confirmed every
        # publication. Preserve the original exception and the known files;
        # a sink that did not return owns its own partial/unknown accounting.
        if paths is not None:
            text_exports._progress(exc, len(paths), len(paths))
        raise


def _fail(reason='protocol'):
    from .job_runtime import JobRuntimeError
    raise JobRuntimeError(reason) from None


def quota():
    from .resource_guard import ResourceLimitError
    raise ResourceLimitError('正文预览超过安全限额，已停止；已提交的本地结果可能保留') from None


def text_bytes(value, maximum, *, multiline=False):
    if type(value) is not str or len(value) > maximum:
        _fail()
    size = 0
    invalid = _INVALID_MULTILINE_TEXT if multiline else _INVALID_TEXT
    for start in range(0, len(value), 4096):
        part = value[start:start + 4096]
        if invalid.search(part) is not None:
            _fail()
        size += len(part.encode('utf-8'))
        if size > maximum:
            _fail()
    return size


def check_page_text(value):
    try:
        text_bytes(value, MAX_PAGE_BYTES, multiline=True)
    except Exception:
        quota()
    return value


def html_bytes(value, *, image_count=None, check=None):
    """Bound and validate the canonical inert fragment at every data boundary."""
    if check is not None:
        check()
    amount = text_bytes(value, MAX_PAGE_HTML_BYTES, multiline=True)
    from .aio_layout import validate_fragment
    validate_fragment(value, image_count=image_count, check=check)
    return amount


def json_preflight(value, *, nodes=0, maximum=MAX_IMAGE_JSON_BYTES):
    """Bound encoded owner JSON structure before a decoder allocates it."""
    text_bytes(value, maximum, multiline=True)
    depth = 0
    quoted = escaped = scalar = False
    for char in value:
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
            continue
        if char == '"':
            quoted, scalar = True, False
            nodes += 1
        elif char in '[{':
            depth += 1
            scalar = False
            nodes += 1
            if depth > 12:
                quota()
        elif char in ']}':
            depth -= 1
            scalar = False
            if depth < 0:
                _fail()
        elif char in ',: \t\r\n':
            scalar = False
        elif not scalar:
            scalar = True
            nodes += 1
        if nodes > MAX_NODES:
            quota()
    if quoted or depth:
        _fail()
    return nodes


def validate_doc(doc):
    if type(doc) is not dict or set(doc) != {'key', 'name', 'url', 'kind'}:
        _fail('input')
    from .job_runtime import JobRuntimeError
    try:
        for name, limit in (('key', 256), ('name', 512), ('kind', 32), ('url', 4096)):
            text_bytes(doc[name], limit * 4)
            if len(doc[name]) > limit:
                _fail('input')
        if (not _KEY.fullmatch(doc['key']) or doc['kind'] not in _KINDS
                or doc['url'] not in ('https://docs.qq.com/' + doc['kind'] + '/' + doc['key'],
                                      'https://docs.qq.com/' + doc['kind'] + '/' + doc['key'] + '/')):
            _fail('input')
    except (JobRuntimeError, TypeError, ValueError):
        _fail('input')
    return doc


def _integer(value, high=2**63 - 1):
    return type(value) is int and 0 <= value <= high


def _pages(doc, pages):
    if type(pages) is not list or len(pages) > MAX_PAGES:
        _fail()
    total = images = page_text = page_html = 0
    nodes = 16
    seen = set()
    for page in pages:
        nodes += 12
        if nodes > MAX_NODES:
            _fail()
        if type(page) is not dict or set(page) != _PAGE_FIELDS:
            _fail()
        if (type(page['id']) is not str or not _KEY.fullmatch(page['id'])
                or page['id'] in seen or not _integer(page['level'], 32)
                or not _integer(page['order'], MAX_PAGES)
                or page['error'] not in ('', _PAGE_ERROR)
                or type(page['images_captured']) is not bool):
            _fail()
        seen.add(page['id'])
        total += text_bytes(page['id'], 256) + text_bytes(page['title'], 2048)
        if len(page['title']) > 512:
            _fail()
        amount = text_bytes(page['text'], MAX_PAGE_BYTES, multiline=True)
        page_text += amount
        total += amount
        if page_text > MAX_PAGE_TEXT_BYTES:
            _fail()
        stamp = page['fetched_at']
        text_bytes(stamp, 19)
        if stamp:
            try:
                if datetime.strptime(stamp, '%Y-%m-%d %H:%M:%S').strftime('%Y-%m-%d %H:%M:%S') != stamp:
                    _fail()
            except ValueError:
                _fail()
        entries = page['images']
        if type(entries) is not list or len(entries) > 200:
            _fail()
        try:
            page_html += html_bytes(page['html'], image_count=len(entries))
        except (ValueError, TypeError):
            _fail()
        if page_html > MAX_HTML_BYTES:
            _fail()
        images += len(entries)
        nodes += len(entries) * 8
        if images > MAX_IMAGES or nodes > MAX_NODES:
            _fail()
        keys = set()
        for item in entries:
            if type(item) is not dict or set(item) != _IMAGE_FIELDS:
                _fail()
            if (type(item['key']) is not str or not _HEX.fullmatch(item['key'])
                    or item['key'] in keys or item['status'] not in ('downloaded', 'failed')
                    or not _integer(item['width'], 32768) or not _integer(item['height'], 32768)):
                _fail()
            keys.add(item['key'])
            for name, limit in (('key', 64), ('name', 1024), ('path', 512), ('error', 512)):
                total += text_bytes(item[name], limit)
            if len(item['name']) > 256 or (item['error'] not in _IMAGE_ERRORS
                    and re.fullmatch(r'图片请求未成功（[1-5][0-9]{2}）', item['error']) is None):
                _fail()
            if item['status'] == 'downloaded':
                prefix = ('正文图片/' + hashlib.sha256(doc['key'].encode('ascii')).hexdigest()
                          + '/' + hashlib.sha256(page['id'].encode('ascii')).hexdigest() + '/')
                if (not item['path'].startswith(prefix)
                        or re.fullmatch(r'[0-9a-f]{64}\.(?:jpg|png|gif|webp|bmp|avif)', item['path'][len(prefix):]) is None
                        or not item['width'] or not item['height']
                        or item['width'] * item['height'] > 50_000_000):
                    _fail()
            elif item['path'] or item['width'] or item['height']:
                _fail()
        if total > MAX_TEXT_BYTES:
            _fail()
    return total


def pages_from_owner(doc, pages):
    """Project trusted owner records, then apply the public wire contract."""
    if type(pages) is not list or len(pages) > MAX_PAGES:
        quota()
    result, byte_count, image_count, nodes = [], 0, 0, 16
    page_text = page_html = 0
    for index, page in enumerate(pages, 1):
        if type(page) is not dict:
            _fail()
        entries = page.get('images', [])
        if type(entries) is not list or len(entries) > 200:
            quota()
        # Count references and all selected strings before allocating another
        # projected page/image dictionary. Never build a 2000 x 200 list first.
        nodes += 12
        if nodes > MAX_NODES:
            quota()
        for name, limit, multiline in (('id', 256, False), ('title', 2048, False),
                ('text', MAX_PAGE_BYTES, True), ('error', 512, False), ('fetched_at', 19, False)):
            amount = text_bytes(page.get(name, ''), limit, multiline=multiline)
            byte_count += amount
            if name == 'text':
                page_text += amount
                if page_text > MAX_PAGE_TEXT_BYTES:
                    quota()
            if byte_count > MAX_TEXT_BYTES:
                quota()
        try:
            page_html += html_bytes(page.get('html', ''), image_count=len(entries))
        except (ValueError, TypeError):
            _fail()
        if page_html > MAX_HTML_BYTES:
            quota()
        projected_images = []
        for item in entries:
            image_count += 1
            nodes += 8
            if image_count > MAX_IMAGES or nodes > MAX_NODES:
                quota()
            if type(item) is not dict:
                _fail()
            for name, limit in (('key', 64), ('name', 1024), ('path', 512), ('error', 512)):
                byte_count += text_bytes(item.get(name, ''), limit)
                if byte_count > MAX_TEXT_BYTES:
                    quota()
            projected_images.append({name: item.get(name, 0 if name in ('width', 'height') else '')
                                     for name in _IMAGE_FIELDS})
        result.append({'id': page.get('id', ''), 'title': page.get('title', ''),
            'level': page.get('level', 0), 'order': page.get('order', index),
            'text': page.get('text', ''), 'html': page.get('html', ''), 'error': page.get('error', ''),
            'fetched_at': page.get('fetched_at', ''),
            'images_captured': page.get('images_captured', 'images' in page),
            'images': projected_images})
    _pages(doc, result)
    return result


def validate_result(doc, value):
    validate_doc(doc)
    if (type(value) is not dict or set(value) != _FIELDS
            or type(value['schema']) is not int or value['schema'] != 1
            or value['doc_key'] != doc['key']
            or value['outcome'] not in ('success', 'partial', 'cancelled')
            or value['preservation'] not in ('confirmed', 'unknown')):
        _fail()
    if (type(value['cache_stamp']) is not str
            or value['cache_stamp'] and _HEX.fullmatch(value['cache_stamp']) is None):
        _fail()
    if value['outcome'] == 'cancelled' and value['cache_stamp']:
        _fail()
    size = _pages(doc, value['pages'])
    size += text_bytes(value['text'], MAX_MERGED_BYTES, multiline=True)
    size += text_bytes(value['title'], 2048)
    if len(value['title']) > 512 or size > MAX_TEXT_BYTES:
        _fail()
    saved, archive = value['saved_pages'], value['archive']
    if saved is not None and not _integer(saved, MAX_PAGES):
        _fail()
    if archive is not None:
        if (type(archive) is not dict or set(archive) != _ARCHIVE_FIELDS
                or any(not _integer(archive[name], 16 * 1024 * 1024 if name == 'chars' else MAX_PAGES) for name in _COUNTS)
                or archive['skipped'] > archive['pages']
                or any(type(archive[name]) is not bool for name in ('complete', 'snapshot_saved', 'version_saved'))
                or archive['error'] not in ('none', 'readback', 'snapshot', 'version', 'snapshot-version', 'readback-snapshot', 'readback-version', 'readback-snapshot-version')):
            _fail()
        text_bytes(archive['artifact'], 1024)
        from .config import doc_stem
        expected = '正文存档/' + doc_stem(doc) + '.md'
        if (archive['artifact'] != (expected if archive['snapshot_saved'] else '')
                or archive['snapshot_saved'] == ('snapshot' in archive['error'])
                or archive['version_saved'] == ('version' in archive['error'])):
            _fail()
    if value['outcome'] == 'success':
        if (archive is None or not archive['complete'] or archive['skipped']
                or archive['error'] != 'none' or doc['kind'] == 'aio'):
            _fail()
    if value['outcome'] != 'cancelled':
        if saved is not None or value['preservation'] != 'confirmed':
            _fail()
    elif value['preservation'] == 'unknown':
        if saved is not None or archive is not None or value['pages'] or value['text']:
            _fail()
    elif saved is None:
        _fail()
    # Check exact JSON expansion before the generic runtime materializes it.
    count = 0
    for chunk in json.JSONEncoder(ensure_ascii=True, allow_nan=False, separators=(',', ':')).iterencode(
            {'type': 'result', 'ok': True, 'result': value}):
        count += len(chunk)  # ensure_ascii yields ASCII code units.
        if count + 4 > MAX_RESULT_BYTES:
            _fail()
    return value


def cancelled_result(doc, *, known=False):
    return validate_result(doc, {'schema': 1, 'doc_key': doc['key'], 'outcome': 'cancelled',
        'title': doc['name'], 'text': '', 'pages': [], 'cache_stamp': '', 'archive': None,
        'saved_pages': 0 if known else None, 'preservation': 'confirmed' if known else 'unknown'})


def as_cancelled(doc, value):
    validate_result(doc, value)
    if value['outcome'] == 'cancelled':
        return value
    if value['archive'] is None:
        return cancelled_result(doc)
    result = dict(value)
    result.update(outcome='cancelled', cache_stamp='',
                  saved_pages=value['archive']['pages'] - value['archive']['skipped'])
    return validate_result(doc, result)


def _finish(doc, raw, *, cancelled=False, saved_pages=None):
    from . import config, job_runtime
    if type(raw) is not dict:
        _fail()
    pages = pages_from_owner(doc, raw.get('pages', []))
    stats = raw.get('save')
    archive = None
    if stats is not None:
        if type(stats) is not dict:
            _fail()
        errors = []
        if raw.get('save_error'):
            errors.append('readback')
        if stats.get('file_error'):
            errors.append('snapshot')
        if stats.get('version_error'):
            errors.append('version')
        artifact = ''
        if not stats.get('file_error'):
            root = Path(job_runtime._BODY_ROOT.get())
            expected = root / '正文存档' / (config.doc_stem(doc) + '.md')
            if type(stats.get('file')) is not str or Path(stats['file']) != expected:
                _fail()
            artifact = expected.relative_to(root).as_posix()
        archive = {name: stats.get(name, 0) for name in _COUNTS}
        archive.update(complete=stats.get('complete'), snapshot_saved=not bool(stats.get('file_error')),
            version_saved=not bool(stats.get('version_error')), error='-'.join(errors) or 'none', artifact=artifact)
    value = {'schema': 1, 'doc_key': doc['key'],
        'outcome': 'cancelled' if cancelled else ('success' if archive and archive['complete']
            and not archive['skipped'] and archive['error'] == 'none' and doc['kind'] != 'aio' else 'partial'),
        'title': raw.get('title', doc['name']), 'text': raw.get('text', ''), 'pages': pages,
        'cache_stamp': raw.get('cache_stamp', '') if not cancelled else '',
        'archive': archive, 'saved_pages': saved_pages if cancelled else None,
        'preservation': 'confirmed'}
    if cancelled and saved_pages is None:
        return cancelled_result(doc)
    return validate_result(doc, value)


def _owned(doc, on_status=None, is_cancelled=None):
    from . import archive, body_images, collector, http_api, job_runtime
    if not job_runtime.is_worker() or job_runtime._WORKER_MODE != 'online':
        _fail('input')
    scope = http_api._JOB_IDENTITY.get()
    if type(scope) is not http_api.JobIdentityScope:
        _fail('session')
    validate_doc(doc)
    try:
        raw = collector._preview_owned(doc, on_status=on_status, is_cancelled=is_cancelled)
    except body_images.BodyImagesCancelled as exc:
        scope.check()
        count = getattr(exc, 'saved_pages', None)
        if count is None:
            # No completed page is known to have committed. Do not guess from
            # an in-memory list or open the database to invent a count.
            return cancelled_result(doc)
        pages = archive.preview_pages(doc['key'])
        raw = {'title': doc['name'], 'pages': pages,
               'text': collector.join_pages(pages) if len(pages) > 1 else (pages[0]['text'] if pages else '')}
        return _finish(doc, raw, cancelled=True, saved_pages=count)
    scope.check()
    return _finish(doc, raw)


def preview(doc, on_status=None, is_cancelled=None):
    """Public compatibility entry; business work never falls back to parent."""
    from . import http_api, job_runtime
    from toolbox import config_manager
    validate_doc(doc)
    if ((on_status is not None and not callable(on_status))
            or (is_cancelled is not None and not callable(is_cancelled)) or job_runtime._IS_WORKER):
        _fail('input')
    with http_api.job_identity_scope() as scope:
        if type(scope) is not http_api.JobIdentityScope:
            _fail('session')
        base = job_runtime._data_root(str(config_manager.get_export_dir_readonly()))
        category = config_manager.EXPORT_CATEGORIES.get('tcdoc')
        if type(category) is not str:
            _fail('input')
        root = job_runtime._data_root(str(base / category))
        caller = job_runtime._CALLER_CHECKPOINT.get()
        claimed = False
        def check():
            scope.check()
            if caller is not None:
                caller()
            scope.check()
        def claim():
            nonlocal claimed
            scope.claim_worker_budget()
            claimed = True
        try:
            check()
            result = job_runtime.run('body_preview', kwargs={'doc': dict(doc)}, data_root=root,
                expected_token=scope.export_token(), check=check, timeout=min(job_runtime.MAX_SECONDS, scope.remaining()),
                on_status=on_status, before_resume=claim, is_cancelled=is_cancelled)
            check()
            return _receipt(validate_result(doc, result), scope, doc)
        except BaseException as exc:
            if claimed or not isinstance(exc, job_runtime.JobRuntimeError) or exc.reason not in {'input', 'busy', 'start'}:
                error = type(exc) if isinstance(exc, http_api.SessionStopped) else http_api.SessionStopped
                try:
                    scope.stop(error)
                except http_api.SessionStopped:
                    pass
            raise
