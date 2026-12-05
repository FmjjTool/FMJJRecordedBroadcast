"""Exact JSON safety check for final public copies; never transform business data."""

from __future__ import annotations

from functools import wraps
import json

from toolbox.output_privacy import json_bytes


def public_json(value):
    """Return a validated independent JSON copy, or refuse without data in the error."""
    try:
        def exact(before, after):
            kind = type(before)
            if type(after) is not kind:
                raise ValueError
            if kind is dict:
                if list(before) != list(after):
                    raise ValueError
                for key in before:
                    exact(before[key], after[key])
            elif kind is list:
                if len(before) != len(after):
                    raise ValueError
                for index, child in enumerate(before):
                    exact(child, after[index])
            elif kind is float:
                if before.hex() != after.hex():
                    raise ValueError
            elif kind not in (str, int, bool, type(None)) or before != after:
                raise ValueError

        final = json.loads(json_bytes(value))
        exact(value, final)
        return final
    except Exception:
        raise ValueError() from None


def checked_public(function):
    """Check only a completed success result; preserve original business exceptions."""
    @wraps(function)
    def run(*args, **kwargs):
        return public_json(function(*args, **kwargs))
    return run
