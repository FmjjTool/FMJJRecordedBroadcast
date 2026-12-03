"""Fixed guest tag lookup DTOs used only by the bounded worker entry."""
from __future__ import annotations

import base64
import math
import re
from urllib.parse import urlsplit, urlunsplit

OPERATIONS = frozenset({"music_tag_manual_search", "music_tag_manual_preview"})
TEXT_FIELDS = ("title", "artist", "album", "year", "track", "disc", "genre", "comment")
PRIVATE_FIELDS = {"source", "source_id", "qq_mid", "kugou_hash", "title", "artist", "album",
                  "year", "track", "disc", "genre", "comment", "cover_url", "duration", "scores"}
SOURCES = ("netease", "qq", "kugou", "kuwo")
MAX_CANDIDATES = 200
MAX_LYRIC = 128 * 1024
# JobManager's existing 1 MiB result cap also includes base64 and lyric fields.
MAX_COVER = 512 * 1024


def _fail():
    raise ValueError("音乐候选参数或结果无法核实") from None


def _text(value, maximum=512):
    if type(value) is not str or len(value) > maximum or "\x00" in value:
        _fail()
    try:
        if len(value.encode("utf-8")) > maximum:
            _fail()
    except UnicodeError:
        _fail()
    return value


def _candidate(value):
    if type(value) is not dict or set(value) != PRIVATE_FIELDS or value["source"] not in SOURCES:
        _fail()
    for key in PRIVATE_FIELDS - {"duration", "track", "disc", "scores"}:
        _text(value[key], 2048 if key == "cover_url" else 8192 if key == "comment" else 512)
    for key in ("source_id", "qq_mid", "kugou_hash"):
        if value[key] and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value[key]) is None:
            _fail()
    if not value["source_id"]:
        _fail()
    for key in ("duration", "track", "disc"):
        if type(value[key]) is not int or not 0 <= value[key] <= 2**31 - 1:
            _fail()
    if (type(value["scores"]) is not list or len(value["scores"]) != 3 or
            any(type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 1 for v in value["scores"])):
        _fail()
    if value["cover_url"]:
        from music.tag_transport import target
        target("GET", value["cover_url"], image=True)
    return dict(value)


def validate_payload(operation, payload):
    if type(payload) is not dict:
        _fail()
    if operation == "music_tag_manual_search":
        if set(payload) != {"title", "artist", "album", "sources", "connector"}:
            _fail()
        for key in ("title", "artist", "album"):
            _text(payload[key])
            if any(ord(c) < 32 for c in payload[key]):
                _fail()
        if not payload["title"].strip():
            _fail()
        _text(payload["connector"], 8)
        sources = payload["sources"]
        if type(sources) is not list or not 1 <= len(sources) <= 4 or any(type(v) is not str or v not in SOURCES for v in sources) or len(set(sources)) != len(sources):
            _fail()
    elif operation == "music_tag_manual_preview":
        if set(payload) != {"candidate", "lyrics", "cover"} or type(payload["lyrics"]) is not bool or type(payload["cover"]) is not bool:
            _fail()
        _candidate(payload["candidate"])
    else:
        _fail()
    return payload


def validate_result(operation, result):
    if type(result) is not dict or type(result.get("version")) is not int or result["version"] != 1:
        _fail()
    if operation == "music_tag_manual_search":
        if set(result) != {"version", "candidates", "sources"}:
            _fail()
        if type(result["candidates"]) is not list or len(result["candidates"]) > MAX_CANDIDATES:
            _fail()
        for value in result["candidates"]:
            _candidate(value)
        if type(result["sources"]) is not list or not 1 <= len(result["sources"]) <= 4:
            _fail()
        names = set()
        for source in result["sources"]:
            if (type(source) is not dict or set(source) != {"source", "status"} or
                    source["source"] not in SOURCES or source["source"] in names or
                    source["status"] not in ("ready", "empty", "error")):
                _fail()
            names.add(source["source"])
        if any(candidate["source"] not in names for candidate in result["candidates"]):
            _fail()
    elif operation == "music_tag_manual_preview":
        if set(result) != {"version", "fields", "cover", "cover_mime"}:
            _fail()
        if type(result["fields"]) is not dict or not set(result["fields"]) <= {*TEXT_FIELDS, "lyrics"}:
            _fail()
        for key, value in result["fields"].items():
            _text(value, MAX_LYRIC if key == "lyrics" else 8192 if key == "comment" else 512)
        _text(result["cover"], 4 * ((MAX_COVER+2)//3))
        if result["cover_mime"] not in ("", "image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp", "image/tiff"):
            _fail()
        try:
            raw = base64.b64decode(result["cover"], validate=True)
            if len(raw) > MAX_COVER or (bool(raw) != bool(result["cover_mime"])):
                _fail()
        except Exception:
            _fail()
    else:
        _fail()
    return result


def run_operation(operation, payload):
    payload = validate_payload(operation, payload)
    from music import tag_search
    if operation == "music_tag_manual_search":
        errors = {}
        matches = tag_search.search_tracks(payload["title"], payload["artist"], payload["album"],
            payload["sources"], connector=payload["connector"], errors=errors)
        candidates = []
        for match in matches:
            value = {key: list(getattr(match, key)) if key == "scores" else getattr(match, key)
                     for key in PRIVATE_FIELDS}
            if value["cover_url"]:
                parts = urlsplit(value["cover_url"])
                value["cover_url"] = urlunsplit(parts._replace(query="", fragment=""))
            candidates.append(_candidate(value))
        result = {"version": 1, "candidates": candidates, "sources": [{"source": source,
            "status": "error" if source in errors else "ready" if any(
                value["source"] == source for value in candidates) else "empty"}
            for source in payload["sources"]]}
    else:
        selected = payload["candidate"]
        candidate = tag_search.TagCandidate(**{key: value for key, value in selected.items() if key != "scores"},
                                            scores=tuple(selected["scores"]))
        fields = {key: str(selected[key]) for key in TEXT_FIELDS
                  if selected[key] and (key not in ("track", "disc") or selected[key] > 0)}
        if payload["lyrics"]:
            lyric, translated = tag_search.load_lyric(candidate, strict=True)
            lyric = tag_search.merge_lyrics(lyric, translated)
            if lyric:
                fields["lyrics"] = _text(lyric, MAX_LYRIC)
        cover = b""
        mime = ""
        if payload["cover"]:
            if not candidate.cover_url:
                raise ValueError("该候选未提供封面")
            cover, mime = tag_search.download_cover(candidate.cover_url, strict=True)
            if not cover or len(cover) > MAX_COVER:
                raise ValueError("封面为空、格式无法核实或超过 512 KiB")
        result = {"version": 1, "fields": fields,
                  "cover": base64.b64encode(cover).decode("ascii"), "cover_mime": mime}
    return validate_result(operation, result)
