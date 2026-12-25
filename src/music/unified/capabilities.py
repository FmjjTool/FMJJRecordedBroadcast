"""五平台统一解析能力矩阵（L3，Qt-free，静态常量单一来源）。

平台顺序沿用 ``music.ALL_PLATFORMS`` 的前五项：
QQ音乐 / 网易云音乐 / 酷狗音乐 / 酷我音乐 / 5sing音乐。

桌面「五平台对比」游客资料能力（独立于统一解析库的功能开关）

平台       关键词检索        单曲与同平台专辑资料                     限制
QQ音乐     默认 8 条         按歌曲及专辑 mid 查询                   搜索兼容旧版脚本类型的 JSON
网易云音乐 默认 8 条         按歌曲 ID 和 v1 专辑 ID 查询            数字时长以毫秒计
酷狗音乐   默认 8 条         按歌曲 hash 和数字专辑 ID 查询          仅固定 HTTPS 网关资料路径
酷我音乐   默认 8 条         按歌曲 rid 查询并补充同平台专辑         网页详情可能没有歌词
5sing音乐  默认每组最多 8 条 共享曲库复用酷狗资料，独立页按原链接    不提供独立专辑检索

本入口仅查公开资料，无账户追踪、用户时间线及评论。原链接优先，未命中再按歌名检索。
每个游客请求作用域限 60 秒、64 次、累计 8 MiB，单响应限 2 MiB，导出每张专辑最多
补充 50 条曲目。缺项保留已有资料，不切换账户。
"""
from __future__ import annotations

from .models import PlatformCapabilities, QualityOption

PLATFORMS = ("qq", "netease", "kugou", "kuwo", "5sing")

PLATFORM_NAMES = {
    "qq": "QQ音乐",
    "netease": "网易云音乐",
    "kugou": "酷狗音乐",
    "kuwo": "酷我音乐",
    "5sing": "5sing音乐",
}

# 统一能力字段（与 UnifiedMusic 对外方法一一对应）
FEATURES = (
    "search_songs",
    "get_song",
    "parse_song",
    "get_lyric",
    "parse_playlist",
    "parse_album",
    "search_albums",
    "resolve_download_url",
    "get_toplists",
    "get_toplist_songs",
    "get_hot_songs",
)

_ALL_FEATURES = frozenset(FEATURES)
_NO_ALBUM = _ALL_FEATURES - {"parse_album", "search_albums"}
_NO_TOPLIST = _NO_ALBUM - {"get_toplists", "get_toplist_songs", "get_hot_songs"}

_QUALITY_OPTIONS = {
    "qq": (
        QualityOption("highest", "最高可用"),
        QualityOption("flac", "无损 FLAC / APE"),
        QualityOption("320k", "320k 高音质"),
        QualityOption("128k", "128k 标准"),
    ),
    "netease": (
        QualityOption("highest", "最高可用（超清母带）"),
        QualityOption("flac", "无损 FLAC"),
        QualityOption("320k", "320k 高音质"),
        QualityOption("128k", "128k 标准"),
    ),
    "kugou": (
        QualityOption("highest", "最高可用"),
        QualityOption("flac", "无损 FLAC / APE"),
        QualityOption("320k", "320k 高音质"),
        QualityOption("128k", "128k 标准"),
    ),
    "kuwo": (
        QualityOption("highest", "最高可用"),
        QualityOption("flac", "无损 FLAC / APE"),
        QualityOption("320k", "320k 高音质"),
        QualityOption("128k", "128k 标准"),
    ),
    "5sing": (
        QualityOption("highest", "最高可用"),
        QualityOption("320k", "320k SQ"),
        QualityOption("192k", "192k HQ"),
        QualityOption("128k", "128k 标准"),
    ),
}

_MATRIX = {
    "qq": PlatformCapabilities(
        platform="qq", name=PLATFORM_NAMES["qq"], features=_ALL_FEATURES,
        qualities=tuple(o.value for o in _QUALITY_OPTIONS["qq"]),
        notes="搜索/单曲/歌单/专辑/歌词复用现有抓取器；下载地址走原生 vkey，游客返回公开音质、部分歌曲需当前 QQ 登录态；榜单已于 2026-12-20 用真实游客接口验证。",
    ),
    "netease": PlatformCapabilities(
        platform="netease", name=PLATFORM_NAMES["netease"], features=_ALL_FEATURES,
        qualities=tuple(o.value for o in _QUALITY_OPTIONS["netease"]),
        notes="搜索/单曲复用现有抓取器，歌单/专辑/专辑搜索与下载地址走现有网易云接口；下载地址按当前账号或游客权限返回；榜单与专辑详情已于 2026-12-20 用真实游客接口验证。",
    ),
    "kugou": PlatformCapabilities(
        platform="kugou", name=PLATFORM_NAMES["kugou"], features=_ALL_FEATURES,
        qualities=tuple(o.value for o in _QUALITY_OPTIONS["kugou"]),
        notes="搜索/单曲/歌单/专辑/歌词复用现有抓取器，短链 mixsong 需联网解析；下载地址按现有通道与实际授权返回，高档 hash 走 trackercdn，免费 320/FLAC 已实测解析并下载，会员曲目按账号权限返回 auth_required（不绕过权限）；榜单已于 2026-12-20 用真实游客接口验证（公开 HTTP 端点、不带凭据）。",
    ),
    "kuwo": PlatformCapabilities(
        platform="kuwo", name=PLATFORM_NAMES["kuwo"], features=_ALL_FEATURES,
        qualities=tuple(o.value for o in _QUALITY_OPTIONS["kuwo"]),
        notes="搜索/单曲/歌单/专辑/歌词复用现有抓取器；下载地址经 mobi 公开接口兜底支持 FLAC 无损（已实测真实下载）与 320kbps MP3，拒绝 mflac 等加密格式；榜单已于 2026-12-20 用真实游客接口验证。",
    ),
    "5sing": PlatformCapabilities(
        platform="5sing", name=PLATFORM_NAMES["5sing"], features=_NO_TOPLIST,
        qualities=tuple(o.value for o in _QUALITY_OPTIONS["5sing"]),
        notes="搜索/单曲/歌单/歌词与下载地址复用现有抓取器；原生 yc/fc/bz 按平台提供 sq/hq/lq 档位（320kbps 已实测下载），共享曲库 hash 曲目走酷狗通道、需付费时返回 auth_required；不提供专辑解析与歌曲榜单（与原页面能力一致）。",
    ),
}


def capability(platform: str) -> PlatformCapabilities:
    if platform not in _MATRIX:
        raise KeyError(platform)
    return _MATRIX[platform]


def capabilities() -> dict[str, PlatformCapabilities]:
    return {name: _MATRIX[name] for name in PLATFORMS}


def quality_options(platform: str) -> list[QualityOption]:
    if platform not in _QUALITY_OPTIONS:
        raise KeyError(platform)
    return list(_QUALITY_OPTIONS[platform])
