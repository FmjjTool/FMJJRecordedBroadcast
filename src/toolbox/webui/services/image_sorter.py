"""Thin WebUI bridge to the capability-bound media-sorter use cases."""
from __future__ import annotations

import copy
import json
import re
import threading
from contextlib import contextmanager
from toolbox.webui.media_stream import ControlledMediaResponse
from toolbox.webui.privacy import json_bytes

_PLAYBACK_MIMES = frozenset({'video/mp4', 'video/webm', 'video/quicktime',
    'video/x-matroska', 'video/x-msvideo', 'video/x-flv', 'video/mp2t'})
from toolbox import webui_image_sorter as api
from toolbox.webui.jobs import JobCancelled


class ImageSorterService:
    def __init__(self, jobs=None, *, playback_manager=None):
        self.jobs = jobs
        self._playback = api.create_playback_manager() if playback_manager is None else playback_manager
        self._playback_lock = threading.Lock()
        self._playback_bindings = {}
        self._playback_released = set()
        self._playback_closed = False

    def _job(self, kind, action):
        if self.jobs is None:
            return action(None, None)
        def work(task):
            try:
                return action(lambda: bool(task.cancel_requested),
                              lambda done,total,message: task.update(message, done/total if total else None))
            except (api.Cancelled, api.MediaCancelled, InterruptedError) as exc:
                raise JobCancelled() from exc
        return {'job':self.jobs.submit(kind,work).id}

    @staticmethod
    def _playback_id(value):
        if type(value) is not str or re.fullmatch('[a-f0-9]{64}', value) is None:
            raise ValueError('媒体播放标识无效')
        return value

    @staticmethod
    def _playback_metadata(value):
        if (type(value) is not dict or set(value) != {'playback_id', 'size', 'content_type'}
                or type(value['size']) is not int or not 0 < value['size'] <= 8 * 1024**3
                or type(value['content_type']) is not str or value['content_type'] not in _PLAYBACK_MIMES):
            raise ValueError('媒体播放结果校验失败')
        ImageSorterService._playback_id(value['playback_id'])
        encoded = json_bytes(value)
        if type(encoded) is not bytes or len(encoded) > 512:
            raise ValueError('媒体播放结果校验失败')
        decoded = json.loads(encoded)
        if (type(decoded) is not dict or set(decoded) != set(value)
                or any(type(decoded[k]) is not type(v) or decoded[k] != v for k,v in value.items())
                or json_bytes(decoded) != encoded):
            raise ValueError('媒体播放结果校验失败')
        return dict(value)

    def prepare_playback(self, raw):
        api.validate_payload(raw, {'ref'}, {'ref'})
        ref = raw['ref']
        if type(ref) is not str or re.fullmatch('[a-f0-9]{32}:[0-9]{1,5}', ref) is None:
            raise ValueError('媒体标识无效，请重新扫描')
        with self._playback_lock:
            if self._playback_closed or len(self._playback_bindings) >= 64:
                raise ValueError('媒体播放服务已停止或预算已用尽')
        if self.jobs is None:
            return self._prepare_playback(ref, None)
        return {'job': self.jobs.submit('image_sorter_playback_prepare',
                                       lambda task: self._prepare_playback_job(task, ref)).id}

    def _prepare_playback_job(self, task, ref):
        scope = {'token': None, 'revoked': False}

        def revoke():
            token = scope['token']
            if token is None or scope['revoked']:
                return
            scope['revoked'] = True
            try:
                released = self._playback.release(token) is True
            except BaseException:
                released = False
            if released:
                with self._playback_lock:
                    self._playback_released.add(token)

        def check():
            with self._playback_lock:
                stopped = self._playback_closed
            if stopped or task.cancel_requested or task.status in ('error', 'cancelled'):
                revoke()

        @contextmanager
        def effect():
            try:
                check()
                yield
                check()
            except BaseException:
                revoke()
                raise

        # The original capability remains owned through JobManager's result
        # copy and final publication. A late cancellation/refusal revokes it,
        # including when no result id can be delivered to the browser.
        task.bind_publication_guard(check, effect=effect)
        result = self._prepare_playback(ref, lambda: bool(task.cancel_requested))
        scope['token'] = result['playback_id']
        check()
        return result

    def _prepare_playback(self, ref, cancel):
        result = None
        try:
            with self._playback_lock:
                if self._playback_closed:
                    raise ValueError('媒体播放服务已停止')
            result = self._playback.prepare(ref, is_cancelled=cancel)
            value = self._playback_metadata(result)
            if cancel is not None and cancel():
                raise JobCancelled()
            with self._playback_lock:
                if (self._playback_closed or len(self._playback_bindings) >= 64
                        or value['playback_id'] in self._playback_bindings):
                    raise ValueError('媒体播放服务已停止或预算已用尽')
                self._playback_bindings[value['playback_id']] = (value['size'], value['content_type'])
            return value
        except BaseException:
            if type(result) is dict:
                token = result.get('playback_id')
                if type(token) is str and re.fullmatch('[a-f0-9]{64}', token) is not None:
                    # A failed/unknown release remains retained by the L3
                    # manager; do not mint a replacement or retry preparation.
                    try:
                        self._playback.release(token)
                    except BaseException:
                        pass
            if cancel is not None:
                try:
                    cancelled = cancel()
                except BaseException:
                    cancelled = False
                if cancelled:
                    raise JobCancelled() from None
            raise

    def release_playback(self, raw):
        api.validate_payload(raw, {'playback_id'}, {'playback_id'})
        token = self._playback_id(raw['playback_id'])
        with self._playback_lock:
            if token not in self._playback_bindings:
                raise ValueError('媒体播放标识不属于此服务')
        released = self._playback.release(token)
        if type(released) is not bool:
            raise ValueError('媒体释放结果校验失败')
        if released:
            with self._playback_lock:
                self._playback_released.add(token)
        value = {'released': released, 'state': 'released' if released else 'closing'}
        encoded = json_bytes(value)
        if type(encoded) is not bytes or len(encoded) > 128:
            raise ValueError('媒体释放结果校验失败')
        decoded = json.loads(encoded)
        if (type(decoded) is not dict or set(decoded) != set(value)
                or any(type(decoded[k]) is not type(v) or decoded[k] != v for k,v in value.items())
                or json_bytes(decoded) != encoded):
            raise ValueError('媒体释放结果校验失败')
        return value

    def playback_file(self, token):
        token = self._playback_id(token)
        with self._playback_lock:
            if (self._playback_closed or token in self._playback_released
                    or token not in self._playback_bindings):
                raise ValueError('媒体播放会话已停止')
            size, content_type = self._playback_bindings[token]
        return ControlledMediaResponse(size, content_type,
            lambda offset, length: self._playback.acquire(token, offset, length))

    def close(self):
        with self._playback_lock:
            self._playback_closed = True
        return self._playback.close()


    def overview(self):
        return api.overview()

    def targets(self, folder=''):
        return api.targets(folder)

    def scan(self, kind='all', keyword='', limit=500, **kwargs):
        return api.scan(kind,keyword,limit,**kwargs)

    def scan_payload(self, raw):
        api.validate_payload(raw,{'kind','keyword','limit','sort_order','sample_size','review_target','after_plan_id'})
        if 'after_plan_id' in raw and set(raw) != {'after_plan_id'}:
            raise ValueError('续扫描不能覆盖原会话查询')
        raw=copy.deepcopy(raw)
        return self._job('image_sorter_scan',lambda cancel,progress:
            api.scan(**raw,is_cancelled=cancel,on_progress=progress))

    def preview(self, ref):
        return api.preview(ref)

    def file(self, ref, preview=False):
        if preview is not True:
            raise ValueError('请使用媒体首帧预览接口')
        return api.preview(ref)

    def metadata(self, ref):
        return api.metadata(ref)

    def plan(self, raw):
        api.validate_payload(raw,{'action','refs','target','name','new_name','options','original_plan_id','next_ref','template_name','tags'},{'action'})
        raw=copy.deepcopy(raw)
        return self._job('image_sorter_plan',lambda cancel,progress:
            api.plan(raw,is_cancelled=cancel,on_progress=progress))

    def execute(self, raw):
        api.validate_payload(raw,{'plan_id','confirmed','irreversible_confirmation'},{'plan_id','confirmed'})
        raw=copy.deepcopy(raw)
        return self._job('image_sorter_execute',lambda cancel,progress:
            api.execute(raw,is_cancelled=cancel,on_progress=progress))

    def receipt(self, plan_id):
        return api.receipt(plan_id)

    def settings(self, raw):
        return api.save_settings(raw)

    def transfer(self, raw):
        return self.execute(raw)

    def delete(self, raw):
        return self.execute(raw)

    def rename(self, raw):
        return self.execute(raw)

    def md5_filter(self, raw):
        api.validate_payload(raw,{'refs'},{'refs'})
        raw=copy.deepcopy(raw)
        return self._job('image_sorter_md5',lambda cancel,progress:
            api.md5_filter(raw['refs'],is_cancelled=cancel,on_progress=progress))

    def duplicates(self, raw):
        api.validate_payload(raw,{'refs','keep_rule'},{'refs'})
        raw=copy.deepcopy(raw)
        return self._job('image_sorter_duplicates',lambda cancel,progress:
            api.duplicate_scan(raw['refs'],keep_rule=raw.get('keep_rule','latest'),
                               is_cancelled=cancel,on_progress=progress))
