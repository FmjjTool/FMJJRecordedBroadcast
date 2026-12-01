"""音乐信息获取 - 多平台综合检索（合并自原「音乐信息获取」项目）。"""

from .models import SongInfo, AlbumInfo, PlaylistInfo, SearchResult
from .scrapers import (
    QQMusicScraper, NeteaseScraper, KugouScraper, KuwoScraper, FiveSingScraper,
    KuGouLiteScraper, NovelfmScraper,
)
from .exporter import export_all_formats

ALL_PLATFORMS = [
    ("qq", "QQ音乐", QQMusicScraper),
    ("netease", "网易云音乐", NeteaseScraper),
    ("kugou", "酷狗音乐", KugouScraper),
    ("kuwo", "酷我音乐", KuwoScraper),
    ("5sing", "5sing音乐", FiveSingScraper),
    ("kugou_lite", "酷狗概念版", KuGouLiteScraper),
    # 番茄音乐没有开放 Web 搜索，只做分享链接单曲解析，不进五平台对比
    ("novelfm", "番茄音乐", NovelfmScraper),
]

__all__ = [
    "SongInfo", "AlbumInfo", "PlaylistInfo", "SearchResult",
    "QQMusicScraper", "NeteaseScraper", "KugouScraper", "KuwoScraper", "FiveSingScraper",
    "KuGouLiteScraper", "NovelfmScraper",
    "export_all_formats", "ALL_PLATFORMS",
]
