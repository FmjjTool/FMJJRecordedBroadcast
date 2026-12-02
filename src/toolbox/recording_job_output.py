"""L5 native recording export capability bound to one real Job workspace.

Job is the Qt-free task/resource facility, despite its historical webui path.
This owner adds no business rules or separate store: ExportOutputs owns the
invocation budget, Job owns the task/retained quotas, and RecordingOutput is
the sole native writer. Partial results are retained without path-based cleanup.
"""
from __future__ import annotations

from .export_output import ExportOutputs, ExportOutputError, MAX_TOTAL_BYTES
from .webui.jobs import Job


class _RecordingExportFile:
    """Normalize only a verified successful close to literal True, once."""
    def __init__(self, stream):
        self._stream = stream
        self._close_attempted = self._close_ok = False

    def write(self, data):
        return self._stream.write(data)

    def flush(self):
        return self._stream.flush()

    def tell(self):
        return self._stream.tell()

    def close(self):
        if not self._close_attempted:
            self._close_attempted = True
            self._stream.close()
            self._close_ok = True
        if not self._close_ok:
            raise ExportOutputError("修复结果未能完整收尾")
        return True

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


class RecordingJobOutputs(ExportOutputs):
    """One workspace, one trusted native factory, no ordinary path fallback."""
    def __init__(self, job):
        if type(job) is not Job:
            raise ExportOutputError("修复任务资源保护不可用，请重新创建任务")
        super().__init__(
            [job.workspace], workspace=job.workspace,
            open_output=job.open_recording_output, checkpoint=job.checkpoint,
            is_cancelled=lambda: bool(job.cancel_requested),
            max_file_bytes=MAX_TOTAL_BYTES)

    def open(self, _value, *, max_bytes=None):
        self.reject()

    def open_recording(self, value, *, max_bytes=None):
        return _RecordingExportFile(super().open(value, max_bytes=max_bytes))

    def remove_owned(self, _value):
        """Keep partial media; never delete a result by its pathname."""

    def cleanup_owned(self):
        """Job storage retains failed/partial results for its own lifecycle."""
