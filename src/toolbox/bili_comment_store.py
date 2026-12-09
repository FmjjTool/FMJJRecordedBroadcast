"""Sole writer of config/bili_comment/{template,journal}.json, schema 1.

Primary data (not a cache): user template + per-account/video publication fence.
Readers use the L3 comment service only. No credentials, source paths or remote
responses are persisted. Dedup scope is account MID + video AID, NOT the text;
editing a template cannot release a publication fence. No automatic pruning or
migration. Unknown schema/corrupt/missing-with-recovery data fails closed.
Native no-follow handles + lifetime writer lock serialize each batch. Publication
uses the shared recoverable backup-then-publish protocol (NOT atomic replace);
old recovery copies remain for manual recovery, never silently deleted here.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import re

from . import config_manager
from .media_file_guard import locked_directory
from .recording_file_store import recording_directory
from .sidecar_merge import _decode_bounded

MAX_BYTES = 5 * 1024**2
STATES = {"sending", "uncertain", "failed", "sent", "pinning", "pin_uncertain", "pin_failed", "pinned"}


class CommentStoreError(ValueError):
    def __init__(self):
        super().__init__("评论记录无法安全读写，任务已停止；请保留记录并核对，不能直接重发")


def dedup_key(mid, aid):
    if any(type(value) is not int or not 0 < value < 2**63 for value in (mid, aid)):
        raise CommentStoreError()
    return hashlib.sha256(f"bili-comment-v1:{mid}:{aid}".encode("ascii")).hexdigest()


def _encode(value):
    try:
        data = (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(data) > MAX_BYTES:
            raise ValueError
        return data
    except Exception:
        raise CommentStoreError() from None


def _validate_journal(document):
    if (type(document) is not dict or set(document) != {"schema", "records"}
            or type(document["schema"]) is not int or document["schema"] != 1
            or type(document["records"]) is not dict or len(document["records"]) > 5000):
        raise CommentStoreError()
    for key, row in document["records"].items():
        if (type(row) is not dict or set(row) != {"mid", "aid", "digest", "state", "rpid", "picture", "updated"}
                or key != dedup_key(row["mid"], row["aid"])
                or type(row["digest"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", row["digest"])
                or row["state"] not in STATES or type(row["rpid"]) is not int or not 0 <= row["rpid"] < 2**63
                or type(row["updated"]) is not str or len(row["updated"]) > 64
                or row["picture"] is not None and type(row["picture"]) is not dict
                or row["state"] in {"sent", "pinning", "pin_uncertain", "pin_failed", "pinned"} and not row["rpid"]):
            raise CommentStoreError()
    return document


class CommentStore:
    def __init__(self):
        self.root = config_manager.get_config_dir_readonly() / "bili_comment"

    @contextmanager
    def session(self, *, write=False):
        try:
            with locked_directory(str(self.root), create=write) as guard:
                with recording_directory(guard.path, write=write) as owner:
                    names = owner.names(24000)
                    if any(name.startswith(".fmjj-recording-stage-") for name in names):
                        raise CommentStoreError()
                    yield StoreSession(owner, names, write)
        except FileNotFoundError:
            if write:
                raise CommentStoreError() from None
            raise
        except CommentStoreError:
            raise
        except Exception:
            raise CommentStoreError() from None

    def template(self):
        try:
            with self.session() as session:
                return session.read("template.json")
        except FileNotFoundError:
            return None

    def save_template(self, value):
        with self.session(write=True) as session:
            session.write("template.json", value)


class StoreSession:
    def __init__(self, owner, names, write):
        self.owner, self.names, self.writable = owner, names, write
        self._journal = None

    def read(self, name):
        if name not in {"template.json", "journal.json"}:
            raise CommentStoreError()
        snapshot = self.owner.snapshot(name, missing_ok=True)
        if snapshot is None:
            if any(item.startswith(name + ".fmjj-recovery-") for item in self.names):
                raise CommentStoreError()
            return None
        try:
            result = _decode_bounded(self.owner.read(name, MAX_BYTES))
            if type(result) is not dict or type(result.get("schema")) is not int or result["schema"] != 1:
                raise ValueError
            return result
        except Exception:
            raise CommentStoreError() from None

    def write(self, name, value):
        if not self.writable or name not in {"template.json", "journal.json"}:
            raise CommentStoreError()
        before = self.owner.snapshot(name, missing_ok=True)
        # Validate any existing document BEFORE moving it to a recovery name.
        if before is not None:
            old = self.read(name)
            if name == "journal.json":
                _validate_journal(old)
        elif any(item.startswith(name + ".fmjj-recovery-") for item in self.names):
            raise CommentStoreError()
        self.owner.backup_replace(name, _encode(value), before)
        if name not in self.names:
            self.names.append(name)

    def journal(self):
        if self._journal is None:
            document = self.read("journal.json")
            self._journal = _validate_journal(document if document is not None else {"schema": 1, "records": {}})
        return self._journal

    def get(self, mid, aid):
        return self.journal()["records"].get(dedup_key(mid, aid))

    def record(self, mid, aid, digest, state, *, rpid=0, picture=None):
        document = self.journal()
        key = dedup_key(mid, aid)
        previous = document["records"].get(key)
        if (state not in STATES or previous is not None
                and (previous["state"] not in {"failed"} and state == "sending"
                     or previous["rpid"] and previous["rpid"] != rpid
                     or previous["state"] != "failed" and previous["digest"] != digest)):
            raise CommentStoreError()
        row = {"mid": mid, "aid": aid, "digest": digest, "state": state, "rpid": rpid,
               "picture": picture, "updated": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        updated = {"schema": 1, "records": {**document["records"], key: row}}
        _validate_journal(updated)
        self.write("journal.json", updated)
        self._journal = updated
        return row
