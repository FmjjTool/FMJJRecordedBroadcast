"""Desktop-only, read-only local lyric/cover matching use case.

This session owns short-lived preview receipts, never media/configuration files.
Only explicitly selected local NTFS directories are scanned. Native pinned reads
reject reparse points, hard links, remote paths and replacement; compressed image
validation stays in the existing owned desktop picture decoder. Native file IO
and caller callbacks have cooperative cancellation/deadlines.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import stat
import threading
import time
import unicodedata

from music import picture_import
from music.tags_io import Pic, SUPPORTED_EXT
from toolbox.image_safety import ImageSafetyError, image_validate
from toolbox.media_file_guard import Directory, valid_name
from toolbox.native_media_directory import locked_directory

MAX_TARGETS = 100
MAX_ROOTS = 8
MAX_DIRECTORIES = 256
MAX_ENTRIES = 10_000
MAX_CANDIDATES = 2_000
MAX_MATCHES = 1_000
MAX_DEPTH = 12
MAX_LYRIC_BYTES = 1024 * 1024
MAX_LYRIC_BATCH_BYTES = 8 * 1024 * 1024
MAX_HASH_BYTES = 256 * 1024 * 1024
OPERATION_TIMEOUT = 30.0
PREVIEW_TTL = 300.0
LYRIC_EXTENSIONS = frozenset({".lrc", ".txt"})
COVER_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"})


class SidecarError(ValueError):
    """Fixed public reason, without paths, file text or decoder diagnostics."""
    def __init__(self, reason="unavailable"):
        self.reason = reason if reason in {"input", "changed", "limit", "timeout",
                                         "unavailable", "image"} else "unavailable"
        super().__init__("本地歌词与封面匹配未能完成")


def _path(value):
    if type(value) is not str or not value or len(value) > 16000:
        raise SidecarError("input")
    parsed = PureWindowsPath(value)
    if (not re.match(r"^[A-Za-z]:[\\/]", value) or len(parsed.parts) > 64
            or any(not valid_name(part) for part in parsed.parts[1:])):
        raise SidecarError("input")
    return str(Path(value))


def _text(value, maximum=4096):
    if (type(value) is not str or len(value) > maximum or "\0" in value
            or any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)):
        raise SidecarError("input")
    return value


def _key(value):
    # No edit distance, transliteration, suffix stripping or fuzzy matching.
    return re.sub(r"[\s\-_·・]+", "", unicodedata.normalize("NFKC", value).casefold())


def _identity(info):
    return info.volume, info.index_high, info.index_low


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _pictures(values, checkpoint):
    if type(values) not in (list, tuple) or len(values) > picture_import.MAX_PICTURES:
        raise SidecarError("limit")
    size, signature = 0, []
    for pic in values:
        checkpoint()
        if (type(pic) is not Pic or type(pic.data) is not bytes or type(pic.mime) is not str
                or type(pic.desc) is not str or type(pic.type) is not int
                or len(pic.mime) > 128 or len(pic.desc) > 4096 or not 0 <= pic.type <= 255):
            raise SidecarError("input")
        size += len(pic.data)
        if size > picture_import.MAX_DRAFT_BYTES:
            raise SidecarError("limit")
        signature.append((hashlib.sha256(pic.data).digest(), pic.mime, pic.type, pic.desc))
    return size, tuple(signature)


def _targets(values, checkpoint):
    if type(values) is not list or not 0 < len(values) <= MAX_TARGETS:
        raise SidecarError("input")
    result, seen, paths = [], set(), set()
    for value in values:
        checkpoint()
        if (type(value) is not dict or not {"id", "path", "title", "artist", "pictures"} <= set(value)
                or not set(value) <= {"id", "path", "title", "artist", "pictures", "lyrics"}):
            raise SidecarError("input")
        key = _text(value["id"], 128)
        path = _path(value["path"])
        if not key or key in seen or os.path.normcase(path) in paths or Path(path).suffix.lower() not in SUPPORTED_EXT:
            raise SidecarError("input")
        seen.add(key)
        paths.add(os.path.normcase(path))
        title, artist = _text(value["title"]), _text(value["artist"])
        lyrics = _text(value.get("lyrics", ""), MAX_LYRIC_BYTES)
        if len(lyrics.encode("utf-8")) > MAX_LYRIC_BYTES:
            raise SidecarError("limit")
        used, pictures = _pictures(value["pictures"], checkpoint)
        result.append({"id": key, "path": path, "title": title, "artist": artist,
                       "lyric_digest": hashlib.sha256(lyrics.encode("utf-8")).digest(),
                       "pictures": pictures, "picture_bytes": used})
    return result


def _binding(targets):
    return {item["id"]: (os.path.normcase(item["path"]), item["title"], item["artist"],
            item["lyric_digest"], item["pictures"]) for item in targets}


def _roots(lyric_dirs, cover_dirs):
    roots = {}
    for kind, values in (("lyrics", lyric_dirs), ("covers", cover_dirs)):
        if type(values) not in (list, tuple) or len(values) > MAX_ROOTS:
            raise SidecarError("input")
        seen = set()
        for raw in values:
            path = _path(raw)
            key = os.path.normcase(path)
            if key in seen:
                raise SidecarError("input")
            seen.add(key)
            roots.setdefault(key, {"path": path, "kinds": set()})["kinds"].add(kind)
    if not 0 < len(roots) <= MAX_ROOTS:
        raise SidecarError("input")
    return list(roots.values())


@dataclass(frozen=True)
class _Candidate:
    root: str
    relative: tuple[str, ...]
    ancestors: tuple[tuple[int, int, int], ...]
    stamp: tuple
    kind: str

    @property
    def path(self):
        return str(Path(self.root).joinpath(*self.relative))


@contextmanager
def _candidate_file(candidate):
    with ExitStack() as stack:
        directory = stack.enter_context(locked_directory(candidate.root))
        info, _ = directory.native.info(directory.handle)
        if _identity(info) != candidate.ancestors[0]:
            raise SidecarError("changed")
        for index, name in enumerate(candidate.relative[:-1], 1):
            handle, info, _ = stack.enter_context(directory.native.opened(name, directory.handle))
            if _identity(info) != candidate.ancestors[index]:
                raise SidecarError("changed")
            directory = Directory(directory.native, directory.path / name, handle)
        stream = stack.enter_context(directory.file(candidate.relative[-1]))
        if _stamp(os.fstat(stream.fileno())) != candidate.stamp:
            raise SidecarError("changed")
        yield stream
        if _stamp(os.fstat(stream.fileno())) != candidate.stamp:
            raise SidecarError("changed")


def _read(stream, maximum, checkpoint):
    before = os.fstat(stream.fileno())
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= maximum:
        raise SidecarError("limit")
    data = bytearray()
    while True:
        checkpoint()
        block = stream.read(min(1024 * 1024, maximum - len(data) + 1))
        if not block:
            break
        data.extend(block)
        if len(data) > maximum:
            raise SidecarError("limit")
    if _stamp(os.fstat(stream.fileno())) != _stamp(before) or len(data) != before.st_size:
        raise SidecarError("changed")
    checkpoint()
    return bytes(data)


def _decode_lyric(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ("utf-16",)
    else:
        encodings = ("utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            text = data.decode(encoding, errors="strict")
        except UnicodeError:
            continue
        if (not text.strip() or "\0" in text or len(text.encode("utf-8")) > MAX_LYRIC_BYTES
                or any(ord(ch) < 32 and ch not in "\r\n\t" for ch in text)):
            raise SidecarError("input")
        return text
    raise SidecarError("input")


class SidecarSession:
    """One bounded preview/confirmation session, independent from Qt.

    ``preview`` returns names/opaque IDs only. ``materialize`` consumes its
    receipt, validates the latest target drafts, rereads unchanged sources and
    returns a complete draft batch. Neither method writes files or settings.
    Repeating confirmation after any failure requires a new preview.
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._closed = self._busy = False
        self._preview = None

    @contextmanager
    def _operation(self, check, progress):
        if ((check is not None and not callable(check))
                or (progress is not None and not callable(progress))):
            raise SidecarError("input")
        with self._lock:
            if self._closed or self._busy:
                raise SidecarError("unavailable")
            self._busy = True
        deadline = time.monotonic() + OPERATION_TIMEOUT

        def checkpoint():
            if check is not None:
                check()
            with self._lock:
                if self._closed:
                    raise InterruptedError()
            if time.monotonic() >= deadline:
                raise SidecarError("timeout")
        try:
            checkpoint()
            yield checkpoint
            checkpoint()
        except (SidecarError, InterruptedError):
            raise
        except picture_import.PictureImportError:
            raise SidecarError("image") from None
        except Exception:
            raise SidecarError("unavailable") from None
        finally:
            with self._lock:
                self._busy = False

    def preview(self, targets, *, lyric_dirs=(), cover_dirs=(), recursive=True,
                check=None, progress=None):
        with self._operation(check, progress) as checkpoint:
            with self._lock:
                self._preview = None
            if type(recursive) is not bool:
                raise SidecarError("input")
            copied = _targets(targets, checkpoint)
            roots = _roots(lyric_dirs, cover_dirs)
            root_labels = {root["path"]: f"{index + 1} · {Path(root['path']).name or '根目录'}"
                           for index, root in enumerate(roots)}
            candidates, stats = [], {"entries": 0, "directories": 0}

            def walk(directory, root, relative, ancestors, kinds):
                checkpoint()
                stats["directories"] += 1
                if stats["directories"] > MAX_DIRECTORIES:
                    raise SidecarError("limit")
                with os.scandir(directory.path) as entries:
                    for entry in entries:
                        checkpoint()
                        stats["entries"] += 1
                        if stats["entries"] > MAX_ENTRIES:
                            raise SidecarError("limit")
                        if progress is not None:
                            progress(stats["entries"], 0)
                        if not valid_name(entry.name):
                            raise SidecarError("input")
                        info = entry.stat(follow_symlinks=False)
                        suffix = Path(entry.name).suffix.lower()
                        is_dir = stat.S_ISDIR(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x10)
                        relevant = (("lyrics" in kinds and suffix in LYRIC_EXTENSIONS)
                                    or ("covers" in kinds and suffix in COVER_EXTENSIONS))
                        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                            if relevant or recursive and is_dir:
                                raise SidecarError("input")
                            continue
                        if is_dir:
                            if recursive:
                                if len(relative) >= MAX_DEPTH:
                                    raise SidecarError("limit")
                                with directory.native.opened(entry.name, directory.handle) as (handle, native_info, _):
                                    child = Directory(directory.native, directory.path / entry.name, handle)
                                    walk(child, root, (*relative, entry.name),
                                         (*ancestors, _identity(native_info)), kinds)
                            continue
                        if not relevant:
                            continue
                        if not stat.S_ISREG(info.st_mode):
                            raise SidecarError("input")
                        kind = "lyrics" if suffix in LYRIC_EXTENSIONS else "covers"
                        limit = MAX_LYRIC_BYTES if kind == "lyrics" else picture_import.MAX_IMAGE_BYTES
                        with directory.file(entry.name) as stream:
                            pinned = os.fstat(stream.fileno())
                            if not stat.S_ISREG(pinned.st_mode) or pinned.st_nlink != 1:
                                raise SidecarError("input")
                            if not 0 < pinned.st_size <= limit:
                                raise SidecarError("limit")
                            candidates.append(_Candidate(root, (*relative, entry.name), ancestors, _stamp(pinned), kind))
                        if len(candidates) > MAX_CANDIDATES:
                            raise SidecarError("limit")

            for root in roots:
                with locked_directory(root["path"]) as directory:
                    info, _ = directory.native.info(directory.handle)
                    walk(directory, root["path"], (), (_identity(info),), root["kinds"])
            checkpoint()
            candidates.sort(key=lambda c: (os.path.normcase(c.root), tuple(n.casefold() for n in c.relative)))
            indexed = {"lyrics": {}, "covers": {}}
            for candidate in candidates:
                indexed[candidate.kind].setdefault(_key(Path(candidate.relative[-1]).stem), []).append(candidate)
            rows, receipts, offered, hashed, matched = [], {}, {}, 0, 0
            for target in copied:
                checkpoint()
                title, artist = target["title"], target["artist"]
                primary = {_key(Path(target["path"]).stem)} - {""}
                secondary = {_key(title)} - {""}
                if title and artist:
                    secondary.update({_key(f"{artist}-{title}"), _key(f"{title}-{artist}")})
                row = {"id": target["id"], "filename": Path(target["path"]).name, "lyrics": [], "covers": []}
                for kind in ("lyrics", "covers"):
                    found = [c for key in primary for c in indexed[kind].get(key, ())]
                    match = "filename"
                    if not found:
                        found = [c for key in sorted(secondary) for c in indexed[kind].get(key, ())]
                        match = "title"
                    unique = dict.fromkeys(found)
                    for candidate in unique:
                        checkpoint()
                        matched += 1
                        if matched > MAX_MATCHES:
                            raise SidecarError("limit")
                        if candidate not in offered:
                            limit = MAX_LYRIC_BYTES if kind == "lyrics" else picture_import.MAX_IMAGE_BYTES
                            if hashed + candidate.stamp[2] > MAX_HASH_BYTES:
                                raise SidecarError("limit")
                            with _candidate_file(candidate) as stream:
                                data = _read(stream, limit, checkpoint)
                            hashed += len(data)
                            offered[candidate] = hashlib.sha256(data).digest()
                        token = secrets.token_urlsafe(18)
                        name = str(Path(root_labels[candidate.root]).joinpath(*candidate.relative))
                        row[kind].append({"id": token, "name": name, "match": match})
                        receipts[token] = (target["id"], kind, candidate, offered[candidate])
                rows.append(row)
            token = secrets.token_urlsafe(24)
            checkpoint()
            with self._lock:
                if self._closed:
                    raise InterruptedError()
                self._preview = {"token": token, "expires": time.monotonic() + PREVIEW_TTL,
                                 "binding": _binding(copied), "receipts": receipts}
            return {"version": 1, "preview": token, "rows": rows, "scanned": stats["entries"]}

    def materialize(self, preview, selections, *, targets, check=None, progress=None):
        with self._operation(check, progress) as checkpoint:
            with self._lock:
                receipt, self._preview = self._preview, None
            if (type(preview) is not str or len(preview) > 128 or receipt is None
                    or preview != receipt["token"] or time.monotonic() >= receipt["expires"]):
                raise SidecarError("changed")
            copied = _targets(targets, checkpoint)
            if _binding(copied) != receipt["binding"]:
                raise SidecarError("changed")
            targets_by_id = {target["id"]: target for target in copied}
            if type(selections) is not list or not 0 < len(selections) <= len(copied):
                raise SidecarError("input")
            chosen, seen = [], set()
            for selection in selections:
                if type(selection) is not dict or set(selection) != {"id", "lyric", "cover"}:
                    raise SidecarError("input")
                key = _text(selection["id"], 128)
                if key not in targets_by_id or key in seen:
                    raise SidecarError("input")
                seen.add(key)
                for field, kind in (("lyric", "lyrics"), ("cover", "covers")):
                    token = _text(selection[field], 128)
                    if not token:
                        continue
                    value = receipt["receipts"].get(token)
                    if value is None or value[:2] != (key, kind):
                        raise SidecarError("input")
                    if kind == "covers":
                        target = targets_by_id[key]
                        if (len(target["pictures"]) + 1 > picture_import.MAX_PICTURES
                                or target["picture_bytes"] + value[2].stamp[2] > picture_import.MAX_DRAFT_BYTES):
                            raise SidecarError("limit")
                    chosen.append((key, kind, value[2], value[3]))
            if not chosen:
                raise SidecarError("input")
            unique = dict.fromkeys((candidate, digest) for _, _, candidate, digest in chosen)
            images, lyric_data, updates = {}, {}, {}
            lyric_bytes = image_bytes = 0
            with ExitStack() as stack:
                if progress is not None:
                    progress(0, len(unique))
                for index, (candidate, digest) in enumerate(unique, 1):
                    checkpoint()
                    stream = stack.enter_context(_candidate_file(candidate))
                    limit = MAX_LYRIC_BYTES if candidate.kind == "lyrics" else picture_import.MAX_IMAGE_BYTES
                    data = _read(stream, limit, checkpoint)
                    if hashlib.sha256(data).digest() != digest:
                        raise SidecarError("changed")
                    if candidate.kind == "lyrics":
                        text = _decode_lyric(data)
                        lyric_bytes += len(text.encode("utf-8"))
                        if lyric_bytes > MAX_LYRIC_BATCH_BYTES:
                            raise SidecarError("limit")
                        lyric_data[candidate] = text
                    else:
                        image_bytes += len(data)
                        if (len(images) >= picture_import.MAX_PICTURES
                                or image_bytes > picture_import.MAX_DRAFT_BYTES):
                            raise SidecarError("limit")
                        images[candidate] = data
                    if progress is not None:
                        progress(index, len(unique))
                # Keep each native directory/file pin through validation. Reuse
                # the desktop importer's policy and owned decoder on exact bytes;
                # do not reopen a path through its older attribute-only guard.
                image_data = {}
                pixels_left = picture_import.MAX_BATCH_PIXELS
                for candidate, data in images.items():
                    checkpoint()
                    if pixels_left <= 0:
                        raise SidecarError("limit")
                    try:
                        info = image_validate(data, max_bytes=picture_import.MAX_IMAGE_BYTES,
                            max_pixels=40_000_000, max_side=8192, max_frames=128,
                            max_total_pixels=min(80_000_000, pixels_left),
                            allowed_formats=picture_import._FORMATS,
                            timeout=picture_import.IMAGE_TIMEOUT, check=checkpoint)
                    except ImageSafetyError:
                        raise SidecarError("image") from None
                    checkpoint()
                    pixels_left -= info["pixels"]
                    image_data[candidate] = Pic(data, info["mime"], 3, candidate.relative[-1])
                for key, kind, candidate, _ in chosen:
                    checkpoint()
                    update = updates.setdefault(key, {"id": key})
                    if kind == "lyrics":
                        update["lyrics"] = lyric_data[candidate]
                    else:
                        picture = image_data[candidate]
                        target = targets_by_id[key]
                        if (len(target["pictures"]) + 1 > picture_import.MAX_PICTURES
                                or target["picture_bytes"] + len(picture.data) > picture_import.MAX_DRAFT_BYTES):
                            raise SidecarError("limit")
                        update["picture"] = Pic(picture.data, picture.mime, 3, picture.desc)
                checkpoint()
            return {"version": 1, "updates": list(updates.values())}

    def close(self):
        with self._lock:
            self._closed = True
            self._preview = None
