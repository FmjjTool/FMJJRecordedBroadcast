"""Shared, Qt-free rules for automatic music tag matching.

These functions only build queries and update drafts. Sidecar entries describe
potential writes; each caller owns path checks, overwrite decisions and IO.
"""

from __future__ import annotations

import os
import re

from music import metadata, tags_io

TEXT_MATCH_FIELDS = [
    ("title", "标题"), ("artist", "艺术家"), ("album", "专辑"),
    ("albumartist", "专辑艺术家"), ("year", "发行日期"), ("track", "音轨"),
    ("disc", "碟号"), ("genre", "风格"), ("composer", "作曲家"),
    ("lyricist", "作词家"), ("comment", "注释"),
]
CREDIT_FIELDS = ("albumartist", "composer", "lyricist")


def lyric_credits(lyrics: str) -> dict[str, str]:
    """Read explicit credits only. An LRC [by:] tag names the file editor."""
    if not isinstance(lyrics, str) or not lyrics:
        return {}
    # Keep processing bounded even for malformed embedded lyrics. Do not
    # interpret a line cut off by the budget as a complete name.
    header = lyrics[:16384]
    if len(lyrics) > len(header):
        header = header.rpartition("\n")[0]
    lines = [line for line in header.splitlines()[:64] if len(line) <= 512]
    header = "\n".join(lines)
    header = re.sub(r"[词詞]家?(?=\s*[:：/／、])", "词", header)
    header = re.sub(r"作曲家(?=\s*[:：/／、])|\bmusic\s+by(?=\s*[:：])", "作曲", header, flags=re.I)
    found = metadata.credits(header)
    result = {}
    for key, role in (("composer", "作曲人"), ("lyricist", "作词人")):
        name = found.get(role, "")
        if (name.strip(" -—_./？?") and not name.isdecimal()
                and name.casefold() not in {"未知", "暂无", "无", "unknown", "n/a"}
                and not re.search(r"[<>\x00-\x1f\x7f\ud800-\udfff]|https?://", name, re.I)):
            result[key] = name
    return result


def suggested_credits(tags: dict, connector: str = "/") -> dict[str, str]:
    """Local suggestions stay separate from the actual tag/history snapshot."""
    result = {}
    if not (tags.get("composer") and tags.get("lyricist")):
        result = {key: name for key, name in lyric_credits(tags.get("lyrics")).items()
                  if not str(tags.get(key) or "").strip()}
    # A single with a matching title may have a companion backing track.
    # This is never a platform credit and must be accepted explicitly.
    if not tags.get("albumartist") and all(str(tags.get(k) or "") in ("", "1", "2")
                                            for k in ("track", "track_count")):
        title = str(tags.get("title") or "").strip()
        album = str(tags.get("album") or "").strip()
        artist = str(tags.get("artist") or "").strip()
        if (album and len(title) <= 512 and 0 < len(artist) <= 240
                and re.sub(r"\s*[（(](?:和声)?伴奏[）)]$", "", title) == album
                and artist.casefold() not in {"群星", "合辑", "未知", "various artists", "unknown"}
                and (not connector or connector not in artist)
                and not re.search(r"[/／&＆、,，;；|+＋\x00-\x1f\x7f\ud800-\udfff]|\bfeat\b|\bft\.", artist, re.I)):
            result["albumartist"] = artist
    return result


def changed_fields(before: dict, after: dict) -> dict:
    """Submit only edited fields so other spellings and values stay intact."""
    changes = {key: value for key, value in after.items() if value != before.get(key, "")}
    for key in ("track", "disc"):
        count = key + "_count"
        if key in changes or count in changes:
            changes.update({key: after.get(key, ""), count: after.get(count, "")})
    return changes


def candidate_fields(candidate, lyric: str, current: dict) -> dict[str, str]:
    """Both match modes keep explicit names and never shorten a known date."""
    result = {}
    for key, _ in TEXT_MATCH_FIELDS:
        value = str(getattr(candidate, key, "") or "").strip()
        if key == "year":
            value = tags_io.release_date(value)
            if len(value) < len(tags_io.release_date(current.get(key))):
                continue
        if value:
            result[key] = value
    if not (result.get("composer") and result.get("lyricist")):
        if (not lyric and result.get("title") and result.get("artist")
                and all(result.get(k, "") == current.get(k, "") for k in ("title", "artist", "album"))):
            lyric = current.get("lyrics", "")
        for key, name in lyric_credits(lyric).items():
            result.setdefault(key, name)
    return result


def build_query(row: dict, settings: dict):
    """Keep the desktop title fallback and optional artist/album conditions."""
    tags = row.get("tags") or {}
    stem = os.path.splitext(os.path.basename(row["path"]))[0]
    if settings.get("use_filename_only") or not (tags.get("title") or "").strip():
        title = stem
        used_filename = True
    else:
        title = (tags.get("title") or "").strip()
        used_filename = False
    artist = (tags.get("artist") or "").strip() if settings.get("use_artist") else ""
    album = (tags.get("album") or "").strip() if settings.get("use_album") else ""
    return title, artist, album, used_filename


def build_update_plan(row: dict, match, settings: dict) -> dict:
    """Merge one match without changing the input or reading/writing files."""
    cand = match.candidate
    tags = dict(row.get("tags") or {})
    overwrite = settings.get("overwrite") or {}
    modes = settings.get("modes") or {}
    for key, value in candidate_fields(cand, cand.lyric, tags).items():
        if modes.get(key, 1) != 0:
            continue
        if overwrite.get(key) or not str(tags.get(key) or "").strip():
            tags[key] = value

    pictures = list(row.get("pictures") or [])
    pictures_dirty = False
    cover_mode = modes.get("cover", 3)
    if cover_mode in (0, 2) and match.cover:
        if overwrite.get("cover") or not any(p.type == 3 for p in pictures):
            pictures = [p for p in pictures if p.type != 3]
            pictures.insert(0, tags_io.Pic(match.cover, match.cover_mime or "image/jpeg", 3, ""))
            pictures_dirty = True

    lyrics_mode = modes.get("lyrics", 3)
    if lyrics_mode in (0, 2) and cand.lyric:
        if overwrite.get("lyrics") or not str(tags.get("lyrics") or "").strip():
            tags["lyrics"] = cand.lyric

    sidecars = []
    if cover_mode in (1, 2) and match.cover:
        sidecars.append({
            "suffix": ".png" if "png" in (match.cover_mime or "") else ".jpg",
            "data": match.cover, "overwrite": bool(overwrite.get("cover")),
        })
    if lyrics_mode in (1, 2) and cand.lyric:
        sidecars.append({
            "suffix": ".lrc", "data": cand.lyric.encode("utf-8"),
            "overwrite": bool(overwrite.get("lyrics")),
        })

    return {
        "tags": tags,
        "pictures": pictures,
        "pictures_dirty": pictures_dirty,
        "_matched": f"{cand.source_name} · {cand.title} · {cand.artist}",
        "sidecars": sidecars,
    }
