"""
======================================================================
  基础抓取器 - 抽象基类
  定义: search / get_song_detail / get_album / get_play_url / fetch_full_detail
======================================================================
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Optional

from .models import SongInfo, AlbumInfo, PlaylistInfo
from . import metadata


class BaseScraper(ABC):
    platform: str = "base"
    platform_name: str = "Base"

    @abstractmethod
    def search_song(self, keyword: str, page: int = 1, limit: int = 10) -> list[SongInfo]:
        """仅搜索（不含详情），返回基础 SongInfo 列表"""
        ...

    @staticmethod
    def _search_rows(rows, parse_item: Callable[[dict], SongInfo], *, id_pattern: str) -> list[SongInfo]:
        """逐条解析搜索摘要。非空列表没有可用歌曲时报告格式异常。"""
        from .complete_transport import MetadataHTTPError

        if not isinstance(rows, list):
            raise MetadataHTTPError("parse_changed")
        songs = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                song = parse_item(row)
            except (ValueError, TypeError, AttributeError, KeyError, IndexError, OverflowError):
                continue
            if (not re.fullmatch(id_pattern, song.song_id) or not song.song_id.strip("0")
                    or not song.song_name.strip()):
                continue
            songs.append(song)
        if rows and not songs:
            raise MetadataHTTPError("parse_changed")
        return songs

    @abstractmethod
    def get_song_detail(self, song_id: str) -> Optional[SongInfo]:
        """获取歌曲详情（歌词 + 所有平台字段）"""
        ...

    def _lyrics_only(self, song_id, reader, error):
        """仅在游客补资料时，单曲临时不可用仍可独立查询原 ID 的公开歌词。"""
        from .metadata_http import active, temporarily_unavailable
        if not active() or not temporarily_unavailable(error):
            raise error
        lyrics = reader(song_id)
        if lyrics:
            return SongInfo(song_id=song_id, platform=self.platform, platform_name=self.platform_name,
                            lyrics=lyrics, fetch_warnings=["单曲详情未返回，已保留同一歌曲的歌词"])
        return None

    def get_album(self, album_id: str) -> Optional[AlbumInfo]:
        return None

    def get_playlist(self, playlist_id: str) -> Optional[PlaylistInfo]:
        """获取歌单信息（含歌曲列表），平台未实现时返回 None"""
        return None

    # ---- 专辑搜索 / 专辑 ID 解析（各平台按需实现，未实现返回空） ----
    def search_album(self, keyword: str, limit: int = 30) -> list[AlbumInfo]:
        """按专辑名搜索，返回 AlbumInfo 列表（只填列表展示所需字段）"""
        return []

    @staticmethod
    def extract_album_id(text: str) -> str:
        """从专辑链接或纯 ID 中解析专辑 ID，解析失败返回空串"""
        return ""

    # ---- 歌手主页（返回普通 dict，页面直接消费） ----
    def search_artist(self, keyword: str, limit: int = 10) -> list[dict]:
        """按歌手名搜索。

        每项：{"id", "name", "pic", "song_count", "album_count", "desc"}
        """
        return []

    def get_artist(self, artist_id: str, name: str = "") -> Optional[dict]:
        """歌手主页数据。

        返回：{"id", "name", "pic", "desc", "song_count", "album_count",
               "url", "songs": [SongInfo], "albums": [AlbumInfo]}
        """
        return None

    # ---- 链接/输入解析：从用户输入提取歌曲或歌单 ID ----
    @staticmethod
    def extract_song_id(text: str) -> str:
        raise NotImplementedError

    @staticmethod
    def extract_playlist_id(text: str) -> str:
        raise NotImplementedError

    def get_play_url(self, song_id: str) -> str:
        return ""

    # ---- 按专辑检索 ----
    def search_by_album(self, singer: str, album_name: str, limit: int = 20) -> list[SongInfo]:
        """
        按专辑名检索：先搜索歌手+专辑名，再筛选匹配的专辑。
        返回该专辑下的歌曲列表（基础信息，不含详情）
        """
        keyword = f"{singer} {album_name}"
        candidates = self.search_song(keyword, limit=limit)
        # 模糊匹配专辑名（去空格、大小写不敏感）
        target = album_name.strip().lower()
        matched = []
        for s in candidates:
            cur = (s.album_name or "").strip().lower()
            if not cur:
                continue
            if target == cur:
                matched.append(s)
            elif target in cur:
                matched.append(s)
            elif len(cur) >= max(3, len(target) * 0.6) and cur in target:
                matched.append(s)
        return matched

    # ---- 搜索（不含详情） ----
    def search(self, keyword: str, limit: int = 5) -> list[SongInfo]:
        """搜索歌曲列表（不自动获取详情），供用户选择"""
        songs = self.search_song(keyword, limit=limit)
        for s in songs:
            s.platform_name = self.platform_name
        return songs

    # ---- 获取完整详情（选定后调用） ----
    def fetch_full_detail(self, song: SongInfo) -> Optional[SongInfo]:
        """对已选歌曲获取完整信息：详情 + 歌词 + 专辑 + 播放直链"""
        detail = self.get_song_detail(song.song_id)
        if not detail:
            return song

        detail.platform_name = self.platform_name

        # 将搜索结果的字段作为基础，详情字段填充空白
        merge_song_details(song, detail)

        # 获取专辑
        album_id = song.album_id or detail.album_id
        if album_id and album_id != "0":
            try:
                album = self.get_album(album_id)
                if album:
                    album.platform_name = self.platform_name
                    song.extra["_album"] = album.model_dump()
            except Exception:
                pass

        # 播放直链
        if not song.play_url:
            try:
                song.play_url = self.get_play_url(song.song_id)
            except Exception:
                pass

        return song


# ------------------------------------------------------------------
# 合并：target (搜索结果) 有值则不覆盖，source (详情) 填充空白
_MERGE_FIELDS = (
    "song_name", "singer", "url", "mode", "platform", "platform_name",
    "album_id", "album_name", "lyrics", "duration", "interval",
    "release_date", "cover_url", "language", "play_url",
    "track_no", "disc_no", "bpm", "genre", "publish_time",
    "title", "subtitle", "singer_id", "singer_mid",
    "popularity", "size128", "size320", "sizeflac", "preview_begin", "preview_end",
)

def merge_song_details(target: SongInfo, source: SongInfo):
    """合并同一平台同一首的已取资料；该步骤不申请播放地址。"""
    if (target.platform and source.platform and target.platform != source.platform
            or target.song_id and source.song_id and target.song_id != source.song_id):
        raise ValueError("歌曲详情与检索结果不一致")
    for field in _MERGE_FIELDS:
        src = getattr(source, field, None)
        tgt = getattr(target, field, None)
        missing = not tgt or isinstance(tgt, str) and not metadata.text(tgt)
        if field in {"singer_id", "album_id", "disc_no"} and tgt == "0":
            missing = True
        if field == "lyrics" and src and not metadata.plain_lyrics(tgt):
            missing = True
        if missing and src:
            setattr(target, field, src)
    for field in ("pay", "mv"):
        old, new = getattr(target, field), getattr(source, field)
        for name in type(new).model_fields:
            if getattr(old, name) in (0, "", "0") and getattr(new, name):
                setattr(old, name, getattr(new, name))
    qualities = {file.quality for file in target.files}
    target.files.extend(file for file in source.files if file.quality not in qualities)
    if source.alias and not target.alias:
        target.alias = source.alias
    target.fetch_warnings = list(dict.fromkeys([*target.fetch_warnings, *source.fetch_warnings]))
    if source.extra:
        for k, v in source.extra.items():
            old = target.extra.get(k)
            if old in (None, "", [], {}) or isinstance(old, str) and not metadata.text(old):
                target.extra[k] = v
