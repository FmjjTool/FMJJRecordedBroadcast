"""Bounded schema-1 receipts for snapshot.py's future derived runtime files.

Unique owner: snapshot.py via this helper. Location: owned-runtime-v1 beneath
the checked proxy root, excluded from backup. Four fixed private leases and
append-only journals account for every outstanding reservation across crashes.
No historical runtime/configuration is opened, migrated, adopted or deleted.
Torn records, incomplete bootstrap and unrecorded identities fail closed. The
bounded journals deliberately stop admission when full; no implicit compaction.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
import secrets

from . import snapshot_native as io

NAME = "owned-runtime-v1"
LIMIT = 8 * 1024 * 1024
JOURNAL_LIMIT = 64 * 1024
ZERO = "0" * 64


class LedgerError(RuntimeError):
    pass


class AdmissionError(LedgerError):
    """Validated capacity is exhausted; no reservation was published."""


def _hex(value, size):
    return type(value) is str and re.fullmatch("[0-9a-f]{%d}" % size, value) is not None


def _identity(value):
    return (type(value) is list and len(value) == 3
            and all(type(item) is int and 0 <= item <= 0xffffffff for item in value)
            and (value[1] or value[2]))


def _state(value):
    if type(value) is not dict or type(value.get("phase")) is not str:
        raise LedgerError()
    phase = value["phase"]
    keys = {"phase"}
    if phase != "free":
        keys |= {"generation", "size", "digest"}
        if (not _hex(value.get("generation"), 32) or not _hex(value.get("digest"), 64)
                or type(value.get("size")) is not int or not 0 < value["size"] <= LIMIT):
            raise LedgerError()
    if phase in ("identified", "ready", "retiring"):
        keys.add("identity")
        if not _identity(value.get("identity")):
            raise LedgerError()
    if phase == "retiring":
        keys.add("complete")
        if type(value.get("complete")) is not bool:
            raise LedgerError()
    if phase not in ("free", "reserved", "identified", "ready", "retiring") or set(value) != keys:
        raise LedgerError()
    return value


def _transition(before, after):
    a, b = before["phase"], after["phase"]
    allowed = {"free": {"reserved"}, "reserved": {"identified", "free"},
               "identified": {"ready", "retiring"}, "ready": {"retiring"}, "retiring": {"free"}}
    if b not in allowed[a]:
        raise LedgerError()
    if a != "free" and b != "free":
        if any(after[key] != value for key, value in before.items() if key != "phase"):
            raise LedgerError()
    if b == "retiring" and after["complete"] != (a == "ready"):
        raise LedgerError()


class Store:
    def __init__(self, root, native, *, create=False):
        self.root, self.n, self.path, self.create = root, native, root / NAME, create
        self.pins, self.slots, self.namespace, self.certificate = [], [], None, None
        self.present = False

    def __enter__(self):
        try:
            if self.n.k.GetDriveTypeW(self.root.anchor) != 3:
                raise LedgerError()
            for path in reversed((self.root, *self.root.parents)):
                handle = self.n.open(path, 0x81, 3)
                self.pins.append(handle)
                self.n.info(handle, path, directory=True)
            try:
                self.path.lstat()
            except FileNotFoundError:
                if not self.create:
                    return self
                self._bootstrap()
            else:
                handle = self.n.open(self.path, 0x20089, 3)
                self.pins.append(handle)
                self.n.info(handle, self.path, directory=True)
                self.n.security(handle)
                tag = io.receipt(self.n, handle)
                if set(tag) != {"v", "namespace", "role"} or tag.get("v") != 1 or tag.get("role") != "namespace" or not _hex(tag.get("namespace"), 32):
                    raise LedgerError()
                self.namespace = tag["namespace"]
            self.present = True
            self._load()
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        failed = False
        for handle in reversed(self.pins):
            try:
                self.n.close(handle)
            except BaseException:
                failed = True
        self.pins.clear()
        if failed:
            raise LedgerError() from None

    def tag(self, role, slot=None, generation=None):
        value = {"v": 1, "namespace": self.namespace, "role": role}
        if slot is not None:
            value["slot"] = slot
        if generation is not None:
            value["generation"] = generation
        return value

    def _bootstrap(self):
        self.namespace = secrets.token_hex(16)
        handle = io.create(self.n, self.path, self.tag("namespace"), directory=True, share=3)
        self.pins.append(handle)
        root_identity, _ = self.n.info(handle, self.path, directory=True)
        slots = []
        for index in range(4):
            lease_path, journal_path = self.path / f"slot-{index}.lease", self.path / f"slot-{index}.ledger"
            lease = io.create(self.n, lease_path, self.tag("lease", index), share=0)
            try:
                lease_identity, _ = self.n.info(lease, lease_path)
            finally:
                self.n.close(lease)
            journal = io.create(self.n, journal_path, self.tag("ledger", index))
            try:
                journal_identity, _ = self.n.info(journal, journal_path)
                record = self._record(index, 0, ZERO, {"phase": "free"})
                io.write(self.n, journal, io.encode(record) + b"\n")
            finally:
                self.n.close(journal)
            slots.append({"lease": list(lease_identity), "ledger": list(journal_identity)})
        path = self.path / "certificate"
        handle = io.create(self.n, path, self.tag("certificate"))
        try:
            identity, _ = self.n.info(handle, path)
            value = {"v": 1, "namespace": self.namespace, "root": list(root_identity),
                     "certificate": list(identity), "slots": slots}
            io.write(self.n, handle, io.encode(value))
        finally:
            self.n.close(handle)

    def _control(self, path, tag, identity=None, *, write=False):
        handle = self.n.open(path, 0xc0020000 if write else 0x80020000, 1)
        try:
            actual, size = self.n.info(handle, path)
            self.n.security(handle)
            if (identity is not None and list(actual) != identity) or io.receipt(self.n, handle) != tag:
                raise LedgerError()
            return handle, list(actual), size
        except BaseException:
            self.n.close(handle)
            raise

    def _load(self):
        handle, identity, _ = self._control(self.path / "certificate", self.tag("certificate"))
        try:
            value = io.decode(io.read(self.n, handle, 4096))
        finally:
            self.n.close(handle)
        if (set(value) != {"v", "namespace", "root", "certificate", "slots"}
                or type(value["v"]) is not int or value["v"] != 1
                or value["namespace"] != self.namespace or value["certificate"] != identity
                or not _identity(value["root"])
                or list(self.n.info(self.pins[-1], self.path, directory=True)[0]) != value["root"]
                or type(value["slots"]) is not list or len(value["slots"]) != 4):
            raise LedgerError()
        self.certificate = value
        for index, info in enumerate(value["slots"]):
            if type(info) is not dict or set(info) != {"lease", "ledger"} or not all(_identity(item) for item in info.values()):
                raise LedgerError()
            # READ_CONTROL alone does not conflict with the lifetime share=0
            # lease. Its persistent identity and exact ACL are still checked.
            lease_path = self.path / f"slot-{index}.lease"
            handle = self.n.open(lease_path, 0x20000, 7)
            try:
                if list(self.n.info(handle, lease_path)[0]) != info["lease"]:
                    raise LedgerError()
                self.n.security(handle)
            finally:
                self.n.close(handle)
            self.slots.append(self._journal(index))
        self.inventory()

    def _record(self, slot, sequence, previous, state):
        value = {"v": 1, "namespace": self.namespace, "slot": slot, "sequence": sequence,
                 "previous": previous, "state": _state(state)}
        return {**value, "hash": hashlib.sha256(io.encode(value)).hexdigest()}

    def _journal(self, index):
        path = self.path / f"slot-{index}.ledger"
        handle, _, size = self._control(path, self.tag("ledger", index), self.certificate["slots"][index]["ledger"])
        try:
            data = io.read(self.n, handle, JOURNAL_LIMIT)
        finally:
            self.n.close(handle)
        if not data.endswith(b"\n") or size != len(data):
            raise LedgerError()
        previous, state, record = ZERO, None, None
        for sequence, raw in enumerate(data[:-1].split(b"\n")):
            record = io.decode(raw, 2048)
            if (set(record) != {"v", "namespace", "slot", "sequence", "previous", "state", "hash"}
                    or type(record["v"]) is not int or record["v"] != 1
                    or type(record["slot"]) is not int or record["slot"] != index
                    or type(record["sequence"]) is not int or record["sequence"] != sequence
                    or record["namespace"] != self.namespace or record["previous"] != previous
                    or not _hex(record["hash"], 64)):
                raise LedgerError()
            next_state = _state(record["state"])
            if state is None:
                if next_state != {"phase": "free"}:
                    raise LedgerError()
            else:
                _transition(state, next_state)
            expected = self._record(index, sequence, previous, next_state)
            if record != expected:
                raise LedgerError()
            previous, state = record["hash"], next_state
        if record is None:
            raise LedgerError()
        return {"record": record, "bytes": len(data)}

    def append(self, index, state):
        slot = self.slots[index]
        previous = slot["record"]
        _state(state)
        _transition(previous["state"], state)
        record = self._record(index, previous["sequence"] + 1, previous["hash"], state)
        raw = io.encode(record) + b"\n"
        if len(raw) > 2048 or slot["bytes"] + len(raw) > JOURNAL_LIMIT:
            raise LedgerError()
        path = self.path / f"slot-{index}.ledger"
        handle, _, size = self._control(path, self.tag("ledger", index), self.certificate["slots"][index]["ledger"], write=True)
        try:
            if size != slot["bytes"]:
                raise LedgerError()
            io.write(self.n, handle, raw, append=True)
        finally:
            self.n.close(handle)
        self.slots[index] = {"record": record, "bytes": size + len(raw)}

    def inventory(self):
        expected = {"certificate", *(f"slot-{i}.{kind}" for i in range(4) for kind in ("lease", "ledger"))}
        optional = set()
        count = total = 0
        for slot in self.slots:
            state = slot["record"]["state"]
            if state["phase"] != "free":
                count += 1
                total += state["size"]
                name = state["generation"] + ".yaml"
                if name in optional:
                    raise LedgerError()
                optional.add(name)
        if count > 4 or total > 4 * LIMIT:
            raise LedgerError()
        seen = set()
        with os.scandir(self.path) as entries:
            for index, entry in enumerate(entries, 1):
                if index > 16 or entry.name in seen or entry.name not in expected | optional:
                    raise LedgerError()
                seen.add(entry.name)
        if not expected <= seen:
            raise LedgerError()
        return seen

    def lease(self, index):
        path = self.path / f"slot-{index}.lease"
        try:
            handle = self.n.open(path, 0x20089, 0)
        except Exception:
            if ctypes.get_last_error() == 32:
                return None
            raise LedgerError() from None
        try:
            if (list(self.n.info(handle, path)[0]) != self.certificate["slots"][index]["lease"]
                    or io.receipt(self.n, handle) != self.tag("lease", index)):
                raise LedgerError()
            self.n.security(handle)
            return handle
        except BaseException:
            self.n.close(handle)
            raise

    def payload(self, index, state, *, exclusive=False):
        path = self.path / (state["generation"] + ".yaml")
        handle = self.n.open(path, 0x80030000 if exclusive else 0x80020000, 0 if exclusive else 3)
        try:
            identity, size = self.n.info(handle, path)
            self.n.security(handle)
            complete = state["phase"] == "ready" or state.get("complete", False)
            if (list(identity) != state["identity"] or size > state["size"]
                    or io.receipt(self.n, handle) != self.tag("payload", index, state["generation"])):
                raise LedgerError()
            if complete and (size != state["size"] or hashlib.sha256(io.read(self.n, handle, LIMIT)).hexdigest() != state["digest"]):
                raise LedgerError()
            return handle
        except BaseException:
            self.n.close(handle)
            raise

    def recover(self):
        seen, leases = self.inventory(), []
        count = 0
        try:
            # Validate every slot before the first recovery mutation.
            for index, slot in enumerate(self.slots):
                state = slot["record"]["state"]
                lease = self.lease(index)
                leases.append(lease)
                if state["phase"] == "free":
                    if lease is None:
                        raise LedgerError()
                    continue
                exists = state["generation"] + ".yaml" in seen
                if state["phase"] == "reserved":
                    if exists or lease is None:
                        raise LedgerError()
                elif not exists:
                    if state["phase"] != "retiring" or lease is None:
                        raise LedgerError()
                else:
                    handle = self.payload(index, state, exclusive=lease is not None)
                    self.n.close(handle)
            for index, slot in enumerate(self.slots):
                state = slot["record"]["state"]
                if state["phase"] == "free" or leases[index] is None:
                    continue
                path = self.path / (state["generation"] + ".yaml")
                if path.name in seen:
                    handle = self.payload(index, state, exclusive=True)
                    try:
                        if state["phase"] != "retiring":
                            state = {**state, "phase": "retiring", "complete": state["phase"] == "ready"}
                            self.append(index, state)
                        self.n.delete(handle)
                    finally:
                        self.n.close(handle)
                    try:
                        path.lstat()
                    except FileNotFoundError:
                        pass
                    else:
                        raise LedgerError()
                self.append(index, {"phase": "free"})
                count += 1
            self.inventory()
            return count
        finally:
            failed = False
            for handle in reversed(leases):
                try:
                    self.n.close(handle)
                except BaseException:
                    failed = True
            if failed:
                raise LedgerError() from None

    def claim(self, size, digest):
        self.inventory()
        for index, slot in enumerate(self.slots):
            if slot["record"]["state"]["phase"] != "free":
                continue
            # Reserve enough journal space for every later lifecycle record
            # before creating a payload, including uncertain retirement.
            if slot["bytes"] + 5 * 2048 > JOURNAL_LIMIT:
                continue
            lease = self.lease(index)
            if lease is None:
                raise LedgerError()
            state = {"phase": "reserved", "generation": secrets.token_hex(16), "size": size, "digest": digest}
            try:
                self.append(index, state)
            except BaseException:
                self.n.close(lease)
                raise
            return index, state, lease
        raise AdmissionError()

    def current(self, index, generation, identity):
        if type(index) is not int or not 0 <= index < 4:
            raise LedgerError()
        state = self.slots[index]["record"]["state"]
        if state.get("generation") != generation or state.get("identity") != list(identity):
            raise LedgerError()
        return state
