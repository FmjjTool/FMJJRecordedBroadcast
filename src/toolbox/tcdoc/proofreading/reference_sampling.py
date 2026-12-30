"""Pure bounded windows for reference readers; never changes full-load results."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Window:
    offset: int
    limit: int
    skipped: int = 0
    has_more: bool = False

    def take(self, values, check):
        result = []
        for value in values:
            check()
            if self.skipped < self.offset:
                self.skipped += 1
            elif len(result) < self.limit:
                result.append(value)
            else:
                self.has_more = True
                # Streaming parsers validate the omitted tail while retaining
                # only this window. Stopping here would hide a malformed or
                # protected later record behind a successful reference sample.
        return result

    def attach(self, data):
        data["_sample_window"] = {"offset": self.offset, "skipped": self.skipped,
                                  "limit": self.limit, "has_more": self.has_more}
        return data


class Sampler:
    def __init__(self, limit, offset=0, select=None):
        self.limit, self.offset, self.select = limit, offset, select

    def window(self, key, name="", fmt="", evidence=None):
        offset, limit = self.offset, self.limit
        if self.select is not None:
            offset, limit = self.select({"key": key, "name": name, "format": fmt,
                                         "evidence": evidence or []})
        if (type(offset) is not int or not 0 <= offset <= 10000
                or type(limit) is not int or not 0 <= limit <= 5):
            raise ValueError("invalid reference window")
        return Window(offset, limit)
