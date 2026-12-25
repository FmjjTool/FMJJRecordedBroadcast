"""五平台歌曲资料的纯转换。保留平台原值，展示和导出时统一时长单位。"""
from __future__ import annotations

import re
from html import unescape


def value(item, name, default=""):
    return item.get(name, default) if isinstance(item, dict) else getattr(item, name, default)


def fields(data) -> dict:
    """接口可选字段显式为 null 时沿用缺省值，保留 0、空字符串等原值。"""
    return {k: v for k, v in data.items() if v is not None} if isinstance(data, dict) else {}


def text(*values) -> str:
    for part in values:
        if isinstance(part, str) and part.strip().casefold() not in {"", "-", "null", "none", "暂无简介"}:
            return part.strip()
    return ""


def description(extra) -> str:
    if not isinstance(extra, dict):
        return ""
    return text(*(extra.get(k) for k in ("description", "intro", "songDesc", "songIntro", "desc", "briefDesc")))


def catalog_source(item) -> str:
    if value(item, "platform") == "5sing":
        shared = "5sing / 酷狗共享曲库"
        if (re.fullmatch(r"[a-fA-F0-9]{32}", str(value(item, "song_id")))
                or value(value(item, "extra"), "_catalog_source") == shared):
            return shared
    return text(value(item, "platform_name"), value(item, "platform"))


def album_for(item) -> dict:
    extra = value(item, "extra", {})
    album = value(extra, "_album")
    if not isinstance(album, dict):
        return {}
    album_id = str(value(item, "album_id") or "")
    if not album_id or album_id == "0" or str(album.get("album_id") or "") != album_id:
        return {}
    if album.get("platform") and album["platform"] != value(item, "platform"):
        return {}
    return album


def introduction(item) -> tuple[str, str]:
    intro = description(value(item, "extra"))
    if intro:
        return intro, "歌曲"
    about = description(album_for(item))
    return (about, "同平台专辑") if about else ("", "")


_TIMING = re.compile(r"^(?:[ \t]*\[(?:\d{1,3}:\d{2}(?:[.:]\d+)?|\d+,\d+)\])+")
_TAG = re.compile(r"\[(?:ti|ar|al|by|offset|id|hash|sign|total|language|kana|re|ve|length|tool):.*\]", re.I)
_MISSING = {"暂无歌词", "暂无歌词，请欣赏", "纯音乐，请欣赏", "纯音乐，请欣赏。", "暂无歌词信息", "暂无歌词，敬请期待"}


def plain_lyrics(raw) -> str:
    """录入正文去掉时间和文件头；原始歌词另存，空行按段保留。"""
    lines = []
    for line in unescape(text(raw)).removeprefix("\ufeff").splitlines():
        line = _TIMING.sub("", line).strip()
        if _TAG.fullmatch(line) or line in _MISSING:
            continue
        line = re.sub(r"<\d+,\d+,\d+>", "", line)
        if line or lines and lines[-1]:
            lines.append(line)
    return "\n".join(lines).strip()


def lyric_lines(rows) -> str:
    if not isinstance(rows, list):
        return ""
    return "\n".join(row["lineLyric"] for row in rows
                     if isinstance(row, dict) and isinstance(row.get("lineLyric"), str)).strip()


def lyrics_for(item) -> str:
    """优先保留歌词接口原文，缺失时再找同一条详情里的明确歌词字段。"""
    original = value(item, "lyrics")
    extra = value(item, "extra")
    if not plain_lyrics(original) and isinstance(extra, dict):
        for key in ("lyric", "lyrics", "lrc"):
            candidate = extra.get(key)
            if isinstance(candidate, dict):
                candidate = candidate.get("lyric")
            if plain_lyrics(candidate):
                return candidate
        lines = lyric_lines(extra.get("lrclist"))
        if plain_lyrics(lines):
            return lines
    return original if isinstance(original, str) else ""


def single_album_credits(title, album_name, count, about):
    """多人多曲专辑的署名不能直接归入某一首。"""
    if str(count) == "1" and _norm(title) and _norm(title) == _norm(album_name):
        return about
    return ""


_ROLES = {
    "词": "作词人", "作词": "作词人", "作词人": "作词人", "填词": "作词人", "词作": "作词人",
    "曲": "作曲人", "作曲": "作曲人", "作曲人": "作曲人", "曲作": "作曲人",
    "原唱": "原唱艺人", "原唱艺人": "原唱艺人", "出品": "出品方", "出品方": "出品方",
    "版权方": "版权方", "版权所有": "版权方",
    "lyricist": "作词人", "lyricsby": "作词人", "composer": "作曲人", "composedby": "作曲人",
}
_NEXT_CREDIT = re.compile(
    r"(?<![ \t\u3000,，;；|])[ \t\u3000,，;；|]+"
    r"(?=(?:作词人?|作曲人?|原唱艺人|原唱|出品方?|版权方|词|曲|编曲|演唱)[ \t\u3000]*[:：])")


def credits(*sources) -> dict[str, str]:
    """只认明确署名，支持同一行的多个角色，例如「策划/作词/作曲」。"""
    result = {}
    for source in sources:
        for line in _NEXT_CREDIT.sub("\n", plain_lyrics(source)).splitlines():
            parts = re.split(r"[：:]", line, maxsplit=1)
            if len(parts) < 2 or len(parts[0]) > 60:
                continue
            who = text(parts[1]).strip("：:;；,， ")
            if not who or len(who) > 240:
                continue
            roles = re.split(r"[/／、&＆+＋|,，·]", parts[0])
            for role in roles:
                role = re.sub(r"\s+", "", role).strip("【】[]").casefold()
                role = re.sub(r"^(作词|作曲)[（(]?(?:lyricist|lyrics(?:by)?|composer|composedby)[）)]?$", r"\1", role)
                if role in ("词曲", "作词作曲"):
                    result.setdefault("作词人", who)
                    result.setdefault("作曲人", who)
                elif role in _ROLES:
                    result.setdefault(_ROLES[role], who)
    return result


def _number(raw) -> int:
    if isinstance(raw, str):
        raw = raw.strip()
        if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,6})?", raw):
            return 0
        raw = float(raw)
    return int(raw) if type(raw) in (int, float) and 0 < raw < 2**31 else 0


def duration_fields(raw, *, in_ms=False) -> dict[str, int]:
    """供搜索、单曲和专辑曲目构造 SongInfo。原始时长字段另留在 extra 中。"""
    if isinstance(raw, (list, dict)):
        raise ValueError("歌曲时长格式无效")
    if isinstance(raw, str):
        clock = re.fullmatch(r"([0-9]{1,4}):([0-5][0-9])", raw.strip())
        if clock:
            seconds = int(clock[1]) * 60 + int(clock[2])
            return {"duration": seconds, "interval": seconds * 1000 if in_ms else seconds}
    # 网易云的数值始终是毫秒，其他平台沿用既有秒数 / 毫秒识别规则。
    # 无时长或占位文本只留空时长，不丢弃已经拿到的歌曲资料。
    interval = _number(raw)
    seconds = interval // 1000 if in_ms or interval >= 10000 else interval
    return {"duration": seconds, "interval": interval}


def milliseconds(item) -> int:
    """SongInfo.duration 为秒，interval 是上游原值，可能是秒或毫秒。"""
    seconds = _number(value(item, "duration"))
    raw = _number(value(item, "interval"))
    if seconds:
        # 保留与秒数对应的毫秒尾数；不把 QQ 的 interval 秒数写成毫秒。
        return raw if raw // 1000 == seconds else seconds * 1000
    if raw:
        return raw if raw >= 10000 or value(item, "platform") == "netease" else raw * 1000
    extra = value(item, "extra")
    if isinstance(extra, dict):
        return _number(extra.get("dt")) or _number(extra.get("duration_ms"))
    return 0


def seconds(item) -> int:
    return milliseconds(item) // 1000


_ACCOMPANIMENT = re.compile(r"伴奏|off[\s-]*vocal|instrumental", re.I)
_VERSION = re.compile(r"现场|翻唱|串烧|片段|铃声|加速|降速|慢速|伴唱|清唱|纯音乐|翻奏|(?<![a-z])(?:dj|live|cover|remix|demo)(?![a-z])", re.I)
_BRACKETS = re.compile(r"[（(【\[][^）)】\]]*[）)】\]]")


def _norm(name) -> str:
    return re.sub(r"[\W_]+", "", str(name or "").casefold())


def _artists(names) -> set[str]:
    return {key for part in re.split(r"[、,，/&＆;；]|\s+(?:feat|ft)\.?\s+", str(names or ""), flags=re.I)
            if (key := _norm(part))}


def version_key(name, singer):
    """本地按曲名汇总时，区分同名异人和不同录音版本。"""
    return frozenset(_artists(singer)), tuple(_VERSION.findall(str(name or "").casefold()))


def accompaniment(item) -> str:
    label = f'{value(item, "song_name")} {value(item, "album_name")} {value(item, "mode")}'
    if "和声伴奏" in label or "伴奏带和声" in label:
        return "和声伴奏"
    return "纯伴奏" if _ACCOMPANIMENT.search(label) else ""


def match_score(item, title: str, singer: str, *, backing=False) -> int:
    """只将同曲、同歌手的版本用于自动填表；列表仍保留所有搜索结果。"""
    name = text(value(item, "song_name"), value(item, "title"))
    original = str(title or "")
    if not name or not _norm(original):
        return 0
    if not backing and bool(accompaniment(item)) != bool(_ACCOMPANIMENT.search(original)):
        return 0
    if backing:
        name = _ACCOMPANIMENT.sub("", name).replace("和声", "")
    exact = _norm(name) == _norm(original)
    if not exact:
        base = _norm(_BRACKETS.sub("", original))
        if not base or _norm(_BRACKETS.sub("", name)) != base:
            return 0
        if _VERSION.findall(name.casefold()) != _VERSION.findall(original.casefold()):
            return 0
    wanted, artists = _artists(singer), _artists(value(item, "singer"))
    if wanted and not wanted.issubset(artists):
        return 0
    return 1 + 2 * exact + 4 * bool(artists) + 8 * bool(wanted and wanted == artists)


def best_match(items, title: str, singer: str):
    """检索补详情和生成候选行共用此选择，分值相同时保留平台顺序。"""
    ranked = ((match_score(item, title, singer), item) for item in items)
    score, item = max(ranked, key=lambda pair: pair[0], default=(0, None))
    return item if score else None
