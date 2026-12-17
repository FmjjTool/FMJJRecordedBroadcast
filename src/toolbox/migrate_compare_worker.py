"""Private read-only migration probe; fixed input and bounded output only.

No configuration or credential lookup is performed. The supervisor owns the
hard process deadline; this worker never starts children or writes user files.
"""
from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import stat
import sys


def _runtime():
    if not __package__ and not getattr(sys, "frozen", False):
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from toolbox.migrate_compare import (MAX_SAMPLE_BYTES, SAMPLE_SEGMENTS, SAMPLE_BYTES,
                                         _MAX_REQUEST, _base, _request)
    from toolbox.native_media_directory import locked_directory
    return MAX_SAMPLE_BYTES, SAMPLE_SEGMENTS, SAMPLE_BYTES, _MAX_REQUEST, _base, _request, locked_directory


def _signature(stream):
    value = os.fstat(stream.fileno())
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1 or value.st_size < 0:
        raise ValueError("unsafe")
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


def _sample_ranges(size, maximum, count, block):
    if size <= maximum:
        return [(0, size)]
    return [(index * (size - block) // (count - 1), block) for index in range(count)]


def _compare(request, locked_directory, maximum, segments, block, base):
    result = base()
    try:
        parts = request["relative_path"].split("/")
        with ExitStack() as stack:
            streams = []
            for root in (request["source_root"], request["target_root"]):
                owner = stack.enter_context(locked_directory(root))
                handle = owner.handle
                for component in parts[:-1]:
                    handle, _, _ = stack.enter_context(owner.native.opened(component, handle))
                from toolbox.media_file_guard import Directory
                directory = Directory(owner.native, Path(root).joinpath(*parts[:-1]), handle)
                streams.append(stack.enter_context(directory.file(parts[-1])))
            left, right = streams
            signatures = [_signature(stream) for stream in streams]
            sizes = [value[2] for value in signatures]
            result.update(source_size=sizes[0], target_size=sizes[1])
            if sizes[0] != sizes[1]:
                result.update(status="size_different", reason="size")
            else:
                full = sizes[0] <= maximum
                for offset, length in _sample_ranges(sizes[0], maximum, segments, block):
                    left.seek(offset)
                    right.seek(offset)
                    left_data, right_data = left.read(length), right.read(length)
                    if len(left_data) != length or len(right_data) != length:
                        raise ValueError("changed")
                    result["sampled_bytes"] += length
                    if left_data != right_data:
                        result.update(status="sample_different", reason="content")
                        break
                else:
                    result.update(status="equal" if full else "sample_equal",
                                  reason="full" if full else "sample")
            if [_signature(stream) for stream in streams] != signatures:
                raise ValueError("changed")
        return result
    except (OSError, ValueError) as error:
        reason = str(error) if str(error) in {"unsafe", "changed"} else "unreadable"
        return base(reason=reason)


def worker_main():
    expected = ["--migrate-compare-worker"] if getattr(sys, "frozen", False) else ["--worker"]
    if sys.argv[1:] != expected:
        return 1
    try:
        maximum, segments, block, limit, base, validate, locked_directory = _runtime()
        source, destination = sys.stdin.buffer, sys.stdout.buffer
        raw = source.read(limit + 1)
        if not 0 < len(raw) <= limit:
            return 1
        value = json.loads(raw.decode("ascii"))
        if (type(value) is not dict
                or set(value) != {"version", "source_root", "target_root", "relative_path"}
                or type(value["version"]) is not int or value["version"] != 1):
            return 1
        request = validate(value["source_root"], value["target_root"], value["relative_path"])
        result = _compare(request, locked_directory, maximum, segments, block, base)
        encoded = json.dumps(result, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        destination.write(encoded)
        destination.flush()
        return 0
    except BaseException:
        return 1


if __name__ == "__main__":
    sys.exit(worker_main() if sys.argv[1:] == ["--worker"] else 1)
