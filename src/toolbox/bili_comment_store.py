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
import base64
import copy
import hashlib
import json
import math
import re
from urllib.parse import urlsplit

from . import config_manager
from .media_file_guard import locked_directory
from .recording_file_store import recording_directory
from .sidecar_merge import _decode_bounded

MAX_BYTES = 5 * 1024**2
STATES = {"sending", "uncertain", "failed", "sent", "pinning", "pin_uncertain", "pin_failed", "pinned"}
_NEXT = {
    "sending": {"uncertain", "failed", "sent"},
    "uncertain": {"uncertain"},
    "failed": {"sending"},
    "sent": {"pinning", "pinned"},
    "pinning": {"pinning", "pin_uncertain", "pin_failed", "pinned"},
    "pin_uncertain": {"pinning", "pinned"},
    "pin_failed": {"pinning", "pinned"},
    "pinned": {"pinning", "pinned"},
}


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


def _valid_text(value, maximum):
    return (type(value) is str and 0 < len(value) <= maximum and bool(value.strip())
            and not any((ord(c) < 32 and c not in "\n\t") or 127 <= ord(c) <= 159
                        or 0xD800 <= ord(c) <= 0xDFFF for c in value))


def validate_picture_metadata(value):
    """Pure allowlist shared by journal validation and the HTTP form boundary."""
    if type(value) is not dict or set(value) != {"img_src", "img_width", "img_height", "img_size"}:
        raise ValueError
    source = value["img_src"]
    if type(source) is not str or len(source) > 2048 or any(ord(c) <= 32 for c in source):
        raise ValueError
    parsed = urlsplit(source)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port is not None
            or parsed.query or parsed.fragment or "\\" in source
            or not re.fullmatch(r"[a-z0-9.-]+\.(?:hdslb|biliimg)\.com", host)
            or not parsed.path.startswith("/bfs/") or ".." in parsed.path.split("/")):
        raise ValueError
    width, height, size = (value[key] for key in ("img_width", "img_height", "img_size"))
    if (type(width) is not int or type(height) is not int or not 0 < width <= 8192
            or not 0 < height <= 8192 or width * height > 16_000_000
            or type(size) not in (int, float) or not 0 < size <= 4096 or not math.isfinite(size)):
        raise ValueError


def _validate_template(document):
    if (type(document) is not dict or set(document) != {"schema", "message", "image"}
            or type(document["schema"]) is not int or document["schema"] != 1
            or not _valid_text(document["message"], 1000)):
        raise CommentStoreError()
    encoded = document["image"]
    if encoded is not None:
        try:
            if type(encoded) is not str or not 0 < len(encoded) <= 3 * 1024**2:
                raise ValueError
            png = base64.b64decode(encoded, validate=True)
            if not 0 < len(png) <= 2 * 1024**2 or not png.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError
        except Exception:
            raise CommentStoreError() from None
    return document


def _validate_journal(document):
    if (type(document) is not dict or set(document) != {"schema", "records"}
            or type(document["schema"]) is not int or document["schema"] != 1
            or type(document["records"]) is not dict or len(document["records"]) > 5000):
        raise CommentStoreError()
    for key, row in document["records"].items():
        if (type(row) is not dict or set(row) != {"mid", "aid", "digest", "state", "rpid", "picture", "updated"}
                or key != dedup_key(row["mid"], row["aid"])
                or type(row["digest"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", row["digest"])
                or type(row["state"]) is not str or row["state"] not in STATES
                or type(row["rpid"]) is not int or not 0 <= row["rpid"] < 2**63
                or not _valid_text(row["updated"], 64)
                or bool(row["rpid"]) != (row["state"] in {"sent", "pinning", "pin_uncertain", "pin_failed", "pinned"})):
            raise CommentStoreError()
        if row["picture"] is not None:
            try:
                validate_picture_metadata(row["picture"])
            except (ValueError, TypeError, OverflowError):
                raise CommentStoreError() from None
    return document


def _validate_transition(previous, current):
    if previous is None:
        if current["state"] != "sending":
            raise CommentStoreError()
        return
    if previous == current:
        return
    if (current["state"] not in _NEXT[previous["state"]]
            or previous["rpid"] and previous["rpid"] != current["rpid"]
            or previous["state"] != "failed" and any(
                previous[key] != current[key] for key in ("digest", "picture"))):
        raise CommentStoreError()


class CommentStore:
    def __init__(self):
        self.root = config_manager.get_config_dir_readonly() / "bili_comment"

    @contextmanager
    def session(self, *, write=False):
        try:
            with locked_directory(str(self.root), create=write) as guard:
                with recording_directory(guard.path, write=write) as owner:
                    names = owner.names(10000)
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
            return _validate_journal(result) if name == "journal.json" else _validate_template(result)
        except Exception:
            raise CommentStoreError() from None

    def write(self, name, value):
        if not self.writable or name not in {"template.json", "journal.json"}:
            raise CommentStoreError()
        value = copy.deepcopy(value)
        (_validate_journal if name == "journal.json" else _validate_template)(value)
        before = self.owner.snapshot(name, missing_ok=True)
        # Validate old AND new data before publishing; direct owner API calls must
        # not reset a durable fence or bypass the record() state machine.
        old = self.read(name) if before is not None else None
        if before is None and any(item.startswith(name + ".fmjj-recovery-") for item in self.names):
            raise CommentStoreError()
        if name == "journal.json":
            previous = old["records"] if old is not None else {}
            if not previous.keys() <= value["records"].keys():
                raise CommentStoreError()
            for key, row in value["records"].items():
                _validate_transition(previous.get(key), row)
        self.owner.backup_replace(name, _encode(value), before)
        if name not in self.names:
            self.names.append(name)
        if name == "journal.json":
            self._journal = value

    def journal(self):
        if self._journal is None:
            document = self.read("journal.json")
            self._journal = _validate_journal(document if document is not None else {"schema": 1, "records": {}})
        return copy.deepcopy(self._journal)

    def get(self, mid, aid):
        return self.journal()["records"].get(dedup_key(mid, aid))

    def record(self, mid, aid, digest, state, *, rpid=0, picture=None):
        document = self.journal()
        key = dedup_key(mid, aid)
        row = {"mid": mid, "aid": aid, "digest": digest, "state": state, "rpid": rpid,
               "picture": copy.deepcopy(picture), "updated": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        updated = {"schema": 1, "records": {**document["records"], key: row}}
        _validate_journal(updated)
        _validate_transition(document["records"].get(key), row)
        self.write("journal.json", updated)
        return copy.deepcopy(row)
