"""Desktop local audio use cases with short-lived draft-only BPM receipts.

No persistent state or tag writer belongs to this session. Only normalization
creates files: exclusive new FLAC copies in the caller-selected local directory.
Source/configuration files are never modified. Progress uses (completed, total);
trusted cancellation callbacks must return None or raise InterruptedError.
"""
from __future__ import annotations

from contextlib import contextmanager
import math
import os
from pathlib import Path
import re
import secrets
import threading
import time

from .media_file_guard import valid_name
from . import music_audio_tools_engine as engine

MAX_TARGETS = 100
MAX_BATCH_SOURCE_BYTES = 2 * 1024**3
PREVIEW_TTL = 300.0
OPERATION_TIMEOUT = 3600.0
SUPPORTED_SUFFIXES = frozenset(engine.DEMUXERS)
_REASONS = frozenset({'input', 'changed', 'limit', 'timeout', 'unavailable',
    'dependency', 'decode', 'unsupported', 'cleanup', 'exists', 'silent',
    'cancelled', 'no_rhythm'})
_SLOTS = threading.BoundedSemaphore(2)


class AudioToolsError(ValueError):
    """Safe reason code, never a path, media tag or native diagnostic."""
    def __init__(self, reason='unavailable'):
        self.reason = reason if reason in _REASONS else 'unavailable'
        super().__init__('本地音频工具未能完成')


def _text(value, maximum=128):
    if (type(value) is not str or len(value) > maximum
            or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF
                   for c in value)):
        raise AudioToolsError('input')
    return value


def _path(value):
    _text(value, 16000)
    if not re.match(r'^[A-Za-z]:[\\/]', value):
        raise AudioToolsError('input')
    parts = value.replace(chr(92), '/').split('/')
    if (len(parts) > 64 or len(parts) < 2
            or any(not valid_name(part) for part in parts[1:] if part)
            or any(not part for part in parts[1:-1])):
        raise AudioToolsError('input')
    return str(Path(value))


def _targets(values, check):
    if type(values) is not list or not 0 < len(values) <= MAX_TARGETS:
        raise AudioToolsError('input')
    result, identifiers, paths = [], set(), set()
    for value in values:
        check()
        if type(value) is not dict or set(value) != {'id', 'path', 'bpm'}:
            raise AudioToolsError('input')
        key, path = _text(value['id']), _path(value['path'])
        # Existing tags are only an opaque draft binding. Legacy fractional or
        # out-of-estimator-range values must not block unrelated audio tools.
        bpm = _text(value['bpm'])
        if (not key or key in identifiers or os.path.normcase(path) in paths):
            raise AudioToolsError('input')
        identifiers.add(key)
        paths.add(os.path.normcase(path))
        result.append({'id': key, 'path': path, 'bpm': bpm})
    return result


def _binding(targets):
    return {row['id']: (row['path'], row['bpm']) for row in targets}


@contextmanager
def _owner(path, check):
    owner = engine.AudioOwner(path, check)
    try:
        yield owner
    finally:
        owner.close()


class LocalAudioSession:
    """One non-concurrent local batch session, independent of UI lifetime."""
    def __init__(self):
        self._lock = threading.Lock()
        self._closed = self._busy = False
        self._preview = None

    @contextmanager
    def _operation(self, check, progress=None):
        if ((check is not None and not callable(check))
                or (progress is not None and not callable(progress))):
            raise AudioToolsError('input')
        with self._lock:
            if self._closed or self._busy:
                raise AudioToolsError('unavailable')
            if not _SLOTS.acquire(blocking=False):
                raise AudioToolsError('unavailable')
            self._busy = True
        deadline = time.monotonic() + OPERATION_TIMEOUT
        def checkpoint():
            with self._lock:
                if self._closed:
                    raise InterruptedError()
            if time.monotonic() >= deadline:
                raise AudioToolsError('timeout')
            if check is not None and check() is not None:
                raise AudioToolsError('input')
        try:
            yield checkpoint
        except (AudioToolsError, InterruptedError):
            raise
        except engine.AudioEngineError as error:
            raise AudioToolsError(error.reason) from None
        except Exception:
            raise AudioToolsError('unavailable') from None
        finally:
            with self._lock:
                self._busy = False
            _SLOTS.release()

    def detect_bpm(self, targets, *, quick=True, check=None, progress=None):
        with self._operation(check, progress) as checkpoint:
            with self._lock:
                self._preview = None
            if type(quick) is not bool:
                raise AudioToolsError('input')
            copied = _targets(targets, checkpoint)
            # Resolve the optional existing dependency once; never install it.
            try:
                import numpy  # noqa: F401
            except (ImportError, OSError):
                raise AudioToolsError('dependency') from None
            rows, receipts, total_bytes = [], {}, 0
            if progress is not None:
                progress(0, len(copied))
            for index, target in enumerate(copied, 1):
                checkpoint()
                row = {'id': target['id'], 'filename': Path(target['path']).name,
                       'bpm': '', 'status': 'failed', 'reason': '', 'sample_seconds': 0.0}
                try:
                    with _owner(target['path'], checkpoint) as owner:
                        total_bytes += owner.size
                        if total_bytes > MAX_BATCH_SOURCE_BYTES:
                            raise engine.AudioEngineError('limit')
                        digest = owner.digest()
                        duration = owner.probe()
                        # Probe duration can be an estimate. Decode until EOF or
                        # the chosen cap, never cut BPM analysis at that hint.
                        seconds = engine.QUICK_SECONDS if quick else engine.MAX_SECONDS
                        data = owner.pcm(seconds)
                        row['sample_seconds'] = len(data) / (engine.PCM_RATE * 4)
                        value = engine.estimate_bpm(data, checkpoint)
                        del data
                        owner.verify()
                        if value is None:
                            row.update(status='unknown', reason='no_rhythm')
                        else:
                            row.update(status='ok', bpm=str(value))
                            receipts[target['id']] = (str(value), owner.identity, digest)
                except engine.AudioEngineError as error:
                    if error.reason in {'cleanup', 'dependency', 'unavailable'}:
                        raise
                    row.update(status='failed', reason=error.reason)
                except (AudioToolsError, InterruptedError):
                    raise
                except (OSError, ValueError):
                    row.update(status='failed', reason='decode')
                rows.append(row)
                if progress is not None:
                    progress(index, len(copied))
            checkpoint()
            token = secrets.token_urlsafe(24)
            with self._lock:
                if self._closed:
                    raise InterruptedError()
                self._preview = {'token': token, 'expires': time.monotonic() + PREVIEW_TTL,
                                 'binding': _binding(copied), 'receipts': receipts}
            return {'version': 1, 'preview': token, 'rows': rows}

    def bpm_updates(self, preview, ids, *, targets, check=None):
        with self._operation(check) as checkpoint:
            with self._lock:
                receipt, self._preview = self._preview, None
            if (type(preview) is not str or not preview.isascii() or len(preview) > 128
                    or receipt is None or not secrets.compare_digest(preview, receipt['token'])
                    or time.monotonic() >= receipt['expires']):
                raise AudioToolsError('changed')
            copied = _targets(targets, checkpoint)
            if _binding(copied) != receipt['binding']:
                raise AudioToolsError('changed')
            if type(ids) is not list or not 0 < len(ids) <= len(copied):
                raise AudioToolsError('input')
            seen, selected = set(), []
            for key in ids:
                _text(key)
                if key in seen or key not in receipt['receipts']:
                    raise AudioToolsError('input')
                selected.append(key)
                seen.add(key)
            by_id = {row['id']: row for row in copied}
            owners, updates, total_bytes = [], [], 0
            try:
                for key in selected:
                    checkpoint()
                    owner = engine.AudioOwner(by_id[key]['path'], checkpoint)
                    owners.append(owner)
                    bpm, expected, digest = receipt['receipts'][key]
                    total_bytes += owner.size
                    if total_bytes > MAX_BATCH_SOURCE_BYTES:
                        raise AudioToolsError('limit')
                    if owner.identity != expected or owner.digest() != digest:
                        raise AudioToolsError('changed')
                    updates.append({'id': key, 'bpm': bpm})
                checkpoint()
            finally:
                failure = None
                for owner in reversed(owners):
                    try:
                        owner.close()
                    except BaseException as error:
                        failure = failure or error
                if failure is not None:
                    raise failure
            return {'updates': updates}

    def waveform(self, target, *, check=None, progress=None):
        with self._operation(check, progress) as checkpoint:
            copied = _targets([target], checkpoint)[0]
            if progress is not None:
                progress(0, 0)
            with _owner(copied['path'], checkpoint) as owner:
                result = owner.waveform(owner.probe())
                owner.verify()
            checkpoint()
            return result

    def normalize(self, targets, *, output_dir, target_lufs=-16.0, check=None, progress=None):
        """Return completed rows even when a runtime fatal error stops the batch.

        Optional stopped_reason is a safe error code; cancelled remains reserved
        for cancellation. Invalid batch arguments are rejected before processing.
        """
        with self._operation(check, progress) as checkpoint:
            # Cancellation is a batch result; already-published copies survive.
            try:
                copied = _targets(targets, checkpoint)
            except InterruptedError:
                return {'rows': [], 'cancelled': True}
            directory = _path(output_dir)
            if (type(target_lufs) not in (int, float) or not math.isfinite(target_lufs)
                    or not -70 <= target_lufs <= -5):
                raise AudioToolsError('input')
            rows, total_bytes, cancelled, stopped_reason = [], 0, False, ''
            if progress is not None:
                progress(0, len(copied))
            for index, target in enumerate(copied, 1):
                row = {'id': target['id'], 'filename': Path(target['path']).name,
                       'status': 'failed', 'reason': '', 'output': '',
                       'input_lufs': None, 'output_lufs': None}
                try:
                    checkpoint()
                    stem = Path(target['path']).stem[:100].rstrip(' .') or 'audio'
                    filename = f'{stem}_LUFS_{target_lufs:g}_{secrets.token_hex(6)}.flac'
                    if not valid_name(filename):
                        raise AudioToolsError('input')
                    with _owner(target['path'], checkpoint) as owner:
                        total_bytes += owner.size
                        if total_bytes > MAX_BATCH_SOURCE_BYTES:
                            raise engine.AudioEngineError('limit')
                        row.update(owner.normalize(directory, filename, float(target_lufs), owner.probe()))
                    row['status'] = 'ok'
                except InterruptedError:
                    cancelled = True
                    break
                except engine.AudioEngineError as error:
                    row['reason'] = error.reason if error.reason in _REASONS else 'unavailable'
                    row['output'] = error.output
                    row['status'] = 'skipped' if error.reason in {'silent', 'exists', 'unsupported', 'limit'} else 'failed'
                    if error.reason in {'cleanup', 'unavailable'}:
                        rows.append(row)
                        stopped_reason = row['reason']
                        break
                except AudioToolsError as error:
                    row['reason'] = error.reason
                    rows.append(row)
                    stopped_reason = error.reason
                    break
                except (OSError, ValueError):
                    row['reason'] = 'decode'
                rows.append(row)
                if progress is not None:
                    progress(index, len(copied))
            # A final progress callback can trigger cancellation or a service
            # timeout after publication. Preserve every published receipt.
            if not cancelled and not stopped_reason:
                try:
                    checkpoint()
                except InterruptedError:
                    cancelled = True
                except AudioToolsError as error:
                    stopped_reason = error.reason
            result = {'rows': rows, 'cancelled': cancelled}
            if stopped_reason:
                result['stopped_reason'] = stopped_reason
            return result

    def close(self):
        with self._lock:
            self._closed = True
            self._preview = None
