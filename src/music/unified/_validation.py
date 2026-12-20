"""统一解析库输入校验（L3，Qt-free）：入口与适配器边界共用同一套规则。"""
from __future__ import annotations

import re

from .capabilities import PLATFORMS
from .errors import UnifiedMusicError

MAX_TEXT = 4000
MAX_KEYWORD = 200
MAX_SEARCH_PAGE = 100
MAX_SEARCH_LIMIT = 50
MAX_ALBUM_LIMIT = 50

_SONG_PATTERNS = {
    "qq": r"[A-Za-z0-9]{1,64}",
    "netease": r"[1-9][0-9]{0,19}",
    "kugou": r"[a-fA-F0-9]{32}",
    "kuwo": r"[0-9]{1,20}",
    "5sing": r"(?:[a-fA-F0-9]{32}|(?:yc|fc|bz)/[0-9]{1,20})",
}
_PLAYLIST_PATTERNS = {
    "qq": r"[0-9]{1,20}",
    "netease": r"[0-9]{1,20}",
    "kugou": r"[0-9]{1,20}",
    "kuwo": r"[0-9]{1,20}",
    "5sing": r"https://5sing\.kugou\.com/[0-9]{1,20}/dj/[0-9a-fA-F]{1,64}\.html",
}
_ALBUM_PATTERNS = {
    "qq": r"[A-Za-z0-9]{8,64}",
    "netease": r"[1-9][0-9]{0,19}",
    "kugou": r"[0-9]{1,20}",
    "kuwo": r"[0-9]{1,20}",
}


def text(value, *, limit: int = MAX_TEXT, label: str = "输入", required: bool = True) -> str:
    """校验用户输入文本：类型、长度、控制字符；不做平台相关解析。"""
    if type(value) is not str:
        raise UnifiedMusicError("invalid_input", f"{label}无效，请重新输入")
    cleaned = value.strip()
    if ((required and not cleaned) or len(cleaned) > limit
            or any(ord(ch) < 32 or ord(ch) == 127 or 0xD800 <= ord(ch) <= 0xDFFF
                   for ch in cleaned)):
        raise UnifiedMusicError("invalid_input", f"{label}无效，请重新输入")
    return cleaned


def keyword(value) -> str:
    cleaned = text(value, limit=MAX_KEYWORD, label="搜索关键词")
    return cleaned


def platform(value) -> str:
    if type(value) is not str or value not in PLATFORMS:
        raise UnifiedMusicError("invalid_input", "不支持的平台")
    return value


def platforms(value) -> tuple[str, ...]:
    if value is None:
        return PLATFORMS
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise UnifiedMusicError("invalid_input", "平台列表无效")
    if not value:
        raise UnifiedMusicError("invalid_input", "请至少选择一个平台")
    names: list[str] = []
    for item in value:
        name = platform(item)
        if name not in names:
            names.append(name)
    return tuple(names)


def page(value) -> int:
    if type(value) is not int or not 1 <= value <= MAX_SEARCH_PAGE:
        raise UnifiedMusicError("invalid_input", "页码无效")
    return value


def search_limit(value) -> int:
    if type(value) is not int or not 1 <= value <= MAX_SEARCH_LIMIT:
        raise UnifiedMusicError("invalid_input", "数量上限无效")
    return value


def album_limit(value) -> int:
    if type(value) is not int or not 1 <= value <= MAX_ALBUM_LIMIT:
        raise UnifiedMusicError("invalid_input", "数量上限无效")
    return value


def song_id(platform_name: str, value) -> str:
    cleaned = text(value, limit=256, label="歌曲 ID")
    pattern = _SONG_PATTERNS.get(platform_name)
    if not pattern or not re.fullmatch(pattern, cleaned):
        raise UnifiedMusicError("invalid_input", "歌曲 ID 无效，请重新解析歌曲")
    if cleaned.isdigit() and int(cleaned) <= 0:
        raise UnifiedMusicError("invalid_input", "歌曲 ID 无效，请重新解析歌曲")
    if platform_name == "netease" and int(cleaned) > 2**63 - 1:
        raise UnifiedMusicError("invalid_input", "歌曲 ID 无效，请重新解析歌曲")
    return cleaned


def playlist_id(platform_name: str, value) -> str:
    cleaned = text(value, limit=512, label="歌单 ID")
    pattern = _PLAYLIST_PATTERNS.get(platform_name)
    if not pattern or not re.fullmatch(pattern, cleaned):
        raise UnifiedMusicError("invalid_input", "歌单链接或 ID 无效")
    if cleaned.isdigit() and int(cleaned) <= 0:
        raise UnifiedMusicError("invalid_input", "歌单链接或 ID 无效")
    return cleaned


def album_id(platform_name: str, value) -> str:
    cleaned = text(value, limit=128, label="专辑 ID")
    pattern = _ALBUM_PATTERNS.get(platform_name)
    if not pattern or not re.fullmatch(pattern, cleaned):
        raise UnifiedMusicError("invalid_input", "专辑链接或 ID 无效")
    if cleaned.isdigit() and int(cleaned) <= 0:
        raise UnifiedMusicError("invalid_input", "专辑链接或 ID 无效")
    return cleaned
