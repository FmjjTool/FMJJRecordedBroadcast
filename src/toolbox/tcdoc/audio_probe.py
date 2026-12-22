"""Bounded offline audio tags in a pinned, owned Windows worker.

The application never imports Mutagen or the music package for this adapter.
Only the private child reads tags, from a source held against write/rename for
its entire lifetime. This is process resource isolation, not a filesystem or
network OS sandbox, nor proof of the installed Python/Mutagen/DLL supply chain.
"""
from __future__ import annotations

from contextlib import ExitStack
import importlib.machinery
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time
import types

FLAG = "--tcdoc-audio-probe-worker"
MAX_SOURCE_BYTES = 512 * 1024 * 1024
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_SCALAR_BYTES = 2 * 1024 * 1024
_MAX_REQUEST_BYTES = 64 * 1024
_MAX_CODE_BYTES = 4 * 1024 * 1024
_TAGS = ("title", "artist", "album", "albumartist", "year", "track", "track_count",
         "disc", "disc_count", "genre", "composer", "lyricist", "comment", "lyrics")
_AUDIO = ("duration", "bitrate", "sample_rate", "channels", "bits_per_sample")
_SUFFIXES = frozenset({".flac", ".ogg", ".oga", ".opus", ".mp3", ".m4a", ".mp4",
    ".m4b", ".wma", ".wav", ".ape", ".wv", ".tta", ".dsf", ".aiff", ".aif", ".mpc", ".aac"})
_REASONS = frozenset({"input", "size", "unsupported", "missing_dependency", "decode",
                     "timeout", "busy", "start", "resources", "protocol", "cleanup"})
# These are two audio slots, separate from the image adapter's two slots.
_SLOTS = threading.BoundedSemaphore(2)
_QUARANTINED = []


class AudioProbeError(ValueError):
    """A fixed safe reason; never child diagnostics, source paths or tag data."""

    def __init__(self, reason="decode"):
        self.reason = reason if reason in _REASONS else "decode"
        super().__init__("音频元数据安全读取未通过")


def _path(value):
    if not isinstance(value, (str, Path)):
        raise AudioProbeError("input")
    raw = os.fspath(value)
    if (not raw or len(raw) > 16000 or raw.startswith(("\\\\", "//"))
            or any(part in (".", "..") for part in raw.replace("/", "\\").split("\\"))
            or any(ord(ch) < 32 or ord(ch) == 127 or 0xD800 <= ord(ch) <= 0xDFFF for ch in raw)):
        raise AudioProbeError("input")
    path = Path(raw)
    if (not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ":"
            or path.drive[0] not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
            or path.suffix.lower() not in _SUFFIXES
            or len(path.parts) > 64 or any(part in (".", "..") for part in path.parts)):
        raise AudioProbeError("input")
    # Do not resolve a supplied symlink/junction into a supposedly safe source.
    return path


def _signature(stream):
    info = os.fstat(stream.fileno())
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _identity(value):
    return (type(value) is list and len(value) == 4
            and all(type(item) is int and 0 <= item < 2**128 for item in value))


def _json(data):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise AudioProbeError("protocol")
            result[key] = value
        return result
    def constant(_value):
        raise AudioProbeError("protocol")
    try:
        result = json.loads(data.decode("utf-8"), object_pairs_hook=pairs,
                            parse_constant=constant)
    except (UnicodeError, ValueError, RecursionError, OverflowError):
        raise AudioProbeError("protocol") from None
    pending, count = [(result, 0)], 0
    while pending:
        value, depth = pending.pop()
        count += 1
        if depth > 4 or count > 128:
            raise AudioProbeError("protocol")
        if type(value) is dict:
            pending.extend((item, depth + 1) for item in value.values())
        elif type(value) is list:
            pending.extend((item, depth + 1) for item in value)
        elif type(value) is float and not math.isfinite(value):
            raise AudioProbeError("protocol")
    return result


def _row(value):
    if (type(value) is not dict or set(value) != {"tags", "audio"}
            or type(value["tags"]) is not dict or set(value["tags"]) != set(_TAGS)
            or type(value["audio"]) is not dict or set(value["audio"]) != set(_AUDIO)):
        raise AudioProbeError("protocol")
    for item in value["tags"].values():
        if type(item) is not str or len(item) > MAX_SCALAR_BYTES:
            raise AudioProbeError("protocol")
        try:
            if len(item.encode("utf-8")) > MAX_SCALAR_BYTES:
                raise AudioProbeError("protocol")
        except UnicodeError:
            raise AudioProbeError("protocol") from None
    for item in value["audio"].values():
        if item is None:
            continue
        if (type(item) not in (int, float) or item < 0
                or type(item) is float and not math.isfinite(item)
                or type(item) is int and item.bit_length() > 128):
            raise AudioProbeError("protocol")
    return value


def _result(data):
    if type(data) is not bytes or not 0 < len(data) <= MAX_OUTPUT_BYTES:
        raise AudioProbeError("protocol")
    value = _json(data)
    if type(value) is not dict or type(value.get("ok")) is not bool:
        raise AudioProbeError("protocol")
    if value["ok"] is False:
        if (set(value) != {"ok", "reason"} or type(value["reason"]) is not str
                or value["reason"] not in _REASONS):
            raise AudioProbeError("protocol")
        raise AudioProbeError(value["reason"])
    if set(value) != {"ok", "metadata"}:
        raise AudioProbeError("protocol")
    return _row(value["metadata"])


def _runtime_files():
    executable = Path(sys.executable).absolute()
    if getattr(sys, "frozen", False):
        return [executable]
    worker = Path(__file__).absolute()
    return [executable, worker, worker.with_name("image_probe.py"),
            worker.parents[1] / "media_file_guard.py",
            worker.parents[2] / "music" / "tags_io.py"]


def _runtime():
    if os.name != "nt":
        raise AudioProbeError("resources")
    if not __package__ and not getattr(sys, "frozen", False):
        # The only source-mode import root is derived from our own fixed module.
        # No request value selects an import root, module, command or component.
        sys.path.insert(0, str(Path(__file__).absolute().parents[2]))
    try:
        from toolbox.media_file_guard import locked_directory
        from toolbox.tcdoc.image_probe import _WindowsJob, _environment
    except (ImportError, OSError, ValueError, RuntimeError):
        raise AudioProbeError("resources") from None
    return locked_directory, _WindowsJob, _environment


def _pinned_file(stack, locked_directory, path, *, limit, reason):
    try:
        directory = stack.enter_context(locked_directory(path.parent))
        stream = stack.enter_context(directory.file(path.name))
        identity = _signature(stream)
    except (OSError, ValueError):
        raise AudioProbeError(reason) from None
    if not 0 < identity[2] <= limit:
        raise AudioProbeError("size" if reason == "input" else "resources")
    return stream, identity


def _pin_runtime(stack, locked_directory):
    records = [_pinned_file(stack, locked_directory, path,
        limit=MAX_SOURCE_BYTES if index == 0 else _MAX_CODE_BYTES, reason="resources")
        for index, path in enumerate(_runtime_files())]
    if getattr(sys, "frozen", False):
        bundle = getattr(sys, "_MEIPASS", None)
        if type(bundle) is not str or not Path(bundle).is_absolute():
            raise AudioProbeError("resources")
        try:
            stack.enter_context(locked_directory(Path(bundle)))
        except (OSError, ValueError):
            raise AudioProbeError("resources") from None
        # Embedded modules are loaded by the packaged importer; individual PYZ
        # entries are not filesystem files. Here the exe and bundle directory
        # are pinned, not a claimed complete native/runtime provenance closure.
    return records


def _verify_pins(records):
    try:
        if any(_signature(stream) != expected for stream, expected in records):
            raise AudioProbeError("input")
    except OSError:
        raise AudioProbeError("input") from None


def _request(value):
    if (type(value) is not dict
            or set(value) != {"version", "operation", "path", "source", "program", "frozen"}
            or type(value["version"]) is not int or value["version"] != 1
            or value["operation"] != "metadata" or type(value["frozen"]) is not bool
            or value["frozen"] != bool(getattr(sys, "frozen", False))
            or not _identity(value["source"]) or type(value["program"]) is not list
            or len(value["program"]) != len(_runtime_files())
            or any(not _identity(item) for item in value["program"])):
        raise AudioProbeError("protocol")
    path = _path(value["path"])
    if not 0 < value["source"][2] <= MAX_SOURCE_BYTES:
        raise AudioProbeError("size")
    return path


def _tags_module(records):
    if getattr(sys, "frozen", False):
        if any(name == "music" or name.startswith("music.") for name in sys.modules):
            raise AudioProbeError("resources")
        # Do not run music/__init__.py (which imports network scrapers). The
        # private child uses only this fixed packaged submodule and package path.
        package = types.ModuleType("music")
        package.__package__ = "music"
        package.__path__ = [str(Path(sys._MEIPASS) / "music")]
        package.__spec__ = importlib.machinery.ModuleSpec("music", loader=None, is_package=True)
        sys.modules["music"] = package
        import music.tags_io as tags
        return tags
    stream = records[-1][0]
    stream.seek(0)
    data = stream.read(_MAX_CODE_BYTES + 1)
    if not 0 < len(data) <= _MAX_CODE_BYTES:
        raise AudioProbeError("resources")
    # Execute the exact pinned source, never a stale or substituted .pyc and
    # never the music package initializer. This module has no relative imports.
    module = types.ModuleType("_tcdoc_audio_readonly_tags")
    module.__file__ = str(_runtime_files()[-1])
    exec(compile(data, module.__file__, "exec"), module.__dict__)
    return module


def _decode(path, records):
    try:
        import mutagen
        tags = _tags_module(records)
    except ImportError:
        raise AudioProbeError("missing_dependency") from None
    fields = tuple(tags.FIELDS)
    if (tuple(field for field in fields if field != "bpm") != _TAGS
            or fields.count("bpm") > 1):
        raise AudioProbeError("protocol")
    audio = mutagen.File(str(path))
    if audio is None:
        raise AudioProbeError("unsupported")
    info = getattr(audio, "info", None)
    # load_tags is the existing read-only adapter. It intentionally retains its
    # old empty-tags-on-read-error semantics; this is not full audio validation.
    value = {"tags": tags.load_tags(str(path)), "audio": {
        "duration": getattr(info, "length", None),
        "bitrate": getattr(info, "bitrate", None),
        "sample_rate": getattr(info, "sample_rate", None),
        "channels": getattr(info, "channels", None),
        "bits_per_sample": getattr(info, "bits_per_sample", None)}}
    return _row(value)


def _read_exact(stream, length):
    output = bytearray()
    while len(output) < length:
        block = stream.read(min(65536, length - len(output)))
        if not block:
            raise AudioProbeError("protocol")
        output.extend(block)
    return bytes(output)


def _encoded_result(result):
    output = bytearray()
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    for part in encoder.iterencode(result):
        block = part.encode("utf-8")
        if len(block) > MAX_OUTPUT_BYTES - len(output):
            raise AudioProbeError("size")
        output.extend(block)
    return bytes(output)


def worker_main() -> int:
    """Fixed private child entry, before all app/config/account/Qt startup."""
    args = sys.argv[1:]
    source_entry = (not getattr(sys, "frozen", False)
                    and Path(sys.argv[0]).name == Path(__file__).name and args == ["--worker"])
    app_entry = (args == [FLAG] and (getattr(sys, "frozen", False)
                                  or Path(sys.argv[0]).name == "main.py"))
    if not (source_entry or app_entry):
        return 1
    sys.dont_write_bytecode = True
    try:
        source = sys.stdin.buffer
        length = struct.unpack(">I", _read_exact(source, 4))[0]
        if not 0 < length <= _MAX_REQUEST_BYTES:
            raise AudioProbeError("protocol")
        request = _json(_read_exact(source, length))
        if source.read(1):
            raise AudioProbeError("protocol")
        path = _request(request)
        locked_directory, _, _ = _runtime()
        with ExitStack() as stack:
            programs = _pin_runtime(stack, locked_directory)
            opened = _pinned_file(stack, locked_directory, path,
                                  limit=MAX_SOURCE_BYTES, reason="input")
            if ([identity for _, identity in programs] != request["program"]
                    or opened[1] != request["source"]):
                raise AudioProbeError("input")
            row = _decode(path, programs)
            _verify_pins([*programs, opened])
            result = {"ok": True, "metadata": row}
            encoded = _encoded_result(result)
    except AudioProbeError as exc:
        encoded = json.dumps({"ok": False, "reason": exc.reason}, separators=(",", ":")).encode("ascii")
    except BaseException:
        encoded = b'{"ok":false,"reason":"decode"}'
    try:
        pending = memoryview(encoded)
        while pending:
            written = sys.stdout.buffer.write(pending)
            if type(written) is not int or not 0 < written <= len(pending):
                raise AudioProbeError("protocol")
            pending = pending[written:]
        sys.stdout.buffer.flush()
        return 0
    except BaseException:
        return 1


def metadata_audio(path, *, timeout=20.0, check=None) -> dict:
    """Return complete 14-field tags and five numeric properties, or fail."""
    path = _path(path)
    if (type(timeout) not in (int, float) or not 0 < timeout <= 20
            or not math.isfinite(timeout)):
        raise AudioProbeError("input")
    deadline = time.monotonic() + timeout
    expired, stop_watch = threading.Event(), threading.Event()
    check_failure = None
    def checkpoint():
        nonlocal check_failure
        if check is not None:
            try:
                check()  # Preserve the caller's cancellation/failure exception.
            except BaseException as exc:
                check_failure = exc
                raise
        if expired.is_set() or time.monotonic() >= deadline:
            raise AudioProbeError("timeout")
    checkpoint()
    if not _SLOTS.acquire(blocking=False):
        raise AudioProbeError("busy")
    stack, records = ExitStack(), []
    process = job = None
    threads, output = [], bytearray()
    job_lock = threading.Lock()
    done, fault, overflow = threading.Event(), threading.Event(), threading.Event()

    def stop_job(until):
        with job_lock:
            return job.stop(until) if job is not None else True

    def watchdog():
        if not stop_watch.wait(max(0, deadline - time.monotonic())):
            expired.set()
            try:
                stop_job(time.monotonic() + 2)
            except BaseException:
                pass  # The calling thread still requires confirmed cleanup.

    def read_output():
        try:
            while True:
                block = process.stdout.read(65536)
                if not block:
                    break
                if len(block) > MAX_OUTPUT_BYTES - len(output):
                    overflow.set()
                elif not overflow.is_set():
                    output.extend(block)
        except (OSError, ValueError):
            fault.set()
        finally:
            done.set()

    def write_input(payload):
        try:
            for block in (struct.pack(">I", len(payload)), payload):
                view = memoryview(block)
                while view:
                    written = process.stdin.write(view[:65536])
                    if not written:
                        raise OSError
                    view = view[written:]
            process.stdin.close()
        except (OSError, ValueError):
            fault.set()

    try:
        locked_directory, WindowsJob, environment = _runtime()
        records.extend(_pin_runtime(stack, locked_directory))
        checkpoint()
        opened = _pinned_file(stack, locked_directory, path,
                              limit=MAX_SOURCE_BYTES, reason="input")
        records.append(opened)
        request = {"version": 1, "operation": "metadata", "path": str(path),
            "source": opened[1], "program": [identity for _, identity in records[:-1]],
            "frozen": bool(getattr(sys, "frozen", False))}
        payload = json.dumps(request, ensure_ascii=False, allow_nan=False,
                             separators=(",", ":")).encode("utf-8")
        if len(payload) > _MAX_REQUEST_BYTES:
            raise AudioProbeError("input")
        executable = str(_runtime_files()[0])
        command = ([executable, FLAG] if getattr(sys, "frozen", False) else
                   [executable, "-I", "-B", str(_runtime_files()[1]), "--worker"])
        checkpoint()
        try:
            job = WindowsJob()
            process = subprocess.Popen(command, shell=False, close_fds=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, cwd=str(Path(_runtime_files()[0]).parent
                    if getattr(sys, "frozen", False) else Path(__file__).absolute().parent),
                env=environment(),
                creationflags=subprocess.CREATE_NO_WINDOW | 4)
            job.assign(process)
        except BaseException:
            raise AudioProbeError("start") from None
        for target, args in ((watchdog, ()), (read_output, ()), (write_input, (payload,))):
            thread = threading.Thread(target=target, args=args, daemon=True)
            threads.append(thread)
            thread.start()
        while process.poll() is None or not done.is_set():
            checkpoint()
            if overflow.is_set():
                raise AudioProbeError("size")
            if fault.is_set():
                raise AudioProbeError("protocol")
            time.sleep(.01)
        checkpoint()
        if overflow.is_set():
            raise AudioProbeError("size")
        if fault.is_set() or process.returncode != 0:
            raise AudioProbeError("decode")
        row = _result(bytes(output))
        _verify_pins(records)
        checkpoint()
        return row
    except BaseException as exc:
        if isinstance(exc, AudioProbeError) or exc is check_failure:
            raise
        raise AudioProbeError("decode") from None
    finally:
        failed = sys.exc_info()[0] is not None
        stop_watch.set()
        until = time.monotonic() + 2
        cleaned = True
        try:
            cleaned = stop_job(until)
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=max(.01, until - time.monotonic()))
            for thread in threads:
                thread.join(max(0, until - time.monotonic()))
            cleaned = cleaned and not any(thread.is_alive() for thread in threads)
            if cleaned and process is not None:
                for stream in (process.stdin, process.stdout):
                    if stream is not None:
                        stream.close()
        except BaseException:
            cleaned = False
        if cleaned:
            try:
                stack.close()
            except BaseException:
                cleaned = False
        if cleaned:
            _SLOTS.release()
        else:
            # Retain source/program pins too: an unconfirmed live tree must not
            # outlive the handles that made its path-based reads stable.
            _QUARANTINED.append((process, job, threads, stack, records))
            if not failed:
                raise AudioProbeError("cleanup") from None


if __name__ == "__main__":
    sys.exit(worker_main())
