"""L2 adapter for the shared public configuration export use case."""
from toolbox import backup_workflow
from toolbox.webui.jobs import JobCancelled


class BackupService:
    def __init__(self, jobs):
        self._jobs = jobs

    def start_configuration_export(self, payload):
        backup_workflow.validate_public_export_request(payload)
        job = self._jobs.submit(backup_workflow.KIND,
            lambda task: self._export(task))
        return {"job": job.id}

    @staticmethod
    def _export(task):
        try:
            return backup_workflow.export_public_configuration({}, task=task)
        except backup_workflow.PublicBackupCancelled:
            raise JobCancelled() from None
