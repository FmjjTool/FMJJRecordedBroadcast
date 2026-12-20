"""五平台统一音乐解析门面（L3，Qt-free）。

对外只暴露统一方法，不直连平台协议、不依赖 Qt、不写数据库或凭据。
"""
from __future__ import annotations

from ..models import AlbumInfo, PlaylistInfo, SongInfo
from . import _validation as _v
from .capabilities import (
    PLATFORMS,
    capabilities as _all_capabilities,
    capability as _capability,
    quality_options as _quality_options,
)
from .errors import UnifiedMusicError
from .models import ResolvedMedia, SearchBatch
from .providers import build_providers, detect_platform


class UnifiedMusic:
    """酷狗 / 酷我 / 5sing / QQ / 网易云 五平台统一解析入口。

    可注入 ``providers``（映射 ``平台 -> provider``）与 ``netease_cookie_getter``
    方便隔离测试；默认复用现有抓取器 / 网易云接口 / 下载直链通道。
    """

    def __init__(self, *, providers=None, netease_cookie_getter=None):
        if providers is not None:
            self._providers = dict(providers)
        else:
            self._providers = build_providers(netease_cookie_getter=netease_cookie_getter)

    def platforms(self) -> tuple[str, ...]:
        return PLATFORMS

    def _ensure(self, platform):
        name = _v.platform(platform)
        provider = self._providers.get(name)
        if provider is None:
            raise UnifiedMusicError("unsupported")
        return name, provider

    def _resolve_platform(self, value: str, platform) -> str:
        if platform is not None:
            return _v.platform(platform)
        detected = detect_platform(value)
        if not detected:
            raise UnifiedMusicError("invalid_input", "无法识别平台，请指定平台或使用完整链接")
        return detected

    # ---- 能力矩阵与音质 ----
    def capabilities(self, platform=None):
        if platform is None:
            return _all_capabilities()
        name, _ = self._ensure(platform)
        return _capability(name)

    def quality_options(self, platform) -> list:
        name, _ = self._ensure(platform)
        return _quality_options(name)

    # ---- 搜索 ----
    def search_songs(self, keyword, *, platforms=None, page: int = 1,
                     limit: int = 10) -> SearchBatch:
        kw = _v.keyword(keyword)
        page = _v.page(page)
        limit = _v.search_limit(limit)
        names = _v.platforms(platforms)
        batch = SearchBatch(keyword=kw)
        for name in names:
            _, provider = self._ensure(name)
            try:
                batch.results[name] = provider.search_songs(kw, page=page, limit=limit)
            except UnifiedMusicError as exc:
                batch.failures[name] = exc
        return batch

    # ---- 单曲 ----
    def get_song(self, platform, song_id) -> SongInfo:
        _, provider = self._ensure(platform)
        return provider.get_song(song_id)

    def parse_song(self, text, *, platform=None) -> SongInfo:
        value = _v.text(text, label="歌曲链接或 ID")
        name = self._resolve_platform(value, platform)
        _, provider = self._ensure(name)
        return provider.parse_song(value)

    def get_lyric(self, platform, song_id) -> str:
        _, provider = self._ensure(platform)
        return provider.get_lyric(song_id)

    # ---- 歌单 ----
    def get_playlist(self, platform, playlist_id) -> PlaylistInfo:
        _, provider = self._ensure(platform)
        return provider.get_playlist(playlist_id)

    def parse_playlist(self, text, *, platform=None) -> PlaylistInfo:
        value = _v.text(text, label="歌单链接或 ID")
        name = self._resolve_platform(value, platform)
        _, provider = self._ensure(name)
        return provider.parse_playlist(value)

    # ---- 专辑 ----
    def get_album(self, platform, album_id) -> AlbumInfo:
        _, provider = self._ensure(platform)
        return provider.get_album(album_id)

    def parse_album(self, text, *, platform=None) -> AlbumInfo:
        value = _v.text(text, label="专辑链接或 ID")
        name = self._resolve_platform(value, platform)
        _, provider = self._ensure(name)
        return provider.parse_album(value)

    def search_albums(self, platform, keyword, *, limit: int = 30) -> list[AlbumInfo]:
        kw = _v.keyword(keyword)
        count = _v.album_limit(limit)
        _, provider = self._ensure(platform)
        return provider.search_albums(kw, count)

    # ---- 音质与下载直链 ----
    def resolve_download_url(self, song: SongInfo, quality: str = "highest") -> ResolvedMedia:
        if not isinstance(song, SongInfo):
            raise UnifiedMusicError("invalid_input", "歌曲参数无效")
        if type(quality) is not str:
            raise UnifiedMusicError("invalid_input", "音质参数无效")
        name, provider = self._ensure(song.platform)
        _v.song_id(name, song.song_id)
        return provider.resolve_download_url(song, quality)

    # ---- 榜单 ----
    def get_toplists(self, platform):
        _, provider = self._ensure(platform)
        return provider.get_toplists()

    def get_toplist_songs(self, platform, toplist_id, *, limit: int = 50) -> list[SongInfo]:
        _, provider = self._ensure(platform)
        return provider.get_toplist_songs(toplist_id, limit=limit)

    def get_hot_songs(self, platform, *, limit: int = 50) -> list[SongInfo]:
        _, provider = self._ensure(platform)
        return provider.get_hot_songs(limit=limit)
