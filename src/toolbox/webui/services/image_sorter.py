"""Thin WebUI bridge to the capability-bound media-sorter use cases."""
from __future__ import annotations

import copy
from toolbox import webui_image_sorter as api
from toolbox.webui.jobs import JobCancelled


class ImageSorterService:
    def __init__(self, jobs=None):
        self.jobs = jobs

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
        api.validate_payload(raw,{'plan_id','confirmed'},{'plan_id','confirmed'})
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
