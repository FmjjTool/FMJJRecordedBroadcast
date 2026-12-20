"""统一音乐解析库的 DTO 定义（L3，Qt-free）。

平台原始数据统一复用 ``music.models`` 的 ``SongInfo`` / ``AlbumInfo`` /
``PlaylistInfo``，这里只补充跨平台统一入口需要的轻量结果类型。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..models import SongInfo
from .errors import UnifiedMusicError


@dataclass(frozen=True, slots=True)
class QualityOption:
    """统一音质档位：value 供解析接口使用，label 供界面展示。"""
    value: str
    label: str


@dataclass(frozen=True, slots=True)
class ResolvedMedia:
    """单曲下载 / 播放直链解析结果（不落盘、不下载媒体）。

    url / referer 带签名或防盗链信息，``repr=False`` 避免被直接打印进日志。
    """
    url: str = field(repr=False)
    ext: str = ""
    quality: str = ""
    is_preview: bool = False
    via_platform: str = ""
    referer: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class PlatformCapabilities:
    """平台能力矩阵条目。"""
    platform: str
    name: str
    features: frozenset[str]
    qualities: tuple[str, ...] = ()
    notes: str = ""

    def supports(self, feature: str) -> bool:
        return feature in self.features


@dataclass(slots=True)
class SearchBatch:
    """多平台聚合搜索结果；单平台失败不影响其余平台。"""
    keyword: str
    results: dict[str, list[SongInfo]] = field(default_factory=dict)
    failures: dict[str, UnifiedMusicError] = field(default_factory=dict)

    def songs(self) -> list[SongInfo]:
        """按平台顺序展开全部歌曲。"""
        return [song for rows in self.results.values() for song in rows]
