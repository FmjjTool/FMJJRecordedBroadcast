"""Account-bound immutable capture generations and cooperative current CAS.

This module owns only the generation envelope (schema 1). Artifact owners still
validate their canonical SQLite/JSON schemas and must close/flush a consistent
artifact before copying it here. Copying an active SQLite file is not a snapshot.

All payloads, manifests and pointer temporaries are reserved against the complete
physical data root before staging. Failed candidates and old generations remain;
there is no recovery promotion, deletion or GC. Locks coordinate participating
writers. Path checks and read-only SQLite URIs are not hostile-filesystem native
handle pinning or an OS disk quota. fsync/replace do not promise power-loss safety.

Production admission requires the current real JobIdentityScope and its sealed
server-principal proof. There is deliberately no account/root/proof override or
test-contract registration API. Missing production principal contracts fail shut.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import stat
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from functools import wraps
from pathlib import Path, PurePosixPath

from . import resource_guard

SCHEMA_VERSION = 1
MAX_FILES = 1024
_BODY_MAX_FILES = 2016
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_POINTER_BYTES = 2048
MAX_READ_BYTES = 32 * 1024 * 1024
CONTROL_BYTES = 64 * 1024
MAX_PAYLOAD_BYTES = (resource_guard.MAX_RESOURCE_BYTES - MAX_MANIFEST_BYTES
                     - MAX_POINTER_BYTES - CONTROL_BYTES)
READ_CHUNK = 64 * 1024
VALIDATION_SECONDS = 60.0
SOURCES = frozenset({"body", "tables", "revisions", "members", "metrics"})
_SEAL = object()
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_UUID = re.compile(r"[0-9a-f]{32}\Z")
_ACCOUNT = re.compile(r"account-[0-9a-f]{64}\Z")
_DEVICES = frozenset({"con", "prn", "aux", "nul", "clock$", "conin$", "conout$",
                      *("com" + str(n) for n in range(1, 10)),
                      *("lpt" + str(n) for n in range(1, 10)),
                      *(prefix + digit for prefix in ("com", "lpt")
                        for digit in ("¹", "²", "³"))})
_MAX_SEQUENCE = (1 << 63) - 1


class GenerationError(ValueError):
    """Invalid, incomplete or unsupported generation; never use a fallback."""


class StaleGenerationError(GenerationError):
    """Another cooperating candidate changed current after this one began."""


def _error():
    return GenerationError("采集代文件不完整或校验失败")


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _name(value):
    if (type(value) is not str or not 1 <= len(value) <= 240
            or value != unicodedata.normalize("NFC", value)
            or any(ord(ch) < 32 or ord(ch) == 127 or ch in '\\<>:"|?*'
                   for ch in value)):
        raise _error()
    parts = value.split("/")
    if (not 1 <= len(parts) <= 8 or any(
            not part or len(part) > 80 or part in (".", "..")
            or part.endswith((".", " "))
            or part.split(".", 1)[0].rstrip(" .").casefold() in _DEVICES
            for part in parts) or parts[0].casefold() == "manifest.json"):
        raise _error()
    return value


def _names(values, source):
    if type(source) is not str or source not in SOURCES:
        raise _error()
    maximum = _BODY_MAX_FILES if source == "body" else MAX_FILES
    if type(values) not in (tuple, list) or not 1 <= len(values) <= maximum:
        raise _error()
    result = tuple(sorted(_name(value) for value in values))
    folded = [value.casefold() for value in result]
    if len(set(folded)) != len(folded):
        raise _error()
    directories = {}
    files = set(folded)
    for value in result:
        parts = value.split("/")
        for count in range(1, len(parts)):
            parent = "/".join(parts[:count])
            key = parent.casefold()
            if key in files or key in directories and directories[key] != parent:
                raise _error()
            directories[key] = parent
    return result


def _inputs(doc_key, source):
    from .storage_guard import validate_capture_key
    validate_capture_key(doc_key)
    if type(source) is not str or source not in SOURCES:
        raise _error()


def _root():
    from toolbox.config_manager import EXPORT_CATEGORIES, get_export_dir_readonly
    path = Path(get_export_dir_readonly()) / EXPORT_CATEGORIES["tcdoc"]
    if ".." in path.parts or str(path).startswith(("\\\\", "//")):
        raise _error()
    return resource_guard._check_path(path, directory=True)


class StorageContext:
    """A fixed current scope/principal/root, constructed by storage_context()."""

    __slots__ = ("_seal", "_scope", "_account", "_root")

    def __init__(self, seal, scope, account, root):
        if seal is not _SEAL:
            raise _error()
        object.__setattr__(self, "_seal", seal)
        object.__setattr__(self, "_scope", scope)
        object.__setattr__(self, "_account", account)
        object.__setattr__(self, "_root", root)

    def __setattr__(self, name, value):
        raise AttributeError("采集存储上下文不可修改")

    def __repr__(self):
        return "StorageContext(<protected>)"

    def check(self):
        from . import http_api
        if (self._seal is not _SEAL or type(self._scope) is not http_api.JobIdentityScope
                or http_api._JOB_IDENTITY.get() is not self._scope):
            raise _error()
        account = self._scope.require_principal()
        if (type(account) is not str or _ACCOUNT.fullmatch(account) is None
                or not hmac.compare_digest(account, self._account)
                or _root() != self._root):
            raise _error()


def storage_context() -> StorageContext:
    """Require the active real scope's principal before any filesystem write."""
    from . import http_api
    scope = http_api._JOB_IDENTITY.get()
    if type(scope) is not http_api.JobIdentityScope:
        raise _error()
    account = scope.require_principal()
    if type(account) is not str or _ACCOUNT.fullmatch(account) is None:
        raise _error()
    context = StorageContext(_SEAL, scope, account, _root())
    context.check()
    return context


def _context(context):
    if type(context) is not StorageContext or context._seal is not _SEAL:
        raise _error()
    context.check()
    return context


def _owner(context, doc_key, source):
    digest = hashlib.sha256(doc_key.encode("ascii")).hexdigest()
    path = (context._root / "accounts" / context._account
            / "generations" / digest / source)
    return resource_guard._check_path(path, directory=True)


def _encode(value, maximum):
    data = json.dumps(value, ensure_ascii=True, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("ascii")
    if len(data) > maximum:
        raise _error()
    return data


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise _error()
        result[key] = value
    return result


def _json(data):
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=lambda value: (_ for _ in ()).throw(_error()))
    except (ValueError, UnicodeError, RecursionError):
        raise _error() from None


def _stat(path, *, directory=False):
    resource_guard._check_path(path, directory=directory)
    info = path.lstat()
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise _error()
    elif not resource_guard._regular(info):
        raise _error()
    return info


def _fingerprint(info):
    # On Windows, immediately opened handles and lstat can expose different
    # ctime values for the same freshly closed file. Compare common metadata;
    # payload/manifest integrity is independently verified by size and SHA-256.
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink)


def _read(path, maximum, check, *, keep=True):
    """Read a bounded regular file, checking identity and metadata in chunks."""
    check()
    try:
        before = _stat(path)
        if not 0 <= before.st_size <= maximum:
            raise _error()
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                     | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (not resource_guard._regular(opened)
                    or _fingerprint(opened) != _fingerprint(before)):
                raise _error()
            pieces = []
            size = 0
            digest = hashlib.sha256()
            while True:
                check()
                part = stream.read(min(READ_CHUNK, maximum - size + 1))
                if not part:
                    break
                size += len(part)
                if size > maximum or size > before.st_size:
                    raise _error()
                digest.update(part)
                if keep:
                    pieces.append(part)
            after = os.fstat(stream.fileno())
        if (size != before.st_size or _fingerprint(after) != _fingerprint(before)
                or _fingerprint(_stat(path)) != _fingerprint(before)):
            raise _error()
        check()
        return (b"".join(pieces) if keep else None), size, digest.hexdigest()
    except OSError:
        raise _error() from None


def _stamp(value):
    keys = {"sequence", "generation", "manifest_sha256"}
    if (type(value) is not dict or set(value) != keys
            or not _integer(value["sequence"], 1, _MAX_SEQUENCE)
            or type(value["generation"]) is not str
            or _UUID.fullmatch(value["generation"]) is None
            or type(value["manifest_sha256"]) is not str
            or _HEX.fullmatch(value["manifest_sha256"]) is None):
        raise _error()
    return {key: value[key] for key in sorted(keys)}


def _pointer(value, context, doc_key, source):
    if (type(value) is not dict or set(value) != {"schema_version", "account",
            "doc_key", "source", "sequence", "generation", "manifest_sha256"}
            or type(value["schema_version"]) is not int
            or value["schema_version"] != SCHEMA_VERSION
            or value["account"] != context._account
            or value["doc_key"] != doc_key or value["source"] != source):
        raise _error()
    return _stamp({key: value[key] for key in ("sequence", "generation", "manifest_sha256")})


def _manifest(value, context, doc_key, source, stamp):
    if (type(value) is not dict or set(value) != {"schema_version", "account",
            "doc_key", "source", "sequence", "generation", "previous",
            "payload_bytes", "files"}
            or type(value["schema_version"]) is not int
            or value["schema_version"] != SCHEMA_VERSION
            or value["account"] != context._account
            or value["doc_key"] != doc_key or value["source"] != source
            or type(value["sequence"]) is not int
            or value["sequence"] != stamp["sequence"]
            or value["generation"] != stamp["generation"]
            or not _integer(value["payload_bytes"], 0, MAX_PAYLOAD_BYTES)
            or type(value["files"]) is not dict):
        raise _error()
    names = _names(list(value["files"]), source)
    previous = value["previous"]
    if stamp["sequence"] == 1:
        if previous is not None:
            raise _error()
    elif _stamp(previous)["sequence"] != stamp["sequence"] - 1:
        raise _error()
    size = 0
    for name in names:
        item = value["files"][name]
        if (type(item) is not dict or set(item) != {"size", "sha256"}
                or not _integer(item["size"], 0, MAX_PAYLOAD_BYTES)
                or type(item["sha256"]) is not str
                or _HEX.fullmatch(item["sha256"]) is None):
            raise _error()
        size += item["size"]
    if size != value["payload_bytes"] or size > MAX_PAYLOAD_BYTES:
        raise _error()
    return value


def _tree(path, names, check, *, manifest):
    expected_files = set(names) | ({"manifest.json"} if manifest else set())
    expected_dirs = set()
    for name in names:
        parts = name.split("/")
        expected_dirs.update("/".join(parts[:n]) for n in range(1, len(parts)))
    actual_files, actual_dirs = set(), set()
    pending = [(path, "")]
    count = 0
    try:
        while pending:
            check()
            folder, prefix = pending.pop()
            _stat(folder, directory=True)
            with os.scandir(folder) as entries:
                for entry in entries:
                    check()
                    count += 1
                    if count > len(expected_files) + len(expected_dirs):
                        raise _error()
                    name = prefix + entry.name
                    info = Path(entry.path).lstat()
                    if stat.S_ISDIR(info.st_mode):
                        if name not in expected_dirs:
                            raise _error()
                        _stat(Path(entry.path), directory=True)
                        actual_dirs.add(name)
                        pending.append((Path(entry.path), name + "/"))
                    elif resource_guard._regular(info):
                        if name not in expected_files:
                            raise _error()
                        _stat(Path(entry.path))
                        actual_files.add(name)
                    else:
                        raise _error()
    except OSError:
        raise _error() from None
    if actual_files != expected_files or actual_dirs != expected_dirs:
        raise _error()


def _validate(context, doc_key, source, stamp, path):
    deadline = time.monotonic() + VALIDATION_SECONDS

    def check():
        context.check()
        if time.monotonic() >= deadline:
            raise _error()

    raw, _, digest = _read(path / "manifest.json", MAX_MANIFEST_BYTES, check)
    if not hmac.compare_digest(digest, stamp["manifest_sha256"]):
        raise _error()
    value = _manifest(_json(raw), context, doc_key, source, stamp)
    _tree(path, value["files"], check, manifest=True)
    for name, item in value["files"].items():
        _, size, digest = _read(path / PurePosixPath(name), item["size"], check, keep=False)
        if size != item["size"] or not hmac.compare_digest(digest, item["sha256"]):
            raise _error()
    check()
    return value


def _current(context, doc_key, source, owner):
    context.check()
    pointer = owner / "current.json"
    resource_guard._check_path(pointer)
    if not pointer.exists():
        return None, None
    raw, _, _ = _read(pointer, MAX_POINTER_BYTES, context.check)
    stamp = _pointer(_json(raw), context, doc_key, source)
    value = _validate(context, doc_key, source, stamp,
                      owner / "generations" / stamp["generation"])
    return stamp, value


class GenerationView:
    """A fixed validated generation; never follows a subsequent current."""

    __slots__ = ("_seal", "_context", "_doc_key", "_source", "_stamp_json",
                 "_path", "_names")

    def __init__(self, seal, context, doc_key, source, stamp, names, path):
        if seal is not _SEAL:
            raise _error()
        for key, value in (("_seal", seal), ("_context", context),
                           ("_doc_key", doc_key), ("_source", source),
                           ("_stamp_json", _encode(stamp, MAX_POINTER_BYTES)),
                           ("_path", path), ("_names", _names(list(names), source))):
            object.__setattr__(self, key, value)

    def __setattr__(self, name, value):
        raise AttributeError("采集代视图不可修改")

    def __repr__(self):
        return "GenerationView(<protected>)"

    @property
    def generation(self):
        return _json(self._stamp_json)["generation"]

    @property
    def sequence(self):
        return _json(self._stamp_json)["sequence"]

    @property
    def files(self):
        return self._names

    def check(self):
        _context(self._context)
        if self._seal is not _SEAL:
            raise _error()
        return _validate(self._context, self._doc_key, self._source,
                         _json(self._stamp_json), self._path)

    def read_bytes(self, name, *, max_bytes=16 * 1024 * 1024):
        """Read one declared file after complete fixed-generation validation."""
        name = _name(name)
        if name not in self._names or not _integer(max_bytes, 0, MAX_READ_BYTES):
            raise _error()
        value = self.check()
        item = value["files"][name]
        if item["size"] > max_bytes:
            raise _error()
        raw, size, digest = _read(self._path / PurePosixPath(name), max_bytes,
                                  self._context.check)
        if size != item["size"] or not hmac.compare_digest(digest, item["sha256"]):
            raise _error()
        return raw

    def sqlite_uri(self, name):
        """Read-only, immutable URI bridge, for owner-validated SQLite only.

        Owners use sqlite3.connect(uri, uri=True), their canonical schema guard,
        short-lived read connections and context checks around their operation.
        This does not pin a hostile filesystem or monitor an external reader.
        """
        name = _name(name)
        if name not in self._names:
            raise _error()
        self.check()
        return (self._path / PurePosixPath(name)).as_uri() + "?mode=ro&immutable=1"


def open_current(context, doc_key, source) -> GenerationView | None:
    """Open exactly current, or None; incomplete/orphan candidates are ignored."""
    context = _context(context)
    _inputs(doc_key, source)
    owner = _owner(context, doc_key, source)
    stamp, value = _current(context, doc_key, source, owner)
    if stamp is None:
        return None
    return GenerationView(_SEAL, context, doc_key, source, stamp, value["files"],
                          owner / "generations" / stamp["generation"])


def _mkdir(path):
    resource_guard._check_path(path, directory=True)
    path.mkdir(parents=True, exist_ok=True)
    resource_guard._check_path(path, directory=True)


def _exclusive(path, data, check):
    """Owned exclusive output; failures retain the partial artifact."""
    check()
    resource_guard._check_path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, "wb") as output:
            if not resource_guard._regular(os.fstat(output.fileno())):
                raise _error()
            digest = hashlib.sha256()
            for start in range(0, len(data), READ_CHUNK):
                check()
                part = data[start:start + READ_CHUNK]
                output.write(part)
                digest.update(part)
            output.flush()
            os.fsync(output.fileno())
        check()
        return digest.hexdigest()
    except OSError:
        raise _error() from None


def _serialized(function):
    @wraps(function)
    def guarded(self, *args, **kwargs):
        while not self._operation.acquire(timeout=0.05):
            _context(self._context)
        try:
            return function(self, *args, **kwargs)
        finally:
            self._operation.release()
    return guarded


class Candidate:
    """Bounded private stage. Use only within begin(); publish at most once."""

    def __init__(self, seal, context, doc_key, source, names, maximum, owner, expected, base):
        if seal is not _SEAL:
            raise _error()
        self._context, self._doc_key, self._source = context, doc_key, source
        self._names, self._maximum, self._owner = names, maximum, owner
        self._expected, self._generation = expected, uuid.uuid4().hex
        self._base_view = (None if expected is None else GenerationView(
            _SEAL, context, doc_key, source, expected, base["files"],
            owner / "generations" / expected["generation"]))
        self._operation = threading.RLock()
        self._stage = owner / (".stage-" + self._generation)
        self._written, self._records, self._size = set(), {}, 0
        self._active, self._published, self._failure = True, False, None
        with context._scope.effect():
            self._check()
            _mkdir(owner / "generations")
            resource_guard._check_path(self._stage, directory=True)
            self._stage.mkdir(exist_ok=False)
            self._check()

    def __repr__(self):
        return "Candidate(<protected>)"

    @property
    def base_view(self) -> GenerationView | None:
        """The immutable baseline captured by this candidate's exact CAS read.

        Owner preparation must consume this view after begin, never a separate
        open_current call followed by a later begin. The view does not follow
        current if another candidate publishes while preparation is running.
        """
        _context(self._context)
        return self._base_view

    def _check(self):
        _context(self._context)
        if not self._active or self._published or self._failure is not None:
            raise _error()

    def _target(self, name):
        self._check()
        name = _name(name)
        if name not in self._names or name in self._written:
            raise _error()
        target = self._stage / PurePosixPath(name)
        resource_guard._check_path(target)
        return name, target

    @_serialized
    def write_bytes(self, name, data):
        """Write a declared bytes payload exclusively, bounded before creation."""
        try:
            name, target = self._target(name)
            if type(data) is not bytes or len(data) > self._maximum - self._size:
                raise _error()
            with self._context._scope.effect():
                self._check()
                _mkdir(target.parent)
                digest = _exclusive(target, data, self._check)
                self._written.add(name)
                self._records[name] = {"size": len(data), "sha256": digest}
                self._size += len(data)
        except BaseException as exc:
            self._failure = exc
            raise

    @_serialized
    def copy_file(self, name, stream):
        """Copy an already consistent, closed/flushed owner's read-only file.

        The caller owns stream and keeps it at offset zero. An active SQLite DB
        (including a DB with live WAL) is forbidden: copying does not snapshot it.
        The engine checks stable regular-file metadata, exact size and EOF only.
        """
        try:
            name, target = self._target(name)
            if (type(stream) not in (io.BufferedReader, io.FileIO)
                    or stream.closed or stream.writable() or not stream.readable()
                    or stream.tell() != 0):
                raise _error()
            before = os.fstat(stream.fileno())
            if (not resource_guard._regular(before)
                    or before.st_size > self._maximum - self._size):
                raise _error()
            with self._context._scope.effect():
                self._check()
                _mkdir(target.parent)
                resource_guard._check_path(target)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                flags |= getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(target, flags, 0o600)
                with os.fdopen(fd, "wb") as output:
                    if not resource_guard._regular(os.fstat(output.fileno())):
                        raise _error()
                    size = 0
                    digest = hashlib.sha256()
                    while True:
                        self._check()
                        part = stream.read(min(READ_CHUNK, before.st_size - size + 1))
                        if not part:
                            break
                        if type(part) is not bytes or len(part) > before.st_size - size:
                            raise _error()
                        output.write(part)
                        digest.update(part)
                        size += len(part)
                    output.flush()
                    os.fsync(output.fileno())
                if (size != before.st_size
                        or _fingerprint(os.fstat(stream.fileno())) != _fingerprint(before)):
                    raise _error()
                self._check()
                self._written.add(name)
                self._records[name] = {"size": size, "sha256": digest.hexdigest()}
                self._size += size
        except BaseException as exc:
            self._failure = exc
            if isinstance(exc, OSError):
                raise _error() from None
            raise

    @_serialized
    def publish(self) -> GenerationView:
        """Seal then atomically compare-and-swap current under a process lock.

        After current replace the generation is published; a later identity or
        cancellation failure can still raise, and never rolls current backwards.
        """
        try:
            self._check()
            if self._written != set(self._names):
                raise _error()
            sequence = 1 if self._expected is None else self._expected["sequence"] + 1
            if sequence > _MAX_SEQUENCE:
                raise _error()
            _tree(self._stage, self._names, self._check, manifest=False)
            files = {}
            for name in self._names:
                _, size, digest = _read(self._stage / PurePosixPath(name),
                                        self._maximum, self._check, keep=False)
                files[name] = {"size": size, "sha256": digest}
                if files[name] != self._records.get(name):
                    raise _error()
            if (sum(item["size"] for item in files.values()) != self._size
                    or self._size > self._maximum):
                raise _error()
            value = {"schema_version": SCHEMA_VERSION, "account": self._context._account,
                     "doc_key": self._doc_key, "source": self._source,
                     "sequence": sequence, "generation": self._generation,
                     "previous": self._expected, "payload_bytes": self._size, "files": files}
            raw = _encode(value, MAX_MANIFEST_BYTES)
            stamp = {"sequence": sequence, "generation": self._generation,
                     "manifest_sha256": hashlib.sha256(raw).hexdigest()}
            with self._context._scope.effect():
                _exclusive(self._stage / "manifest.json", raw, self._check)
            _validate(self._context, self._doc_key, self._source, stamp, self._stage)
            with resource_guard._gate(self._context._root, self._check):
                with self._context._scope.effect():
                    self._check()
                    current, _ = _current(self._context, self._doc_key, self._source, self._owner)
                    if current != self._expected:
                        raise StaleGenerationError("已有较新采集代，本次候选未发布")
                    final = self._owner / "generations" / self._generation
                    resource_guard._check_path(final, directory=True)
                    if final.exists():
                        raise _error()
                    os.rename(self._stage, final)
                    _validate(self._context, self._doc_key, self._source, stamp, final)
                    pointer = {"schema_version": SCHEMA_VERSION,
                               "account": self._context._account, "doc_key": self._doc_key,
                               "source": self._source, **stamp}
                    temporary = self._owner / (".current-" + self._generation + ".tmp")
                    _exclusive(temporary, _encode(pointer, MAX_POINTER_BYTES), self._check)
                    self._check()
                    resource_guard._check_path(self._owner / "current.json")
                    os.replace(temporary, self._owner / "current.json")
                    self._published = True
                    view = GenerationView(_SEAL, self._context, self._doc_key, self._source,
                                          stamp, files, final)
            return view
        except BaseException as exc:
            self._failure = exc
            if isinstance(exc, OSError):
                raise _error() from None
            raise


@contextmanager
def begin(context, doc_key, source, *, files, max_bytes):
    """Reserve full additional peak, create a private stage and capture CAS.

    Explicit max_bytes covers all payloads together; overhead is added, never
    deducted from another account's usage. Exiting without publish retains stage.
    No context, account, namespace or current override is accepted.
    Owners must not wrap engine calls in an outer identity effect/manager lock;
    the engine admits its own effects and uses resource-gate -> identity order.
    """
    context = _context(context)
    _inputs(doc_key, source)
    names = _names(files, source)
    if not _integer(max_bytes, 0, MAX_PAYLOAD_BYTES):
        raise _error()
    owner = _owner(context, doc_key, source)
    expected, base = _current(context, doc_key, source, owner)
    peak = max_bytes + MAX_MANIFEST_BYTES + MAX_POINTER_BYTES + CONTROL_BYTES
    reservation = resource_guard.reserve(peak, root=context._root, check=context.check)
    candidate = None
    primary = None
    entered = False
    try:
        # Resource gates acquire the manager identity lock during checkpoints.
        # Never wait for that gate while holding an identity effect lease. Only
        # quota control metadata can be created here; account staging below is
        # admitted separately under the unchanged original scope's effect.
        reservation.__enter__()
        entered = True
        candidate = Candidate(_SEAL, context, doc_key, source, names, max_bytes, owner,
                              expected, base)
        yield candidate
    except BaseException as exc:
        primary = exc
        raise
    finally:
        if candidate is not None:
            with candidate._operation:
                candidate._active = False
        if entered:
            try:
                reservation.__exit__(None if primary is None else type(primary), primary,
                                     None if primary is None else primary.__traceback__)
            except BaseException:
                if primary is not None:
                    raise primary from None
                raise
