"""L2 account configuration adapter; all rules and effects belong to L3."""
from __future__ import annotations

import threading

from toolbox.account_config_operations import default_operations
from toolbox.webui.errors import Conflict


class AccountConfigService:
    def __init__(self, operations=None):
        self._operations = operations or default_operations()
        self._saving = threading.Lock()

    def _call(self, action):
        if not self._saving.acquire(blocking=False):
            raise Conflict("账号配置正在处理，请稍后刷新")
        try:
            return action()
        finally:
            self._saving.release()

    def overview(self):
        return self._call(self._operations.overview)

    def plan(self, payload):
        return self._call(lambda: self._operations.plan(payload))

    def apply(self, payload):
        return self._call(lambda: self._operations.apply(payload))

    def search(self, payload):
        return self._call(lambda: self._operations.search(payload))

    def parse_live_room(self, payload):
        return self._call(lambda: self._operations.parse_live_room(payload))

    def auto_name(self, payload):
        return self._call(lambda: self._operations.auto_name(payload))

    def _legacy(self, operation, payload, allowed, required):
        # Existing routes remain compatible. The server creates and consumes a
        # fresh immutable plan once; clients get honest per-store receipts. New
        # review UI should call plan/apply explicitly. Validation stays in L3.
        from toolbox.account_config_operations import _payload
        values = _payload(payload, allowed, required)
        return self._call(lambda: self._operations.execute(operation, **values))

    def add(self, payload):
        return self._legacy("add", payload, ("name", "url", "modules", "group_ids", "kind"),
                            ("name", "url", "modules", "group_ids"))

    def update(self, payload):
        return self._legacy("update", payload, ("id", "name", "url", "kind"), ("id",))

    def remove(self, payload):
        return self._legacy("remove", payload, ("id",), ("id",))

    def module(self, payload):
        return self._legacy("module", payload, ("id", "module", "enabled"), ("id", "module", "enabled"))

    def account_groups(self, payload):
        return self._legacy("groups", payload, ("id", "group_ids"), ("id", "group_ids"))

    def move(self, payload):
        return self._legacy("move", payload, ("id", "delta"), ("id", "delta"))

    def kind(self, payload):
        return self._legacy("kind", payload, ("id", "kind"), ("id", "kind"))

    def live(self, payload):
        return self._legacy("live", payload, ("id", "room", "enabled"), ("id", "room"))

    def group_save(self, payload):
        return self._legacy("group_save", payload, ("gid", "name"), ("gid", "name"))

    def group_delete(self, payload):
        return self._legacy("group_delete", payload, ("gid",), ("gid",))

    def group_move(self, payload):
        return self._legacy("group_move", payload, ("gid", "delta"), ("gid", "delta"))
