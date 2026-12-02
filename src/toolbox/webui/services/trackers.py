"""L2 tracker adapter: DTO forwarding and existing JobStore lifecycle only."""
from __future__ import annotations

import threading

from toolbox import webui_trackers
from toolbox.webui.jobs import JobCancelled

_RESERVATION_LOCK = threading.Lock()
_ACTIVE_COLLECTIONS = {}


def _not_started(reason):
    # Minted only by admission checks before jobs.submit is entered.
    return {'version': 1, 'operation': 'tracker_collect_one',
            'status': 'not_started', 'submitted': False, 'reason': reason}


class TrackerService:
    def __init__(self, jobs=None):
        self.jobs = jobs

    def music(self):
        return webui_trackers.music_overview()

    def media(self):
        return webui_trackers.media_overview()

    def history(self, payload):
        return webui_trackers.history_page(payload)

    def music_history(self, name='', limit=50, offset=0, sort='', direction='', **binding):
        return webui_trackers.music_history(name, limit, offset, sort, direction, **binding)

    def media_history(self, name='', limit=50, offset=0, sort='', direction='', **binding):
        return webui_trackers.media_history(name, limit, offset, sort, direction, **binding)

    def media_live_history(self, name, limit=50, offset=0, sort='', direction=''):
        return webui_trackers.media_live_history(name, limit, offset, sort, direction)

    def _submit_collect(self, kind, job_kind, work, *, admission_receipt=False):
        if self.jobs is None:
            if admission_receipt:
                return _not_started('service_unavailable')
            raise ValueError('任务服务不可用')
        def run(task):
            result = work(task)
            if result.get('cancelled') or task.cancel_requested:
                result = webui_trackers.public_result(dict(result, cancelled=True))
                task.result = result
                if result.get('summary'):
                    task.log(result['summary'])
                raise JobCancelled()
            return result
        # JobStore may cancel before entering the callback; a pre-acquired
        # lock released only inside that callback would then leak forever.
        with _RESERVATION_LOCK:
            previous = _ACTIVE_COLLECTIONS.get(kind)
            if previous is not None and previous.active:
                if admission_receipt:
                    return _not_started('category_busy')
                raise ValueError('正在采集此类账号数据或直播历史，请等待任务实际结束')
            job = self.jobs.submit(job_kind, run)
            _ACTIVE_COLLECTIONS[kind] = job
        return {'job': job.id}

    def start_collect(self, payload):
        plans = webui_trackers.prepare_collect_all(payload)
        return self._submit_collect(plans[0].kind, 'tracker_collect', lambda task:
            webui_trackers.collect_prepared(plans, self._progress(task), task.log,
                                           lambda: bool(task.cancel_requested)))

    def start_collect_one(self, payload, *, admission_receipt=False):
        # Only preparation is caught. Once submit is entered, even an error
        # carrying a familiar status cannot prove that no job was created.
        try:
            plan = webui_trackers.prepare_collect_one(payload)
        except ValueError:
            if admission_receipt:
                return _not_started('selection_invalid')
            raise
        return self._submit_collect(plan.kind, 'tracker_collect_one', lambda task:
            webui_trackers.collect_one(plan, self._progress(task), task.log,
                                      lambda: bool(task.cancel_requested)),
                                    admission_receipt=admission_receipt)

    def start_live_collect(self, payload):
        plans = webui_trackers.prepare_media_live_collect(payload)
        return self._submit_collect('media', 'tracker_live_collect', lambda task:
            webui_trackers.collect_media_live_history(plans, self._progress(task), task.log,
                                                     lambda: bool(task.cancel_requested)))

    def export_png(self, payload):
        return webui_trackers.export_png(dict(payload))

    def groups(self, kind):
        return webui_trackers.groups(kind)

    def export_group_png(self, payload):
        return webui_trackers.group_png(dict(payload))

    @staticmethod
    def _progress(task):
        def progress(done, total, text):
            task.update(str(text), float(done) / total if total else None)
        return progress
