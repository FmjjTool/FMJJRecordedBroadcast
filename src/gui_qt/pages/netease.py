"""音乐搜索下载页（PySide6 版，原「音乐信息获取」+「音乐下载」合并为单页）。

一条主线：平台选择 → 输入 → 结果表 → 勾选后下载 / 导出。
- 平台选择 + 模式按钮 + 动态输入区（搜索模式带歌手预填）
- 「五平台对比」：一次并行搜五个平台，结果按平台分成五个独立栏
- 网易云走 netease 模块（登录态 + 音质选择）
- 其余平台走 music/scrapers（游客直采：搜索/单曲解析/歌单解析/专辑解析/歌手主页）
- 五个主平台能力对齐：搜索 / 单曲 / 歌单 / 专辑 / 歌手主页（名称或主页链接）
- 详情滚动区：歌曲列表（封面+时长）、单曲详情卡（封面+歌词）、歌单信息卡、
  专辑详情卡、歌手主页（信息卡 + 热门歌曲 + 专辑，均可勾选下载）
- 下载：网易云 MusicDownloader；其余 music/downloader（默认最高可用，失败自动换源）
- 导出：勾选结果导出 Excel/JSON/Markdown（原「音乐信息获取」能力）
"""

import html
import math
import os
import re
import threading
import time
import weakref
from datetime import datetime, timezone

from PySide6.QtCore import QEvent, QPoint, QRect, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QMenu, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QStackedWidget,
    QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from gui_qt import theme
from gui_qt.common import icon_button, run_bg
from gui_qt.cover_loader import load_cover
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.row_widgets import ElidedLabel, make_row_clickable
from toolbox.config_manager import load_convert_config, save_convert_config

QUALITY_NAMES = {
    "standard": "标准",
    "exhigh": "极高",
    "lossless": "无损",
    "hires": "Hi-Res",
    "sky": "沉浸环绕声",
    "jyeffect": "高清环绕声",
    "jymaster": "超清母带",
}

# (platform_id, 显示名, 模式列表) —— netease 走独立模块，其余走 music scrapers
PLATFORMS = [
    ("all", "五平台对比", ["search"]),
    ("netease", "网易云音乐", ["search", "song", "playlist", "album", "artist"]),
    ("qq", "QQ音乐", ["search", "song", "playlist", "album", "artist"]),
    ("kugou", "酷狗音乐", ["search", "song", "playlist", "album", "artist"]),
    ("kuwo", "酷我音乐", ["search", "song", "playlist", "album", "artist"]),
    # 5sing 没有专辑，不提供「专辑解析」
    ("5sing", "5sing音乐", ["search", "song", "playlist", "artist"]),
    ("kugou_lite", "酷狗概念版", ["search", "song", "playlist", "album", "artist"]),
    # 番茄音乐无开放 Web 搜索，只提供分享链接单曲解析
    ("novelfm", "番茄音乐", ["song"]),
]

MERGE_PLATFORM = "all"

# 五平台对比的参与平台（酷狗概念版需登录，单独入口，不进对比）
MERGE_SOURCES = [
    ("kugou", "酷狗"), ("qq", "QQ"), ("netease", "网易云"),
    ("kuwo", "酷我"), ("5sing", "5sing"),
]

MODES = [
    ("search", "歌曲搜索"),
    ("song", "单曲解析"),
    ("playlist", "歌单解析"),
    ("album", "专辑解析"),
    ("artist", "歌手主页"),
]

PLACEHOLDERS = {
    "netease": {
        "song": "歌曲链接或 ID（例：https://music.163.com/song?id=xxx）",
        "playlist": "歌单链接或 ID（例：https://music.163.com/playlist?id=xxx）",
        "album": "专辑链接 / ID / 专辑名",
        "artist": "歌手名或主页链接（例：https://music.163.com/artist?id=xxx）",
    },
    "qq": {
        "song": "歌曲链接或 songmid（例：https://y.qq.com/n/ryqq/songDetail/xxx）",
        "playlist": "歌单链接或 dissid（例：https://y.qq.com/n/ryqq/playlist/7256912512）",
        "album": "专辑链接 / 专辑 mid / 专辑名",
        "artist": "歌手名或主页链接（例：https://y.qq.com/n/ryqq/singer/xxx）",
    },
    "kugou": {
        "song": "歌曲链接或 hash（例：https://www.kugou.com/mixsong/xxx.html）",
        "playlist": "歌单链接或 specialid（例：https://www.kugou.com/yy/special/single/9580287.html）",
        "album": "专辑链接 / 专辑 ID / 专辑名",
        "artist": "歌手名或主页链接（例：https://www.kugou.com/singer/188254.html 或 singer/info/ 哈希链接）",
    },
    "kuwo": {
        "song": "歌曲链接或 rid（例：https://www.kuwo.cn/play_detail/228908）",
        "playlist": "歌单链接或 pid（例：https://www.kuwo.cn/playlist_detail/1082685104）",
        "album": "专辑链接 / 专辑 ID / 专辑名",
        "artist": "歌手名或主页链接（例：https://www.kuwo.cn/singer_detail/260226）",
    },
    "5sing": {
        "song": "歌曲页链接（例：https://5sing.kugou.com/yc/4219209.html）",
        "playlist": "歌单链接（例：https://5sing.kugou.com/65188239/dj/61d1a130683d8134f5a28493.html）",
        "artist": "歌手名或音乐空间链接（例：https://5sing.kugou.com/65188239/default.html）",
    },
    "kugou_lite": {
        "song": "歌曲 hash（32 位十六进制，可从酷狗概念版搜索结果复制）",
        "playlist": "歌单链接或 specialid（与酷狗同库，例：https://www.kugou.com/yy/special/single/9580287.html）",
        "album": "专辑链接 / 专辑 ID / 专辑名（与酷狗同库）",
        "artist": "歌手名或主页链接（与酷狗同库，例：https://www.kugou.com/singer/188254.html）",
    },
    "novelfm": {
        "song": "粘贴番茄音乐整段分享口令，或 https://m.novelfm.com/s/xxx/ 链接",
    },
}


def _fmt_duration(ms):
    if not ms:
        return "?:??"
    s = ms // 1000
    return f"{s // 60}:{s % 60:02d}"


def _netease_names(value):
    if isinstance(value, str):
        return value.strip()[:300]
    if isinstance(value, dict):
        return str(value.get("name") or "").strip()[:300]
    if isinstance(value, (list, tuple)):
        names = [_netease_names(item) for item in value[:20]]
        return " / ".join(name for name in names if name)
    return ""


def _netease_number_is_finite(value):
    return (type(value) is int and abs(value) <= 10**15
            or type(value) is float and math.isfinite(value) and abs(value) <= 10**15)


def _netease_song_display(song):
    """把网易云原始详情字段整理为页面用的稳定展示值。"""
    song = song if isinstance(song, dict) else {}
    album = song.get("al") if isinstance(song.get("al"), dict) else {}
    artist_names = _netease_names(song.get("artists")) or _netease_names(song.get("ar"))
    album_name = song.get("album")
    if isinstance(album_name, dict):
        album_name = album_name.get("name")
    album_name = str(album_name or album.get("name") or "").strip()
    duration = song.get("dt")
    if not _netease_number_is_finite(duration) or duration <= 0:
        duration = song.get("duration", 0)
    if not _netease_number_is_finite(duration) or duration < 0:
        duration = 0
    duration = int(duration)

    extra_fields = []
    aliases = _netease_names(song.get("alia") or song.get("alias"))
    if aliases:
        extra_fields.append(("别名", aliases[:240]))

    publish_time = song.get("publishTime") or album.get("publishTime")
    publish_date = ""
    if type(publish_time) in (int, float) and publish_time > 0:
        try:
            publish_date = datetime.fromtimestamp(
                publish_time / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            publish_date = ""
    elif isinstance(publish_time, str):
        publish_date = publish_time.strip()[:10]
    if publish_date:
        extra_fields.append(("发行日期", publish_date))

    track_no = song.get("no") or song.get("position")
    if track_no not in (None, "", 0, "0"):
        extra_fields.append(("曲目编号", str(track_no)[:24]))
    disc_no = song.get("disc") or song.get("cd")
    if disc_no not in (None, "", 0, "0"):
        extra_fields.append(("碟号", str(disc_no)[:24]))

    popularity = song.get("pop", song.get("popularity"))
    if _netease_number_is_finite(popularity):
        extra_fields.append(("热度", f"{popularity:g}"))

    fee = song.get("fee")
    fee_labels = {0: "免费", 1: "VIP", 4: "需购买或登录", 8: "需购买或登录"}
    if type(fee) is int and fee in fee_labels:
        extra_fields.append(("付费类型", fee_labels[fee]))

    mv = song.get("mv")
    mv_id = song.get("mvid")
    if isinstance(mv, dict):
        mv_id = mv.get("id") or mv.get("vid") or mv_id
    elif mv not in (None, "", 0, "0"):
        mv_id = mv
    if mv_id not in (None, "", 0, "0"):
        extra_fields.append(("MV", f"可查看（ID: {str(mv_id)[:40]}）"))

    quality_names = []
    for keys, label in (
            (("hrMusic", "hr"), "Hi-Res"), (("sqMusic", "sq"), "无损"),
            (("hMusic", "h"), "320 kbps"), (("mMusic", "m"), "192 kbps"),
            (("lMusic", "l"), "128 kbps")):
        if any(isinstance(song.get(key), dict) and song.get(key) for key in keys):
            quality_names.append(label)
    if quality_names:
        extra_fields.append(("可用音质", " / ".join(quality_names)))
    from toolbox.music_complete_songs import current_song_metadata
    extra_fields.extend(current_song_metadata(song))

    return {
        "title": str(song.get("name") or song.get("title") or "").strip(),
        "artists": artist_names,
        "album": album_name,
        "duration": _fmt_duration(duration),
        "extra_fields": extra_fields,
    }


def _songinfo_detail_fields(song):
    """SongInfo → 安全、跨平台的单曲补充字段；只展示已归一化的非凭据元数据。"""
    fields = []

    def value_text(value, limit=240):
        if isinstance(value, (list, tuple)):
            value = "、".join(str(item).strip() for item in value if item not in (None, ""))
        elif isinstance(value, float):
            if not math.isfinite(value):
                return ""
            value = f"{value:g}"
        elif value is None:
            return ""
        else:
            value = str(value)
        return value.strip()[:limit]

    def add(label, value, *, limit=240):
        text = value_text(value, limit)
        if text and text not in {"0", "0.0"}:
            fields.append((label, text))

    add("别名", getattr(song, "alias", []))
    add("副标题", getattr(song, "subtitle", ""))
    release_date = getattr(song, "release_date", "")
    if not release_date:
        publish_time = getattr(song, "publish_time", 0)
        if isinstance(publish_time, (int, float)) and not isinstance(publish_time, bool) \
                and math.isfinite(publish_time) and publish_time > 0:
            try:
                release_date = datetime.fromtimestamp(
                    publish_time / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
            except (OverflowError, OSError, ValueError):
                release_date = ""
    add("发行日期", release_date, limit=48)
    add("曲目编号", getattr(song, "track_no", 0))
    add("碟号", getattr(song, "disc_no", ""), limit=48)
    add("歌手ID", getattr(song, "singer_id", "") or getattr(song, "singer_mid", ""), limit=64)
    add("专辑ID", getattr(song, "album_id", ""), limit=64)
    add("流派", getattr(song, "genre", ""))
    add("语种", getattr(song, "language", ""))
    add("演唱模式", getattr(song, "mode", ""))
    bpm = getattr(song, "bpm", 0)
    if isinstance(bpm, (int, float)) and not isinstance(bpm, bool) and bpm > 0:
        add("BPM", bpm)
    popularity = getattr(song, "popularity", 0)
    if isinstance(popularity, (int, float)) and not isinstance(popularity, bool) and math.isfinite(popularity) and popularity > 0:
        add("热度", popularity)

    mv = getattr(song, "mv", None)
    mv_name = value_text(getattr(mv, "title", "") or getattr(mv, "name", ""), 120)
    mv_id = value_text(getattr(mv, "id", "") or getattr(mv, "vid", ""), 64)
    if mv_name or mv_id:
        add("MV", f"{mv_name}（ID: {mv_id}）" if mv_name and mv_id
            else mv_name or f"可查看（ID: {mv_id}）")

    pay = getattr(song, "pay", None)
    fee = getattr(pay, "fee", 0)
    fee_label = {1: "VIP", 4: "需购买或登录", 8: "需购买或登录"}.get(fee)
    if fee_label:
        add("付费类型", fee_label)
    prices = []
    for attr, label in (("price_track", "单曲"), ("price_album", "专辑")):
        price = getattr(pay, attr, 0)
        if isinstance(price, (int, float)) and not isinstance(price, bool) and price > 0:
            prices.append(f"{label} ¥{price / 100:.2f}")
    if prices:
        add("价格", " / ".join(prices))

    files = getattr(song, "files", []) or []
    quality = []
    for file_info in files[:8]:
        label = value_text(getattr(file_info, "quality", ""), 40)
        size = getattr(file_info, "size", 0)
        if label:
            details = []
            if isinstance(size, (int, float)) and not isinstance(size, bool) and size > 0:
                details.append(f"{size / (1024 * 1024):.1f} MB")
            bitrate = getattr(file_info, "bitrate", 0)
            if isinstance(bitrate, (int, float)) and not isinstance(bitrate, bool) and bitrate > 0:
                details.append(f"{bitrate / 1000:g} kbps")
            sample_rate = getattr(file_info, "sr", 0)
            if isinstance(sample_rate, (int, float)) and not isinstance(sample_rate, bool) and sample_rate > 0:
                details.append(f"{sample_rate / 1000:g} kHz")
            quality.append(f"{label}（{', '.join(details)}）" if details else label)
    if not quality:
        for attr, label in (("size128", "128 kbps"), ("size320", "320 kbps"),
                            ("sizeflac", "FLAC")):
            size = getattr(song, attr, 0)
            if isinstance(size, (int, float)) and size > 0:
                quality.append(f"{label}（{size / (1024 * 1024):.1f} MB）")
    if quality:
        add("可用音质", " / ".join(quality), limit=240)

    warnings = getattr(song, "fetch_warnings", []) or []
    if warnings:
        add("补充信息状态", warnings, limit=240)
    from toolbox.music_complete_songs import current_song_metadata
    fields.extend(current_song_metadata(song))
    return fields


def _song_to_row(s):
    """SongInfo(pydc) → 页面统一行 dict（duration 统一为 ms）。"""
    from toolbox.music_complete_songs import song_duration_ms
    return {
        "id": s.song_id,
        "name": s.song_name or s.title,
        "artists": s.singer or "",
        "album": s.album_name or "",
        "picUrl": s.cover_url or "",
        "duration": song_duration_ms(s),
        "_platform": s.platform,
        "_mode": getattr(s, "mode", "") or "",
        "_song": s,
    }


class _SongResultRow(QFrame):
    """可双击打开单曲详情的歌曲行。"""

    double_clicked = Signal(object)

    def __init__(self, song, parent=None):
        super().__init__(parent)
        self.song = song

    def bind_child_double_clicks(self):
        """让封面/文字等子控件上的双击也进入歌曲详情。"""
        for child in self.findChildren(QWidget):
            if isinstance(child, (QCheckBox, QPushButton)):
                continue
            child.installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.MouseButtonDblClick \
                and event.button() == Qt.LeftButton:
            self.double_clicked.emit(self.song)
            return True
        return super().eventFilter(watched, event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.double_clicked.emit(self.song)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


# 五平台栏里的勾选框：默认样式在白色栏内太浅（选中态只剩一个勾、看不到框），
# 这里未选态加深边框，选中态用绿底 + 自绘白勾，保证两种状态都能一眼看清。
# 整页只应用一次（按 #mergeCheck 选中），不再逐行 setStyleSheet。
MERGE_CHECK_QSS = (
    "QCheckBox#mergeCheck { spacing: 0px; }"
    "QCheckBox#mergeCheck::indicator { width: 16px; height: 16px; }"
    "QCheckBox#mergeCheck::indicator:unchecked {"
    " background: #ffffff; border: 2px solid #77818f; border-radius: 4px; }"
    "QCheckBox#mergeCheck::indicator:unchecked:hover { border-color: #2e7d32; }"
    "QCheckBox#mergeCheck::indicator:checked {"
    " background: #2e7d32; border: 2px solid #2e7d32; border-radius: 4px;"
    " image: url(\"%s\"); }"
    "QCheckBox#mergeCheck::indicator:checked:hover { background: #276b2b; border-color: #276b2b; }"
)

_MERGE_CHECK_PATH = None


def _merge_check_image() -> str:
    """生成白勾小图（QSS 里给选中态用），失败时返回空串退回纯绿底。"""
    global _MERGE_CHECK_PATH
    if _MERGE_CHECK_PATH is not None:
        return _MERGE_CHECK_PATH
    import tempfile
    from PySide6.QtCore import QPointF, Qt as _Qt
    from PySide6.QtGui import QColor, QPainter, QPen, QPixmap, QPolygonF

    path = os.path.join(tempfile.gettempdir(), "fmjj_music_check.png")
    if os.path.exists(path):
        _MERGE_CHECK_PATH = path
        return path
    pixmap = QPixmap(32, 32)
    pixmap.fill(_Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(QPen(QColor("#ffffff"), 4.0, _Qt.SolidLine, _Qt.RoundCap, _Qt.RoundJoin))
    painter.drawPolyline(QPolygonF([QPointF(8, 17), QPointF(14, 23), QPointF(24, 10)]))
    painter.end()
    try:
        pixmap.save(path)
    except Exception:
        _MERGE_CHECK_PATH = ""
        return ""
    _MERGE_CHECK_PATH = path
    return path


def _merge_check_qss() -> str:
    path = _merge_check_image()
    if not path:
        return MERGE_CHECK_QSS % ""
    return MERGE_CHECK_QSS % path.replace(os.sep, "/")


# 结果行样式：整页按 objectName 应用一次。旧写法每行、每个控件各自
# setStyleSheet，几百行时光 QSS 解析/重抛光就要一百多毫秒。
ROW_QSS = (
    "QFrame#songRow, QFrame#albumRow {"
    " background: transparent; border: none; }"
    # 五平台对比里每首歌单独成卡，和所在平台栏拉开层次
    "QFrame#mergeRow {"
    " background: palette(alternate-base); border: 1px solid palette(shadow);"
    " border-radius: 6px; }"
    "QFrame#mergeRow:hover {"
    " background: palette(midlight); border-color: palette(highlight); }"
    "QLabel#rowText { background: transparent; border: none; }"
    "QLabel#rowTitle { font-size: 13px; background: transparent; border: none; }"
    "QLabel#rowArtist { color: palette(placeholder-text); font-size: 11px;"
    " background: transparent; border: none; }"
    "QLabel#rowDur { color: #888; font-size: 11px;"
    " background: transparent; border: none; }"
    "QLabel#rowPic { background: palette(midlight); border-radius: 4px;"
    " color: palette(placeholder-text); font-size: 16px; }"
)


_TITLE_PUNCT = re.compile(
    r"[\s\-_·・.,，。()（）\[\]【】{}<>《》\"'’‘“”：:;；!！?？/、|~～]+")


def _norm_title(text) -> str:
    return _TITLE_PUNCT.sub("", str(text or "")).lower()


def _match_score(title, keyword) -> int:
    """匹配度：0 完全相同 / 1 前缀相同 / 2 包含 / 3 不相关。"""
    name, key = _norm_title(title), _norm_title(keyword)
    if not key:
        return 0
    if name == key:
        return 0
    if name.startswith(key):
        return 1
    if key in name:
        return 2
    return 3


_SEARCH_ERRORS = {
    "certificate": "证书校验失败",
    "timeout": "请求超时",
    "network_error": "网络连接失败",
    "rate_limited": "请求过于频繁",
    "denied": "平台拒绝访问",
    "unavailable": "服务暂不可用",
    "parse_changed": "返回格式异常",
    "invalid_target": "请求未通过校验",
    "limited": "请求已达上限",
    "cancelled": "检索已取消",
}


def _merged_song_rows(results, title, singer, states, errors=None):
    """保留所有候选，默认勾选明确链接或同名同歌手的匹配版本。"""
    from toolbox.music_complete_songs import preferred_song

    rows = []
    failed = {key: label for key, label in MERGE_SOURCES if states.get(key) == "unavailable"}
    for key, label in MERGE_SOURCES:
        songs = results.get(key) or []
        if not songs:
            continue
        preferred = preferred_song(songs, title, singer, linked=states.get(key) == "matched")
        for song in songs:
            row = _song_to_row(song)
            row.update(_platform_key=key, _platform_name=label, _preferred=song is preferred)
            rows.append(row)
    if failed and not rows:
        reasons = {}
        for key, label in failed.items():
            reason = _SEARCH_ERRORS.get((errors or {}).get(key), "检索失败")
            reasons.setdefault(reason, []).append(label)
        detail = "，".join(f"{'、'.join(names)}{reason}" for reason, names in reasons.items())
        raise ValueError(f"检索失败（{detail}），请稍后重试")
    rows.sort(key=lambda r: (not r["_preferred"], _match_score(r["name"], title)))
    if failed:
        rows[0]["_search_failed"] = list(failed.values())
        rows[0]["_search_errors"] = {key: (errors or {}).get(key, "failed") for key in failed}
    return rows


def _row_cover_url(row) -> str:
    """结果行封面：优先 SongInfo.cover_url，其次各平台返回里的备用字段。"""
    song = row.get("_song")
    url = row.get("picUrl") or getattr(song, "cover_url", "") or ""
    extra = dict(getattr(song, "extra", {}) or {})
    if not url:
        trans = extra.get("trans_param") or {}
        union = trans.get("union_cover") or extra.get("union_cover") or ""
        if union:
            url = str(union).replace("{size}", "400")
    if not url:
        key = row.get("_platform_key") or row.get("_platform") or ""
        album_mid = getattr(song, "album_id", "") or ""
        if key == "qq" and album_mid:
            url = f"https://y.gtimg.cn/music/photo_new/T002R300x300M000{album_mid}.jpg"
    if not url:
        for field in ("picUrl", "imgurl", "img_url", "songimg", "userimg", "cover"):
            value = extra.get(field)
            if isinstance(value, str) and value.startswith("http"):
                url = value
                break
    return _thumb_cover_url(url)


def _thumb_cover_url(url: str) -> str:
    """五平台栏里封面只显示 36px，按平台缩到小图，减少加载失败与流量。"""
    if not url:
        return ""
    if "y.gtimg.cn" in url:
        return (url.replace("T002R800x800M000", "T002R300x300M000")
                   .replace("800x800", "300x300"))
    if "music.126.net" in url:
        return url + ("&" if "?" in url else "?") + "param=300y300"
    if "kuwo.cn" in url:
        return url.replace("/700/", "/300/")
    return url


class _AlbumDescBox(QPlainTextEdit):
    """专辑介绍只读框：内容超出时可滚动，滚到顶/底后把滚轮交还外层页面。"""

    def wheelEvent(self, event):
        bar = self.verticalScrollBar()
        delta = event.angleDelta().y()
        at_top = bar.value() <= bar.minimum()
        at_bottom = bar.value() >= bar.maximum()
        if (delta > 0 and at_top) or (delta < 0 and at_bottom):
            event.ignore()
            return
        super().wheelEvent(event)


class _DownloadStatusLabel(QLabel):
    """提示独占底栏上方的宽度，空闲时不留空行。"""

    def __init__(self):
        super().__init__()
        self.setProperty("role", "muted")
        self.setWordWrap(True)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.hide()

    def setText(self, text):
        super().setText(text)
        self.setVisible(bool(text))


class _MergedStatusLabel(ElidedLabel):
    """五平台对比顶部提示：单行显示，宽度不足用省略号，空闲时不占位。"""

    def __init__(self):
        super().__init__("")
        self.setProperty("role", "muted")
        self.setContentsMargins(4, 0, 0, 0)
        self.hide()

    def setText(self, text):
        text = str(text or "")
        super().setText(text)
        self.setVisible(bool(text))

    def text(self):
        return self.full_text()


class NeteasePage(BasePage):
    SESSION_FIELDS = ("platform", "mode", "_result_snapshot")

    def restore_session_data(self):
        platform, mode = self.platform, self.mode
        index = next((i for i, (pid, _n, _m) in enumerate(PLATFORMS) if pid == platform), 0)
        self.platform_menu.blockSignals(True)
        self.platform_menu.setCurrentIndex(index)
        self.platform_menu.blockSignals(False)
        self._apply_platform(platform)
        self._switch_mode(mode)
        snapshot = getattr(self, "_result_snapshot", None)
        if snapshot:
            self._render_result(snapshot)

    def __init__(self, app):
        super().__init__(app)
        self.platform = "netease"
        self.mode = "search"
        self.results = []           # 当前模式的结果（统一为 [{id, name, artists, album, duration, _kind}]）
        self.check_boxes = []
        self.single_song_id = None  # 单曲解析时的当前歌曲 ID
        self.single_song = None     # 单曲解析时的 SongInfo（四平台）
        self._export_cancel = None
        self._cover_epoch = 0       # 结果换代计数：清空结果后旧封面任务作废
        self._artist_request_seq = 0  # 快速切换候选时，只接收最后一次请求
        self._cover_pending = []    # [(label 弱引用, url, size, epoch)] 等滚到可见再拉
        self._cover_retry = 0       # 布局未稳定时的重试次数（防止隐藏页面空转）

        # 行样式整页应用一次（按 objectName 选中），不再逐行 setStyleSheet
        self.setStyleSheet(ROW_QSS)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(self._build_func())
        # 页面被回收重建后，恢复上次五平台搜索的临时结果
        self._restore_merged_cache(apply_platform=True)

    # ===================== 公共：登录态 =====================
    def _cookies(self):
        from auth import get_netease_cookie
        from netease import parse_cookie_string
        try:
            content = get_netease_cookie()
            return parse_cookie_string(content) if content else {}
        except Exception:
            return {}

    def _scraper(self):
        """当前平台的抓取器实例（网易云也走 scraper，仅用于专辑展开）。"""
        from music import ALL_PLATFORMS
        scraper_cls = next(cls for pid, _, cls in ALL_PLATFORMS if pid == self.platform)
        return scraper_cls()

    # ===================== 功能页 =====================
    def _build_func(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)

        # 顶部：平台选择 + 模式按钮；五平台对比的提示单独放这一行右侧，
        # 其他平台沿用原来的顶部布局（末尾弹簧撑开，提示仍在底栏上方）
        top = QHBoxLayout()
        self.platform_menu = QComboBox()
        for _, label, _ in PLATFORMS:
            self.platform_menu.addItem(label)
        self.platform_menu.currentIndexChanged.connect(self._switch_platform)
        top.addWidget(self.platform_menu)
        self.mode_btns = {}
        self.mode_row = QHBoxLayout()
        top.addLayout(self.mode_row)
        self.merged_status_label = _MergedStatusLabel()
        top.addWidget(self.merged_status_label, 1)
        self._top_spacer = QWidget()
        self._top_spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        top.addWidget(self._top_spacer, 1)
        v.addLayout(top)

        # 输入区（动态，随模式变化）
        self.input_row = QHBoxLayout()
        v.addLayout(self.input_row)

        # 详情区：空白页 + 结果页切换，空态不显示灰框也不留布局空隙
        self.detail_stack = QStackedWidget()
        self.empty_page = QWidget()
        self.detail_stack.addWidget(self.empty_page)
        self.detail_scroll = QScrollArea()
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setStyleSheet(
            "QScrollArea { background: palette(base); border: 1px solid palette(shadow);"
            " border-radius: 6px; }"
            "QScrollArea > QWidget > QWidget { background: transparent; }")
        self.detail_container = QWidget()
        self.detail_layout = QVBoxLayout(self.detail_container)
        self.detail_layout.setContentsMargins(8, 8, 8, 8)
        self.detail_layout.setSpacing(2)
        self.detail_layout.setAlignment(Qt.AlignTop)
        self.detail_scroll.setWidget(self.detail_container)
        # 结果多时封面按「滚到可见」再拉，避免一次性打出几百个请求
        self.detail_scroll.verticalScrollBar().valueChanged.connect(
            lambda _v: self._load_visible_covers())
        self.detail_stack.addWidget(self.detail_scroll)
        # 五平台对比独立页：五个平台各一栏框架，各自滚动，不走上面的大滚动区
        self.merged_page = QWidget()
        self.merged_page.setStyleSheet(_merge_check_qss())
        self.merged_outer = QVBoxLayout(self.merged_page)
        self.merged_outer.setContentsMargins(0, 0, 0, 0)
        self.merged_outer.setSpacing(4)
        self._merged_groups = []
        self.detail_stack.addWidget(self.merged_page)
        v.addWidget(self.detail_stack, 1)

        from gui_qt.music_player import MusicPlayerBar
        self.music_player = MusicPlayerBar(self)
        v.addWidget(self.music_player)

        self.bottom_status_label = _DownloadStatusLabel()
        v.addWidget(self.bottom_status_label)
        self.status_label = self.bottom_status_label

        # 底部：下载设置在左，操作按钮在右。
        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.more_btn = QPushButton("更多")
        self.more_btn.setProperty("menuButton", True)
        more_menu = QMenu(self.more_btn)
        more_menu.setToolTipsVisible(True)
        self.more_btn.setMenu(more_menu)
        self.selection_action_buttons = []
        for label, mode in (("全选", "all"), ("反选", "invert"),
                            ("全不选", "none")):
            action = more_menu.addAction(label)
            if mode == "none":
                action.setProperty("neteaseSelectionIcon", "close")
                action.setIcon(line_icon("close", theme.color("text"), 16))
            action.triggered.connect(
                lambda _checked=False, value=mode: self._sel(value))
            self.selection_action_buttons.append(action)
        self.fallback_check = QCheckBox("自动换源")
        self.fallback_check.setChecked(self._load_fallback())
        self.fallback_check.toggled.connect(self._save_fallback)
        self.fallback_check.setToolTip(
            "其他平台按既有规则寻找同名歌曲。网易云仅明确的网络或媒体传输失败可寻找候选；\n"
            "试听、权限不足和安全连接验证失败不换源。网易云的酷我、酷狗换源通道暂未开放。")
        bottom.addWidget(self.fallback_check)
        self.cover_check = QCheckBox("下载封面")
        self.cover_check.setChecked(self._load_cover_download())
        self.cover_check.toggled.connect(self._save_cover_download)
        bottom.addWidget(self.cover_check)
        bottom.addWidget(QLabel("音质:"))
        self.quality_menu = QComboBox()
        self.quality_menu.setMinimumWidth(120)
        self.quality_menu.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        bottom.addWidget(self.quality_menu)
        # 导出位置双选项：默认位置（统一导出目录/歌曲文件） / 固定位置（自选文件夹）
        bottom.addWidget(QLabel("导出:"))
        self.export_loc_combo = QComboBox()
        self.export_loc_combo.setMinimumWidth(120)
        self.export_loc_combo.addItem("默认位置")
        self.export_loc_combo.addItem("固定位置")
        try:
            if load_convert_config().get("music_download_use_custom"):
                self.export_loc_combo.setCurrentIndex(1)
        except Exception:
            pass
        self.export_loc_combo.currentIndexChanged.connect(self._on_export_loc_changed)
        bottom.addWidget(self.export_loc_combo)
        self.pick_dir_btn = icon_button("", "选择固定导出位置（文件夹）", on_click=self._pick_music_dir)
        self.pick_dir_btn.setIcon(line_icon("folder", theme.color("text"), 16))
        bottom.addWidget(self.pick_dir_btn)

        self.download_btn = QPushButton("下载选中")
        self.download_btn.setProperty("variant", "primary")
        self.download_btn.clicked.connect(self._download_selected)
        # 导出歌曲信息数据：恢复为主界面直接可见的独立按钮（原「音乐信息获取」能力）
        self.export_btn = QPushButton("导出选中")
        self.export_btn.setToolTip("补齐勾选歌曲的公开详情、歌词和专辑资料，导出 Excel、JSON 和 Markdown")
        self.export_btn.clicked.connect(self._export_selected)
        action_row = QHBoxLayout()
        # 将组间留白计入最小宽度，避免刚好放不下时挤压按钮。
        action_row.setContentsMargins(12, 0, 0, 0)
        action_row.setSpacing(8)
        action_row.addStretch(1)
        action_row.addWidget(self.more_btn)
        action_row.addWidget(self.export_btn)
        action_row.addWidget(self.download_btn)

        # 由 Qt 按两组控件的实际宽度换行，窄窗下整组操作仍靠右。
        footer = QFormLayout()
        footer.setRowWrapPolicy(QFormLayout.WrapLongRows)
        footer.setHorizontalSpacing(0)
        footer.setVerticalSpacing(8)
        footer.setLayout(0, QFormLayout.LabelRole, bottom)
        footer.setLayout(0, QFormLayout.FieldRole, action_row)
        v.addLayout(footer)

        # 默认平台/模式：沿用原行为（网易云 + 歌曲搜索）
        self.platform_menu.blockSignals(True)
        self.platform_menu.setCurrentIndex(1)
        self.platform_menu.blockSignals(False)
        self._apply_platform("netease")
        return w

    def on_theme_changed(self):
        self.music_player._sync()
        self.pick_dir_btn.setIcon(line_icon("folder", theme.color("text"), 16))
        for action in self.selection_action_buttons:
            name = action.property("neteaseSelectionIcon")
            if name:
                action.setIcon(line_icon(name, theme.color("text"), 16))

    def has_active_tasks(self):
        return self._export_cancel is not None or self.music_player.has_active_tasks()

    def shutdown(self):
        if self._export_cancel is not None:
            self._export_cancel.set()
        self.music_player.shutdown()
        super().shutdown()

    def _play_song(self, row):
        from gui_qt.music_player import playback_song
        self.music_player.play_song(playback_song(row, self.platform))

    def _play_button(self, row):
        button = QPushButton("播放")
        button.setToolTip("在程序内播放这首歌曲")
        button.clicked.connect(lambda _checked=False, song=row: self._play_song(song))
        return button

    # ===================== 自动换源勾选持久化 =====================
    @staticmethod
    def _load_fallback() -> bool:
        try:
            return bool(load_convert_config().get("music_fallback_enabled", True))
        except Exception:
            return True

    def _save_fallback(self, checked):
        try:
            cfg = load_convert_config()
            cfg["music_fallback_enabled"] = bool(checked)
            save_convert_config(cfg)
        except Exception:
            pass

    @staticmethod
    def _load_cover_download() -> bool:
        try:
            return bool(load_convert_config().get("music_download_cover", True))
        except Exception:
            return True

    def _save_cover_download(self, checked):
        try:
            cfg = load_convert_config()
            cfg["music_download_cover"] = bool(checked)
            save_convert_config(cfg)
        except Exception:
            pass

    def _set_single_download_selection(self, row, checkbox):
        """让单曲详情复用统一的「下载选中」操作。"""
        checkbox.setChecked(True)
        checkbox.hide()
        self.results = [row]
        self.check_boxes = [checkbox]
        # 单曲只有一个结果，直接自动选中并隐藏批量选择操作。
        for action in self.selection_action_buttons:
            action.setVisible(False)

    # ===================== 导出位置（默认/固定 双选项） =====================
    def _on_export_loc_changed(self, index):
        try:
            cfg = load_convert_config()
            cfg["music_download_use_custom"] = index == 1
            save_convert_config(cfg)
        except Exception:
            pass
        self._update_export_dir_tip()

    def _pick_music_dir(self):
        from PySide6.QtWidgets import QFileDialog
        import os
        try:
            cur = load_convert_config().get("music_download_custom_dir", "") or os.path.expanduser("~")
        except Exception:
            cur = ""
        picked = QFileDialog.getExistingDirectory(self, "选择歌曲固定导出位置", cur)
        if not picked:
            return
        try:
            cfg = load_convert_config()
            cfg["music_download_custom_dir"] = picked
            save_convert_config(cfg)
        except Exception:
            pass
        self.export_loc_combo.setCurrentIndex(1)
        self._update_export_dir_tip()
        self.app.toast(f"固定导出位置: {picked}", "success")

    def _update_export_dir_tip(self):
        try:
            from toolbox.config_manager import get_music_download_dir
            self.export_loc_combo.setToolTip(f"当前下载目录: {get_music_download_dir()}")
        except Exception:
            pass

    # ===================== 平台切换 =====================
    def _switch_platform(self, index):
        target = PLATFORMS[index][0]
        if self.platform == MERGE_PLATFORM and target != MERGE_PLATFORM:
            self._save_merged_cache()
        self._apply_platform(target)
        if target == MERGE_PLATFORM:
            self._restore_merged_cache(apply_platform=False)

    def _apply_platform(self, platform):
        self.platform = platform
        # 只有五平台对比把提示放顶部；单平台切换回原顶部弹簧与底部提示行。
        if platform == MERGE_PLATFORM:
            self.bottom_status_label.setText("")
            self.status_label = self.merged_status_label
            self._top_spacer.hide()
        else:
            self.merged_status_label.setText("")
            self.status_label = self.bottom_status_label
            self._top_spacer.show()
        # 模式按钮按平台重建
        while self.mode_row.count():
            item = self.mode_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.mode_btns = {}
        allowed = next(modes for pid, _, modes in PLATFORMS if pid == platform)
        for mode_id, label in MODES:
            if mode_id not in allowed:
                continue
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.clicked.connect(lambda checked, m=mode_id: self._switch_mode(m))
            self.mode_row.addWidget(btn)
            self.mode_btns[mode_id] = btn
        # 音质选项
        self.quality_menu.blockSignals(True)
        self.quality_menu.clear()
        if platform == MERGE_PLATFORM:
            # 对比模式混合多平台，网易云优先超清母带，其余取最高可用。
            self.quality_menu.addItem("各平台最高可用", "highest")
            self.quality_menu.setEnabled(False)
        elif platform == "netease":
            self.quality_menu.addItems(list(QUALITY_NAMES.values()))
            self.quality_menu.setCurrentText(QUALITY_NAMES["jymaster"])
            self.quality_menu.setEnabled(True)
        else:
            from music.downloader import quality_options
            for value, name in quality_options(platform):
                self.quality_menu.addItem(name, value)
            self.quality_menu.setEnabled(self.quality_menu.count() > 1)
        self.quality_menu.blockSignals(False)
        # 默认模式（album 仅网易云）；只支持单曲解析的平台直接进该模式
        self._switch_mode("search" if "search" in allowed else allowed[0])
        if platform == MERGE_PLATFORM:
            # 切到五平台对比就先把五个空框架摆出来，不等搜索
            self._result_kind = "multi"
            self._render_merged([], placeholder="—")
            self.detail_stack.setCurrentWidget(self.merged_page)

    # ===================== 模式切换 =====================
    def _switch_mode(self, mode):
        self.mode = mode
        for m, btn in self.mode_btns.items():
            btn.setChecked(m == mode)
            if m == mode:
                btn.setStyleSheet("background: #1a5c2a; color: white;")
            else:
                btn.setStyleSheet("")
        # 清空输入区重建
        while self.input_row.count():
            item = self.input_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.singer_entry = None
        if mode == "search":
            self.singer_entry = QLineEdit()
            self.singer_entry.setPlaceholderText("歌手（默认封茗囧菌）")
            self.singer_entry.setFixedWidth(150)
            if self.platform in ("netease", MERGE_PLATFORM):
                self.singer_entry.setText("封茗囧菌")
            self.input_row.addWidget(self.singer_entry)
        ph = PLACEHOLDERS.get(self.platform, {}).get(mode, "歌曲关键词")
        if self.platform == MERGE_PLATFORM:
            ph = "歌曲名 / 专辑名（五个平台一次搜）"
        self.kw_entry = QLineEdit()
        self.kw_entry.setPlaceholderText(ph)
        self.kw_entry.returnPressed.connect(self._search)
        self.input_row.addWidget(self.kw_entry, 1)
        self.search_btn = QPushButton("搜索五平台" if self.platform == MERGE_PLATFORM else "获取")
        self.search_btn.clicked.connect(self._search)
        self.input_row.addWidget(self.search_btn)
        if self.platform == MERGE_PLATFORM:
            self.complete_btn = QPushButton("从完整歌曲选择")
            self.complete_btn.setToolTip("从腾讯文档「完整歌曲」本地快照选歌，优先用歌曲平台链接取详情")
            self.complete_btn.clicked.connect(self._pick_complete_song)
            self.input_row.addWidget(self.complete_btn)
        else:
            self.complete_btn = None
        # 清空详情
        self._clear_detail()
        self.results = []
        self.check_boxes = []
        self._merged_rows = []
        self.single_song_id = None
        self.single_song = None
        self._show_empty()
        if self.download_btn.isEnabled() and self.export_btn.isEnabled():
            self.status_label.setText("")

    def _clear_detail(self):
        # 旧结果的封面任务全部作废，避免清空后还在后台拉几百张图
        self._cover_epoch += 1
        self._cover_pending = []
        self._cover_retry = 0
        for action in self.selection_action_buttons:
            action.setVisible(True)
        while self.detail_layout.count():
            item = self.detail_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
            elif item.layout():
                while item.layout().count():
                    sub = item.layout().takeAt(0)
                    if sub.widget():
                        sub.widget().deleteLater()
        self._clear_merged()

    def _show_empty(self):
        self._clear_detail()
        self.detail_stack.setCurrentWidget(self.empty_page)

    # ===================== 全选/反选 =====================
    def _sel(self, mode):
        for cb in self.check_boxes:
            if mode == "all":
                cb.setChecked(True)
            elif mode == "none":
                cb.setChecked(False)
            else:
                cb.setChecked(not cb.isChecked())

    # ===================== 封面图（共享加载器 + 可见才拉） =====================
    def _cover_check(self, epoch):
        return lambda: epoch != self._cover_epoch

    def _load_image_async(self, url, size, parent_layout, lazy=False, placeholder=""):
        """占位 QLabel + 异步封面。

        lazy=True：先登记，滚到可见区域才真正发请求（结果列表动辄几百行）；
        lazy=False：单曲/歌单信息卡、五平台栏等少量图片立即加载。
        placeholder 在无封面或加载失败时保留，避免留下空白方块。
        """
        lbl = QLabel(placeholder)
        lbl.setObjectName("rowPic")
        lbl.setFixedSize(size, size)
        lbl.setAlignment(Qt.AlignCenter)
        parent_layout.addWidget(lbl)
        if not url:
            if placeholder:
                lbl.setToolTip("平台未提供封面")
            return lbl

        epoch = self._cover_epoch
        stale = self._cover_check(epoch)
        if lazy:
            self._cover_pending.append((weakref.ref(lbl), url, int(size), epoch))
        else:
            load_cover(url, size, lbl, stale)
        return lbl

    def _load_visible_covers(self):
        """只加载当前视口（上下各留 400px）内的懒加载封面。"""
        pending = self._cover_pending
        if not pending:
            return
        try:
            self.detail_container.layout().activate()
            viewport = self.detail_scroll.viewport().rect()
            need = self.detail_layout.sizeHint().height()
            settled = self.detail_container.height() + 4 >= need
        except (RuntimeError, AttributeError):
            return
        if not settled:
            # 行还没完成布局时（插入瞬间）所有行都挤在顶部，按几何判定会把
            # 全部行误判成可见、一次拉满封面；等布局稳定后再判定（最多重试 20 次，
            # 页面隐藏时不再空转，显示时由 on_show 重置重试）。
            if self._cover_retry < 20:
                self._cover_retry += 1
                QTimer.singleShot(50, self._load_visible_covers)
            return
        self._cover_retry = 0
        keep = []
        for ref, url, size, epoch in pending:
            lbl = ref()
            if lbl is None or epoch != self._cover_epoch:
                continue
            try:
                if not isValid(lbl):
                    continue
                # 布局还没落位时行高为 0，先留着，等下一次判定，
                # 否则所有行会挤在顶部被误判成「全部可见」而一次性全拉。
                if lbl.height() <= 0:
                    keep.append((ref, url, size, epoch))
                    continue
                pos = lbl.mapTo(self.detail_scroll.viewport(), QPoint(0, 0))
            except RuntimeError:
                continue
            rect = QRect(pos, lbl.size())
            if viewport.adjusted(0, -400, 0, 400).intersects(rect):
                load_cover(url, size, lbl, self._cover_check(epoch))
            else:
                keep.append((ref, url, size, epoch))
        self._cover_pending = keep

    def on_show(self):
        # 页面从隐藏变可见时，视口尺寸才有效，需要重新判定可见封面
        self._cover_retry = 0
        QTimer.singleShot(0, self._load_visible_covers)
        QTimer.singleShot(80, self._load_visible_covers)

    def on_hide(self):
        self._save_merged_cache()
        super().on_hide()

    # ===================== 五平台结果临时缓存 =====================
    def _save_merged_cache(self):
        """离开或切换页面前，把本次五平台结果与勾选/筛选状态暂存在应用内存中。"""
        if getattr(self, "platform", "") != MERGE_PLATFORM:
            return
        if getattr(self, "_result_kind", "") != "multi":
            return
        snapshot = getattr(self, "_result_snapshot", None)
        if not snapshot or snapshot[0] != "multi" or not snapshot[1] or not self.results:
            return
        singer = self.singer_entry.text() if getattr(self, "singer_entry", None) else ""
        kw = self.kw_entry.text() if getattr(self, "kw_entry", None) else ""
        checked = [i for i, cb in enumerate(getattr(self, "check_boxes", []))
                   if cb.isChecked()]
        try:
            self.app._music_merged_cache = {
                "rows": list(snapshot[1]),
                "singer": singer,
                "kw": kw,
                "checked": checked,
                "status": "" if self._export_cancel is not None else self.status_label.text(),
            }
        except Exception:
            pass

    def _clear_merged_cache(self):
        try:
            if hasattr(self.app, "_music_merged_cache"):
                delattr(self.app, "_music_merged_cache")
        except Exception:
            pass

    def _restore_merged_cache(self, apply_platform=False):
        """恢复五平台搜索结果；页面重建或从其他平台切回时调用。"""
        cache = getattr(self.app, "_music_merged_cache", None)
        if not isinstance(cache, dict):
            return False
        rows = cache.get("rows")
        if not isinstance(rows, list) or not rows:
            return False
        if apply_platform:
            index = next((i for i, (pid, _n, _m) in enumerate(PLATFORMS)
                          if pid == MERGE_PLATFORM), 0)
            self.platform_menu.blockSignals(True)
            self.platform_menu.setCurrentIndex(index)
            self.platform_menu.blockSignals(False)
            self._apply_platform(MERGE_PLATFORM)
        if getattr(self, "platform", "") != MERGE_PLATFORM:
            return False
        if getattr(self, "singer_entry", None) is not None:
            self.singer_entry.setText(str(cache.get("singer") or ""))
        if getattr(self, "kw_entry", None) is not None:
            self.kw_entry.setText(str(cache.get("kw") or ""))
        self._result_snapshot = ("multi", list(rows))
        checked = cache.get("checked")
        self._render_merged(
            rows, checked_indices=checked if isinstance(checked, list) else None)
        status = str(cache.get("status") or "")
        if status:
            self.status_label.setText(status)
        return True

    # ===================== 搜索/解析入口 =====================
    def _search(self):
        if not self.search_btn.isEnabled():
            return
        kw = self.kw_entry.text().strip()
        if not kw:
            self.app.toast("请输入关键词或链接", "warning")
            return
        singer = self.singer_entry.text().strip() if getattr(self, "singer_entry", None) else ""

        self._search_btn_busy(True)
        self.status_label.setText("获取中...")
        self._clear_detail()
        self.results = []
        self.check_boxes = []
        self.single_song_id = None
        self.single_song = None
        mode = self.mode
        platform = self.platform
        epoch = self._cover_epoch
        search_errors = {}
        if platform == MERGE_PLATFORM:
            # 搜索期间保留五个平台栏骨架，结果返回前不清空成空白页
            self._clear_merged_cache()
            self._show_merged_loading()

        def work():
            if platform == MERGE_PLATFORM:
                return self._work_all(kw, singer, search_errors)
            return self._fetch_platform_result(platform, mode, kw, singer)

        def done(result, err):
            if (self.platform, self.mode, self._cover_epoch) != (platform, mode, epoch):
                return
            self._search_btn_busy(False)
            if err:
                if self.platform == MERGE_PLATFORM:
                    self._clear_merged_cache()
                    self._render_merged([], search_errors=search_errors,
                                        placeholder="未找到歌曲" if search_errors else "—")
                    self.detail_stack.setCurrentWidget(self.merged_page)
                else:
                    self._show_empty()
                self.status_label.setText(f"{err}")
                return
            self._result_snapshot = result
            self._render_result(result)
            if result and result[0] == "multi" and not result[1]:
                self.status_label.setText("五平台均未返回歌曲，请核对歌名和歌手后重试")
            if platform == MERGE_PLATFORM:
                if result and result[0] == "multi" and result[1]:
                    self._save_merged_cache()
                else:
                    self._clear_merged_cache()

        if run_bg(work, done) is None:
            done(None, "检索任务未启动，请重试")

    def _open_song_detail(self, song):
        """任一歌曲列表双击后，沿用对应平台的单曲解析入口。"""
        if not isinstance(song, dict):
            return
        platform = str(song.get("_platform_key") or song.get("_platform") or self.platform or "")
        if platform == MERGE_PLATFORM:
            platform = str(song.get("platform") or "")
        platform_index = next((i for i, (key, _label, modes) in enumerate(PLATFORMS)
                               if key == platform and "song" in modes), None)
        if platform_index is None:
            self.app.toast("无法识别这首歌的平台，请重新解析歌单或专辑", "warning")
            return
        detail = song.get("_song")
        # 搜索结果里的规范 ID 比平台展示链接更稳定（例如 5sing 的
        # /m/detail/<hash>.html 并非所有适配器都能直接解析）。
        query = str(song.get("id")
                    or getattr(detail, "song_id", "")
                    or song.get("url")
                    or getattr(detail, "url", "")
                    or "").strip()
        if not query:
            self.app.toast("这首歌没有可用的平台 ID，无法打开单曲解析", "warning")
            return
        if platform != self.platform:
            self.platform_menu.setCurrentIndex(platform_index)
        self._switch_mode("song")
        self.kw_entry.setText(query)
        self._search()

    def _render_result(self, result):
        kind, data = result
        self._result_kind = kind
        if kind == "multi":
            self.detail_stack.setCurrentWidget(self.merged_page)
        else:
            self.detail_stack.setCurrentWidget(self.detail_scroll)
        render = {"songs": self._render_songs, "song": self._render_single_song,
                  "playlist": self._render_playlist, "album": self._render_album,
                  "albums": self._render_albums, "multi": self._render_merged,
                  "artist": self._render_artist}.get(kind)
        if render:
            render(data or [] if kind in ("songs", "albums", "multi") else data)
        self._fit_detail_top()

    def _fit_detail_top(self):
        """结果按顶部排，末尾补弹簧。

        不给 detail_layout 留弹簧时，最后一行（歌曲/专辑行）会被拉伸到
        填满整个滚动区：单曲专辑只剩一行时中间出现大片空白。
        """
        layout = self.detail_layout
        if layout.count() and layout.itemAt(layout.count() - 1).spacerItem() is not None:
            return
        layout.addStretch(1)

    # ===================== 五平台对比：搜索与渲染 =====================
    def _work_all(self, kw, singer, search_errors=None):
        """五平台先查列表，只给用户选择的歌曲补资料。"""
        from toolbox.music_complete_songs import fetch_platform_songs

        states = {}
        errors = {} if search_errors is None else search_errors
        results = fetch_platform_songs({"title": kw, "singer": singer}, status_out=states,
                                       errors_out=errors, search_only=True)
        return "multi", _merged_song_rows(results, kw, singer, states, errors)

    def _clear_merged(self):
        """清空五平台对比页（五个平台栏）。"""
        while self.merged_outer.count():
            item = self.merged_outer.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
                continue
            layout = item.layout()
            if layout is None:
                continue
            while layout.count():
                sub = layout.takeAt(0)
                if sub.widget():
                    sub.widget().hide()
                    sub.widget().deleteLater()
                elif sub.layout():
                    while sub.layout().count():
                        deep = sub.layout().takeAt(0)
                        if deep.widget():
                            deep.widget().hide()
                            deep.widget().deleteLater()
        self._merged_groups = []

    def _show_merged_loading(self, hint="正在搜索五个平台…"):
        """五平台搜索进行中：保留五个平台栏，只把栏内占位切为搜索中。"""
        self._render_merged([], empty_hint=hint, placeholder="搜索中…", update_status=False)
        self.detail_stack.setCurrentWidget(self.merged_page)

    def _render_merged(self, rows, empty_hint="输入歌曲名后点「搜索五平台」",
                       placeholder="未找到歌曲", update_status=True, checked_indices=None, search_errors=None):
        """五平台各一栏独立框架并排：尚未搜索时也先把五个空框架显示出来。"""
        self._clear_merged()
        self._result_kind = "multi"
        self.results = []
        self.check_boxes = []
        rows = list(rows or [])
        errors = rows[0].get("_search_errors", {}) if rows else search_errors or {}
        checked_set = set(checked_indices) if checked_indices is not None else None

        columns = QHBoxLayout()
        columns.setSpacing(8)
        self.merged_outer.addLayout(columns, 1)
        for key, label in MERGE_SOURCES:
            group_rows = [r for r in rows if (r.get("_platform_key") or "") == key]
            frame = QFrame()
            frame.setObjectName("mergeGroup")
            frame.setStyleSheet(
                "QFrame#mergeGroup { background: palette(base);"
                " border: 1px solid palette(shadow); border-radius: 6px; }")
            fv = QVBoxLayout(frame)
            fv.setContentsMargins(6, 6, 6, 6)
            fv.setSpacing(4)
            head = QLabel(f"{label} · {len(group_rows)}")
            head.setStyleSheet(
                "font-weight: bold; color: palette(window-text);"
                " background: transparent; border: none;")
            fv.addWidget(head)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            scroll.setStyleSheet(
                "QScrollArea { background: transparent; border: none; }"
                "QScrollArea > QWidget > QWidget { background: transparent; }")
            host = QWidget()
            hv = QVBoxLayout(host)
            hv.setContentsMargins(0, 0, 0, 0)
            hv.setSpacing(4)
            hv.setAlignment(Qt.AlignTop)
            if not group_rows:
                message = _SEARCH_ERRORS.get(errors[key], "检索失败") if key in errors else placeholder
                blank = QLabel(message)
                blank.setWordWrap(True)
                blank.setAlignment(Qt.AlignCenter)
                blank.setStyleSheet(
                    "color: palette(placeholder-text); background: transparent;"
                    " border: none; padding: 18px 0;")
                hv.addWidget(blank)
            for index, s in enumerate(group_rows):
                row_index = len(self.results)
                self.results.append(s)
                # 手动选择优先于新搜索的默认匹配结果。
                if checked_set is not None:
                    checked = row_index in checked_set
                else:
                    checked = index == 0 and s.get("_preferred", True)
                hv.addWidget(self._merged_row(s, checked=checked))
            scroll.setWidget(host)
            fv.addWidget(scroll, 1)
            columns.addWidget(frame, 1)
            self._merged_groups.append((key, frame))

        if not rows:
            if update_status:
                self.status_label.setText(empty_hint)
            return
        counts = []
        for key, name in MERGE_SOURCES:
            n = sum(1 for r in self.results if r.get("_platform_key") == key)
            if n:
                counts.append(f"{name} {n}")
        failed = rows[0].get("_search_failed") or []
        note = f"{'、'.join(failed)}检索失败，" if failed else ""
        self.status_label.setText(
            f"{note}共 {len(self.results)} 首（{' / '.join(counts)}），请核对版本，勾选后下载或导出")

    def _merged_row(self, s, checked=False):
        """五平台栏内的一行：勾选 + 封面 + 歌名/歌手 + 时长。"""
        row = _SongResultRow(s)
        row.double_clicked.connect(self._open_song_detail)
        row.setObjectName("mergeRow")
        h = QHBoxLayout(row)
        h.setContentsMargins(6, 4, 6, 4)
        h.setSpacing(6)
        cb = QCheckBox()
        cb.setObjectName("mergeCheck")
        cb.setFixedSize(20, 20)
        cb.setChecked(bool(checked))
        self.check_boxes.append(cb)
        h.addWidget(cb, 0, Qt.AlignVCenter)
        self._load_image_async(_row_cover_url(s), 36, h, placeholder="♪")
        name = str(s.get("name") or "")
        if s.get("_mode"):
            name += f"[{s.get('_mode')}]"
        artists = str(s.get("artists") or "")
        info = QWidget()
        iv = QVBoxLayout(info)
        iv.setContentsMargins(0, 0, 0, 0)
        iv.setSpacing(1)
        title = ElidedLabel(name)
        title.setObjectName("rowTitle")
        artist = ElidedLabel(artists)
        artist.setObjectName("rowArtist")
        tip = "\n".join(x for x in (name, artists, str(s.get("album") or "")) if x)
        title.setToolTip(tip)
        artist.setToolTip(tip)
        iv.addWidget(title)
        sub = QHBoxLayout()
        sub.setContentsMargins(0, 0, 0, 0)
        sub.setSpacing(4)
        sub.addWidget(artist, 1)
        dur = QLabel(_fmt_duration(s.get("duration", 0)))
        dur.setObjectName("rowDur")
        sub.addWidget(dur, 0, Qt.AlignBottom)
        iv.addLayout(sub)
        h.addWidget(info, 1)
        make_row_clickable(row, cb)
        row.bind_child_double_clicks()
        return row

    # ===================== 完整歌曲 → 五平台（原音乐信息页入口） =====================
    def _pick_complete_song(self):
        from gui_qt.pages.music_complete_dialog import CompleteSongDialog
        from toolbox.music_complete_songs import load_complete_songs

        songs = load_complete_songs()
        if not songs:
            self.app.toast("没有找到完整歌曲本地快照，请先在腾讯文档页采集", "warning")
            return
        dialog = CompleteSongDialog(songs, self)
        if dialog.exec() != QDialog.Accepted:
            return
        picked = dialog.selected_song()
        if not picked:
            return
        self.singer_entry.setText(picked.get("singer") or "")
        self.kw_entry.setText(picked.get("title") or "")
        self._search_btn_busy(True)
        self._clear_merged_cache()
        self._clear_detail()
        epoch = self._cover_epoch
        self.status_label.setText(f"正在按完整歌曲《{picked.get('title')}》匹配五平台...")
        self._show_merged_loading("正在匹配五平台…")
        search_errors = {}

        def work():
            from toolbox.music_complete_songs import fetch_platform_songs
            states = {}
            found = fetch_platform_songs(picked, status_out=states, errors_out=search_errors)
            rows = _merged_song_rows(found, picked.get("title"), picked.get("singer"), states, search_errors)
            if not rows:
                raise ValueError("完整歌曲链接和歌名搜索都没有返回结果")
            return ("multi", rows)

        def done(result, err):
            if self.platform != MERGE_PLATFORM or self._cover_epoch != epoch:
                return
            self._search_btn_busy(False)
            if err:
                self._clear_merged_cache()
                self._render_merged([], search_errors=search_errors)
                self.status_label.setText(f"{err}")
                return
            self._result_snapshot = result
            self._render_result(result)
            if self.results:
                self.status_label.setText(
                    self.status_label.text() + "（完整歌曲：链接优先，缺失平台回退歌名搜索）")
                self._save_merged_cache()
            else:
                self._clear_merged_cache()

        if run_bg(work, done) is None:
            done(None, "匹配任务未启动，请重试")

    def _search_btn_busy(self, busy):
        self.search_btn.setEnabled(not busy)
        if getattr(self, "complete_btn", None) is not None:
            self.complete_btn.setEnabled(not busy)

    # ===================== 导出选中（原音乐信息页能力） =====================
    def _export_selected(self):
        if getattr(self, "_result_kind", "") not in ("songs", "multi"):
            self.app.toast("当前结果不是歌曲列表，先把歌单/专辑解析成歌曲再导出", "warning")
            return
        results = self.results
        indices = [i for i, cb in enumerate(self.check_boxes) if cb.isChecked() and i < len(results)]
        selected = [results[i] for i in indices]
        if not selected:
            self.app.toast("请先勾选要导出的歌曲", "warning")
            return
        keyword = " ".join(
            part for part in ((self.singer_entry.text().strip()
                               if getattr(self, "singer_entry", None) else ""),
                              self.kw_entry.text().strip())
            if part).strip()
        from gui_qt.download_float import get_float
        from toolbox.music_info_export import export_selected
        platform = self.platform
        durations = []
        cancel = self._export_cancel = threading.Event()
        card = get_float().add_batch("导出歌曲资料", total=len(selected), threads=min(5, len(selected)),
                                     cancel_cb=cancel.set)
        self.export_btn.setEnabled(False)
        self.status_label.setText(f"正在补充 {len(selected)} 首歌曲的歌词、时长和专辑资料…")

        def work():
            return export_selected(selected, platform, keyword, cancelled=cancel.is_set,
                                   event=card.handle_event, durations_out=durations)

        def done(message, err):
            self._export_cancel = None
            self.export_btn.setEnabled(True)
            message = err or message or "导出未完成"
            card.finish(message.split("目录 ", 1)[0])
            if self.results is not results:
                return
            for index, ms in zip(indices, durations):
                if not ms or results[index].get("duration"):
                    continue
                results[index]["duration"] = ms
                label = self.check_boxes[index].parentWidget().findChild(QLabel, "rowDur")
                if label is not None:
                    label.setText(_fmt_duration(ms))
            self.status_label.setText(message)

        if run_bg(work, done) is None:
            done(None, "导出任务未启动，请重试")

    def _fetch_platform_result(self, platform, mode, query, singer="", artist_name=""):
        """共享模块负责当前平台取数，页面仅适配歌曲行。"""
        from toolbox.music_complete_songs import fetch_platform_resource
        kind, data = fetch_platform_resource(
            platform, mode, query, singer=singer, artist_name=artist_name)
        if kind == "songs" and platform != "netease":
            data = [_song_to_row(song) for song in data]
        return kind, data

    # ===================== 渲染：歌曲列表（带封面） =====================
    def _render_songs(self, songs):
        self.results = songs
        if not songs:
            lbl = QLabel("（无结果）")
            lbl.setStyleSheet("color: gray; padding: 20px;")
            lbl.setAlignment(Qt.AlignCenter)
            self.detail_layout.addWidget(lbl)
            self.status_label.setText("无结果")
            return
        self._render_song_rows(songs)
        self.status_label.setText(f"共 {len(songs)} 首，勾选后批量下载")

    def _render_song_rows(self, songs):
        """只画歌曲行（不重置 results / status），供歌手主页分节复用。"""
        for s in songs:
            row = _SongResultRow(s)
            row.setObjectName("songRow")
            row.double_clicked.connect(self._open_song_detail)
            h = QHBoxLayout(row)
            h.setContentsMargins(0, 1, 0, 1)
            cb = QCheckBox()
            cb.setFixedSize(18, 18)
            self.check_boxes.append(cb)
            h.addWidget(cb)
            pic = s.get("picUrl") or (s.get("al") or {}).get("picUrl")
            self._load_image_async(pic, 44, h, lazy=True)
            text = f"{s.get('name', '')} - {s.get('artists', '')}"
            if s.get("album"):
                text += f"  ({s['album']})"
            info = ElidedLabel(text)
            info.setObjectName("rowText")
            h.addWidget(info, 1)
            dur = QLabel(_fmt_duration(s.get("duration", 0)))
            dur.setObjectName("rowDur")
            h.addWidget(dur)
            h.addWidget(self._play_button(s))
            make_row_clickable(row, cb)
            row.bind_child_double_clicks()
            self.detail_layout.addWidget(row)
        QTimer.singleShot(0, self._load_visible_covers)

    # ===================== 渲染：单曲解析（详情 + 歌词） =====================
    def _render_single_song(self, song):
        if not song:
            self._show_empty()
            return
        if self.platform == "netease":
            self._render_single_song_netease(song)
        else:
            self.single_song = song
            info_card = QFrame()
            info_card.setStyleSheet("QFrame { background: palette(base); border: 1px solid palette(shadow); border-radius: 8px; }")
            h = QHBoxLayout(info_card)
            h.setContentsMargins(10, 10, 10, 10)
            self._load_image_async(song.cover_url, 120, h)
            lines = [
                f"{song.song_name or song.title or '歌曲详情'}",
                f"歌手: {song.singer or '未知'}",
            ]
            if song.album_name:
                lines.append(f"专辑: {song.album_name}")
            if song.duration:
                lines.append(f"时长: {song.duration // 60}:{song.duration % 60:02d}")
            if song.mode:
                lines.append(f"模式: {song.mode}")
            if song.language:
                lines.append(f"语种: {song.language}")
            if song.genre:
                lines.append(f"流派: {song.genre}")
            if song.release_date:
                lines.append(f"发行: {song.release_date}")
            if song.pay and song.pay.fee:
                lines.append("VIP 歌曲（下载可能受限）")
            lines.append(f"ID: {song.song_id}")
            if song.platform_name:
                lines.append(f"平台: {song.platform_name}")
            txt = QLabel("\n".join(lines))
            txt.setTextFormat(Qt.TextFormat.PlainText)
            txt.setWordWrap(True)
            h.addWidget(txt, 1)
            h.addWidget(self._play_button(_song_to_row(song)))
            selected = QCheckBox(info_card)
            self._set_single_download_selection(_song_to_row(song), selected)
            self.detail_layout.addWidget(info_card)

            self._render_netease_metadata(_songinfo_detail_fields(song))
            lyric = song.lyrics or ""
            if lyric:
                lyric_card = QFrame()
                lyric_card.setStyleSheet("QFrame { background: palette(base); border: 1px solid palette(shadow); border-radius: 8px; }")
                lv = QVBoxLayout(lyric_card)
                lv.setContentsMargins(10, 6, 10, 8)
                lv.setSpacing(2)
                title_lbl = QLabel("歌词")
                title_lbl.setStyleSheet("font-weight: bold; font-size: 12px; background: transparent; border: none;")
                title_lbl.setFixedHeight(18)
                lv.addWidget(title_lbl)
                lyric_text = QPlainTextEdit()
                lyric_text.setReadOnly(True)
                lyric_text.setMinimumHeight(160)
                lyric_text.setMaximumHeight(260)
                lyric_text.setStyleSheet("font-family: Consolas; font-size: 12px;")
                # 仅显示前 100 行避免卡顿
                lines = lyric.splitlines()
                display = "\n".join(lines[:100]) + ("\n…(更多歌词省略)" if len(lines) > 100 else "")
                lyric_text.setPlainText(display)
                lv.addWidget(lyric_text, 1)
                self.detail_layout.addWidget(lyric_card)
            else:
                warnings = getattr(song, "fetch_warnings", []) or []
                message = "；".join(str(item) for item in warnings if item) or "平台暂未提供歌词"
                lbl = QLabel(f"（{message}；歌曲详情已保留）")
                lbl.setTextFormat(Qt.TextFormat.PlainText)
                lbl.setStyleSheet("color: palette(placeholder-text); padding: 8px;")
                self.detail_layout.addWidget(lbl)
            status = "单曲已就绪，点击下方“下载选中”即可开始下载"
            if getattr(song, "fetch_warnings", None):
                status += "；部分补充信息未能获取，歌曲详情已保留"
            self.status_label.setText(status)
    def _render_single_song_netease(self, song):
        self.single_song_id = song.get("id")
        info_card = QFrame()
        info_card.setStyleSheet(
            "QFrame { background: palette(base); border: 1px solid palette(shadow); border-radius: 8px; }")
        h = QHBoxLayout(info_card)
        h.setContentsMargins(10, 10, 10, 10)
        h.setSpacing(12)
        al = song.get("al") if isinstance(song.get("al"), dict) else {}
        album = song.get("album") if isinstance(song.get("album"), dict) else {}
        pic = song.get("_picUrl") or al.get("picUrl") or song.get("picUrl") or album.get("picUrl")
        self._load_image_async(pic, 120, h)
        display = _netease_song_display(song)
        info_text = (
            f"{display['title']}\n"
            f"歌手: {display['artists'] or '未知'}\n"
            f"专辑: {display['album'] or '未知'}\n"
            f"时长: {display['duration']}\n"
            f"ID: {song.get('id', '')}"
        )
        txt = QLabel(info_text)
        txt.setTextFormat(Qt.TextFormat.PlainText)
        txt.setWordWrap(True)
        h.addWidget(txt, 1)
        h.addWidget(self._play_button(dict(song, _platform="netease")))
        selected = QCheckBox(info_card)
        self._set_single_download_selection(song, selected)
        self.detail_layout.addWidget(info_card)

        # 原文与翻译共用滚动区；歌词接口失败时保留已取得的歌曲详情。
        lyric = song.get("_lyric", "") if isinstance(song.get("_lyric", ""), str) else ""
        tlyric = song.get("_tlyric", "") if isinstance(song.get("_tlyric", ""), str) else ""
        lyric_sections = []
        for section_name, content in (("歌词", lyric), ("翻译", tlyric)):
            if not content:
                continue
            lines = content.splitlines()
            display_lines = lines[:100]
            section_text = f"【{section_name}】\n" + "\n".join(display_lines)
            if len(lines) > 100:
                section_text += "\n…(更多内容省略)"
            lyric_sections.append(section_text)
        if lyric_sections:
            lyric_card = QFrame()
            lyric_card.setStyleSheet(
                "QFrame { background: palette(base); border: 1px solid palette(shadow); border-radius: 8px; }")
            lv = QVBoxLayout(lyric_card)
            lv.setContentsMargins(10, 6, 10, 8)
            lv.setSpacing(2)
            title_lbl = QLabel("歌词")
            title_lbl.setStyleSheet("font-weight: bold; font-size: 14px;")
            title_lbl.setFixedHeight(18)
            lv.addWidget(title_lbl)
            lyric_text = QPlainTextEdit()
            lyric_text.setReadOnly(True)
            lyric_text.setMinimumHeight(160)
            lyric_text.setMaximumHeight(260)
            lyric_text.setStyleSheet("font-family: Consolas; font-size: 12px;")
            lyric_text.setPlainText("\n\n".join(lyric_sections))
            lv.addWidget(lyric_text, 1)
            self.detail_layout.addWidget(lyric_card)
        else:
            message = ("歌词获取失败，歌曲信息已保留，请稍后重新解析"
                       if song.get("_lyric_unavailable") else "平台暂未提供歌词")
            lbl = QLabel(message)
            lbl.setStyleSheet("color: palette(placeholder-text); padding: 8px;")
            self.detail_layout.addWidget(lbl)
        self._render_netease_metadata(display["extra_fields"])
        status = "单曲已就绪，点击下方“下载选中”即可开始下载"
        if song.get("_lyric_unavailable"):
            status += "；歌词获取失败，歌曲信息已保留，可稍后重新解析"
        self.status_label.setText(status)

    def _render_netease_metadata(self, extra_fields):
        if not extra_fields:
            return
        metadata_card = QFrame()
        metadata_card.setObjectName("songMetadataCard")
        metadata_card.setStyleSheet(
            "QFrame { background: palette(base); border: 1px solid palette(shadow); border-radius: 8px; }"
            "QLabel#songMetadataTitle { font-size: 14px; font-weight: bold; }"
            "QLabel#songMetadataLabel { color: palette(placeholder-text); font-size: 11px; }")
        metadata_layout = QVBoxLayout(metadata_card)
        metadata_layout.setContentsMargins(12, 10, 12, 10)
        metadata_layout.setSpacing(8)
        metadata_title = QLabel("其他信息")
        metadata_title.setObjectName("songMetadataTitle")
        metadata_layout.addWidget(metadata_title)
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        for index, (label_text, value_text) in enumerate(extra_fields):
            row, col = divmod(index, 2)
            label = QLabel(label_text)
            label.setObjectName("songMetadataLabel")
            label.setAlignment(Qt.AlignTop | Qt.AlignLeft)
            value = QLabel(value_text)
            value.setTextFormat(Qt.TextFormat.PlainText)
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            grid.addWidget(label, row, col * 2, Qt.AlignTop)
            grid.addWidget(value, row, col * 2 + 1, Qt.AlignTop)
        metadata_layout.addLayout(grid)
        self.detail_layout.addWidget(metadata_card)

    # ===================== 渲染：歌单解析 =====================
    def _render_playlist(self, pl):
        if not pl:
            self._show_empty()
            return
        if self.platform == "netease":
            self._render_playlist_netease(pl)
            return
        info_card = QFrame()
        info_card.setStyleSheet("QFrame { background: #ffffff; border: 1px solid #d0d6df; border-radius: 6px; }")
        h = QHBoxLayout(info_card)
        h.setContentsMargins(10, 10, 10, 10)
        self._load_image_async(pl.cover_url, 96, h)
        lines = [
            f"{pl.name}",
            f"创建者: {pl.creator or '未知'}",
            f"歌曲数: {pl.song_count}",
        ]
        if pl.play_count:
            lines.append(f"▶ 播放: {pl.play_count:,}")
        if pl.tags:
            lines.append(f"标签: {pl.tags}")
        if pl.description:
            lines.append(f"简介: {pl.description[:90]}")
        txt = QLabel("\n".join(lines))
        txt.setWordWrap(True)
        h.addWidget(txt, 1)
        self.detail_layout.addWidget(info_card)
        self.results = [_song_to_row(s) for s in pl.songs]
        self._render_songs(self.results)
        self.status_label.setText(f"歌单「{pl.name}」共 {len(self.results)} 首（{pl.platform_name}）")

    def _render_playlist_netease(self, pl):
        # get_playlist_detail 返回扁平结构：{id, name, coverImgUrl, creator(str), trackCount, description, tracks}
        info_card = QFrame()
        info_card.setStyleSheet("QFrame { background: #ffffff; border: 1px solid #d0d6df; border-radius: 6px; }")
        h = QHBoxLayout(info_card)
        h.setContentsMargins(10, 10, 10, 10)
        pic = pl.get("coverImgUrl")
        self._load_image_async(pic, 96, h)
        txt = QLabel(
            f"{pl.get('name', '')}\n"
            f"创建者: {pl.get('creator') or ''}\n"
            f"歌曲数: {pl.get('trackCount', 0)}\n"
            f"简介: {(pl.get('description') or '无')[:90]}"
        )
        txt.setWordWrap(True)
        h.addWidget(txt, 1)
        self.detail_layout.addWidget(info_card)
        # 歌曲列表（tracks 已是 {id, name, artists, album, picUrl, duration} 结构）
        tracks = [t for t in (pl.get("tracks") or [])
                  if isinstance(t, dict) and t.get("id")]
        self.results = [
            {"id": t["id"], "name": t.get("name", ""),
             "artists": t.get("artists", ""),
             "album": t.get("album", ""),
             "picUrl": t.get("picUrl", ""),
             "duration": t.get("duration", 0)}
            for t in tracks
        ]
        self._render_songs(self.results)
        self.status_label.setText(f"歌单「{pl.get('name', '')}」共 {len(self.results)} 首")

    # ===================== 渲染：专辑详情卡（各平台共用） =====================
    # 卡片高度固定：封面 96 + 上下的 10 边距 + 介绍框 64 + 间距 6
    ALBUM_CARD_HEIGHT = 186
    ALBUM_DESC_HEIGHT = 64

    @staticmethod
    def _clean_album_desc(desc):
        """专辑介绍统一成纯文本（部分平台返回 <br>/实体）。"""
        text = str(desc or "").strip()
        if "<" in text and ">" in text:
            text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
            text = re.sub(r"</p\s*>", "\n", text, flags=re.I)
            text = re.sub(r"<[^>]+>", "", text)
            text = html.unescape(text)
        return re.sub(r"\n{3,}", "\n\n", text).strip()

    def _album_info_card(self, name, singer, count, publish, cover, desc):
        """专辑信息卡：封面 + 基本信息 + 固定高度的可滚动介绍框。

        介绍框高度写死（滚动看全文），卡片高度也随之固定，
        不同专辑 / 不同平台之间卡片大小一致。
        """
        card = QFrame()
        card.setStyleSheet(
            "QFrame { background: #ffffff; border: 1px solid #d0d6df; border-radius: 6px; }")
        card.setFixedHeight(self.ALBUM_CARD_HEIGHT)
        v = QVBoxLayout(card)
        v.setContentsMargins(10, 10, 10, 10)
        v.setSpacing(6)

        row = QHBoxLayout()
        row.setSpacing(10)
        self._load_image_async(cover, 96, row)
        lines = [f"{name}", f"歌手: {singer or '未知'}", f"歌曲数: {count}"]
        if publish:
            lines.append(f"发行: {publish}")
        info = QLabel("\n".join(lines))
        info.setWordWrap(True)
        info.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        info.setFixedHeight(96)
        info.setStyleSheet("background: transparent; border: none;")
        row.addWidget(info, 1)
        v.addLayout(row)

        desc_box = _AlbumDescBox()
        desc_box.setReadOnly(True)
        desc_box.setFrameShape(QFrame.NoFrame)
        desc_box.setFixedHeight(self.ALBUM_DESC_HEIGHT)
        desc_box.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        desc_box.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        desc_box.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        desc_box.setPlainText(self._clean_album_desc(desc) or "（暂无专辑介绍）")
        desc_box.setStyleSheet(
            "QPlainTextEdit { background: #f7f8fa; border: 1px solid #e3e7ee;"
            " border-radius: 4px; padding: 2px 4px; font-size: 12px; color: #444; }")
        v.addWidget(desc_box)
        return card

    # ===================== 渲染：专辑解析（专辑详情） =====================
    def _render_album(self, album):
        if not album:
            self._show_empty()
            return
        if not isinstance(album, dict):
            self._render_album_info(album)
            return
        songs = [s for s in (album.get("songs") or []) if isinstance(s, dict)]
        # 网易云 /api/v1/album/ 是扁平结构（顶部 name/coverImgUrl/artist），
        # 同时兼容带一层 album 的旧结构
        album_info = album.get("album") if isinstance(album.get("album"), dict) else album
        pic = (album_info.get("picUrl") or album_info.get("coverImgUrl")
               or album_info.get("blurPicUrl") or "")
        artist = album_info.get("artist") or album_info.get("artists") or ""
        artist_name = artist.get("name", "") if isinstance(artist, dict) else str(artist)
        name = album_info.get("name") or ""
        publish = album_info.get("publishTime") or 0
        try:
            pub_str = (time.strftime("%Y-%m-%d", time.localtime(publish / 1000))
                       if publish else "未知")
        except (ValueError, OSError, OverflowError):
            pub_str = "未知"
        card = self._album_info_card(
            name, artist_name, album_info.get("size") or len(songs), pub_str, pic,
            album_info.get("description") or album_info.get("briefDesc") or "")
        self.detail_layout.addWidget(card)
        self.results = [
            {"id": s["id"], "name": s.get("name", ""),
             "artists": s.get("artists") or "/".join(
                 a.get("name", "") for a in (s.get("ar") or [])),
             "album": (s.get("al") or {}).get("name") or name,
             "picUrl": s.get("picUrl") or (s.get("al") or {}).get("picUrl") or pic,
             "duration": s.get("duration") or s.get("dt") or 0}
            for s in songs if s.get("id")
        ]
        self._render_songs(self.results)
        self.status_label.setText(f"专辑「{name}」共 {len(self.results)} 首")

    # ===================== 渲染：专辑搜索结果（整张专辑下载） =====================
    def _album_row(self, album):
        """专辑（网易云 dict / 各平台 AlbumInfo）→ 页面统一行。"""
        if isinstance(album, dict):
            album_id = album.get("id")
            name = album.get("name", "")
            artist = album.get("artist")
            if isinstance(artist, dict):
                artist = artist.get("name", "")
            pic = album.get("picUrl") or album.get("blurPicUrl") or ""
            count = album.get("size") or album.get("song_count") or 0
        else:
            album_id = album.album_id
            name = album.album_name
            artist = album.singer
            pic = album.cover_url
            count = album.song_count
        return {
            "_kind": "album",
            "id": album_id,
            "name": name,
            "artists": artist or "",
            "picUrl": pic or "",
            "song_count": int(count or 0),
            "_platform": self.platform,
        }

    def _render_albums(self, albums):
        rows = [self._album_row(a) for a in albums or []]
        self.results = rows
        if not rows:
            lbl = QLabel("（无结果）")
            lbl.setStyleSheet("color: gray; padding: 20px;")
            lbl.setAlignment(Qt.AlignCenter)
            self.detail_layout.addWidget(lbl)
            self.status_label.setText("无结果")
            return
        self._render_album_rows(rows)
        self.status_label.setText(f"共 {len(rows)} 个专辑，勾选后下载整张专辑")

    def _render_album_rows(self, rows):
        """只画专辑行（不重置 results / status），供歌手主页分节复用。"""
        for row in rows:
            frame = QFrame()
            frame.setObjectName("albumRow")
            h = QHBoxLayout(frame)
            h.setContentsMargins(0, 1, 0, 1)
            cb = QCheckBox()
            cb.setFixedSize(18, 18)
            self.check_boxes.append(cb)
            h.addWidget(cb)
            self._load_image_async(row.get("picUrl"), 44, h, lazy=True)
            text = f"{row.get('name', '')} - {row.get('artists', '')}"
            if row.get("song_count"):
                text += f"（{row['song_count']} 首）"
            lbl = ElidedLabel(text)
            lbl.setObjectName("rowText")
            h.addWidget(lbl, 1)
            make_row_clickable(frame, cb)
            self.detail_layout.addWidget(frame)
        QTimer.singleShot(0, self._load_visible_covers)

    def _render_album_info(self, album):
        """各平台 AlbumInfo → 专辑信息卡 + 曲目列表。"""
        card = self._album_info_card(
            album.album_name, album.singer,
            album.song_count or len(album.songs), album.release_date,
            album.cover_url, album.description)
        self.detail_layout.addWidget(card)
        self.results = [_song_to_row(s) for s in album.songs]
        self._render_songs(self.results)
        self.status_label.setText(f"专辑「{album.album_name}」共 {len(self.results)} 首")

    # ===================== 渲染：歌手主页 =====================
    def _render_artist(self, payload):
        payload = payload or {}
        artist = payload.get("artist") or {}
        if not artist:
            self._show_empty()
            return
        self._artist_payload = payload
        self._artist_candidates = payload.get("candidates") or []
        self.results = []
        self.check_boxes = []

        if len(self._artist_candidates) > 1:
            bar = QHBoxLayout()
            bar.setContentsMargins(0, 0, 0, 2)
            bar.addWidget(QLabel("匹配歌手:"))
            combo = QComboBox()
            current = 0
            for index, cand in enumerate(self._artist_candidates):
                count = cand.get("song_count") or 0
                label = cand.get("name", "")
                if count:
                    label += f"（{count} 首）"
                combo.addItem(label, cand.get("id"))
                if cand.get("name") == artist.get("name"):
                    current = index
            combo.setCurrentIndex(current)
            combo.currentIndexChanged.connect(self._switch_artist_candidate)
            bar.addWidget(combo)
            bar.addStretch(1)
            self.detail_layout.addLayout(bar)

        songs = self._artist_song_rows(artist.get("songs") or [])
        albums = [self._album_row(a) for a in (artist.get("albums") or [])]

        info_card = QFrame()
        info_card.setStyleSheet(
            "QFrame { background: #ffffff; border: 1px solid #d0d6df; border-radius: 6px; }")
        h = QHBoxLayout(info_card)
        h.setContentsMargins(10, 10, 10, 10)
        pic = artist.get("pic") or (songs[0].get("picUrl") if songs else "")
        self._load_image_async(pic, 96, h)
        lines = [f"{artist.get('name', '')}"]
        stats = []
        if artist.get("song_count"):
            stats.append(f"歌曲 {artist['song_count']}")
        if artist.get("album_count"):
            stats.append(f"专辑 {artist['album_count']}")
        if artist.get("fans"):
            stats.append(f"粉丝 {artist['fans']}")
        if stats:
            lines.append(" / ".join(stats))
        if artist.get("desc"):
            lines.append(str(artist["desc"])[:120])
        if artist.get("url"):
            lines.append(str(artist["url"]))
        txt = QLabel("\n".join(lines))
        txt.setWordWrap(True)
        txt.setTextInteractionFlags(Qt.TextSelectableByMouse)
        h.addWidget(txt, 1)
        self.detail_layout.addWidget(info_card)

        if songs:
            self._section_title(f"热门歌曲 · {len(songs)}")
            self.results.extend(songs)
            self._render_song_rows(songs)
        if albums:
            self._section_title(f"专辑 · {len(albums)}")
            self.results.extend(albums)
            self._render_album_rows(albums)
        if not songs and not albums:
            hint = QLabel("（没有取到公开曲目：换个输入，或改用「歌曲搜索」按歌手名查）")
            hint.setStyleSheet("color: #888; padding: 10px 2px;")
            self.detail_layout.addWidget(hint)

        album_part = f" / {len(albums)} 个专辑" if albums else ""
        self.status_label.setText(
            f"歌手「{artist.get('name', '')}」：{len(songs)} 首歌曲{album_part}，勾选后下载")

    def _section_title(self, text):
        lbl = QLabel(text)
        lbl.setStyleSheet(
            "font-weight: bold; font-size: 12px; padding: 6px 2px 2px 2px;"
            " background: transparent; border: none;")
        self.detail_layout.addWidget(lbl)

    def _artist_song_rows(self, songs):
        rows = []
        for item in songs:
            if isinstance(item, dict):
                row = {
                    "id": item.get("id"),
                    "name": item.get("name", ""),
                    "artists": item.get("artists", ""),
                    "album": item.get("album", ""),
                    "picUrl": item.get("picUrl", ""),
                    "duration": item.get("duration", 0),
                    "_platform": self.platform,
                }
            else:
                row = _song_to_row(item)
            rows.append(row)
        return rows

    def _switch_artist_candidate(self, index):
        cands = getattr(self, "_artist_candidates", [])
        if not (0 <= index < len(cands)):
            return
        cand = cands[index]
        self._load_artist(cand.get("id"), cand.get("name", ""))

    def _load_artist(self, artist_id, name=""):
        """切歌手候选：只重取歌手主页，不动输入框。"""
        if artist_id is None:
            return
        self.status_label.setText(f"正在加载歌手「{name or artist_id}」...")
        self.search_btn.setEnabled(False)
        platform, mode = self.platform, self.mode
        epoch = self._cover_epoch
        self._artist_request_seq += 1
        request_seq = self._artist_request_seq
        candidates = list(getattr(self, "_artist_candidates", []))

        def work():
            kind, payload = self._fetch_platform_result(
                platform, "artist", str(artist_id), artist_name=name)
            payload["candidates"] = candidates
            return kind, payload

        def done(result, err):
            if (request_seq != self._artist_request_seq
                    or (self.platform, self.mode, self._cover_epoch) != (platform, mode, epoch)):
                return
            self.search_btn.setEnabled(True)
            if err:
                self.status_label.setText(f"{err}")
                return
            if isinstance(result, tuple):
                result = result[1]
            self._clear_detail()
            self._render_result(("artist", result))
            self._result_snapshot = ("artist", result)

        run_bg(work, done)

    # ===================== 下载：批量下载（单曲/歌曲/专辑） =====================
    def _download_selected(self):
        selected = [self.results[i] for i, cb in enumerate(self.check_boxes)
                    if cb.isChecked() and i < len(self.results)]
        if not selected:
            self.app.toast("请先勾选要下载的歌曲", "warning")
            return
        if self.platform == MERGE_PLATFORM:
            self._download_selected_multi(selected)
            return
        if self.platform == "netease":
            self._download_selected_netease(selected)
            return

        quality = self.quality_menu.currentData() or ""
        use_fallback = self.fallback_check.isChecked()
        include_cover = self.cover_check.isChecked()
        self.download_btn.setEnabled(False)
        self.status_label.setText("下载中..." if not use_fallback else "下载中（失败将自动换源）...")
        from gui_qt.download_float import get_float
        card = get_float().add_batch(f"音乐下载 · {self.platform}", total=len(selected), threads=4)

        def work():
            from concurrent.futures import ThreadPoolExecutor, as_completed
            from music.downloader import download_song_smart
            from music.models import SongInfo
            from toolbox.config_manager import get_music_download_dir
            out_dir = str(get_music_download_dir())
            ok, fail, preview, via_cnt, first_err = 0, 0, 0, 0, ""

            # 勾选的专辑先展开成曲目（各平台专辑接口），再统一下载
            jobs = []
            for item in selected:
                if item.get("_kind") == "album":
                    try:
                        scraper = self._scraper()
                        album = scraper.get_album(str(item.get("id") or ""))
                    except Exception as exc:
                        album = None
                        if not first_err:
                            first_err = f"专辑展开失败：{exc}"
                    if album:
                        for s in album.songs:
                            jobs.append(_song_to_row(s))
                    else:
                        fail += 1
                else:
                    jobs.append(item)
            if jobs:
                card.plan(len(jobs) + fail, 4)

            def _one(item):
                song = item.get("_song")
                if song is None:
                    song = SongInfo(song_id=str(item.get("id", "")),
                                    song_name=item.get("name", ""),
                                    singer=item.get("artists", ""),
                                    album_name=item.get("album", ""),
                                    duration=(item.get("duration") or 0) // 1000,
                                    cover_url=item.get("picUrl") or "",
                                    platform=self.platform)
                name = f"{item.get('name', '')} - {item.get('artists', '')}".strip(" -")
                card.handle_event("start", name[:40] or f"歌曲 {song.song_id}")
                r = download_song_smart(song, out_dir, quality, fallback=use_fallback,
                                        include_cover=include_cover)
                card.handle_event("done", name[:40] or f"歌曲 {song.song_id}",
                                  bool(r and r.success))
                return r

            with ThreadPoolExecutor(max_workers=4) as ex:
                futs = {ex.submit(_one, it): it for it in jobs}
                for fut in as_completed(futs):
                    try:
                        r = fut.result()
                    except Exception as e:
                        r = None
                        if not first_err:
                            first_err = str(e)
                    if r is None:
                        fail += 1
                    elif r.success and r.is_preview:
                        preview += 1
                    elif r.success:
                        ok += 1
                        if r.via_platform:
                            via_cnt += 1
                    else:
                        fail += 1
                        if not first_err:
                            first_err = r.error_message
            return ok, fail, preview, via_cnt, first_err

        def done(result, err):
            self.download_btn.setEnabled(True)
            if err:
                self.status_label.setText(f"{err}")
                card.finish(f"下载失败: {str(err)[:50]}")
                return
            ok, fail, preview, via_cnt, first_err = result
            parts = [f"成功 {ok}"]
            if via_cnt:
                parts.append(f"换源 {via_cnt}")
            if preview:
                parts.append(f"试听 {preview}")
            if fail:
                parts.append(f"失败 {fail}")
            tip = ("完成（" + " / ".join(parts) + ")") if (fail or preview) else ("下载完成（成功 " + str(ok) + "）")
            if first_err and (fail or preview):
                tip += f"：{first_err[:40]}"
            self.status_label.setText(tip)
            card.finish(" / ".join(parts))

        run_bg(work, done)

    def _download_selected_multi(self, selected):
        """五平台勾选批量下载，保留试听、换源与实际完成结果。"""
        use_fallback = self.fallback_check.isChecked()
        include_cover = self.cover_check.isChecked()
        self.download_btn.setEnabled(False)
        self.status_label.setText(
            "下载中（五平台混合，按平台规则尝试换源）..." if use_fallback
            else "下载中（五平台混合）...")
        from gui_qt.download_float import get_float
        cancel_event = threading.Event()
        card = get_float().add_batch("音乐下载 · 五平台", total=len(selected), threads=4,
                                     cancel_cb=cancel_event.set)

        def work():
            if cancel_event.is_set():
                return 0, 0, 0, {}, "", 0, len(selected), True, 0
            from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
            from music.downloader import download_netease_song, download_song_smart
            from music.models import SongInfo
            from toolbox.config_manager import get_music_download_dir
            out_dir = str(get_music_download_dir())
            if cancel_event.is_set():
                return 0, 0, 0, {}, "", 0, len(selected), True, 0

            def _one(item):
                if cancel_event.is_set():
                    return False, False, "", "", True, False
                key = item.get("_platform_key") or item.get("_platform") or ""
                label = (f"{item.get('name', '')} - {item.get('artists', '')}".strip(" -")
                         or f"歌曲 {item.get('id', '')}")[:40]
                card.handle_event("start", label)
                ok = preview = was_cancelled = False
                via = ""
                err = ""
                lyric_missing = False
                try:
                    song = item.get("_song")
                    if not isinstance(song, SongInfo):
                        duration = item.get("duration") or 0
                        if not _netease_number_is_finite(duration) or duration < 0:
                            duration = 0
                        album = item.get("album")
                        song = SongInfo(
                            song_id=str(item.get("id") or ""),
                            song_name=str(item.get("name") or ""),
                            singer=_netease_names(item.get("artists")),
                            album_name=(str(album.get("name") or "")
                                        if isinstance(album, dict) else str(album or "")),
                            duration=int(duration) // 1000,
                            cover_url=str(item.get("picUrl") or ""),
                            platform=key)
                    if key == "netease":
                        r = download_netease_song(
                            song, out_dir, "jymaster", fallback=use_fallback,
                            include_cover=include_cover, is_cancelled=cancel_event.is_set,
                            cancel_event=cancel_event,
                            progress_cb=lambda done, total, _label=label: card.handle_event(
                                "bytes", _label, done, total))
                    else:
                        r = download_song_smart(song, out_dir, "", fallback=use_fallback,
                                                include_cover=include_cover,
                                                is_cancelled=cancel_event.is_set,
                                                cancel_event=cancel_event)
                    ok = bool(r and r.success and not r.is_preview)
                    preview = bool(r and r.success and r.is_preview)
                    was_cancelled = bool(r and getattr(r, "error_code", "") == "cancelled")
                    via = (getattr(r, "via_platform", "") or "") if ok or preview else ""
                    lyric_missing = bool(
                        (ok or preview) and getattr(r, "warning_message", "")
                        == "歌词暂未取得，音频已保存")
                    if not (ok or preview or was_cancelled):
                        err = "下载失败：当前歌曲暂不可用，请稍后重试"
                except Exception:
                    err = "下载失败：当前歌曲暂不可用，请稍后重试"
                if was_cancelled:
                    card.handle_event("cancelled", label)
                else:
                    card.handle_event("done", label, ok or preview)
                return ok, preview, via, err, was_cancelled, lyric_missing

            ok = fail = preview = completed = lyric_missing_count = 0
            via_names = {}
            first_err = ""
            with ThreadPoolExecutor(max_workers=4) as ex:
                futs = [ex.submit(_one, item) for item in selected]
                queue_cancelled = False
                for fut in as_completed(futs):
                    if cancel_event.is_set() and not queue_cancelled:
                        queue_cancelled = True
                        for pending in futs:
                            pending.cancel()
                    try:
                        got_ok, got_preview, got_via, got_err, was_cancelled, lyric_missing = fut.result()
                    except CancelledError:
                        continue
                    except Exception:
                        got_ok, got_preview, got_via, was_cancelled = False, False, "", False
                        got_err = "下载失败：当前歌曲暂不可用，请稍后重试"
                        lyric_missing = False
                    if was_cancelled:
                        continue
                    completed += 1
                    lyric_missing_count += int(lyric_missing)
                    if got_ok:
                        ok += 1
                    elif got_preview:
                        preview += 1
                    else:
                        fail += 1
                        if not first_err:
                            first_err = got_err
                    if got_via:
                        via_names[got_via] = via_names.get(got_via, 0) + 1
            planned = len(selected)
            cancelled = cancel_event.is_set() and completed < planned
            return ok, fail, preview, via_names, first_err, completed, planned, cancelled, lyric_missing_count

        def done(result, err):
            self.download_btn.setEnabled(True)
            if err:
                self.status_label.setText("下载失败：无法完成当前批次，请稍后重试")
                card.finish("下载失败，请稍后重试")
                return
            ok, fail, preview, via_names, first_err, completed, planned, cancelled, lyric_missing_count = result
            parts = [f"成功 {ok}"]
            if via_names:
                via = sum(via_names.values())
                sources = "、".join(f"{name} {count}" for name, count in sorted(via_names.items()))
                parts.append(f"换源 {via}（{sources}）")
            if preview:
                parts.append(f"试听 {preview}")
            if fail:
                parts.append(f"失败 {fail}")
            if lyric_missing_count:
                parts.append(f"歌词未取得 {lyric_missing_count}")
            tip = " / ".join(parts)
            if first_err and (fail or preview):
                tip += f"：{first_err}"
            if cancelled:
                tip = f"已取消（已处理 {completed}/{planned} 首；{tip}）"
            else:
                tip = f"下载已完成（{tip}）"
            destination = "；文件已保存到歌曲下载目录" if ok or preview else ""
            self.status_label.setText(tip + destination)
            card.finish(tip)

        run_bg(work, done)

    def _download_selected_netease(self, selected):
        quality = [k for k, v in QUALITY_NAMES.items() if v == self.quality_menu.currentText()][0]
        use_fallback = self.fallback_check.isChecked()
        include_cover = self.cover_check.isChecked()
        # 歌手主页/专辑搜索结果：行上带 _kind=album 的展开成整张专辑
        album_rows = [r for r in selected if r.get("_kind") == "album"]
        song_rows = [r for r in selected if r.get("_kind") != "album"]

        self.download_btn.setEnabled(False)
        self.status_label.setText("下载中...")
        from gui_qt.download_float import get_float
        # total 先按歌曲数估（专辑要拉详情后才知道总数，plan 由实际任务数修正）
        cancel_event = threading.Event()
        card = get_float().add_batch("音乐下载 · 网易云",
                                     total=len(selected), threads=4,
                                     cancel_cb=cancel_event.set)

        def work():
            if cancel_event.is_set():
                return 0, 0, 0, {}, "", 0, 0, True, 0, bool(album_rows), 0
            from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
            from music.downloader import download_netease_song
            from music.models import SongInfo
            from netease import album_detail
            from toolbox.config_manager import get_music_download_dir
            out_dir = str(get_music_download_dir())
            if cancel_event.is_set():
                return 0, 0, 0, {}, "", 0, 0, True, 0, bool(album_rows), 0
            jobs = []
            fail = 0
            album_fail = 0
            first_err = ""
            album_cancelled = False

            def as_song(item, album=None):
                song = item.get("_song")
                if isinstance(song, SongInfo):
                    return song
                album = album if isinstance(album, dict) else {}
                album_data = item.get("al") or item.get("album") or album
                album_name = (str(album_data.get("name") or "")
                              if isinstance(album_data, dict) else str(album_data or ""))
                album_cover = (album_data.get("picUrl", "")
                               if isinstance(album_data, dict) else "")
                duration = item.get("dt") or item.get("duration") or 0
                if not _netease_number_is_finite(duration) or duration < 0:
                    duration = 0
                return SongInfo(
                    song_id=str(item.get("id") or ""),
                    song_name=str(item.get("name") or ""),
                    singer=_netease_names(item.get("artists") or item.get("ar")
                                          or album.get("artists") or album.get("artist")),
                    album_name=album_name, duration=int(duration) // 1000,
                    cover_url=str(item.get("picUrl") or album_cover or album.get("picUrl") or ""),
                    platform="netease")

            if album_rows and not cancel_event.is_set():
                cookies = self._cookies()
                for alb in album_rows:
                    if cancel_event.is_set():
                        album_cancelled = True
                        break
                    try:
                        info = album_detail(int(alb["id"]), cookies)
                        if cancel_event.is_set():
                            album_cancelled = True
                            break
                        songs = info.get("songs", [])
                        if not songs:
                            album_fail += 1
                            if not first_err:
                                first_err = "专辑内无可下载歌曲，请重新选择"
                            continue
                        jobs.extend(as_song(song, info.get("album")) for song in songs)
                    except Exception:
                        if cancel_event.is_set():
                            album_cancelled = True
                            break
                        album_fail += 1
                        if not first_err:
                            first_err = "专辑展开失败，请稍后重试"
            elif album_rows:
                album_cancelled = True
            jobs.extend(as_song(song) for song in song_rows)
            card.plan(len(jobs), 4)
            planned = len(jobs)

            def _one(song):
                if cancel_event.is_set():
                    return False, False, "", "", True, False
                name = (song.song_name or f"歌曲{song.song_id}")[:40]
                card.handle_event("start", name)
                try:
                    r = download_netease_song(
                        song, out_dir, quality, fallback=use_fallback,
                        include_cover=include_cover, is_cancelled=cancel_event.is_set,
                        cancel_event=cancel_event,
                        progress_cb=lambda done, total, _name=name: card.handle_event(
                            "bytes", _name, done, total))
                    okf = bool(r and r.success and not r.is_preview)
                    is_preview = bool(r and r.success and r.is_preview)
                    via = (getattr(r, "via_platform", "") or "") if okf or is_preview else ""
                    errm = ("" if okf or is_preview else
                            "下载失败：当前歌曲暂不可用，请稍后重试")
                    was_cancelled = bool(r and getattr(r, "error_code", "") == "cancelled")
                    lyric_missing = bool(
                        (okf or is_preview) and getattr(r, "warning_message", "")
                        == "歌词暂未取得，音频已保存")
                except Exception:
                    okf = is_preview = False
                    via = ""
                    errm = "下载失败：当前歌曲暂不可用，请稍后重试"
                    was_cancelled = False
                    lyric_missing = False
                if was_cancelled:
                    card.handle_event("cancelled", name)
                else:
                    card.handle_event("done", name, okf or is_preview)
                return okf, is_preview, via, errm, was_cancelled, lyric_missing

            ok = preview = lyric_missing_count = 0
            via_names = {}
            completed = 0
            if jobs:
                with ThreadPoolExecutor(max_workers=4) as ex:
                    futs = [ex.submit(_one, j) for j in jobs]
                    queue_cancelled = False
                    for fut in as_completed(futs):
                        if cancel_event.is_set() and not queue_cancelled:
                            queue_cancelled = True
                            for pending in futs:
                                pending.cancel()
                        try:
                            okf, is_preview, via, errm, was_cancelled, lyric_missing = fut.result()
                        except CancelledError:
                            continue
                        except Exception:
                            okf = is_preview = was_cancelled = False
                            via = ""
                            errm = "下载失败：当前歌曲暂不可用，请稍后重试"
                            lyric_missing = False
                        if was_cancelled:
                            continue
                        completed += 1
                        lyric_missing_count += int(lyric_missing)
                        if okf:
                            ok += 1
                        elif is_preview:
                            preview += 1
                        else:
                            fail += 1
                            if not first_err:
                                first_err = errm
                        if via:
                            via_names[via] = via_names.get(via, 0) + 1
            cancelled = cancel_event.is_set() and (completed < planned or album_cancelled)
            return (ok, fail, preview, via_names, first_err, completed, planned,
                    cancelled, album_fail, album_cancelled, lyric_missing_count)

        def done(result, err):
            self.download_btn.setEnabled(True)
            if err:
                self.status_label.setText("下载失败：无法完成当前批次，请稍后重试")
                card.finish("下载失败，请稍后重试")
                return
            (ok, fail, preview, via_names, first_err, completed, planned,
             cancelled, album_fail, album_cancelled, lyric_missing_count) = result
            album_tip = f"；专辑解析失败 {album_fail} 个" if album_fail else ""
            parts = [f"成功 {ok}"]
            if via_names:
                via = sum(via_names.values())
                sources = "、".join(f"{name} {count}" for name, count in sorted(via_names.items()))
                parts.append(f"换源 {via}（{sources}）")
            if preview:
                parts.append(f"试听 {preview}")
            if fail or album_fail or cancelled:
                parts.append(f"失败 {fail}")
            if lyric_missing_count:
                parts.append(f"歌词未取得 {lyric_missing_count}")
            summary = " / ".join(parts)
            destination = "；文件已保存到歌曲下载目录" if ok or preview else ""
            if cancelled:
                tip = (f"已取消（已处理 {completed}/{planned} 首；{summary}）"
                       if planned else "已取消（尚未开始下载）")
                tip += album_tip
                if album_cancelled:
                    tip += "；专辑曲目未全部解析"
                self.status_label.setText(tip + destination)
                card.finish(tip)
                return
            tip = f"下载已完成（{summary}）" + album_tip
            if first_err:
                tip += f"：{first_err}"
            self.status_label.setText(tip + destination)
            card.finish(tip)

        run_bg(work, done)
