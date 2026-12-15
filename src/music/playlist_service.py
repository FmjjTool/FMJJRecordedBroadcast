"""歌曲合集编排（L3）：来源读取、跨平台匹配、预览计划与写入执行。

写入默认只生成计划，不触碰平台；调用方确认后才创建歌单并分批加歌。
真实凭据只通过统一管理接口只读获取，不写回、不记录。
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable, Optional

from .models import SongInfo
from .playlist import (
    WRITERS,
    AuthRequiredError,
    BasePlaylistWriter,
    ParseChangedError,
    PlatformRejectedError,
    PlaylistWriteError,
    RateLimitedError,
    UnsupportedPlatformError,
)
from .scrapers import (
    FiveSingScraper,
    KugouScraper,
    KuwoScraper,
    NeteaseScraper,
    QQMusicScraper,
)

SOURCE_SCRAPERS = {
    "qq": QQMusicScraper,
    "netease": NeteaseScraper,
    "kugou": KugouScraper,
    "kuwo": KuwoScraper,
    "5sing": FiveSingScraper,
}

PLATFORM_NAMES = {
    "qq": "QQ音乐",
    "netease": "网易云音乐",
    "kugou": "酷狗音乐",
    "kuwo": "酷我音乐",
    "5sing": "5sing",
}

PLAYLIST_NAME_PREFIX = "封茗囧菌数据汇总库-"
MAX_PLAYLIST_NAME_LENGTH = 60
# 网易云网页接口标题宽度上限：汉字 / 全角符号计 2，ASCII 计 1；超限返回 code 400
NETEASE_MAX_NAME_WIDTH = 40


def default_playlist_name(value: str) -> str:
    """为选中的活动生成可编辑默认名，不用于重写用户输入。"""
    title = str(value or "").strip()
    return (PLAYLIST_NAME_PREFIX + title)[:MAX_PLAYLIST_NAME_LENGTH] if title else ""


def validate_playlist_name(value: str) -> str:
    """校验最终歌单名，保留用户对默认前缀的删除与修改。"""
    if type(value) is not str or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value):
        raise ValueError("歌单名称必须是无控制字符的文本")
    name = value.strip()
    if not name:
        raise ValueError("请填写歌单名称")
    if len(name) > MAX_PLAYLIST_NAME_LENGTH:
        raise ValueError(f"歌单名称不能超过 {MAX_PLAYLIST_NAME_LENGTH} 个字符")
    return name


def playlist_name_width(value: str) -> int:
    """平台的标题显示宽度：ASCII 计 1，其余（汉字 / 全角符号等）计 2。"""
    return sum(1 if ord(char) < 128 else 2 for char in str(value or ""))


def fit_playlist_name(platform: str, value: str) -> str:
    """按平台标题上限适配已校验的歌单名；超限仅截短该平台名称并加省略号。"""
    name = validate_playlist_name(value)
    if ((platform or "").strip().lower() != "netease"
            or playlist_name_width(name) <= NETEASE_MAX_NAME_WIDTH):
        return name
    suffix = "…"
    limit = NETEASE_MAX_NAME_WIDTH - playlist_name_width(suffix)
    chars = []
    width = 0
    for char in name:
        char_width = 1 if ord(char) < 128 else 2
        if width + char_width > limit:
            break
        chars.append(char)
        width += char_width
    trimmed = "".join(chars).rstrip()
    return (trimmed + suffix) if trimmed else name[:1]


_LINK_KEYS = {
    "qq": ("qq", "QQ音乐", "QQ音乐链接"),
    "netease": ("netease", "网易云音乐", "网易云音乐链接"),
    "kugou": ("kugou", "酷狗音乐", "酷狗音乐链接"),
    "kuwo": ("kuwo", "酷我音乐", "酷我音乐链接"),
    "5sing": ("5sing", "5sing链接"),
}

_VERSION_RULES = (
    ("和声伴奏", ("和声伴奏",)),
    ("伴奏", ("伴奏", "instrumental", "off vocal", "offvocal")),
    ("live", ("live", "现场")),
    ("remix", ("remix", "混音")),
    ("dj", ("dj",)),
    ("cover", ("cover", "翻唱")),
    ("片段", ("片段",)),
    ("demo", ("demo",)),
)


@dataclass
class SourceSong:
    title: str
    artist: str = ""
    album: str = ""
    song_id: str = ""
    platform: str = ""
    raw: Optional[SongInfo] = None
    links: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        data = {
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "song_id": self.song_id,
            "platform": self.platform,
        }
        links = {key: value for key, value in self.links.items() if value}
        if links:
            data["links"] = links
        return data


@dataclass
class MatchItem:
    source: SourceSong
    status: str = ""  # matched / uncertain / missing / duplicate
    target: Optional[SongInfo] = None
    score: float = 0.0
    candidates: list[tuple[SongInfo, float]] = field(default_factory=list)
    note: str = ""
    # 逐首写入勾选：None = 按状态默认（已匹配写入、待确认不写入），
    # True / False = 用户在结果表里手动勾选的结果，写入时以此为准。
    selected: Optional[bool] = None

    @property
    def selectable(self) -> bool:
        """结果表里能否勾选：只有找到了平台曲目且不是重复的才有可写入对象。"""
        return bool(self.target) and self.status in ("matched", "uncertain")

    def is_selected(self, include_uncertain: bool = False) -> bool:
        if not self.selectable:
            return False
        if self.selected is None:
            return self.status == "matched" or bool(include_uncertain)
        return bool(self.selected)

    def to_dict(self) -> dict:
        return {
            "source": self.source.to_dict(),
            "status": self.status,
            "score": round(self.score, 4),
            "target": _song_brief(self.target),
            "candidates": [
                {"song": _song_brief(song), "score": round(score, 4)}
                for song, score in self.candidates[:3]
            ],
            "note": self.note,
            "selectable": self.selectable,
            "selected": self.is_selected(False),
        }


@dataclass
class PlatformPlan:
    platform: str
    playlist_name: str
    items: list[MatchItem]
    writer: BasePlaylistWriter
    source_label: str = ""

    @property
    def platform_name(self) -> str:
        return self.writer.platform_name or PLATFORM_NAMES.get(self.platform, self.platform)

    def counts(self) -> dict[str, int]:
        counts = {"matched": 0, "uncertain": 0, "missing": 0, "duplicate": 0}
        for item in self.items:
            counts[item.status] = counts.get(item.status, 0) + 1
        return counts

    def selected(self, include_uncertain: bool = False) -> list[MatchItem]:
        return [item for item in self.items if item.is_selected(include_uncertain)]

    def select_all(self, include_uncertain: bool = False) -> int:
        """按默认规则把可勾选曲目全部勾上（未找到 / 重复的无法勾选）。"""
        count = 0
        for item in self.items:
            if not item.selectable:
                item.selected = False
                continue
            item.selected = item.status == "matched" or bool(include_uncertain)
            if item.selected:
                count += 1
        return count

    def clear_selection(self) -> None:
        for item in self.items:
            item.selected = False

    def selected_count(self, include_uncertain: bool = False) -> int:
        return len(self.selected(include_uncertain))

    def to_dict(self) -> dict:
        return {
            "platform": self.platform,
            "platform_name": self.platform_name,
            "playlist_name": self.playlist_name,
            "source": self.source_label,
            "experimental": self.writer.experimental,
            "counts": self.counts(),
            "items": [item.to_dict() for item in self.items],
        }


@dataclass
class ApplyResult:
    platform: str
    playlist_name: str
    playlist_id: str = ""
    playlist_url: str = ""
    added: list[str] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    stopped: str = ""
    sort_error: str = ""
    reused: bool = False     # True = 复用了账号里同名的旧歌单，没有新建

    def to_dict(self) -> dict:
        return {
            "platform": self.platform,
            "playlist_name": self.playlist_name,
            "playlist_id": self.playlist_id,
            "playlist_url": self.playlist_url,
            "added": self.added,
            "failed": self.failed,
            "skipped": self.skipped,
            "stopped": self.stopped,
            "sort_error": self.sort_error,
            "reused": self.reused,
        }


def get_scraper(platform: str):
    platform = (platform or "").strip().lower()
    cls = SOURCE_SCRAPERS.get(platform)
    if not cls:
        raise ValueError(f"不支持的来源平台：{platform}")
    return cls()


def get_writer(platform: str) -> BasePlaylistWriter:
    platform = (platform or "").strip().lower()
    writer = WRITERS.get(platform)
    if not writer:
        raise ValueError(f"不支持的目标平台：{platform}")
    return writer


def get_login_jar(platform: str) -> dict[str, str]:
    """只读获取目标平台当前登录态；未登录时抛 AuthRequiredError。"""
    from .playlist.base import cookie_from_auth

    return cookie_from_auth(platform)


def login_slot_label(platform: str) -> str:
    """建单实际使用的账号（网易云分权：歌单账号优先，未配置时用主账号）。"""
    if (platform or "").strip().lower() != "netease":
        return ""
    from auth import netease_playlist_configured

    return ("网易云（歌单创建）" if netease_playlist_configured()
            else "网易云（会员下载）主账号")


def capabilities() -> list[dict]:
    rows = []
    for platform, writer in WRITERS.items():
        rows.append({
            "platform": platform,
            "name": writer.platform_name,
            "supports_create": writer.supports_create,
            "available": writer.available,
            "experimental": writer.experimental,
            "verified": writer.verified,
            "note": writer.note,
            "batch_size": writer.batch_size,
        })
    return rows


def supported_targets() -> list[str]:
    return [platform for platform, writer in WRITERS.items() if writer.supports_create]


def detect_platform(text: str) -> str:
    value = (text or "").strip().lower()
    if "5sing.kugou.com" in value or "5sing.com" in value:
        return "5sing"
    if "y.qq.com" in value or "qq.com" in value:
        return "qq"
    if "music.163.com" in value:
        return "netease"
    if "kugou.com" in value:
        return "kugou"
    if "kuwo.cn" in value:
        return "kuwo"
    return ""


def read_source_playlist(platform: str, url_or_id: str) -> tuple[list[SourceSong], str]:
    scraper = get_scraper(platform)
    value = (url_or_id or "").strip()
    playlist_id = ""
    try:
        playlist_id = scraper.extract_playlist_id(value)
    except NotImplementedError:
        playlist_id = ""
    if not playlist_id:
        playlist_id = value
    playlist = scraper.get_playlist(playlist_id)
    if not playlist:
        raise ValueError(f"未能读取{PLATFORM_NAMES.get(platform, platform)}歌单：{url_or_id}")
    songs = [
        SourceSong(
            title=song.song_name or song.title,
            artist=song.singer,
            album=song.album_name,
            song_id=song.song_id,
            platform=platform,
            raw=song,
        )
        for song in playlist.songs
        if (song.song_name or song.title)
    ]
    return songs, playlist.name or playlist_id


def read_source_complete_songs(path: str | Path | None = None) -> tuple[list[SourceSong], str]:
    """从腾讯文档「完整歌曲」本地快照取歌。

    快照里的平台链接是官方歌曲 ID，匹配时优先直连，比纯搜索稳定；
    链接缺失的平台才回退官方搜索接口。
    """
    from toolbox.music_complete_songs import load_complete_songs

    rows = load_complete_songs(path)
    if not rows:
        raise ValueError("本地没有「完整歌曲」快照，请先在腾讯文档页完成一次同步")

    sources: list[SourceSong] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        title = (row.get("title") or "").strip()
        if not title:
            continue
        artist = (row.get("singer") or "").strip()
        key = (title.lower(), artist.lower())
        if key in seen:
            continue
        seen.add(key)
        links = {platform: str(url).strip()
                 for platform, url in (row.get("links") or {}).items() if url}
        sources.append(SourceSong(
            title=title,
            artist=artist,
            album=(row.get("album") or "").strip(),
            links=links,
        ))
    if not sources:
        raise ValueError("「完整歌曲」快照中没有可用歌曲")
    return sources, f"完整歌曲快照（{len(sources)} 首）"


OFFLINE_EVENT_DOC = "DRnd3bkhkQUR1aEJr"
OFFLINE_EVENT_TAB = "ss_e1kkm2"
_SONG_NO_RE = re.compile(r"^\s*\d+\s*[.、,，:：]\s*")


def _tables_db_path() -> Path:
    from toolbox.tcdoc import config as tcdoc_config
    return Path(tcdoc_config.tables_db_path())


def _event_date_text(value) -> str:
    text = _text_value(value)
    match = re.search(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", text)
    if not match:
        return text[:10]
    try:
        return datetime(*(int(part) for part in match.groups())).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return text[:10]


def _event_sort_key(event: dict) -> tuple[int, int]:
    """活动日期降序；同日或无日期时按快照行号倒序。"""
    try:
        ordinal = datetime.strptime(str(event.get("date") or ""), "%Y-%m-%d").toordinal()
    except (TypeError, ValueError):
        ordinal = 0
    try:
        row_no = int(event.get("row_no") or 0)
    except (TypeError, ValueError):
        row_no = 0
    return ordinal, row_no


def load_offline_events(path: str | Path | None = None) -> list[dict]:
    """读取腾讯文档「线下活动」本地快照（只读），返回活动与演唱曲目。"""
    db = Path(path) if path else _tables_db_path()
    if not db.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT row_no, record_id, data_json FROM rows "
                "WHERE tab_id=? ORDER BY row_no",
                (OFFLINE_EVENT_TAB,)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []

    events: list[dict] = []
    for row_no, record_id, payload in rows:
        try:
            values = json.loads(payload or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        name = _text_value(values.get("活动名称"))
        if not name:
            continue
        songs = _parse_event_songs(values)
        events.append({
            "row_no": row_no,
            "record_id": str(record_id or ""),
            "name": name,
            "date": _event_date_text(values.get("活动日期")),
            "city": _text_value(values.get("城市")),
            "songs": songs,
            "song_count": len(songs),
        })
    events.sort(key=_event_sort_key, reverse=True)
    return events


def read_source_event(row_no: int, path: str | Path | None = None) -> tuple[list[SourceSong], str]:
    """把某场线下活动的演唱曲目转成来源歌曲，并用「完整歌曲」补官方链接。"""
    events = load_offline_events(path)
    event = next((item for item in events if int(item["row_no"]) == int(row_no)), None)
    if not event:
        raise ValueError("没有找到该线下活动，请刷新腾讯文档快照后重试")
    if not event["songs"]:
        raise ValueError(f"活动「{event['name']}」没有登记演唱曲目")

    index = _complete_song_index(path)
    sources: list[SourceSong] = []
    for title in event["songs"]:
        matched = index.get(_normalize_title(title)) or _find_song(index, title)
        links = dict((matched or {}).get("links") or {})
        singer = (matched or {}).get("singer") or ""
        if "封茗囧菌" not in singer:
            # 活动曲目都是她本人演唱，完整歌曲里的原唱歌手不参与匹配
            singer = "封茗囧菌"
        sources.append(SourceSong(
            title=title,
            artist=singer,
            album=(matched or {}).get("album") or "",
            links={platform: url for platform, url in links.items() if url},
        ))
    label = f"线下活动「{event['name']}」（{len(sources)} 首）"
    return sources, label


def _complete_song_index(path: str | Path | None = None) -> dict[str, dict]:
    from toolbox.music_complete_songs import load_complete_songs

    index: dict[str, dict] = {}
    for row in load_complete_songs(path):
        key = _normalize_title(row.get("title") or "")
        if key:
            index.setdefault(key, row)
    return index


def _find_song(index: dict[str, dict], title: str) -> dict:
    key = _normalize_title(title)
    if not key:
        return {}
    for name, row in index.items():
        if key in name or name in key:
            return row
    return {}


def _parse_event_songs(values: dict) -> list[str]:
    raw = _text_value(values.get("标准化曲目"))
    if raw:
        parts = re.split(r"[、,，;；\n]+", raw)
    else:
        parts = _text_value(values.get("演唱曲目")).splitlines()
    songs: list[str] = []
    for part in parts:
        text = _SONG_NO_RE.sub("", part or "").strip()
        text = text.strip("《》 \t")
        if text and text not in songs:
            songs.append(text)
    return songs


def _text_value(value) -> str:
    if isinstance(value, list):
        return "、".join(_text_value(item) for item in value if _text_value(item))
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or "").strip()
    return str(value or "").strip()


def report_dir(*, create=True) -> Path:
    """预览、执行和恢复共用同一报告目录，查询历史时不创建。"""
    from toolbox.config_manager import export_output_dir
    return export_output_dir("music_info", "歌曲合集", create=create)


def write_report(path: str | Path, data: dict) -> None:
    from toolbox.playlist_report_output import write_report_json
    write_report_json(path, data)


def plan_fingerprint(platform: str, playlist_name: str, selected: list[dict]) -> str:
    """Canonical original selection fingerprint shared by journal and recovery.

    selected contains ordered {song_id, title} pairs from the actual execution
    selection, including explicitly selected uncertain matches.
    """
    data = {"platform": platform, "playlist_name": playlist_name, "selected": selected}
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def find_existing_playlist(platform: str, playlist_name: str) -> str:
    """在历史执行报告里找同平台、同名歌单，返回最近一次的 playlist_id。

    用于重跑时复用账号里已经建好的歌单：调用方还会用平台接口核对它是否
    还在、名字是否一致，核对不通过再新建。
    """
    name = str(playlist_name or "").strip()
    if not name:
        return ""
    try:
        paths = sorted(report_dir(create=False).glob("result_*.json"), reverse=True)
    except OSError:
        return ""
    for path in paths:
        data = load_journal(path)
        results = data.get("results")
        if type(results) is not list or len(results) > 100:
            continue
        for item in results:
            if not isinstance(item, dict):
                continue
            if str(item.get("platform") or "") != platform:
                continue
            if str(item.get("playlist_name") or "").strip() != name:
                continue
            raw_id = item.get("playlist_id")
            ident = str(raw_id).strip() if type(raw_id) in (str, int) else ""
            if (re.fullmatch(r"[1-9][0-9]{0,19}", ident)
                    and not (platform == "qq" and ident == "201")):
                return ident
    return ""


def read_source_file(path: str | Path) -> list[SourceSong]:
    from .playlist_source_input import read_source_input

    source = read_source_input(path)
    if source.kind == "json":
        return _sources_from_json(source.items)
    return _rows_to_sources(source.rows)


def build_plan(platform: str, songs: list[SourceSong], playlist_name: str, *,
               scraper=None, min_score: float = 0.72, uncertain_score: float = 0.55,
               search_limit: int = 5, search_interval: float = 0.35,
               progress: Optional[Callable[[int, int, SourceSong, MatchItem], None]] = None,
               cancel=None) -> PlatformPlan:
    if type(platform) is not str or platform not in SOURCE_SCRAPERS:
        raise ValueError("目标平台无效")
    playlist_name = fit_playlist_name(platform, playlist_name)
    if (type(songs) is not list or len(songs) > 10000
            or any(not isinstance(source, SourceSong) for source in songs)):
        raise ValueError("来源歌曲数量或类型无效")
    for source in songs:
        if (any(type(value) is not str or len(value) > 4096 for value in (
                source.title, source.artist, source.album, source.song_id, source.platform))
                or not source.title.strip()):
            raise ValueError("来源歌曲字段无效")
    if any(type(value) not in (int, float) or not math.isfinite(value)
           or not 0 <= value <= 1 for value in (min_score, uncertain_score)):
        raise ValueError("匹配分数必须为 0 到 1 之间的有限数值")
    if type(search_limit) is not int or not 1 <= search_limit <= 20:
        raise ValueError("搜索候选数量必须为 1 到 20 之间的整数")
    if (type(search_interval) not in (int, float) or not math.isfinite(search_interval)
            or not 0 <= search_interval <= 10):
        raise ValueError("搜索间隔必须为 0 到 10 之间的有限数值")
    writer = get_writer(platform)
    if not writer.supports_create:
        raise UnsupportedPlatformError(
            f"{writer.platform_name}没有公开的歌单创建接口，暂不支持",
            platform=platform, phase="plan",
        )
    scraper = scraper or get_scraper(platform)
    items: list[MatchItem] = []
    used_ids: dict[str, int] = {}
    total = len(songs)
    for index, source in enumerate(songs, 1):
        if cancel is not None and cancel.is_set():
            break
        item = _match_one(
            platform, source, scraper,
            min_score=min_score, uncertain_score=uncertain_score,
            search_limit=search_limit,
        )
        if item.target and item.status in ("matched", "uncertain"):
            previous = used_ids.get(item.target.song_id)
            if previous:
                item.status = "duplicate"
                item.note = f"与第 {previous} 首匹配到同一首歌，已跳过"
            else:
                used_ids[item.target.song_id] = index
        items.append(item)
        if progress:
            progress(index, total, source, item)
        if search_interval and index < total:
            end = time.monotonic() + search_interval
            while time.monotonic() < end:
                if cancel is not None and cancel.is_set():
                    break
                time.sleep(min(0.1, max(0.0, end - time.monotonic())))
    return PlatformPlan(
        platform=platform,
        playlist_name=playlist_name,
        items=items,
        writer=writer,
        source_label="",
    )


def apply_plan(plan: PlatformPlan, cookie: dict[str, str], *,
               transport=None, include_uncertain: bool = False,
               interval: float = 0.8,
               on_progress: Optional[Callable[[int, int, str], None]] = None,
               journal_path: str | Path | None = None,
               journal_metadata: dict | None = None,
               resume: dict | None = None,
               cancel=None) -> ApplyResult:
    if (not isinstance(plan, PlatformPlan) or type(plan.platform) is not str
            or plan.platform not in SOURCE_SCRAPERS
            or not isinstance(plan.writer, BasePlaylistWriter)
            or plan.writer.platform != plan.platform
            or type(plan.items) is not list or len(plan.items) > 10000
            or type(include_uncertain) is not bool
            or any(not isinstance(item, MatchItem)
                   or item.selected is not None and type(item.selected) is not bool
                   for item in plan.items)):
        raise ValueError("歌单计划、平台绑定或选择参数无效")
    # A local journal is an untrusted historical hint, not proof that the
    # current account owns its target. Verified recovery has a separate use
    # case which binds the account, original selection and live playlist.
    if resume is not None:
        raise PlaylistWriteError(
            "旧式断点记录缺少账号、原计划与远端归属核验，已拒绝；请使用已验证的日志恢复",
            platform=plan.platform, phase="resume")
    plan.playlist_name = validate_playlist_name(plan.playlist_name)
    if (type(interval) not in (int, float) or not math.isfinite(interval)
            or not 0 <= interval <= 30):
        raise ValueError("加歌间隔必须为 0 到 30 之间的有限数值")
    selected = plan.selected(include_uncertain)
    result = ApplyResult(platform=plan.platform, playlist_name=plan.playlist_name)

    def stop_if_cancelled() -> bool:
        if cancel is None or not cancel.is_set():
            return False
        result.stopped = "已手动停止"
        return True

    if stop_if_cancelled():
        return result
    if plan.platform == "5sing" and journal_metadata is not None:
        # Deterministic normalization only. Legacy or hand-built unresolved
        # plans fail before creating a playlist or making any remote write.
        normalized = [plan.writer.normalize_native_song(item.target) for item in selected]
        if len({song.song_id for song in normalized}) != len(normalized):
            raise ParseChangedError("5sing 计划存在重复曲目，请重新预览",
                                    platform="5sing", phase="plan")
        for item, song in zip(selected, normalized):
            item.target = song
    binding = None
    if journal_metadata is not None:
        # Opt-in v1 metadata is owned here; callers cannot override result fields
        # or supply a fingerprint for a different effective selection.
        if not journal_path:
            raise ValueError("恢复日志绑定需要有效日志路径")
        if (plan.platform not in ("netease", "qq", "5sing") or not isinstance(journal_metadata, dict)
                or set(journal_metadata) != {"account_id", "preview_report"}):
            raise ValueError("恢复日志绑定参数无效")
        account_id = journal_metadata["account_id"]
        report = journal_metadata["preview_report"]
        if (not isinstance(account_id, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", account_id)
                or not isinstance(report, str) or not re.fullmatch(r"preview_[A-Za-z0-9_\-]{1,140}\.json", report)):
            raise ValueError("恢复日志账号或预览报告标识无效")
        binding = {"resume_schema": 1, "account_id": account_id, "preview_report": report,
                   "plan_sha256": plan_fingerprint(plan.platform, plan.playlist_name, [
                       {"song_id": item.target.song_id,
                        "title": item.target.song_name or item.target.title}
                       for item in selected if item.target])}
    if not selected:
        return result

    remaining = list(selected)
    # Ordinary creation can reuse a prior same-name target after the platform
    # confirms it still exists for this request. A failed or unsupported check
    # is never treated as proof. Bound recovery keeps its separate target rules.
    if stop_if_cancelled():
        return result
    playlist_id = ""
    checker = getattr(plan.writer, "playlist_exists_ordinary", plan.writer.playlist_exists)
    if (not binding and getattr(checker, "__func__", None) is not BasePlaylistWriter.playlist_exists):
        reusable = find_existing_playlist(plan.platform, plan.playlist_name)
        if reusable:
            try:
                still_there = checker(reusable, cookie, name=plan.playlist_name, transport=transport)
            except Exception:
                still_there = False
            if still_there is True:
                playlist_id = reusable
                result.reused = True
    if stop_if_cancelled():
        return result
    if not playlist_id:
        playlist_id = plan.writer.create_playlist(
            plan.playlist_name, cookie, transport=transport)
    result.playlist_id = playlist_id
    if binding:
        # Persist target and original binding before the first remote add. Even
        # a timeout in that first batch can then be reconciled from live state.
        _write_journal(journal_path, result, metadata=binding)
    if stop_if_cancelled():
        _write_journal(journal_path, result, metadata=binding)
        return result

    # 复用的歌单里可能已经有这些歌：已存在的不再重复添加，否则数量会翻倍
    try:
        present = plan.writer.playlist_song_ids(playlist_id, cookie, transport=transport)
        if (type(present) not in (set, list, tuple) or len(present) > 100000
                or any(type(ident) is not str or not ident or len(ident) > 256 for ident in present)):
            raise ValueError
        present = set(present)
    except Exception:
        if binding:
            result.stopped = "无法核对远端歌单内容，已停止添加；请核对歌单与执行报告"
            _write_journal(journal_path, result, metadata=binding)
            return result
        # Ordinary creation retains its established best-effort deduplication.
        # Failure of this optional read must not prevent adding the selection.
        present = set()
    if present:
        kept = []
        normalized = {str(x).upper() for x in present if x}
        for item in remaining:
            if item.target and str(item.target.song_id).upper() in normalized:
                result.skipped.append({
                    "song": item.target.song_name if item.target else item.source.title,
                    "reason": "歌单里已有这首歌",
                })
            else:
                kept.append(item)
        remaining = kept

    # QQ 等平台会把新歌插到最前，按来源顺序逐首添加会得到倒序；
    # 对这类平台反向添加，最终顺序才与来源一致。
    add_sequence = list(reversed(remaining)) if plan.writer.prepend else remaining
    total = len(add_sequence)
    done = 0
    batch_size = 1 if plan.writer.prepend else max(1, int(plan.writer.batch_size or 50))
    for start in range(0, total, batch_size):
        if cancel is not None and cancel.is_set():
            result.stopped = "已手动停止"
            for item in add_sequence[start:]:
                result.skipped.append({
                    "song": item.target.song_name if item.target else item.source.title,
                    "reason": result.stopped,
                })
            _write_journal(journal_path, result, metadata=binding)
            break
        batch = add_sequence[start:start + batch_size]
        batch_songs = [item.target for item in batch if item.target]
        try:
            add_songs = (plan.writer.add_songs if binding else
                         getattr(plan.writer, "add_songs_ordinary", plan.writer.add_songs))
            added = add_songs(
                playlist_id, batch_songs, cookie, transport=transport,
            )
            result.added.extend(added.added)
            for name, reason in added.failed:
                result.failed.append({"song": name, "reason": reason})
        except (AuthRequiredError, RateLimitedError, UnsupportedPlatformError,
                ParseChangedError, PlatformRejectedError) as exc:
            result.stopped = str(exc)
            for item in add_sequence[start:]:
                result.skipped.append({
                    "song": item.target.song_name if item.target else item.source.title,
                    "reason": result.stopped,
                })
            _write_journal(journal_path, result, metadata=binding)
            break
        except PlaylistWriteError as exc:
            result.failed.append({"song": f"第 {start + 1}-{start + len(batch)} 首", "reason": str(exc)})
        done += len(batch)
        if on_progress:
            on_progress(done, total, f"已添加 {len(result.added)} 首")
        _write_journal(journal_path, result, metadata=binding)
        if interval and done < total:
            end = time.monotonic() + interval
            while time.monotonic() < end:
                if stop_if_cancelled():
                    break
                time.sleep(min(0.1, max(0.0, end - time.monotonic())))

    added_set = set(result.added)
    if plan.platform == "5sing" and not binding:
        # Ordinary 5sing resolves shared hashes at write time. Its confirmed
        # native IDs differ from the preview IDs and must not disappear here.
        result.added = list(dict.fromkeys(result.added))
    else:
        result.added = [
            item.target.song_id for item in selected
            if item.target and item.target.song_id in added_set
        ]
    if stop_if_cancelled():
        _write_journal(journal_path, result, metadata=binding)
        return result
    if not result.stopped and plan.writer.supports_sort and selected:
        ordered_ids = [item.target.song_id for item in selected if item.target]
        try:
            plan.writer.sort_songs(playlist_id, ordered_ids, cookie,
                                   transport=transport)
        except PlaylistWriteError as exc:
            result.sort_error = str(exc)
    # 歌单公开链接：QQ 需要把 dirId 换成 tid，酷狗只有已分配 specialid 才有网页页
    if stop_if_cancelled():
        _write_journal(journal_path, result, metadata=binding)
        return result
    try:
        result.playlist_url = str(plan.writer.playlist_url(
            playlist_id, cookie, name=plan.playlist_name,
            transport=transport) or "").strip()
    except Exception:  # noqa: BLE001 - 拿不到链接不影响已写入的歌单
        result.playlist_url = ""
    return result


def load_journal(path: str | Path) -> dict:
    try:
        target = Path(path)
        if target.is_symlink() or getattr(target, "is_junction", lambda: False)():
            return {}
        with target.open("rb") as stream:
            raw = stream.read(32 * 1024 * 1024 + 1)
        if len(raw) > 32 * 1024 * 1024:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def match_score(source: SourceSong, candidate: SongInfo) -> float:
    norm_source = _normalize_title(source.title)
    norm_candidate = _normalize_title(candidate.song_name or candidate.title)
    if not norm_source or not norm_candidate:
        return 0.0
    if norm_source == norm_candidate:
        title_score = 1.0
    elif norm_source in norm_candidate or norm_candidate in norm_source:
        title_score = 0.9
    else:
        title_score = SequenceMatcher(None, norm_source, norm_candidate).ratio()

    if source.artist:
        norm_artist = _normalize_artist(source.artist)
        cand_artist = _normalize_artist(candidate.singer)
        if not norm_artist or not cand_artist:
            artist_score = 0.5
        elif norm_artist == cand_artist:
            artist_score = 1.0
        elif norm_artist in cand_artist or cand_artist in norm_artist:
            artist_score = 0.85
        else:
            artist_score = SequenceMatcher(None, norm_artist, cand_artist).ratio() * 0.7
        # 歌手权重高于歌名：避免同名翻唱被当成原曲加进合集
        score = title_score * 0.65 + artist_score * 0.35
    else:
        score = title_score

    if _version_tokens(source.title) != _version_tokens(candidate.song_name or candidate.title):
        # 原曲与伴奏/DJ/Live 等版本不能互相替代，压到默认阈值以下
        score = min(score - 0.2, 0.68)
    return max(0.0, min(1.0, score))


def _match_one(platform: str, source: SourceSong, scraper, *,
               min_score: float, uncertain_score: float, search_limit: int) -> MatchItem:
    if source.platform == platform and source.song_id and source.raw:
        return MatchItem(source=source, status="matched", target=source.raw, score=1.0,
                         note="同平台直接使用原歌曲 ID")
    link = (source.links or {}).get(platform, "")
    if link:
        extract = getattr(scraper, "extract_song_id", None)
        try:
            linked_id = extract(link) if extract else ""
        except NotImplementedError:
            linked_id = ""
        linked_extra = {}
        if not linked_id:
            # 链接里不带平台 ID（如酷狗 m.kugou.com/mixsong/<短码>.html）时，
            # 交给平台自己解析一次，解析成功就不用再搜索匹配
            resolver = getattr(scraper, "resolve_link_ids", None)
            if resolver:
                try:
                    resolved = resolver(link) or {}
                except Exception:  # noqa: BLE001 - 解析失败退回搜索
                    resolved = {}
                linked_id = str(resolved.get("song_id") or "")
                linked_extra = resolved.get("extra") or {}
        if linked_id:
            return MatchItem(
                source=source,
                status="matched",
                target=SongInfo(
                    song_id=linked_id,
                    song_name=source.title,
                    title=source.title,
                    singer=source.artist,
                    album_name=source.album,
                    platform=platform,
                    platform_name=getattr(scraper, "platform_name", "") or PLATFORM_NAMES.get(platform, platform),
                    url=link,
                    extra=dict(linked_extra),
                ),
                score=1.0,
                note="使用完整歌曲表中的平台链接",
            )
    query = f"{source.title} {source.artist}".strip()
    candidates = scraper.search_song(query, limit=search_limit) or []
    # 歌手名可能让搜索漏掉原曲（平台只收录翻唱/别名），高分不足时再用纯歌名补搜
    if source.artist:
        best_so_far = max((match_score(source, song) for song in candidates), default=0.0)
        if best_so_far < min_score:
            seen_ids = {song.song_id for song in candidates}
            for song in scraper.search_song(source.title, limit=search_limit) or []:
                if song.song_id not in seen_ids:
                    seen_ids.add(song.song_id)
                    candidates.append(song)
    scored = sorted(
        ((song, match_score(source, song)) for song in candidates),
        key=lambda pair: pair[1],
        reverse=True,
    )
    best_song, best_score = scored[0] if scored else (None, 0.0)
    item = MatchItem(source=source, target=best_song, score=best_score,
                     candidates=scored[:3])
    if best_song and best_score >= min_score:
        item.status = "matched"
    elif best_song and best_score >= uncertain_score:
        item.status = "uncertain"
        item.note = "相似度不足，需人工确认"
    else:
        item.status = "missing"
        item.target = None
        item.note = "未找到足够相似的歌曲"
    return item


def _write_journal(path, result: ApplyResult, *, metadata: dict | None = None) -> None:
    """Sole journal writer: legacy schema plus optional v1 original-plan binding.

    Reports under music_info/歌曲合集 are derived execution records, not account
    storage. No existing journal is migrated. Opt-in binding failures stop the
    caller; legacy callers retain their established best-effort write behavior.
    """
    if not path:
        return
    from toolbox.playlist_report_output import write_report_json
    try:
        write_report_json(path, {
            **result.to_dict(),
            **(metadata or {}),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }, indent=1)
    except Exception:
        if metadata:
            raise OSError("执行日志保存失败，已停止后续添加；请核对歌单与执行报告") from None


def _song_brief(song: Optional[SongInfo]) -> dict:
    if not song:
        return {}
    return {
        "song_id": song.song_id,
        "song_name": song.song_name or song.title,
        "singer": song.singer,
        "album_name": song.album_name,
        "duration": song.duration,
        "url": song.url,
    }


def _normalize_title(text: str) -> str:
    value = (text or "").lower().strip()
    value = re.sub(r"[\(\)\[\]【】（）]", "", value)
    value = re.sub(r"[^\w\u4e00-\u9fff]+", "", value, flags=re.UNICODE)
    return value


def _normalize_artist(text: str) -> str:
    value = (text or "").lower()
    value = re.sub(r"[^\w\u4e00-\u9fff]+", "", value, flags=re.UNICODE)
    return value


def _version_tokens(text: str) -> set[str]:
    lowered = (text or "").lower()
    tokens: set[str] = set()
    for label, needles in _VERSION_RULES:
        if any(needle in lowered for needle in needles):
            tokens.add(label)
    return tokens


def _sources_from_json(data: list) -> list[SourceSong]:
    sources: list[SourceSong] = []
    seen: dict[tuple[str, str], SourceSong] = {}
    for item in data:
        links: dict[str, str] = {}
        if isinstance(item, str):
            title = item.strip()
            artist = album = ""
        elif isinstance(item, dict):
            title = _first_value(item, "title", "song_name", "name", "歌名", "歌曲", "歌曲名称")
            artist = _first_value(item, "artist", "singer", "歌手", "演唱者")
            album = _first_value(item, "album", "album_name", "专辑", "所属专辑")
            raw_links = item.get("links")
            if isinstance(raw_links, dict):
                links.update({str(key).lower(): str(value).strip()
                              for key, value in raw_links.items() if value})
            for platform, keys in _LINK_KEYS.items():
                for key in keys:
                    value = item.get(key)
                    if value not in (None, ""):
                        links[platform] = str(value).strip()
                        break
        else:
            continue
        if not title:
            continue
        links = {key: value for key, value in links.items() if value}
        dedup_key = (title.lower(), artist.lower())
        if dedup_key in seen:
            seen[dedup_key].links.update(links)
            continue
        source = SourceSong(title=title, artist=artist, album=album, links=links)
        seen[dedup_key] = source
        sources.append(source)
    return sources


def _rows_from_xlsx(path: Path) -> list[list[str]]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise ValueError("读取 Excel 需要 openpyxl") from exc
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        return [
            ["" if cell is None else str(cell).strip() for cell in row]
            for row in sheet.iter_rows(values_only=True)
        ]
    finally:
        workbook.close()


def _rows_from_text(path: Path) -> list[list[str]]:
    rows = []
    with path.open("r", encoding="utf-8-sig") as stream:
        for line in stream:
            value = line.strip()
            if not value or value.startswith("#"):
                continue
            parts = re.split(r"\t|\s+\|\s+|\s+-\s+|\s+—\s+", value, maxsplit=2)
            rows.append([part.strip() for part in parts])
    return rows


def _rows_to_sources(rows: list[list[str]]) -> list[SourceSong]:
    if not rows:
        return []
    title_index, artist_index, album_index = 0, 1, 2
    first = [str(cell or "").strip().lower() for cell in rows[0]]
    header_hit = any(cell in ("歌名", "歌曲", "标题", "title", "song", "song_name")
                     for cell in first)
    if header_hit:
        title_index = _column_index(first, ("歌名", "歌曲", "标题", "title", "song", "song_name"))
        artist_index = _column_index(first, ("歌手", "艺人", "artist", "singer"))
        album_index = _column_index(first, ("专辑", "album", "album_name"))
        rows = rows[1:]
    sources: list[SourceSong] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        title = _cell(row, title_index)
        if not title:
            continue
        artist = _cell(row, artist_index) if artist_index >= 0 else ""
        album = _cell(row, album_index) if album_index >= 0 else ""
        key = (title.strip().lower(), artist.strip().lower())
        if key in seen:
            continue
        seen.add(key)
        sources.append(SourceSong(title=title, artist=artist, album=album))
    return sources


def _column_index(row: list[str], names: tuple[str, ...]) -> int:
    for index, cell in enumerate(row):
        if cell in names:
            return index
    return -1


def _cell(row: list[str], index: int) -> str:
    if 0 <= index < len(row):
        return str(row[index] or "").strip()
    return ""


def _first_value(item: dict, *keys: str) -> str:
    for key in keys:
        value = item.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return ""
