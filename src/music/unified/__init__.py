"""五平台统一音乐解析库（L3 应用服务 / 领域统一入口，Qt-free）。

覆盖本项目软件内五平台：QQ音乐、网易云音乐、酷狗音乐、酷我音乐、5sing音乐。
统一复用现有抓取器（``music.scrapers``）、网易云专用接口（``netease``）与
下载直链通道（``music.downloader``），只读查询，不保存凭据、不落盘媒体。

能力矩阵（详细说明见 ``capabilities.py``，该方法可直接查询）：

| 能力 | QQ | 网易云 | 酷狗 | 酷我 | 5sing |
| --- | --- | --- | --- | --- | --- |
| 搜索歌曲 | 有 | 有 | 有 | 有 | 有 |
| 单曲详情 / 链接解析 | 有 | 有 | 有（含 mixsong 短链） | 有 | 有 |
| 歌词 | 有 | 有 | 有 | 有 | 有 |
| 歌单链接解析 | 有 | 有 | 有 | 有 | 有 |
| 专辑解析 / 专辑搜索 | 有 | 有 | 有 | 有 | 无 |
| 音质档位 / 下载直链 | 有 | 有 | 有 | 有 | 有 |
| 榜单目录 / 榜单歌曲 / 热门单曲 | 有 | 有 | 有 | 有 | 无 |

用法示例::

    from music.unified import UnifiedMusic, UnifiedMusicError

    music = UnifiedMusic()
    batch = music.search_songs("封茗囧菌", limit=5)          # 五平台聚合
    song = music.parse_song("https://y.qq.com/n/ryqq/songDetail/xxxx")
    media = music.resolve_download_url(song, "highest")     # 仅解析地址，不下载
    rows = music.get_toplists("netease")
    print(music.capabilities("5sing").notes)

错误统一抛出 ``UnifiedMusicError``（稳定错误码 + 固定中文提示）；多平台搜索
的单个平台失败放入 ``SearchBatch.failures``，不影响其它平台结果。
榜单为参考公开开源实现独立编写的协议适配；2026-12-20 已用真实游客接口验证
四平台榜单目录 / 榜单歌曲 / 热门单曲（酷狗榜单走公开 HTTP 端点、不带凭据）。
"""
from __future__ import annotations

from .capabilities import (
    FEATURES,
    PLATFORMS,
    PLATFORM_NAMES,
    capabilities,
    capability,
    quality_options,
)
from .errors import CODES, UnifiedMusicError
from .models import (
    PlatformCapabilities,
    QualityOption,
    ResolvedMedia,
    SearchBatch,
)
from .providers import (
    FiveSingProvider,
    KugouProvider,
    KuwoProvider,
    NeteaseProvider,
    QQMusicProvider,
    build_providers,
    detect_platform,
)
from .service import UnifiedMusic

__all__ = [
    "CODES", "FEATURES", "PLATFORMS", "PLATFORM_NAMES",
    "UnifiedMusic", "UnifiedMusicError",
    "PlatformCapabilities", "QualityOption", "ResolvedMedia", "SearchBatch",
    "capabilities", "capability", "quality_options",
    "detect_platform", "build_providers",
    "QQMusicProvider", "NeteaseProvider", "KugouProvider", "KuwoProvider",
    "FiveSingProvider",
]
