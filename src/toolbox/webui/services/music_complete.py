"""L2 JSON/job adapter for one app's complete-song read-only service."""
from __future__ import annotations

from toolbox.webui_music_complete import MusicCompleteOwner
from toolbox.webui.jobs import JobCancelled


class MusicCompleteService:
    def __init__(self, jobs=None, *, owner=None):
        self.jobs=jobs
        self.owner=owner if owner is not None else MusicCompleteOwner()

    def close(self):
        self.owner.close()

    def _submit(self, kind, operation, payload, handler):
        if self.jobs is None: raise ValueError('任务服务不可用')
        body=self.owner.payload(operation,payload)

        def run(job):
            try:
                outcome=handler(body,is_cancelled=lambda:bool(job.cancel_requested))
                result=self.owner.job_summary(outcome)
                if job.cancel_requested or outcome.get('status')=='cancelled':
                    job.result=result
                    raise JobCancelled()
                return result
            except InterruptedError:
                raise JobCancelled() from None

        return {'job':self.jobs.submit(kind,run).id}

    def start_local_query(self, payload):
        return self._submit('music_complete_query','local_query',payload,self.owner.capture_local_query)

    def local_query(self, payload):
        return self.owner.local_query(payload)

    def local_batch(self, payload):
        return self.owner.local_batch(payload)

    def batch_page(self, payload):
        return self.owner.batch_page(payload)

    def start_match(self, payload):
        return self._submit('music_complete_match','match',payload,self.owner.match)

    def match_result(self, payload):
        return self.owner.match_result(payload)

    def start_entity(self, payload):
        return self._submit('music_complete_entity','entity',payload,self.owner.entity)

    def continue_entity(self, payload):
        return self._submit('music_complete_entity_continue','continue_entity',payload,self.owner.continue_entity)

    def entity_query(self, payload):
        return self.owner.entity_query(payload)

    def entity_batch(self, payload):
        return self.owner.entity_batch(payload)

    def entity_batch_page(self, payload):
        return self.owner.entity_batch_page(payload)

    def entity_export_prepare(self,payload):
        return self.owner.entity_export_prepare(payload)

    def entity_export_status(self,payload):
        return self.owner.entity_export_status(payload)

    def start_entity_export(self,payload):
        if self.jobs is None: raise ValueError('任务服务不可用')
        plan_id=self.owner.claim_entity_export(payload)
        def run(job):
            try:
                # Audited L3 sink bounds: 64 MiB source files + 65 MiB ZIP,
                # <=310 outputs plus directories and one publication temporary.
                with job.native_output_scope(max_bytes=129*1024*1024,max_entries=512):
                    return self.owner.run_entity_export(plan_id,job.workspace,
                        checkpoint=job.checkpoint,
                        on_progress=lambda message,value:job.update(message,value),
                        publish_file=job.add_native_file,is_cancelled=lambda:bool(job.cancel_requested))
            except InterruptedError:
                job.files=[]
                raise JobCancelled() from None
            except BaseException:
                job.files=[]
                job.checkpoint()
                raise
        try:
            task=self.jobs.submit('music_entity_basic_export',run)
            self.owner.bind_entity_export_job(plan_id,lambda:None if task.active else task.status)
            return {'job':task.id}
        except BaseException:
            self.owner.entity_export_submission_failed(plan_id)
            raise
