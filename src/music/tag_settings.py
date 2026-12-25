"""Public music-tag preferences: pure schema shared by UI and config owner."""
from __future__ import annotations

import copy
from music.tag_match_rules import TEXT_MATCH_FIELDS

SOURCES = ("netease", "qq", "kugou", "kuwo")
MATCH_FIELDS = tuple(key for key, _label in TEXT_MATCH_FIELDS) + ("lyrics", "cover")
COLUMN_KEYS = ("filename", "filedir", "tagtypes", "title", "artist", "album", "albumartist",
               "year", "trackstr", "discstr", "genre", "composer", "lyricist", "comment",
               "haspicture", "lyrics", "bitpersample", "channels", "samplerate", "bitrate",
               "durationinms", "updatetime")
DEFAULTS = {"id3_version": 3, "connector": "/", "threads": 3,
            "use_filename_only": False, "use_artist": True, "use_album": True,
            "sources": list(SOURCES), "overwrite": {},
            "modes": {key: 0 for key in MATCH_FIELDS}, "columns": {}}
PUBLIC_KEYS = frozenset(DEFAULTS) - {"columns"}


def validate_patch(patch, *, columns=False):
    allowed = set(DEFAULTS) if columns else set(PUBLIC_KEYS)
    if type(patch) is not dict or not patch or not set(patch) <= allowed:
        raise ValueError("invalid_music_tag_settings")
    for key, value in patch.items():
        valid = True
        if key == "id3_version":
            valid = type(value) is int and value in (3, 4)
        elif key == "threads":
            valid = type(value) is int and 1 <= value <= 8
        elif key == "connector":
            valid = (type(value) is str and 1 <= len(value) <= 8
                     and not any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value))
        elif key in ("use_filename_only", "use_artist", "use_album"):
            valid = type(value) is bool
        elif key == "sources":
            valid = (type(value) is list and 1 <= len(value) <= len(SOURCES)
                     and all(type(source) is str and source in SOURCES for source in value)
                     and len(set(value)) == len(value))
        elif key in ("overwrite", "modes"):
            valid = type(value) is dict and set(value) <= set(MATCH_FIELDS)
            if valid:
                valid = all(type(v) is bool if key == "overwrite" else
                            type(v) is int and 0 <= v <= (3 if field in ("cover", "lyrics") else 1)
                            for field, v in value.items())
        elif key == "columns":
            valid = (type(value) is dict and set(value) <= set(COLUMN_KEYS)
                     and all(type(visible) is bool for visible in value.values()))
        if not valid:
            raise ValueError("invalid_music_tag_settings")
    return copy.deepcopy(patch)


def settings_from_section(section):
    if type(section) is not dict:
        raise ValueError("invalid_music_tag_settings")
    selected = {key: value for key, value in section.items() if key in DEFAULTS}
    if selected:
        selected = validate_patch(selected, columns=True)
    # Older settings don't mention album artist or song credits.
    selected["modes"] = {**DEFAULTS["modes"], **selected.get("modes", {})}
    return dict(copy.deepcopy(DEFAULTS), **selected)
