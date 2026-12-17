"""L3 desktop emoji comparison and no-clobber export.

This is the sole desktop image writer; douyin_emoji.download_items is its
compatibility entry point. Existing images are primary user files, never
replaced or deleted. SHA-256 indexes live for one operation only (no persisted
schema, cache or configuration). Only the selected directory's first level is
read, through pinned NTFS handles. The Web ZIP workflow remains independent.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import threading

from . import douyin_emoji as emoji
from . import media_download_http as http
from .media_file_guard import valid_name
from .native_media_directory import locked_directory

MAX_ITEMS = 2000
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_SCAN_ENTRIES = 10000
MAX_LOCAL_FILES = 4096
MAX_SCAN_BYTES = 512 * 1024 * 1024
MAX_REMOTE_BYTES = 256 * 1024 * 1024
_FORMATS = frozenset({'.png', '.jpg', '.jpeg', '.gif', '.webp'})
_OPERATION_LOCK = threading.Lock()
_STOP_CODES = frozenset({'cancelled', 'timeout', 'checkpoint', 'budget'})


def _rows(items):
    if type(items) not in (list, tuple) or len(items) > MAX_ITEMS:
        raise ValueError('每次最多处理 2000 个表情，请分批操作')
    rows = []
    for item in items:
        row = {'key': '', 'name': '表情', 'url': '', 'error': ''}
        try:
            if type(item) is not dict:
                raise ValueError
            url, name = item.get('url'), item.get('name') or '表情'
            if (type(url) is not str or len(url) > 4096
                    or type(name) is not str or len(name) > 512):
                raise ValueError
            # Preserve the page's path key, never a signed query or raw URL.
            row['key'] = emoji.url_key(url)
            http.target(url, 'douyin')
            stem = emoji._clean_name(name)
            if not valid_name(stem + '.png'):
                raise ValueError
            row.update(url=url, name=stem)
        except Exception:
            row['error'] = '表情条目、名称或下载目标无效'
        rows.append(row)
    return rows


def _budget(stop):
    return http.Budget(cancelled=stop, seconds=900, max_bytes=MAX_REMOTE_BYTES,
        max_requests=4096, max_files=MAX_ITEMS)


@contextmanager
def _operation(budget):
    while not _OPERATION_LOCK.acquire(timeout=.05):
        budget.check(effect=True)
    try:
        budget.check(effect=True)
        yield
    finally:
        _OPERATION_LOCK.release()


@contextmanager
def _output_directory(path, *, create):
    # locked_directory validates all components before opening; only a missing
    # directory can mean an empty comparison. Unsupported/linked roots fail.
    manager = locked_directory(path, create=create)
    try:
        directory = manager.__enter__()
    except FileNotFoundError:
        if create:
            raise
        yield None
    else:
        try:
            yield directory
        finally:
            manager.__exit__(None, None, None)


def _scan(directory, budget):
    hashes, names, total_bytes, total_files = {}, [], 0, 0
    if directory is None:
        return hashes, names
    with os.scandir(directory.path) as entries:
        for count, entry in enumerate(entries, 1):
            budget.check(effect=True)
            if count > MAX_SCAN_ENTRIES:
                raise ValueError('本地目录条目超过安全上限，请使用单独的表情目录')
            name = entry.name
            if Path(name).suffix.lower() not in _FORMATS:
                continue
            total_files += 1
            if total_files > MAX_LOCAL_FILES:
                raise ValueError('本地表情超过 4096 个安全上限，请分目录保存')
            digest, size = hashlib.sha256(), 0
            # No-follow file handles reject directories, hardlinks, reparse
            # points and races; unreadable media must never imply new.
            with directory.file(name) as stream:
                while True:
                    budget.check(effect=True)
                    chunk = stream.read(64 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    total_bytes += len(chunk)
                    if size > MAX_IMAGE_BYTES or total_bytes > MAX_SCAN_BYTES:
                        raise ValueError('本地表情扫描超过大小上限，未完成比对')
                    digest.update(chunk)
            names.append(name)
            hashes.setdefault(digest.digest(), name)
    return hashes, names


def _remote(row, budget):
    budget.check(effect=True)
    data, extension = emoji.read_emoji_controlled(row['url'], budget=budget)
    if (type(data) is not bytes or not 0 < len(data) <= MAX_IMAGE_BYTES
            or extension not in _FORMATS - {'.jpeg'}
            or emoji._sniff_ext(data) != extension):
        raise ValueError('表情图片未通过内容核对')
    budget.check(effect=True)
    return data, extension, hashlib.sha256(data).digest()


def _same_name(names, stem):
    pattern = re.compile(re.escape(stem) + r'(?:_[2-9][0-9]*|_1[0-9]+)?', re.I)
    return next((name for name in names if pattern.fullmatch(Path(name).stem)), '')


def _verify_existing(directory, name, digest, budget):
    # Network validation can take time after the scan. A vanished or changed
    # entry cannot authorize an existing result or silently skipped output.
    with directory.file(name) as stream:
        current, used = hashlib.sha256(), 0
        while True:
            budget.check(effect=True)
            chunk = stream.read(64 * 1024)
            if not chunk:
                break
            used += len(chunk)
            if used > MAX_IMAGE_BYTES:
                raise ValueError('本地表情已变化')
            current.update(chunk)
        if current.digest() != digest:
            raise ValueError('本地表情已变化，请重新比对')


def _error(exc, *, scan=False, exporting=False):
    if isinstance(exc, http.MediaDownloadError):
        if exc.code == 'cancelled':
            return '操作已取消，未完成的表情未作比对或导出'
        if exc.code in {'timeout', 'budget', 'checkpoint'}:
            return '操作达到安全限额或状态校验失败，未完成的表情已停止'
    if scan:
        return '本地目录不可安全读取或超过扫描上限，请检查目录后重新比对'
    if exporting:
        return '安全导出未完成，目录可能已有成功文件，请先重新比对后核对'
    return '表情读取或本地文件核对失败，请重新拉取并比对'


def _progress(callback, done, total, row, ok):
    if callback is not None:
        try:
            callback(done, total, row['name'], ok)
        except Exception:
            pass


def _failed(row, message):
    return {'key': row['key'], 'status': 'failed', 'local_name': '', 'error': message}


def compare_items(items, out_dir, *, on_progress=None, stop=None):
    """Compare current remote bytes with a bounded flat local snapshot.

    existing means identical SHA-256 under any allowed local filename.
    changed means only the cleaned name or an old _2 variant matches.
    Cancellation preserves completed results and marks every unfinished row
    failed; failures are never reported as new. No file is created.
    Progress retains the export callback shape (done, total, name, ok).
    """
    rows, results, cancelled, finalizing = _rows(items), [], False, False
    budget = _budget(stop)
    try:
        with _operation(budget), _output_directory(out_dir, create=False) as directory:
            hashes, names = _scan(directory, budget)
            for index, row in enumerate(rows, 1):
                try:
                    if row['error']:
                        result = _failed(row, row['error'])
                    else:
                        _, _, digest = _remote(row, budget)
                        local_name = hashes.get(digest, '')
                        status = 'existing' if local_name else 'new'
                        if local_name:
                            _verify_existing(directory, local_name, digest, budget)
                        if not local_name:
                            local_name = _same_name(names, row['name'])
                            if local_name:
                                status = 'changed'
                        result = {'key': row['key'], 'status': status, 'local_name': local_name}
                except http.MediaDownloadError as exc:
                    if exc.code in _STOP_CODES:
                        raise
                    result = _failed(row, _error(exc))
                except Exception as exc:
                    result = _failed(row, _error(exc))
                results.append(result)
                _progress(on_progress, index, len(rows), row, result['status'] != 'failed')
            finalizing = True
    except Exception as exc:
        cancelled = isinstance(exc, http.MediaDownloadError) and exc.code == 'cancelled'
        message = _error(exc, scan=not results)
        if finalizing:
            results = []  # A failed native final check invalidates the snapshot.
        for index in range(len(results), len(rows)):
            results.append(_failed(rows[index], message))
            _progress(on_progress, index + 1, len(rows), rows[index], False)
    counts = {status: sum(item['status'] == status for item in results)
              for status in ('new', 'existing', 'changed', 'failed')}
    return {'items': results, 'counts': counts, 'cancelled': cancelled}


def _publish(directory, row, data, extension, budget):
    # Checking the candidate through Directory also rejects a linked or unsafe
    # conflict; publication itself is atomic and refuses replacement.
    for number in range(1, MAX_SCAN_ENTRIES + MAX_ITEMS + 2):
        budget.check(effect=True)
        name = row['name'] + (f'_{number}' if number > 1 else '') + extension
        if not valid_name(name):
            raise ValueError('表情输出名称无效')
        try:
            path = directory.publish_bytes(name, data, MAX_IMAGE_BYTES)
            return str(path), name
        except FileExistsError:
            continue
    raise ValueError('表情重名数量超过安全上限')


def export_items(items, out_dir, *, on_progress=None, stop=None):
    """Write validated images without replacing any existing file.

    Identical content is skipped, including duplicates within this batch.
    A matching name with different content receives the next free suffix.
    Completed files survive cancellation; unfinished rows are failed results.
    """
    rows, results = _rows(items), []
    saved, failed, skipped, cancelled, finalizing = [], [], [], False, False
    budget = _budget(stop)
    try:
        with _operation(budget), _output_directory(out_dir, create=True) as directory:
            hashes, _ = _scan(directory, budget)
            for index, row in enumerate(rows, 1):
                try:
                    if row['error']:
                        result = _failed(row, row['error'])
                    else:
                        data, extension, digest = _remote(row, budget)
                        local_name = hashes.get(digest, '')
                        if local_name:
                            _verify_existing(directory, local_name, digest, budget)
                            skipped.append(str(directory.path / local_name))
                            result = {'key': row['key'], 'status': 'skipped', 'local_name': local_name}
                        else:
                            path, local_name = _publish(directory, row, data, extension, budget)
                            saved.append(path)
                            hashes[digest] = local_name
                            result = {'key': row['key'], 'status': 'saved', 'local_name': local_name}
                except http.MediaDownloadError as exc:
                    if exc.code in _STOP_CODES:
                        raise
                    result = _failed(row, _error(exc, exporting=True))
                except Exception as exc:
                    result = _failed(row, _error(exc, exporting=True))
                results.append(result)
                if result['status'] == 'failed':
                    failed.append({'key': row['key'], 'name': row['name'], 'error': result['error']})
                _progress(on_progress, index, len(rows), row, result['status'] != 'failed')
            finalizing = True
    except Exception as exc:
        cancelled = isinstance(exc, http.MediaDownloadError) and exc.code == 'cancelled'
        message = _error(exc, scan=not results, exporting=True)
        if finalizing:
            # Files may exist, but no success receipt survives a failed final
            # location check. A fresh comparison safely discovers their state.
            results, saved, failed, skipped = [], [], [], []
        for index in range(len(results), len(rows)):
            row = rows[index]
            results.append(_failed(row, message))
            failed.append({'key': row['key'], 'name': row['name'], 'error': message})
            _progress(on_progress, index + 1, len(rows), row, False)
    return {'saved': saved, 'failed': failed, 'skipped': skipped,
            'cancelled': cancelled, 'results': results}
