"""L3 bounded public config.json backup; source settings are never written.

Only the configuration owner locates the source. One pinned native session
supplies the document, the desktop codec owns its supported public schema,
and the original native writer supplies the sole downloadable capability.
This is a strict public subset, not full configuration backup or restoration.
Cancellation and the 60-second deadline are cooperative around local I/O.
"""
from __future__ import annotations

import hashlib
import json
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from .backup import encode_supported_config_payload
from .config_manager import open_config_readonly_snapshot
from .convert_cache_store import config_readonly_session_probe
from .native_export_file import NativeExportFile
from .output_privacy import json_bytes
from .recording_download import RecordingReceipt

KIND = "configuration_public_export"
SCOPE = "config_json_public_subset"
MAX_PUBLIC_BYTES = 8 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024
MAX_ZIP_BYTES = 9 * 1024 * 1024
MAX_WRITTEN_BYTES = 18 * 1024 * 1024
MAX_OPERATIONS = 4096
DEADLINE_SECONDS = 60.0
_ERROR = "公共设置备份未生成：设置范围或安全校验未通过，请核对设置后重试"
_CANCELLED = "公共设置备份已取消，未提供下载"
_PATH_FIELDS = frozenset({
    "work_dir", "export_dir", "output_dir", "root_path", "audio_output_dir",
    "local_folder", "music_download_custom_dir", "wechat_custom_dir",
    "migrate_target_dir", "background_image_path", "ffmpeg_path",
    "webwiki_dir", "livestream_summary_output_dir", "image_search_model",
    "source_folders", "launcher_items",
})
_FILE_FIELDS = frozenset({"cache_filename", "cache_file", "log_file", "history_file"})


class PublicBackupError(ValueError):
    def __init__(self):
        super().__init__(_ERROR)


class PublicBackupCancelled(PublicBackupError):
    def __init__(self):
        ValueError.__init__(self, _CANCELLED)


def validate_public_export_request(payload):
    if type(payload) is not dict or payload:
        raise PublicBackupError()


def _public_encoded(value, maximum):
    """Return only the encoded gate result, never the object before the gate."""
    try:
        encoded = json_bytes(value)
        if (type(encoded) is not bytes or not 0 < len(encoded) <= maximum
                or json.loads(encoded) != value):
            raise PublicBackupError()
        return encoded
    except Exception:
        raise PublicBackupError() from None


def _check_public_paths(document):
    """Reject known path-bearing settings; never silently omit their values.

    Legacy basename cache/log filenames are supported, while directory or
    drive syntax in those filename fields is refused. A colon in an ordinary
    caption/template is not a path and is not rejected by this policy.
    """
    pending = [document]
    while pending:
        value = pending.pop()
        if type(value) is list:
            pending.extend(value)
        elif type(value) is dict:
            for key, child in value.items():
                if key in _PATH_FIELDS and child not in (None, "", [], {}):
                    raise PublicBackupError()
                if (key in _FILE_FIELDS and type(child) is str
                        and any(char in child for char in ("/", "\\", ":"))):
                    raise PublicBackupError()
                if type(child) in (dict, list):
                    pending.append(child)


class _PublicArchiveOwner:
    def __init__(self, task):
        self.task, self.failed = task, False
        self.deadline = time.monotonic() + DEADLINE_SECONDS
        self.published, self.receipts = {}, {}
        self.message_gates = []
        self.position = self.high = self.written = self.operations = 0
        # ZIP local headers are rewritten using seek. A bounded in-memory
        # mirror allows comparison to the writer's final digest without ever
        # reopening the output pathname or minting another receipt.
        self.mirror = bytearray()

    def checkpoint(self):
        if self.failed:
            raise PublicBackupError()
        if self.task.cancel_requested:
            raise PublicBackupCancelled()
        if time.monotonic() >= self.deadline:
            self.reject()
        try:
            if self.task.checkpoint() is not None:
                self.reject()
        except Exception:
            if self.task.cancel_requested:
                raise PublicBackupCancelled() from None
            raise PublicBackupError() from None
        if self.task.cancel_requested:
            raise PublicBackupCancelled()
        if time.monotonic() >= self.deadline:
            self.reject()

    def reject(self):
        self.failed = True
        raise PublicBackupError()

    def operation(self):
        self.checkpoint()
        if self.operations >= MAX_OPERATIONS:
            self.reject()
        self.operations += 1

    def update(self, message, progress):
        self.checkpoint()
        encoded = _public_encoded(message, 4096)
        self.message_gates.append((encoded, 4096))
        safe = json.loads(encoded)
        if self.task.update(safe, progress) is not None:
            self.reject()
        self.checkpoint()


class _PublicArchiveStream:
    def __init__(self, owner, native):
        self.owner, self.native = owner, native

    def write(self, data):
        owner = self.owner
        owner.operation()
        if type(data) is not bytes:
            owner.reject()
        size = len(data)
        end = owner.position + size
        if (end > MAX_ZIP_BYTES or owner.written + size > MAX_WRITTEN_BYTES):
            owner.reject()
        count = self.native.write(data)
        if type(count) is not int or count != size:
            owner.reject()
        owner.mirror[owner.position:end] = data
        owner.position = end
        owner.high = max(end, owner.high)
        owner.written += count
        owner.checkpoint()
        return count

    def tell(self):
        self.owner.operation()
        value = self.native.tell()
        if type(value) is not int or value != self.owner.position:
            self.owner.reject()
        self.owner.checkpoint()
        return value

    def seek(self, offset, whence=0):
        owner = self.owner
        owner.operation()
        if (type(offset) is not int or type(whence) is not int
                or whence not in (0, 1, 2)):
            owner.reject()
        end = offset if whence == 0 else (owner.position if whence == 1 else owner.high) + offset
        if not 0 <= end <= owner.high:
            owner.reject()
        actual = self.native.seek(offset, whence)
        if type(actual) is not int or actual != end:
            owner.reject()
        owner.position = end
        owner.checkpoint()
        return end

    def flush(self):
        self.owner.operation()
        self.native.flush()
        self.owner.checkpoint()


def export_public_configuration(payload, *, task):
    validate_public_export_request(payload)
    owner = _PublicArchiveOwner(task)
    native = None
    gates = []
    pending_error = False

    def publication_check():
        # Jobs recheck this trusted guard while staging their final result.
        # It performs no storage access, and cancellation remains the Job
        # lifecycle's decision rather than being turned into a privacy error.
        if time.monotonic() >= owner.deadline:
            raise PublicBackupError()
        for encoded, maximum in (*owner.message_gates, *gates):
            if _public_encoded(json.loads(encoded), maximum) != encoded:
                raise PublicBackupError()
        if time.monotonic() >= owner.deadline:
            raise PublicBackupError()

    try:
        task.bind_publication_guard(publication_check)
        owner.update("正在核对公共设置", 0.05)
        redacted = [0]
        # Keep the configuration file and ancestry pinned through production
        # of the exact public bytes; no legacy locator or path-open is used.
        with open_config_readonly_snapshot(config_readonly_session_probe) as document:
            owner.checkpoint()
            encoded = encode_supported_config_payload(document, ("config", "config.json"), redacted)
            owner.checkpoint()
            public = json.loads(encoded)
            _check_public_paths(public)
            public_bytes = _public_encoded(public, MAX_PUBLIC_BYTES)
            gates.append((public_bytes, MAX_PUBLIC_BYTES))
            owner.checkpoint()
        owner.checkpoint()  # A failing source close never reaches output creation.
        manifest = {
            "type": "config", "version": 1,
            "created": datetime.now(timezone.utc).isoformat(),
            "generator": "FMJJRecordedBroadcast", "scope": SCOPE,
            "excluded_fields": redacted[0],
            "files": [{"path": "config/config.json", "bytes": len(public_bytes),
                       "sha256": hashlib.sha256(public_bytes).hexdigest()}],
        }
        manifest_bytes = _public_encoded(manifest, MAX_MANIFEST_BYTES)
        gates.append((manifest_bytes, MAX_MANIFEST_BYTES))
        archive = Path(task.workspace) / "public-settings.zip"
        with task.native_output_scope(max_bytes=MAX_ZIP_BYTES, max_entries=4):
            owner.update("正在生成公共设置备份", 0.35)
            native = NativeExportFile(owner, archive)
            with zipfile.ZipFile(_PublicArchiveStream(owner, native), "w",
                    compression=zipfile.ZIP_STORED, allowZip64=False) as bundle:
                for name, body in (("config/config.json", public_bytes),
                                   ("backup_manifest.json", manifest_bytes)):
                    owner.checkpoint()
                    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_STORED
                    bundle.writestr(info, body)
            owner.checkpoint()
            result_bytes = _public_encoded({
                "scope": SCOPE, "files": 1, "entries": 2,
                "public_bytes": len(public_bytes), "archive_bytes": owner.high,
                "excluded_fields": redacted[0],
            }, MAX_MANIFEST_BYTES)
            gates.append((result_bytes, MAX_MANIFEST_BYTES))
            owner.update("公共设置备份已生成，可在任务结果下载", 1.0)
            owner.checkpoint()
            native.close()
            receipt = owner.receipts.get(archive)
            if (owner.failed or not native.closed
                    or owner.published.get(archive) != owner.high
                    or not 0 < owner.high <= MAX_ZIP_BYTES
                    or len(owner.mirror) != owner.high
                    or type(receipt) is not RecordingReceipt
                    or receipt.size != owner.high
                    or receipt.sha256 != hashlib.sha256(owner.mirror).digest()):
                owner.reject()
            owner.checkpoint()
        owner.checkpoint()
        publication_check()
        task.add_native_file(archive, receipt)
        owner.checkpoint()
        publication_check()
        owner.checkpoint()
        return json.loads(result_bytes)
    except PublicBackupCancelled:
        owner.failed = True
        pending_error = True
        raise
    except Exception:
        owner.failed = True
        pending_error = True
        raise PublicBackupError() from None
    finally:
        if native is not None and not native.closed:
            owner.failed = True
            # The native owner discards only its registered temporary. If
            # discard/close fails, propagate a fixed refusal and register no file.
            try:
                native.close()
            except PublicBackupError:
                # An owner already refusing work still lets NativeExportFile
                # run its registered-handle cleanup in close's finally block.
                if not pending_error:
                    raise PublicBackupError() from None
            except Exception:
                raise PublicBackupError() from None
