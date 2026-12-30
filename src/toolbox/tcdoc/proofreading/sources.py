"""腾讯文档校对层的业务来源目录（L3，Qt-free、只读）。

只定位各功能已经保存的成果，不导入会初始化、建库或迁移的业务 owner。
格式解析由 readers 负责；菜单按业务与表/嵌套记录集聚合，而非按文件展开。
显式读取账户文档指标经受监督 reader 复验当前身份，不接收凭据或账户路径；
目录发现仍只检查本地候选。所有来源均不写设置或回写腾讯文档。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import stat
import time
from typing import Callable


_MAX_ENTRIES = 20000
_MAX_FILES = 10000
_EXPORT_BATCH_FILES = 500
_REFERENCE_ROWS = 5
_REFERENCE_DEFAULT = 3
_MAX_EXPORT_BATCH_BYTES = 64 * 1024 * 1024
_MAX_EXPORT_INDEX_BYTES = 64 * 1024 * 1024
_EXPORT_SUFFIXES = (
    ".json", ".jsonl", ".ndjson", ".md", ".markdown", ".xlsx",
    ".xlsm", ".xltx", ".xltm", ".csv", ".tsv", ".txt")
# exporter.writer's interrupted atomic workbook writes are not saved results.
_EXPORT_TEMP_NAME = re.compile(r"tmp[a-z0-9_]{8}[.]xlsx\Z", re.I)
_MAX_ROWS = 500000
_MAX_SCAN_SECONDS = 60
_DISCOVERY_MAX_ENTRIES = 20000
_DISCOVERY_MAX_SECONDS = 5
_MAX_SETTINGS = 32 * 1024 * 1024
_DATE_DIR = re.compile(r"^20\d{6}")
_BLOCKED_DIRS = {"config", "logs", "cache", "__pycache__", "backup",
                 "backups", "备份", "备份文件", "缓存", ".git", "_smoking"}
_SECRET_NAME = re.compile(r"cookie|credential|password|token|登录快照|凭据|登录态", re.I)
_MEDIA = {".mp4", ".mkv", ".flv", ".ts", ".mov", ".avi", ".webm",
          ".m4v", ".mp3", ".flac", ".ape", ".ogg", ".opus", ".wav",
          ".aac", ".m4a", ".wma", ".wmv", ".rmvb", ".m4b", ".amr"}
_IMAGES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".svga",
           ".heic", ".heif", ".livp", ".tif", ".tiff"}
_SUBTITLES = {".srt", ".ass", ".ssa", ".vtt", ".bcc", ".ttml"}
_LYRICS = {".lrc", ".yrc", ".krc", ".krcd", ".qrc", ".ksc", ".trc", ".elrc"}
_PLATFORM_TABLES = ("douyin", "bilibili", "weibo", "kuaishou",
                    "xiaohongshu", "xigua", "acfun", "other")
_TCDOC_JSON_FIELDS = ("data_json", "cols_json", "before_json", "after_json",
                      "images_json", "authors_json", "roles_json")

# id 是持久化方案的键，中文名称和导航路径只用于显示。
_CATALOG = (
    ("download_files", "download 完整目录", "本地数据 → download 完整目录", ("业务数据", "文档", "数据库", "附件属性")),
    ("collected", "采集结果", "内容采集 → 采集结果", ("SQLite", "JSON", "XLSX", "Markdown")),
    ("collected_exports", "已获取数据", "内容采集 → 已获取数据", ("JSON", "JSONL", "XLSX", "Markdown", "CSV", "TXT")),
    ("increment", "采集增量归档", "内容采集 → 采集任务 → 增量模式", ("SQLite",)),
    ("video_comments", "视频评论", "内容采集 → 采集工具 → 视频评论", ("JSON", "TXT", "图片")),
    ("video_danmaku", "作品弹幕", "内容采集 → 采集工具 → 作品弹幕", ("XML", "JSON", "ASS", "CSV", "TXT")),
    ("netease_fans", "网易云乐迷团", "内容采集 → 采集工具 → 乐迷团统计", ("JSON",)),
    ("chat_history", "聊天记录", "本地工具 → 聊天记录", ("SQLite", "JSON", "CSV", "TXT", "PDF")),
    ("webwiki_metrics", "站点访问统计", "本地数据 → 站点访问统计", ("SQLite",)),
    ("wechat", "公众号文章", "内容采集 → 采集工具 → 公众号文章", ("SQLite", "HTML", "DOCX", "Markdown", "PDF", "CSV")),
    ("bili_resources", "B站资源", "内容采集 → 采集工具 → B站资源", ("图片", "视频", "SVGA")),
    ("douyin_emoji", "抖音表情", "内容采集 → 采集工具 → 抖音表情", ("PNG", "GIF", "WebP", "JPEG")),
    ("tracker_metrics", "网媒账号指标", "账户追踪 → 网媒账号 → 历史数据", ("SQLite", "XLSX")),
    ("tracker_lives", "网媒账号直播记录", "账户追踪 → 网媒账号 → 历史数据 → 直播记录", ("SQLite", "XLSX")),
    ("music_tracker", "音乐账号指标", "账户追踪 → 音乐账号 → 历史数据", ("SQLite", "XLSX")),
    ("douyin_index", "抖音指数", "账户追踪 → 抖音指数", ("JSON",)),
    ("weibo_chaohua", "微博超话", "账户追踪 → 微博超话", ("SQLite", "XLSX")),
    ("fan_groups", "平台粉丝群", "账户追踪 → 粉丝群", ("SQLite", "JSON", "XLSX")),
    ("qq_groups", "QQ群人数历史", "账户追踪 → 粉丝群 → QQ群", ("SQLite", "JSON")),
    ("tcdoc_history", "腾讯文档历史", "账户追踪 → 腾讯文档 → 已保存历史", ("SQLite", "TCDOC")),
    ("tickets", "票务演出", "票务购物 → 票务解析", ("JSON", "图片")),
    ("shop_taobao", "淘宝商品", "票务购物 → 购物解析 → 淘宝", ("JSON", "XLSX", "图片")),
    ("shop_douyin", "抖音商城商品", "票务购物 → 购物解析 → 抖音商城", ("JSON", "XLSX", "图片")),
    ("shop_bili", "B站小店", "票务购物 → 购物解析 → B站小店", ("JSON", "XLSX", "图片")),
    ("shop_xianyu", "闲鱼商品", "票务购物 → 购物解析 → 闲鱼", ("JSON", "JPEG")),
    ("music_info", "歌曲与专辑信息", "音乐工具 → 歌曲下载 → 更多 → 导出选中", ("JSON", "XLSX", "Markdown")),
    ("music_files", "已下载歌曲", "音乐工具 → 歌曲下载 → 下载选中", ("音频", "封面")),
    ("music_tag_history", "音乐标签历史", "音乐工具 → 音乐标签 → 历史记录", ("SQLite",)),
    ("music_playlist", "歌单制作报告", "音乐工具 → 歌单制作 → 本地报告", ("JSON",)),
    ("recording_files", "工作目录录播文件", "录播工具箱 → 既有日期目录成果（只读）", ("视频", "音频", "图片", "XML")),
    ("live_record", "直播录制成果", "直播录制 → 直播录制", ("视频", "音频", "图片", "CSV", "XML", "JSONL")),
    ("bili_danmaku", "B站弹幕", "直播录制 → B站弹幕姬", ("XML", "ASS", "CSV", "TXT")),
    ("douyin_danmaku", "抖音弹幕", "直播录制 → 抖音弹幕姬", ("JSONL", "ASS", "CSV", "TXT")),
    ("subtitles", "字幕与转录成果", "录播工具箱 → 字幕转换 / 音频提取 → 既有输出（只读）", ("BCC", "JSON", "SRT", "ASS", "TXT", "VTT")),
    ("lyrics", "歌词转换成果", "录播工具箱 → 字幕转换 → 歌词工具 → 既有输出（只读）", ("LRC", "YRC", "KRC", "QRC", "KSC", "TRC", "ELRC", "TXT")),
    ("video_segments", "视频片段与章节", "录播工具箱 → 视频操作 → 既有片段导出（只读）", ("CSV", "EDL", "ffmetadata")),
    ("livestream_summary", "直播总结", "本地工具 → 直播总结", ("TXT", "Markdown", "DOCX")),
    ("cover_maker", "封面制作成果", "本地工具 → 封面制作", ("PNG", "JPEG")),
    ("certificate_maker", "证书制作成果", "本地工具 → 证书制作", ("JSON", "PNG", "PDF", "ZIP附件属性")),
    ("image_crop", "图片裁切成果", "本地工具 → 图片操作", ("图片",)),
    ("image_sorter", "媒体筛选分类成果", "本地工具 → 媒体筛选", ("图片", "视频", "音频")),
)
_BY_ID = {item[0]: item for item in _CATALOG}
_COMMERCE = {"tickets", "shop_taobao", "shop_douyin", "shop_bili", "shop_xianyu"}
_ATTACHMENT_ONLY = frozenset({"bili_resources", "douyin_emoji", "music_files",
                              "recording_files", "cover_maker", "image_crop", "image_sorter"})
_EMPTY_REFERENCE_ENTITIES = {
    "collected": ("videos",), "increment": _PLATFORM_TABLES,
    "video_comments": ("记录",), "netease_fans": ("记录",),
    "tracker_metrics": ("records",), "tracker_lives": ("live_records",),
    "music_tracker": ("records",), "music_info": ("歌曲", "专辑"),
    "music_tag_history": ("tag_history",), "webwiki_metrics": ("snapshots",),
    "chat_history": ("conversations", "messages"), "wechat": ("accounts", "articles"),
    "fan_groups": ("snapshots", "groups"), "qq_groups": ("group_snapshot",),
    "weibo_chaohua": ("topics", "runs", "posts", "post_metrics", "topic_snapshots"),
}


class SourceError(ValueError):
    """可展示的来源读取错误；不携带任意底层异常或配置内容。"""


class _DiscoveryLimit(SourceError):
    """目录发现达到整体限额；其余来源尚未检查，不当作空来源。"""


@dataclass
class _DiscoveryBudget:
    cancel: object = None
    started: float = field(default_factory=time.monotonic)
    entries: int = 0

    def check(self, *, entry=False):
        _check(self.cancel)
        if entry:
            self.entries += 1
        if (self.entries > _DISCOVERY_MAX_ENTRIES
                or time.monotonic() - self.started > _DISCOVERY_MAX_SECONDS):
            raise _DiscoveryLimit("来源目录检查达到资源上限，其余来源尚未检查；请缩小原功能归档范围后刷新目录")


@dataclass
class _Input:
    path: Path
    root: Path
    group: str = ""
    tables: tuple[str, ...] | None = None
    context: dict = field(default_factory=dict)
    supplement: bool = False
    metadata_only: bool = False
    attributes_only: bool = False
    allow_missing_tables: bool = False


class _ReferenceInputs(list):
    """Bounded candidates with explicit unparsed-tail coverage."""
    def __init__(self, values, *, total=None, unread_groups=()):
        super().__init__(values)
        self.total = len(self) if total is None else total
        self.unread_groups = frozenset(unread_groups)


def catalog() -> list[dict]:
    """返回静态业务来源，不访问设置、数据目录或网络。"""
    return [{"id": sid, "label": label, "function_path": path,
             "formats": list(formats)} for sid, label, path, formats in _CATALOG]


def discover_sources(*, roots=None, cancel=None, progress=None) -> dict:
    """Keep every registered kind visible; probe names without parsing records."""
    result = {"sources": [{**source, "availability": "unchecked",
                            "message": "尚未检查已保存样例"} for source in catalog()], "issues": []}
    budget = _DiscoveryBudget(cancel)

    def present(item):
        budget.check()
        path = _safe(item.path, item.root)
        if not path.exists():
            return False
        if not path.is_file():
            raise SourceError("业务来源位置不是文件，请在原功能检查保存位置")
        # Active database engines can keep zero-byte SQLite-compatible path
        # placeholders; candidate discovery must not claim those are absent.
        return path.suffix.lower() in {".db", ".sqlite", ".sqlite3", ".db3"} or path.stat().st_size > 0

    try:
        budget.check()
        resolved = _roots(roots, validate_work=True)
        budget.check()
    except InterruptedError:
        raise
    except _DiscoveryLimit as exc:
        result["issues"].append({"id": "", "label": "来源目录", "message": str(exc)})
        return result
    except (SourceError, OSError, ValueError, TypeError, RuntimeError):
        result["issues"].append({"id": "", "label": "来源目录",
                                 "message": "来源目录设置无法安全读取，未猜测来源位置"})
        return result
    for source in result["sources"]:
        sid = source["id"]
        if sid == "download_files":
            # Full inventory is explicit and lazy; refreshing the source menu
            # must not recursively scan repositories or the download tree.
            source["availability"] = "available" if _safe(resolved["export"], resolved["export"]).is_dir() else "empty"
            source["message"] = "选择业务目录后取样；尚未读取文件正文" if source["availability"] == "available" else "尚无已保存业务目录"
            continue
        if sid == "tcdoc_history":
            result["issues"].append({"id": sid, "label": source["label"],
                "message": "账户文档指标需验证当前身份，未纳入本地目录发现；请从腾讯文档历史来源显式读取"})
        try:
            budget.check()
            _notify(progress, "正在检查已保存数据：" + source["label"])
            primary, fallback = _plan(sid, resolved, cancel, progress, probe=budget)
            found = any(present(item) for item in primary)
            if not found and fallback:
                found = any(present(item) for item in (fallback() if callable(fallback) else fallback))
            budget.check()
            source["availability"] = ("metadata" if sid in _ATTACHMENT_ONLY else "available") if found else "empty"
            source["message"] = ("已有附件属性样例，未解析附件正文" if sid in _ATTACHMENT_ONLY else "已有保存成果，可读取参考样例") if found else "暂无样例；仍可查看固定字段模板"
        except InterruptedError:
            raise
        except _DiscoveryLimit as exc:
            source["message"] = str(exc)
            result["issues"].append({"id": sid, "label": source["label"], "message": str(exc)})
            break
        except SourceError as exc:
            source.update(availability="error", message=str(exc))
            result["issues"].append({"id": sid, "label": source["label"], "message": str(exc)})
        except (OSError, ValueError, TypeError, RuntimeError):
            source.update(availability="error", message="来源目录暂时无法安全检查")
            result["issues"].append({"id": sid, "label": source["label"],
                                     "message": "来源目录暂时无法安全检查，请在原功能检查归档后重试"})
    return result


def _check(cancel):
    if cancel is not None:
        stopped = cancel() if callable(cancel) else getattr(cancel, "is_set", lambda: bool(cancel))()
        if stopped:
            raise InterruptedError("读取已取消")


def _notify(progress, message, current=0, total=0):
    if progress is not None:
        try:
            progress(message, current, total)
        except TypeError:
            progress(message)


def _linked(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0)
                                             & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024))


def _safe(path: Path, root: Path) -> Path:
    """每次打开前检查边界和整条根内路径，拒绝链接和逃逸。"""
    path, root = Path(path).absolute(), Path(root).absolute()
    if str(root).startswith(("\\", "//")) or ".." in path.parts or ".." in root.parts:
        raise SourceError("仅允许已配置的本地业务目录，不读取网络或上级跳转路径")
    try:
        rel = path.relative_to(root)
        path.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        raise SourceError("来源文件越出已配置业务目录，未读取") from None
    current = root
    if any(_linked(parent) for parent in (root, *root.parents)):
        raise SourceError("来源根目录经过链接，未读取")
    for part in rel.parts:
        current = current / part
        if _linked(current):
            raise SourceError("来源路径含链接，未读取")
    if any(_SECRET_NAME.search(part) for part in rel.parts):
        raise SourceError("来源路径属于受保护凭据范围，未读取")
    return path


def _settings(path: Path, root: Path) -> dict:
    path = _safe(path, root)
    if not path.exists():
        return {}
    try:
        if not path.is_file() or path.stat().st_size > _MAX_SETTINGS:
            raise SourceError("本地设置超过读取上限或不可读取")
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        raise SourceError("本地设置无法读取，未猜测来源位置") from None
    if not isinstance(value, dict):
        raise SourceError("本地设置格式不支持，未猜测来源位置")
    return value


def _roots(values=None, *, validate_work=False) -> dict:
    if values is None:
        from toolbox import dashboard_catalog as dashboard
        app, config, export, convert = dashboard.readonly_roots()
        values = {"app": app, "config": config, "export": export, "convert": convert}
        saved = _settings(Path(config) / "config.json", Path(config)).get("work_dir")
        if saved and validate_work:
            _safe(Path(saved), Path(saved))
        values["work"] = Path(saved) if saved and Path(saved).is_dir() else Path.cwd()
    elif not isinstance(values, dict):
        raise SourceError("来源目录参数格式不支持")
    # 注入根时绝不补读宿主真实设置，便于完全隔离验证。
    app = Path(values.get("app") or Path.cwd()).absolute()
    result = {"app": app, "config": Path(values.get("config") or app / "config").absolute(),
              "export": Path(values.get("export") or app / "download").absolute(),
              "work": Path(values.get("work") or app).absolute(),
              "convert": values.get("convert", {})}
    if not isinstance(result["convert"], dict):
        raise SourceError("本地功能设置格式不支持")
    if validate_work:
        for key in ("app", "config", "export", "work"):
            _safe(result[key], result[key])
    return result


def resolve_roots(roots=None) -> dict:
    """给校对服务共用的只读根解析；注入时不读取宿主设置。"""
    return _roots(roots)


def _fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _digest(path: Path, root: Path, cancel=None, *, limit=None) -> dict:
    """摘要与解析前后成对核对；大媒体流式读取，不引入新的大小上限。"""
    from . import readers
    path = _safe(path, root)
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise SourceError("来源不是普通业务文件，未读取")
    if limit is not None and before.st_size > limit:
        raise SourceError("来源文件大小超过格式读取安全上限，未返回不完整数据")
    started, digest = time.monotonic(), sha256()
    with path.open("rb") as handle:
        opened = os.fstat(handle.fileno())
        if _fingerprint(opened) != _fingerprint(before):
            raise SourceError("来源在摘要读取前发生变化，请重新读取")
        while True:
            _check(cancel)
            if time.monotonic() - started > readers.MAX_READ_SECONDS:
                raise SourceError("来源摘要校验超过安全时限，未返回不完整数据")
            block = handle.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
        closed = os.fstat(handle.fileno())
        if _fingerprint(closed) != _fingerprint(opened) or closed.st_ctime_ns != opened.st_ctime_ns:
            raise SourceError("来源在摘要读取期间发生变化，请重新读取")
    _safe(path, root)
    after = path.stat()
    if _fingerprint(after) != _fingerprint(before) or after.st_ctime_ns != before.st_ctime_ns:
        raise SourceError("来源在摘要读取期间发生变化，请重新读取")
    return {"path": str(path), "size": before.st_size, "mtime_ns": before.st_mtime_ns,
            "sha256": digest.hexdigest()}


def _stamp(path: Path, root: Path, cancel=None) -> dict:
    from . import readers
    path = _safe(path, root)
    suffix = path.suffix.lower()
    databases = {".db", ".sqlite", ".sqlite3", ".db3"}
    if suffix in databases:
        limit = readers.MAX_DB_BYTES
    elif suffix in {".xlsx", ".xlsm", ".xltx", ".xltm", ".zip", ".tcdoc", ".livp"}:
        limit = readers.MAX_ARCHIVE_BYTES
    else:
        limit = None if suffix in _MEDIA else readers.MAX_FILE_BYTES
    result = _digest(path, root, cancel, limit=limit)
    if suffix in databases:
        for key, ending in (("wal", "-wal"), ("journal", "-journal")):
            sidecar = _safe(Path(str(path) + ending), root)
            result[key] = {"path": str(sidecar), "exists": sidecar.exists()}
            if result[key]["exists"]:
                if key == "journal" and sidecar.stat().st_size:
                    raise SourceError("业务库存在未完成的事务日志，请等待原功能保存完成后重新读取")
                result[key].update(_digest(sidecar, root, cancel, limit=readers.MAX_DB_BYTES))
    return result


def _attribute_stamp(path, root, cancel=None):
    """File-property references do not read or hash multi-gigabyte media bodies."""
    _check(cancel)
    path = _safe(path, root)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SourceError("附件属性来源不是普通单链接文件")
    return {"path": str(path), "size": info.st_size, "mtime_ns": info.st_mtime_ns,
            "ctime_ns": info.st_ctime_ns, "inode": info.st_ino, "device": info.st_dev,
            "properties_only": True}


def _scan(root, depth, accept: Callable[[Path, tuple], bool], *, cancel=None, work=False,
          first_only=False, probe=None):
    """固定层级扫描；work 仅展开日期业务树，其余目录不展开。"""
    if first_only and probe is None:
        probe = _DiscoveryBudget(cancel)
    root = Path(root).absolute()
    _safe(root, root)
    if not root.exists():
        return []
    if not root.is_dir():
        raise SourceError("来源位置不是目录")
    pending, found, visited = [(root, 0)], [], 0
    while pending:
        _check(cancel)
        if probe is not None:
            probe.check()
        folder, level = pending.pop()
        try:
            entries = []
            with os.scandir(_safe(folder, root)) as handle:
                if first_only:
                    entries = handle
                else:
                    for entry in handle:
                        _check(cancel)
                        visited += 1
                        if visited > _MAX_ENTRIES:
                            raise SourceError(f"来源超过 {_MAX_ENTRIES} 个目录项上限，未返回不完整数据；请在原功能缩小归档范围")
                        entries.append(entry)
                    entries.sort(key=lambda entry: entry.name.casefold())
                for item in entries:
                    _check(cancel)
                    if probe is not None:
                        probe.check(entry=True)
                    path = Path(item.path)
                    if item.name.startswith((".", "~$")) or _SECRET_NAME.search(item.name):
                        continue
                    if _linked(path):
                        raise SourceError("来源目录含链接，未展开读取")
                    rel = path.relative_to(root).parts
                    if item.is_file(follow_symlinks=False):
                        if accept(path, rel):
                            if path.lstat().st_nlink != 1:
                                raise SourceError("来源文件包含硬链接，未读取")
                            if first_only and item.stat(follow_symlinks=False).st_size == 0:
                                continue
                            found.append(path)
                            if first_only:
                                return found
                            if len(found) > _MAX_FILES:
                                raise SourceError(f"来源超过 {_MAX_FILES} 个业务文件上限，未返回不完整数据")
                    elif item.is_dir(follow_symlinks=False) and level < depth:
                        if item.name.casefold() in _BLOCKED_DIRS:
                            continue
                        if work and level == 0 and not _DATE_DIR.match(item.name):
                            continue
                        pending.append((path, level + 1))
        except InterruptedError:
            raise
        except OSError:
            raise SourceError("业务目录不可读取，请检查访问权限或文件占用") from None
    return sorted(found, key=lambda path: str(path).casefold(), reverse=True)


def _files(root, depth, accept, cancel, group="", *, work=False, first_only=False, probe=None):
    return [_Input(path, Path(root), group=group)
            for path in _scan(root, depth, accept, cancel=cancel, work=work,
                              first_only=first_only, probe=probe)]


def _prefer(files, identity=None):
    """同一业务文件的多格式表示只选首选；不吞掉独立 sheet。"""
    rank = {".json": 0, ".html": 1, ".md": 2, ".xlsx": 3,
            ".docx": 4, ".pdf": 5, ".txt": 6}
    selected = {}
    for item in files:
        key = identity(item) if identity else str(item.path.with_suffix(""))
        if key not in selected or rank.get(item.path.suffix.lower(), 9) < rank.get(selected[key].path.suffix.lower(), 9):
            selected[key] = item
    return list(selected.values())


def _collected_exports(root, cancel=None, progress=None, *, first_only=False, probe=None,
                       full_tree=False, index_only=False):
    """读取采集导出；显式文件来源另含原始参数、评论和业务子目录。"""
    from toolbox.platform_names import DIRECTORY_PLATFORM_NAMES

    if first_only and probe is None:
        probe = _DiscoveryBudget(cancel)
    root = Path(root).absolute()
    started = time.monotonic()

    def check_scan():
        _check(cancel)
        if probe is not None:
            probe.check()
        if time.monotonic() - started > _MAX_SCAN_SECONDS:
            raise SourceError("采集结果扫描超过时限，未返回不完整数据；请在原功能缩小归档范围后重读来源")

    check_scan()
    _safe(root, root)
    if not root.exists():
        return []
    if not root.is_dir():
        raise SourceError("来源位置不是目录")
    legacy = {name.casefold() for name in (*DIRECTORY_PLATFORM_NAMES, *_PLATFORM_TABLES, "unknown")}
    rank = {".json": 0, ".md": 1, ".xlsx": 2}
    if full_tree:
        rank = {suffix: order for order, suffix in enumerate(_EXPORT_SUFFIXES)}
    pending, selected, scanned, directories = [root], {}, 0, 0
    index_bytes = 0

    def notify_scan():
        _notify(progress, f"扫描采集结果：已检查 {scanned} 项，选中 {len(selected)} 个数据文件", scanned)

    notify_scan()
    while pending:
        check_scan()
        folder = pending.pop()
        try:
            with os.scandir(_safe(folder, root)) as handle:
                for item in handle:
                    check_scan()
                    if probe is not None:
                        probe.check(entry=True)
                    scanned += 1
                    if scanned % 256 == 0:
                        notify_scan()
                    name = item.name.casefold()
                    if name.startswith((".", "~$", "_")) or _SECRET_NAME.search(name) or name in _BLOCKED_DIRS:
                        continue
                    if full_tree and _EXPORT_TEMP_NAME.fullmatch(name):
                        continue
                    path = Path(item.path)
                    # 旧中文目录是媒体目录；仅展开根层的新数据目录及旧英文平台目录。
                    data_dir = folder == root and (
                        (name.endswith("_文件") and bool(name[:-3])) or name in legacy)
                    if full_tree and folder != root:
                        if item.is_symlink():
                            raise SourceError("来源目录含链接，未展开读取")
                        data_dir = item.is_dir(follow_symlinks=False)
                    data_file = (path.suffix.lower() in rank
                                 and (full_tree or not re.search(r"_(?:raw|comments)(?:_\d+)*$", path.stem, re.I)))
                    if not data_dir and not data_file:
                        continue
                    # 父目录已在打开前核验；候选拒绝链接，实际读取仍逐文件 _safe。
                    if path.parent != folder:
                        raise SourceError("来源文件越出已配置业务目录，未读取")
                    if _linked(path):
                        raise SourceError("来源目录含链接，未展开读取")
                    if data_dir and item.is_dir(follow_symlinks=False):
                        if full_tree and len(path.relative_to(root).parts) > 8:
                            raise SourceError("采集结果业务子目录超过 8 层上限，未返回不完整数据")
                        directories += 1
                        if directories > _MAX_ENTRIES:
                            raise SourceError(f"采集结果超过 {_MAX_ENTRIES} 个业务子目录上限，未返回不完整数据")
                        pending.append(path)
                    elif data_file and item.is_file(follow_symlinks=False):
                        if path.lstat().st_nlink != 1:
                            raise SourceError("来源文件包含硬链接，未读取")
                        if first_only:
                            if item.stat(follow_symlinks=False).st_size > 0:
                                return [_Input(path, root)]
                            continue
                        key = str(path.with_suffix("")).casefold()
                        previous = selected.get(key)
                        if previous is None or rank[path.suffix.lower()] < rank[previous.path.suffix.lower()]:
                            if previous is None and index_only:
                                # Only names and small descriptors are indexed, never record bodies.
                                index_bytes += 512 + 4 * len(key.encode("utf-8"))
                                if index_bytes > _MAX_EXPORT_INDEX_BYTES:
                                    raise SourceError("导出目录索引超过资源上限，未返回不完整目录；可选择具体导出文件读取")
                            group = _export_group(path, root) if full_tree else ""
                            selected[key] = _Input(path, root, group=group)
                        if not index_only and len(selected) > _MAX_FILES:
                            raise SourceError(f"来源超过 {_MAX_FILES} 个业务文件上限，未返回不完整数据")
            check_scan()
        except InterruptedError:
            raise
        except OSError:
            raise SourceError("业务目录不可读取，请检查访问权限或文件占用") from None
    result = sorted(selected.values(), key=lambda item: str(item.path).casefold(), reverse=True)
    check_scan()
    notify_scan()
    return result


def _export_group(path, root):
    related = re.search(r"_(raw|comments)(?:_\d+)*$", path.stem, re.I)
    role = ({"raw": "原始参数", "comments": "评论记录"}.get(
        related.group(1).casefold()) if related else "作品记录")
    return " / ".join((*(path.relative_to(root).parts[:-1] or ("根目录导出",)), role))


def _export_batch_id(group, index):
    key = json.dumps([group, index], ensure_ascii=False, separators=(",", ":"))
    return "collected_exports/batch/" + sha256(key.encode("utf-8")).hexdigest()[:20]


def _export_selection(batch):
    value = {key: batch[key] for key in ("group", "index", "files")}
    if "total_file_count" in batch:
        value["total_file_count"] = batch["total_file_count"]
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":")).encode("utf-8")).hexdigest()


def _export_batches(root, cancel, progress, *, reference=False, sample_limit=_REFERENCE_DEFAULT, sample_offset=0):
    """Index all eligible filenames; record parsing remains bounded to one explicit batch."""
    inputs = _collected_exports(root, cancel, progress, full_tree=True, index_only=True)
    groups = {}
    for item in inputs:
        _check(cancel)
        groups.setdefault(item.group, []).append((item.path.relative_to(root).as_posix(), item.path.stat().st_size))
    result = []
    for group, files in groups.items():
        if reference:
            files.sort(key=lambda value: value[0].casefold())
            names = [name for name, _size in files[:min(_EXPORT_BATCH_FILES, sample_offset + sample_limit + 1)]]
            batch = {"group": group, "index": 1, "files": names, "total_file_count": len(files)}
            batch["selection"] = _export_selection(batch)
            data = _dataset("collected_exports", group + " / 参考样本", status="deferred",
                            message=f"每类业务记录合计 {sample_limit} 条完整参考；跨文件共用数量，用于配置和测试对应")
            data.update(id=_export_batch_id(group, 1), batch=batch, file_count=len(names), total_file_count=len(files),
                        reference_only=True, navigation_path=group.split(" / "), display_name=f"参考样本（最多 {sample_limit} 条）")
            result.append(data)
            continue
        chunks, chunk, size = [], [], 0
        for name, file_size in files:
            _check(cancel)
            if chunk and (len(chunk) >= _EXPORT_BATCH_FILES or size + file_size > _MAX_EXPORT_BATCH_BYTES):
                chunks.append(chunk)
                chunk, size = [], 0
            chunk.append(name)
            size += file_size
        if chunk:
            chunks.append(chunk)
        for index, chunk in enumerate(chunks, 1):
            _check(cancel)
            batch = {"group": group, "index": index, "files": chunk}
            batch["selection"] = _export_selection(batch)
            name = f"第 {index} / {len(chunks)} 批"
            data = _dataset("collected_exports", group + " / " + name, status="deferred",
                            message="选择本批后读取标准记录；其它批次尚未载入")
            data.update(id=_export_batch_id(group, index), batch=batch, file_count=len(batch["files"]),
                        navigation_path=group.split(" / "), display_name=name)
            result.append(data)
    return result


def _export_batch_inputs(root, batch, cancel):
    from toolbox.platform_names import DIRECTORY_PLATFORM_NAMES
    if (not isinstance(batch, dict) or set(batch) not in (
            {"group", "index", "files", "selection"},
            {"group", "index", "files", "selection", "total_file_count"})
            or not isinstance(batch["group"], str) or len(batch["group"]) > 4096
            or type(batch["index"]) is not int or not 1 <= batch["index"] <= 1000000
            or not isinstance(batch["files"], list) or not 1 <= len(batch["files"]) <= _EXPORT_BATCH_FILES
            or any(not isinstance(name, str) or not name or len(name) > 4096 for name in batch["files"])):
        raise SourceError("数据批次无效，请重读来源目录后重新选择")
    if "total_file_count" in batch and (type(batch["total_file_count"]) is not int
            or not len(batch["files"]) <= batch["total_file_count"] <= _MAX_FILES):
        raise SourceError("参考候选总数无效，请重读来源目录后重新选择")
    if batch["selection"] != _export_selection(batch):
        raise SourceError("数据批次内容已变化，请重读来源目录后重新选择")
    legacy = {name.casefold() for name in (*DIRECTORY_PLATFORM_NAMES, *_PLATFORM_TABLES, "unknown")}
    inputs, seen = [], set()
    for name in batch["files"]:
        _check(cancel)
        relative = Path(name)
        parts = relative.parts
        if (not parts or relative.is_absolute() or relative.as_posix() != name or len(parts) > 9
                or any(part.startswith((".", "~$", "_")) or ":" in part
                       or part.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL",
                           *(f"COM{index}" for index in range(1, 10)),
                           *(f"LPT{index}" for index in range(1, 10))}
                       or part.casefold() in _BLOCKED_DIRS
                       or _SECRET_NAME.search(part) for part in parts)
                or _EXPORT_TEMP_NAME.fullmatch(parts[-1])
                or relative.suffix.lower() not in _EXPORT_SUFFIXES
                or len(parts) > 1 and not (parts[0].casefold() in legacy
                    or parts[0].casefold().endswith("_文件") and bool(parts[0][:-3]))):
            raise SourceError("数据批次超出业务导出范围，未读取")
        path = _safe(root / relative, root)
        key = relative.with_suffix("").as_posix().casefold()
        if key in seen or _export_group(path, root) != batch["group"]:
            raise SourceError("数据批次包含重复或其它分组文件，请重读来源目录")
        seen.add(key)
        if not path.is_file() or path.lstat().st_nlink != 1:
            raise SourceError("所选批次文件已变化或包含硬链接，请重读来源目录")
        inputs.append(_Input(path, root, group=batch["group"]))
    if "total_file_count" in batch:
        return _ReferenceInputs(inputs, total=batch["total_file_count"],
                                unread_groups=(batch["group"],) if batch["total_file_count"] > len(inputs) else ())
    return inputs


def _history(files, latest):
    history_parents = {item.path.parent for item in files if item.path.name not in latest}
    return [item for item in files if item.path.name not in latest or item.path.parent not in history_parents]


def _db(r, name, tables, group=""):
    return _Input(r["config"] / name, r["config"], group=group, tables=tuple(tables))


def _category(export, key):
    # 注入的导出根与业务端采用相同的旧目录优先规则，校对不初始化目录。
    from toolbox.config_manager import export_category_path
    try:
        return export_category_path(key, export)
    except (ValueError, OSError):
        raise SourceError("来源目录不可用或含链接，未读取") from None


def _recording_roots(r):
    result = [(_category(r["export"], "live_record"), 4)]
    state = _settings(r["config"] / "live_record.json", r["config"])
    platforms = state.get("platforms", {})
    if not isinstance(platforms, dict):
        raise SourceError("录制目录设置格式不支持")
    for saved in platforms.values():
        if not isinstance(saved, dict):
            raise SourceError("录制平台设置格式不支持")
        settings = saved.get("settings") or {}
        if not isinstance(settings, dict):
            raise SourceError("录制平台设置格式不支持")
        custom = settings.get("outdir")
        if custom:
            result.append((Path(str(custom)).absolute(), 2))
    return list(dict.fromkeys(result))


def _plan(sid, r, cancel, progress=None, *, probe=None):
    """返回主数据、回退表示；未知目录不作为自动发现来源。"""
    export, config, convert = r["export"], r["config"], r["convert"]
    def category(key):
        return _category(export, key)

    ext = lambda values: lambda p, parts: p.suffix.lower() in values

    def find_files(root, depth, accept, cancel, group="", *, work=False):
        if probe is not None and sid not in _ATTACHMENT_ONLY:
            original = accept
            accept = lambda path, parts: (path.suffix.lower() not in _MEDIA | _IMAGES
                                          and original(path, parts))
        return _files(root, depth, accept, cancel, group, work=work,
                      first_only=probe is not None, probe=probe)

    if sid == "collected":
        root = export / "已获取数据"
        def fallback():
            return _collected_exports(root, cancel, progress, first_only=probe is not None, probe=probe)
        return [_db(r, "collected.db", ("videos",), "作品主记录")], fallback
    if sid == "collected_exports":
        return _collected_exports(export / "已获取数据", cancel, progress,
                                  first_only=probe is not None, probe=probe, full_tree=True), []
    if sid == "increment":
        item = _db(r, "increment.db", _PLATFORM_TABLES, "平台增量归档")
        item.allow_missing_tables = True  # 平台表按首次写入动态建立，始终只读取固定白名单。
        return [item], []
    if sid == "video_comments":
        root = category("video_comments")
        def comments(path, _parts):
            return (path.suffix.lower() in {".json", ".txt"}
                    and re.fullmatch(r"(?:comments|.+_comments)(?:_\d+)*", path.stem, re.I) is not None)
        files = find_files(root, 2, comments, cancel)
        if probe is None or not files:
            files += find_files(export / "已获取数据", 7, comments, cancel)
        return _prefer(files), []
    if sid == "video_danmaku":
        return find_files(category("video_danmaku"), 4, ext({".xml", ".json", ".jsonl", ".ass", ".csv", ".txt"}), cancel), []
    if sid == "netease_fans":
        files = find_files(category("netease_fans"), 2, lambda p, _: p.suffix.lower() == ".json"
                           and (p.name == "latest.json" or p.name.startswith("乐迷团统计_")), cancel)
        return _history(files, {"latest.json"}), []
    if sid == "chat_history":
        root = category("chat_export")
        files = find_files(root, 4, lambda p, _: p.name == "chat_export.db" or
                           p.suffix.lower() in {".json", ".csv", ".txt", ".pdf"}, cancel)
        for item in files:
            if item.path.name == "chat_export.db":
                item.tables = ("conversations", "messages")
        return files, []
    if sid == "webwiki_metrics":
        root = category("webwiki_monitor")
        return [_Input(root / "访问统计.db", root, tables=("snapshots",))], []
    if sid == "wechat":
        root = Path(str(convert["wechat_custom_dir"])) if convert.get("wechat_use_custom_dir") and convert.get("wechat_custom_dir") else category("wechat")
        if probe is not None:
            return ([_db(r, "wechat_library.db", ("accounts", "articles"), "文章资料库")],
                    lambda: find_files(root, 2, ext({".html", ".md", ".docx", ".pdf"}), cancel, "文章正文"))
        bodies = find_files(root, 2, ext({".html", ".md", ".docx", ".pdf"}), cancel, "文章正文")
        return [_db(r, "wechat_library.db", ("accounts", "articles"), "文章资料库")] + _prefer(bodies), []
    if sid in {"bili_resources", "douyin_emoji"}:
        root = category("bili_resource" if sid == "bili_resources" else "douyin_emoji")
        return find_files(root, 4 if sid == "bili_resources" else 1, ext(_MEDIA | _IMAGES), cancel, "附件属性"), []
    if sid in {"tracker_metrics", "tracker_lives", "music_tracker"}:
        music = sid == "music_tracker"
        root = category("music_tracker" if music else "tracker")
        database = root / "账号历史.db"
        if database.is_file():
            tables = ("live_records",) if sid == "tracker_lives" else ("records", "record_extra")
            return [_Input(database, root, group="账号历史", tables=tables,
                           allow_missing_tables=sid != "tracker_lives")], []
        # Legacy XLSX remains a read-only fallback until the account history DB
        # has been created by the explicit migration.
        main = find_files(root, 0, ext({".xlsx"}), cancel)
        legacy_root = r["app"] / "src" / ("music_account" if music else "tracker") / "data"
        if probe is not None:
            return main, lambda: find_files(legacy_root, 0, ext({".xlsx"}), cancel)
        fallback = find_files(legacy_root, 0, ext({".xlsx"}), cancel)
        names = {item.path.name.casefold() for item in main}
        for item in main + fallback:
            item.context = {"账号归档名称": item.path.stem}
        return main + [item for item in fallback if item.path.name.casefold() not in names], []
    if sid == "douyin_index":
        root = category("douyin_index")
        files = find_files(root, 1, lambda p, _: p.name == "latest.json" or
                       (p.name.startswith("抖音指数_") and p.suffix.lower() == ".json"), cancel)
        return _history(files, {"latest.json"}), []
    if sid == "weibo_chaohua":
        main = [_db(r, "weibo_chaohua.db", ("topics", "runs", "posts", "post_metrics", "topic_snapshots"))]
        return main, lambda: find_files(category("weibo_chaohua"), 1, ext({".xlsx"}), cancel)
    if sid == "tcdoc_history":
        root = export / "腾讯文档数据"
        specifications = (
            ("tables.db", "表格同步", ("sheets", "rows", "changes", "doc_meta", "images")),
            ("pages.db", "正文存档", ("pages", "page_changes", "page_assets", "archive_meta")),
            ("revisions.db", "修订记录", ("revision_rows", "revision_meta")),
            ("members.db", "成员名单", ("members", "member_meta")),
        )
        inputs = [_Input(root / filename, root, group=group, tables=tables, allow_missing_tables=True)
                  for filename, group, tables in specifications]
        if probe is not None:
            return inputs, lambda: find_files(root / "采集版本", 1, ext({".tcdoc"}), cancel, "采集版本")
        inputs += find_files(root / "采集版本", 1, ext({".tcdoc"}), cancel, "采集版本")
        return inputs, []
    if sid in {"fan_groups", "qq_groups"}:
        root = category("fan_groups")
        if sid == "qq_groups":
            root = root / "QQ群"
            primary = [_Input(root / "qq_groups.db", root, tables=("group_snapshot",))]
            def fallback():
                files = find_files(root, 1, lambda p, _: p.name == "最新.json" or
                               (p.name.startswith("快照_") and p.suffix.lower() == ".json"), cancel)
                return _history(files, {"最新.json"})
            return primary, fallback
        database = root / "fan_groups.db"
        if database.is_file():
            excel_fallback = lambda: find_files(
                root, 2, lambda p, parts: "QQ群" not in parts and p.suffix.lower() == ".xlsx",
                cancel)
            return ([_Input(database, root, group="平台粉丝群",
                            tables=("snapshots", "groups"))], excel_fallback)
        files = find_files(root, 2, lambda p, parts: "QQ群" not in parts and
                       (p.name == "最新.json" or (p.name.startswith("快照_") and p.suffix.lower() == ".json")), cancel)
        if probe is not None:
            return files, lambda: find_files(root, 2, lambda p, parts: "QQ群" not in parts and p.suffix.lower() == ".xlsx", cancel)
        return _history(files, {"最新.json"}), find_files(root, 2, lambda p, parts: "QQ群" not in parts and p.suffix.lower() == ".xlsx", cancel)
    if sid in _COMMERCE:
        key = {"tickets": "tickets", "shop_taobao": "taobao_shop", "shop_douyin": "douyin_shop",
               "shop_bili": "bili_shop", "shop_xianyu": "xianyu_shop"}[sid]
        root = category(key)
        filename = "event.json" if sid == "tickets" else "item.json"
        def detail(p, parts):
            if sid in {"shop_douyin", "shop_bili"}:
                return p.suffix.lower() == ".json" and (p.name.startswith("商品信息_") or
                       (sid == "shop_bili" and p.name == "小店信息.json"))
            return p.name == filename
        files = find_files(root, 3, detail, cancel)
        if probe is not None:
            if files:
                return files, []
            latest = [_Input(root / "_latest.json", root)] if sid in {"tickets", "shop_taobao"} else []
            return latest, lambda: (find_files(root, 3, ext({".xlsx"}), cancel, "导出表")
                                    if sid in {"shop_taobao", "shop_douyin", "shop_bili"} else [])
        # 新资料旁车与同一归档目录的旧旁车是同一项；优先新位置。
        files.sort(key=lambda item: (item.path.parent.name == "资料", str(item.path)), reverse=True)
        unique, seen = [], set()
        for item in files:
            home = item.path.parent.parent if item.path.parent.name == "资料" else item.path.parent
            key = (str(home), "店铺" if item.path.name == "小店信息.json" else "详情")
            if key not in seen:
                seen.add(key)
                item.group = key[1]
                unique.append(item)
        latest = root / "_latest.json"
        if latest.is_file() and sid in {"tickets", "shop_taobao"}:
            unique.append(_Input(latest, root, "详情", supplement=True))
        # 列表导出可能是关闭自动保存后唯一的成果，不能被其它批次的 JSON 遮住。
        exports = find_files(root, 3, ext({".xlsx"}), cancel, "导出表") if sid in {"shop_taobao", "shop_douyin", "shop_bili"} else []
        return unique + exports, []
    if sid == "music_info":
        root = category("music_info")
        main = find_files(root, 2, lambda p, parts: len(parts) == 3 and parts[1] == "translated"
                      and p.name.endswith("_full.json"), cancel)
        if probe is not None and main:
            return main, []
        batches = {item.path.relative_to(root).parts[0] for item in main}
        fallback = find_files(root, 2, lambda p, parts: len(parts) == 3 and parts[0] not in batches and
                          ((parts[1] == "raw" and p.name == "full_raw.json") or
                           (parts[1] == "translated" and p.suffix.lower() in {".xlsx", ".md"})), cancel)
        by_batch = {}
        for item in fallback:
            batch = item.path.relative_to(root).parts[0]
            by_batch.setdefault(batch, []).append(item)
        for items in by_batch.values():
            raw = [item for item in items if item.path.name == "full_raw.json"]
            main.extend(raw or _prefer(items))
        return main, []
    if sid == "music_files":
        custom = convert.get("music_download_custom_dir")
        root = Path(str(custom)) if convert.get("music_download_use_custom") and custom else category("music")
        return find_files(root, 3, ext(_MEDIA | _IMAGES), cancel, "歌曲附件属性"), []
    if sid == "music_tag_history":
        return [_db(r, "music_tag_history.db", ("tag_history",))], []
    if sid == "music_playlist":
        return find_files(category("music_info") / "歌曲合集", 0, lambda p, _: p.suffix.lower() == ".json"
                      and p.name.startswith(("result_", "preview_", "journal_")), cancel), []
    if sid == "recording_files":
        return find_files(r["work"], 3, ext(_MEDIA | _IMAGES | {".xml"}), cancel, "录播附件属性", work=True), []
    if sid == "live_record":
        files = []
        default = (category("live_record"), 4)

        def recording_roots():
            if probe is not None:
                yield default
            for item in _recording_roots(r):
                if probe is None or item != default:
                    yield item
        for root, depth in recording_roots():
            events = root / "记录数据" if (root, depth) == default else root.parent / "记录数据"
            if probe is not None:
                saved_events = find_files(events, 0, lambda p, _: p.name.endswith("_录制事件.csv"), cancel, "录制事件")
                if saved_events:
                    return saved_events, []
            files += find_files(root, depth, ext(_MEDIA | _IMAGES | {".xml", ".jsonl", ".ass"}), cancel)
            if probe is not None:
                if files:
                    return files, []
                continue
            files += find_files(events, 0, lambda p, _: p.name.endswith("_录制事件.csv"), cancel, "录制事件")
        return files, []
    if sid in {"bili_danmaku", "douyin_danmaku"}:
        root = category("danmaku_bili" if sid == "bili_danmaku" else "danmaku")
        suffixes = {".xml", ".jsonl", ".ass", ".csv", ".txt"}
        files = find_files(root, 2, ext(suffixes), cancel)
        live_root = category("live_record") / ("B站直播" if sid == "bili_danmaku" else "抖音直播")
        files += find_files(
            live_root, 3,
            lambda p, parts: p.suffix.lower() in suffixes and "弹幕" in parts[:-1],
            cancel)
        return files, []
    if sid in {"subtitles", "lyrics", "video_segments"}:
        def accepted(p, parts):
            suffix = p.suffix.lower()
            if sid == "video_segments":
                return (suffix in {".csv", ".edl", ".ffmeta", ".ffmetadata"} and "片段" in p.stem) or p.name.endswith(".chapters.txt")
            if sid == "lyrics":
                return suffix in _LYRICS or (suffix == ".txt" and "歌词" in p.stem)
            paired = suffix == ".txt" and any(p.with_suffix(other).is_file() for other in _SUBTITLES | _MEDIA)
            return suffix in _SUBTITLES or paired or (suffix == ".json" and ("字幕" in p.stem or p.stem.endswith(".bcc")))
        files = find_files(r["work"], 3, accepted, cancel, work=True)
        if probe is not None and files:
            return files, []
        if sid == "subtitles":
            files += find_files(category("subtitle"), 1, lambda p, _: p.suffix.lower() in _SUBTITLES | {".json", ".txt"}, cancel)
        # 视频操作的已存片段清单默认落在工作根；只看匹配后缀，不展开其他根目录。
        if sid == "video_segments":
            files += find_files(r["work"], 0, accepted, cancel)
        return files, []
    if sid == "livestream_summary":
        # 现行桌面常规保存显式使用统一导出目录，不用遗留 output_dir 代替。
        root = category("livestream_summary")
        files = find_files(root, 1, ext({".txt", ".md", ".docx"}), cancel)
        if probe is not None and files:
            return files, []
        files += find_files(r["work"], 3, lambda p, _: p.suffix.lower() in {".txt", ".md", ".docx"}
                        and ("总结" in p.stem or "直播内容" in p.stem), cancel, work=True)
        return _prefer(files), []
    if sid == "cover_maker":
        return find_files(category("cover_output"), 0, ext(_IMAGES), cancel, "导出封面"), []
    if sid == "image_crop":
        files = find_files(category("image_crop"), 2, ext(_IMAGES), cancel)
        files += find_files(r["work"], 3, lambda p, _: p.suffix.lower() in _IMAGES
                        and "_cropped" in p.stem, cancel, work=True)
        return files, []
    if sid in {"certificate_maker", "image_sorter"}:
        if sid == "certificate_maker" and probe is not None:
            return [_Input(config / "certificate_history.json", config, "证书历史")], []
        values = _settings(config / "config.json", config)
        settings = values.get(sid, {})
        if not isinstance(settings, dict):
            raise SourceError("业务目录设置格式不支持")
        if sid == "image_sorter":
            work = settings.get("work_dir")
            if not work:
                return [], []
            return find_files(Path(str(work)), 2, ext(_MEDIA | _IMAGES), cancel, "已分类媒体属性"), []
        root = Path(str(settings["out_dir"])) if settings.get("out_dir") else category("certificate")
        files = [_Input(config / "certificate_history.json", config, "证书历史")]
        artifacts = find_files(root, 1, ext(_IMAGES | {".pdf", ".zip"}), cancel, "导出证书")
        for item in artifacts:
            item.metadata_only = item.path.suffix.lower() == ".zip"
        return files + artifacts, []
    return [], []


def _table(dataset):
    for evidence in dataset.get("evidence") or []:
        if isinstance(evidence, dict) and evidence.get("table"):
            return str(evidence["table"])
    key = str(dataset.get("key") or dataset.get("name") or "")
    return re.split(r"[:/#]", key)[-1]


def _tracker_parameters(parsed, cancel):
    """Reattach schema-2 typed parameters from the same bounded DB snapshot.

    Older schema-1/legacy databases may have no extension table. Unknown types,
    duplicate/orphan fields and protected decoded content fail the whole read.
    The storage owner is deliberately not imported (it may migrate on load).
    """
    failed = {"error", "unsupported", "missing_dependency"}
    if any(item.get("status") in failed for item in parsed):
        return parsed
    records = next((item for item in parsed if _table(item) == "records"), None)
    if records is None:
        raise SourceError("账号历史缺少指标主表，未返回不完整参数")
    extra = next((item for item in parsed if _table(item) == "record_extra"), None)
    if not extra or not extra.get("rows"):
        return [records]
    by_id = {}
    for row in records.get("rows") or []:
        _check(cancel)
        identifier = row.get("id")
        if type(identifier) is not int or identifier in by_id:
            raise SourceError("账号历史记录编号无效，未返回不完整参数")
        by_id[identifier] = row
    seen = set()
    for row in extra["rows"]:
        _check(cancel)
        identifier, name = row.get("record_id"), row.get("field")
        kind, text = row.get("value_type"), row.get("value_text")
        if (type(identifier) is not int or identifier not in by_id or not isinstance(name, str)
                or not name or len(name) > 80 or (identifier, name) in seen
                or name in {"_source_context", "_source_evidence", "_decoded"}
                or name in by_id[identifier] or not isinstance(text, str) or len(text) > 2 * 1024 * 1024):
            raise SourceError("账号历史扩展参数无效，未返回不完整记录")
        seen.add((identifier, name))
        try:
            if kind == "s":
                value = text
            elif kind == "j":
                value = _strict_json_loads(text)
            elif kind == "b" and text in {"0", "1"}:
                value = text == "1"
            elif kind == "i" and len(text) <= 40:
                value = int(text)
            elif kind == "f" and len(text) <= 128:
                value = float(text)
            else:
                raise ValueError
        except (ValueError, TypeError, RecursionError, OverflowError):
            raise SourceError("账号历史扩展参数类型或内容损坏，未返回不完整记录") from None
        _decoded_tree({name: value})
        by_id[identifier][name] = value
    return [records]


def _logical_key(sid, dataset, item):
    key = str(dataset.get("key") or dataset.get("name") or "记录")
    if item.tables is not None:
        table = _table(dataset)
        return item.group + " / " + table if sid == "tcdoc_history" else table
    if "#" in key:
        key = key.split("#", 1)[1]
    if key in {item.path.name, item.path.stem, str(item.path)}:
        key = "记录"
    key = key.removeprefix("json:").removeprefix("sheet:").removeprefix("$").strip("./") or "记录"
    if sid in _COMMERCE and key in {"data", "products", "events", "记录", "records", "root"}:
        key = "记录"
    if sid == "music_info":
        key = {"歌曲列表": "歌曲", "songs": "歌曲", "专辑列表": "专辑", "albums": "专辑",
               "记录": "导出批次"}.get(key, key)
    if sid in {"fan_groups", "qq_groups"} and item.tables is None:
        key = {"groups": "群记录", "记录": "快照批次"}.get(key, key)
    if sid == "douyin_index" and key == "记录":
        key = "指数报告"
    if sid == "tcdoc_history" and item.path.suffix.lower() == ".tcdoc":
        name = str(dataset.get("name") or key)
        key = name + (" [" + key + "]" if name != key else "")
    return " / ".join(part for part in (item.group, key) if part)


def _context(sid, parsed, *, group=""):
    """把单项档案的父记录身份带给其 SKU/票档等子记录集。"""
    if sid not in _COMMERCE | {"douyin_index", "fan_groups", "qq_groups", "music_info"}:
        return {}
    root = next((dataset for dataset in parsed if isinstance(dataset, dict) and
                 dataset.get("key") == "json:/" and len(dataset.get("rows") or []) == 1), None)
    if root is None or not isinstance(root["rows"][0], dict):
        return {}
    row = _unpack(root["rows"][0])
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    author = row.get("author") if isinstance(row.get("author"), dict) else {}
    values = {"父记录ID": next((row.get(key) for key in ("演出ID", "商品ID", "event_id", "product_id", "item_id", "owner_id") if row.get(key) not in (None, "")), None),
              "父记录标题": row.get("标题") or row.get("title") or author.get("user_name"),
              "来源平台": row.get("平台") or row.get("platform") or meta.get("platform"),
              "快照时间": row.get("fetched_at") or row.get("采集时间") or meta.get("fetched_at"),
              "达人ID": meta.get("uid")}
    if sid == "shop_bili" and group == "店铺":
        shop = row.get("shop") if isinstance(row.get("shop"), dict) else row
        values.update({"父记录ID": shop.get("mid"), "父记录标题": shop.get("name"),
                       "店铺ID": shop.get("mid"), "店铺名称": shop.get("name"),
                       "快照时间": shop.get("parsed_at")})
    return {key: value for key, value in values.items() if value not in (None, "")}


def _decoded_tree(value):
    from .readers import _protected_field

    stack, count = [(value, 0)], 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if depth > 32 or count > 2000000:
            raise SourceError("业务 JSON 嵌套或字段数量超过安全上限")
        if isinstance(node, dict):
            for key, child in node.items():
                if _protected_field(key, child):
                    raise SourceError("业务记录包含受保护认证字段，未载入校对数据")
                stack.append((child, depth + 1))
        elif isinstance(node, list):
            stack.extend((child, depth + 1) for child in node)
        elif isinstance(node, float) and not math.isfinite(node):
            raise SourceError("业务 JSON 字段包含非有限数值，未载入校对数据")


def _strict_json_loads(value):
    def pairs(items):
        result = {}
        for key, cell in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = cell
        return result

    def constant(_value):
        raise ValueError("nonstandard JSON number")

    return json.loads(value, object_pairs_hook=pairs, parse_constant=constant)


def _unpack(row, *, strict=False, extra_json=()):
    row = dict(row)
    base = ("data", "raw_json", "payload", "item", "shop")
    for key in (*base, *extra_json):
        value = row.get(key)
        if isinstance(value, str) and (value.lstrip().startswith(("{", "[")) or
                                      (strict and key in {"data", "raw_json", "payload", *extra_json} and value.strip())):
            try:
                value = _strict_json_loads(value)
            except (ValueError, TypeError, RecursionError):
                raise SourceError("业务库中的 JSON 字段损坏，未伪装为完整记录") from None
            _decoded_tree(value)
        if isinstance(value, (dict, list)):
            # 保留原始 data/raw_json 字段；便捷字段不覆盖同名数据库列。
            row.setdefault("_decoded", {})[key] = value
        if isinstance(value, dict) and key in {*base, "data_json"}:
            for name, cell in value.items():
                row.setdefault(name, cell)
    return row


def _identity(sid, row, logical, item):
    def first(*keys):
        return next((str(row[key]) for key in keys if row.get(key) not in (None, "")), "")
    scope = logical
    if sid in {"collected", "increment"}:
        identity = first("dedup_key") or "|".join((first("platform", "平台"), first("video_id", "视频ID", "作品ID")))
        if identity.strip("|"):
            return scope, identity
    if sid in _COMMERCE:
        identity = first("演出ID", "商品ID", "product_id", "item_id", "event_id")
        if identity and logical.endswith("记录"):
            return scope, first("平台", "platform"), identity
    if sid == "wechat" and item.tables is not None:
        identity = first("id", "biz")
        if identity:
            return scope, identity
    if sid == "tracker_lives":
        account = first("account", "账号") or str(item.context.get("账号归档名称") or item.path.stem)
        session = first("live_id", "liveId", "session_id", "record_id")
        if session:
            return scope, account, "场次", session
        start = first("start", "start_time", "开播时间")
        if start:
            return (scope, account, "时间段",
                    first("room_id", "房间号", "直播间ID"), start,
                    first("end", "end_time", "结束时间"))
        # 房间号是主播身份，不能作为场次唯一键；无场次时间时保留行级差异。
    # 历史指标/快照不按标题、群号去重，避免抹掉不同采集时刻。
    clean = {key: value for key, value in row.items() if key != "_source_evidence"}
    body = json.dumps(clean, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    return scope, str(item.path.parent), item.path.stem, sha256(body.encode("utf-8")).hexdigest()


def _dataset(sid, key, *, rows=None, status="empty", message="", format="", evidence=None):
    source = _BY_ID[sid]
    return {"id": sid + "/" + sha256(key.encode("utf-8")).hexdigest()[:16],
            "name": key, "source_id": sid, "source_name": source[1],
            "function_path": source[2], "format": format, "status": status,
            "message": message, "rows": rows or [], "evidence": evidence or []}


def _reference_logical(sid, data, item):
    logical = _logical_key(sid, data, item)
    if item.tables is not None or str(data.get("key") or "").startswith("sheet:"):
        # Workbook sheets are independent datasets, even when their default
        # names happen to be Sheet / Sheet1. Never consume their offsets twice.
        return logical
    if sid in _COMMERCE:
        entity = str(data.get("key") or "").removeprefix("json:").strip("/")
        if entity in {"products", "events"}:
            logical = " / ".join(part for part in (item.group, entity) if part)
    # Alternate serialisations share one record budget. Named entities and
    # worksheets (songs/albums, records/live_records, etc.) remain distinct.
    head, separator, tail = logical.rpartition(" / ")
    generic = {"records", "table", "lines", "Sheet", "Sheet1", "表格", "逐行文本", "记录"}
    if (tail if separator else logical) in generic:
        logical = (head + " / " if separator else "") + "记录"
    return logical


def _read(sid, inputs, cancel, progress, *, max_bytes=None, row_limit=None, row_offset=0):
    from . import readers
    groups, seen, unique_files, row_count = {}, {}, set(), 0
    input_bytes = row_bytes = 0
    sample_states = {}
    for number, item in enumerate(inputs, 1):
        _check(cancel)
        path = _safe(item.path, item.root)
        file_key = str(path.resolve()).casefold()
        if file_key in unique_files or not path.exists():
            continue
        unique_files.add(file_key)
        if len(unique_files) > _MAX_FILES:
            raise SourceError(f"来源超过 {_MAX_FILES} 个业务文件上限，未返回不完整数据")
        if not path.is_file():
            raise SourceError("业务来源不是可读取文件")
        if sid == "collected_exports" and path.stat().st_nlink != 1:
            raise SourceError("来源文件包含硬链接，未读取")
        if not item.attributes_only and max_bytes is not None and input_bytes + path.stat().st_size > max_bytes:
            raise SourceError("本批文件内容超过读取上限，请重读目录重新划分批次或选择具体导出文件")
        location = path.relative_to(item.root).as_posix()
        caption = f"{_BY_ID[sid][1]} {number}/{len(inputs)} · {location}"
        _notify(progress, f"核验{caption}", number, len(inputs))
        stamp_reader = _attribute_stamp if item.attributes_only else _stamp
        stamp = stamp_reader(path, item.root, cancel)
        input_bytes += 0 if item.attributes_only else stamp["size"]
        if max_bytes is not None and input_bytes > max_bytes:
            raise SourceError("本批文件在读取前发生变化并超过上限，请重读来源目录")
        _notify(progress, f"读取{caption}", number, len(inputs))

        def reader_progress(message):
            _check(cancel)
            _notify(progress, f"读取{caption} · {message}", number, len(inputs))

        kwargs = {"root": item.root, "cancel": cancel, "progress": reader_progress}
        if row_limit is not None:
            kwargs["sample_rows"] = row_limit
            kwargs["sample_offset"] = row_offset
            def select_window(data):
                key = _reference_logical(sid, data, item)
                state = sample_states.setdefault(key, {"skip": row_offset, "returned": 0, "has_more": False})
                return state["skip"], max(0, row_limit - state["returned"])
            kwargs["_sample_select"] = select_window
        if item.tables is not None:
            kwargs["allowed_tables"] = item.tables
            if item.allow_missing_tables:
                kwargs["allow_missing_tables"] = True
        if item.attributes_only:
            parsed = [{"key": "文件属性", "name": "文件属性", "format": path.suffix[1:].upper() or "FILE",
                       "status": "metadata", "message": "仅提供文件属性参考，未解析或识别附件正文",
                       "rows": [{"文件名": path.name, "相对路径": location, "文件类型": path.suffix.lower(),
                                 "文件大小": stamp["size"], "修改时间戳": stamp["mtime_ns"] / 1_000_000_000}], "evidence": []}]
        elif item.metadata_only:
            parsed = [{"key": "附件属性", "name": "附件属性", "format": "ZIP",
                       "status": "metadata", "message": "仅展示文件属性，未展开或解密证据包",
                       "rows": [{"文件名": path.name, "文件大小": path.stat().st_size}], "evidence": []}]
        else:
            parsed = readers.read_file(path, **kwargs)
        if row_limit is not None and (item.attributes_only or item.metadata_only):
            from .reference_sampling import Sampler
            sampler = Sampler(row_limit, row_offset, select_window)
            for data in parsed:
                window = sampler.window(data["key"], data["name"], data["format"])
                data["rows"] = window.take(data["rows"], lambda: _check(cancel))
                window.attach(data)
        _check(cancel)
        if stamp_reader(path, item.root, cancel) != stamp:
            raise SourceError("来源在读取期间发生变化，请等待原功能保存完成后重新读取")
        if not isinstance(parsed, list):
            raise SourceError("格式读取器未返回有效数据集")
        if sid == "collected_exports" and max_bytes is not None:
            for data in parsed:
                if isinstance(data, dict) and data.get("status") not in {"ready", "empty", "metadata"}:
                    reason = str(data.get("message") or "格式读取器未返回可用记录")
                    raise SourceError(f"所选批次第 {number} 个文件读取失败：{reason}；本批未返回记录，请检查原导出文件后重读")
        if sid in {"tracker_metrics", "music_tracker"} and item.tables is not None:
            parsed = _tracker_parameters(parsed, cancel)
        elif sid == "download_files" and path.name == "账号历史.db":
            metrics = [data for data in parsed if _table(data) in {"records", "record_extra"}]
            if metrics:
                parsed = (_tracker_parameters(metrics, cancel)
                          + [data for data in parsed if _table(data) not in {"records", "record_extra"}])
        context = {**_context(sid, parsed, group=item.group), **item.context}
        if row_limit is not None:
            parent = next((data.get("parent_context") for data in parsed if isinstance(data, dict)
                           and isinstance(data.get("parent_context"), dict) and data["parent_context"]), None)
            if parent:
                context["父级参数"] = parent
        for dataset in parsed:
            _check(cancel)
            if not isinstance(dataset, dict):
                raise SourceError("格式读取器返回的数据集格式不支持")
            if row_limit is not None and dataset.get("sample_container"):
                # Retained above for parent identity/context, not an incomplete
                # business row containing sliced child collections.
                continue
            status = str(dataset.get("status") or "error")
            # 最近列表的顶层只是容器；业务行来自 events/products 子记录集。
            if item.supplement and dataset.get("key") == "json:/" and any(
                    isinstance(row, dict) and any(isinstance(row.get(key), list) for key in ("events", "products"))
                    for row in dataset.get("rows") or []):
                continue
            if status not in {"ready", "empty", "metadata", "unsupported", "missing_dependency", "error"}:
                status = "error"
            table = _table(dataset)
            absent_whitelist = status == "empty" and any(
                isinstance(entry, dict) and entry.get("selection") == "allowed_tables_only"
                for entry in dataset.get("evidence") or [])
            if item.tables is not None and table not in item.tables and not absent_whitelist and status not in {"error", "unsupported", "missing_dependency"}:
                continue
            logical = _reference_logical(sid, dataset, item) if row_limit is not None else _logical_key(sid, dataset, item)
            if sid in {"tracker_lives", "tracker_metrics"}:
                # SQLite uses the storage table ID; only legacy workbooks use
                # Chinese worksheet names. Never discard the allowed live table.
                is_live = (table == "live_records" if item.tables is not None else
                           "直播历史" in logical or "直播记录" in logical)
                if is_live != (sid == "tracker_lives") and status in {"ready", "empty", "metadata"}:
                    continue
            fmt = str(dataset.get("format") or path.suffix.lstrip(".").upper())
            failed = status in {"error", "unsupported", "missing_dependency"}
            group_key = (logical, "" if row_limit is not None else fmt, status if failed else "records")
            key = logical + (f"（{fmt}）" if fmt and row_limit is None else "") + (" · " + status if failed else "")
            if group_key not in groups:
                groups[group_key] = _dataset(sid, key, status=status, format=fmt, message=str(dataset.get("message") or ""))
                groups[group_key].update(logical_key=logical, reader_dataset_keys=[], source_groups=[], formats=[])
                if row_limit is not None:
                    groups[group_key]["legacy_dataset_ids"] = []
                if sid in {"collected_exports", "download_files"}:
                    groups[group_key]["navigation_path"] = item.group.split(" / ")
                    groups[group_key]["display_name"] = key.removeprefix(item.group + " / ")
                seen[group_key] = set()
            target = groups[group_key]
            if row_limit is not None:
                old_name = _logical_key(sid, dataset, item) + (f"（{fmt}）" if fmt else "") + (" · " + status if failed else "")
                old_id = _dataset(sid, old_name)["id"]
                if old_id not in target["legacy_dataset_ids"]:
                    target["legacy_dataset_ids"].append(old_id)
                target.setdefault("legacy_dataset_id", old_id)
            for field_name, value in (("reader_dataset_keys", str(dataset.get("key") or logical)),
                                      ("source_groups", item.group), ("formats", fmt)):
                if value not in target[field_name]:
                    target[field_name].append(value)
            if row_limit is not None and not failed:
                state = sample_states.setdefault(logical, {"skip": row_offset, "returned": 0, "has_more": False})
                window = dataset.get("_sample_window") or {}
                state["skip"] = max(0, state["skip"] - int(window.get("skipped") or 0))
                state["has_more"] |= bool(window.get("has_more"))
            proof = {"source_id": sid, "function_path": _BY_ID[sid][2],
                     **stamp,
                     "file": path.relative_to(item.root).as_posix(),
                     "file_id": sha256(file_key.encode("utf-8")).hexdigest()[:20],
                     "dataset": str(dataset.get("key") or logical), "format": fmt}
            if item.tables is not None:
                proof["table"] = table
            if proof not in target["evidence"]:
                target["evidence"].append(proof)
            raw_rows = dataset.get("rows") or []
            if not isinstance(raw_rows, list) or any(not isinstance(row, dict) for row in raw_rows):
                raise SourceError("业务记录格式不支持，未返回不完整数据")
            if failed:
                continue
            row_context = dict(context)
            if sid == "tcdoc_history" and path.suffix.lower() == ".tcdoc":
                row_context["采集版本"] = path.stem
                for entry in dataset.get("evidence") or []:
                    if isinstance(entry, dict):
                        for original_key, label in (("doc_key", "文档ID"), ("tab_id", "云端表ID"),
                                                    ("tab_name", "云端表名"), ("source", "采集类型")):
                            if entry.get(original_key) not in (None, ""):
                                row_context[label] = entry[original_key]
            for index, original in enumerate(raw_rows):
                if row_limit is not None and len(target["rows"]) >= row_limit:
                    break
                if index % 100 == 0:
                    _check(cancel)
                    _notify(progress, f"整理{caption} · {index}/{len(raw_rows)} 条",
                            number, len(inputs))
                    _check(cancel)
                row = _unpack(original, strict=item.tables is not None,
                              extra_json=_TCDOC_JSON_FIELDS if sid in {"tcdoc_history", "download_files", "chat_history"} else ())
                if row_context:
                    row.setdefault("_source_context", {}).update(row_context)
                if max_bytes is not None:
                    row_bytes += len(json.dumps(row, ensure_ascii=False, default=str,
                                               separators=(",", ":")).encode("utf-8"))
                    if row_bytes > max_bytes:
                        raise SourceError("本批展开后的记录超过读取上限，未返回部分记录；请选择更小的导出文件")
                identity = _identity(sid, row, logical, item)
                # 最近列表仅补详情未提供的稳定业务 ID。
                if identity in seen[group_key]:
                    continue
                seen[group_key].add(identity)
                source_offset = int((dataset.get("_sample_window") or {}).get("offset") or 0) if row_limit is not None else 0
                row["_source_evidence"] = {**proof, "row": source_offset + index + 1}
                target["rows"].append(row)
                if row_limit is not None:
                    state["returned"] += 1
                row_count += 1
                if row_count > _MAX_ROWS:
                    raise SourceError(f"来源超过 {_MAX_ROWS} 条记录上限，未返回不完整数据；请在原功能缩小归档范围")
            if target["rows"]:
                target["status"] = "metadata" if status == "metadata" else "ready"
            elif status in {"ready", "metadata"}:
                target["status"] = "empty"
        _notify(progress, f"已读取{caption} · 累计 {row_count} 条记录", number, len(inputs))
    if row_limit is not None:
        for data in groups.values():
            state = sample_states.get(data["logical_key"], {})
            unread = bool(set(data["source_groups"]) & getattr(inputs, "unread_groups", frozenset()))
            unread |= len(unique_files) < len(inputs)
            found_more = bool(state.get("has_more"))
            data["sample"] = {"limit": row_limit, "offset": row_offset, "returned": len(data["rows"]),
                              "has_more": found_more or unread,
                              "more_status": "available" if found_more else "unknown" if unread else "exhausted",
                              "coverage": "reference_only", "files_read": len(unique_files),
                              "candidate_files": getattr(inputs, "total", len(inputs)),
                              "unread_candidate_files": max(0, getattr(inputs, "total", len(inputs)) - len(unique_files))}
            data.update(sample_limit=row_limit, sample_offset=row_offset)
    return list(groups.values())


def _reference_inputs(inputs, limit=_REFERENCE_DEFAULT, offset=0):
    """Bound parsing per business group; never parse the full source to sample it."""
    selected, counts, unread_groups = [], {}, set()
    preferred = sorted(_prefer(inputs), key=lambda value: str(value.path).casefold())
    for item in preferred:
        group = item.group
        if counts.get(group, 0) < offset + limit + 1:
            selected.append(item)
            counts[group] = counts.get(group, 0) + 1
        else:
            unread_groups.add(group)
    return _ReferenceInputs(selected, total=len(preferred), unread_groups=unread_groups)


def _metrics_source(cancel, progress):
    """Adapt complete fixed datasets; parent never reopens the worker DB."""
    from .. import job_runtime, metrics_reader
    _check(cancel)
    _notify(progress, "正在核实文档指标历史")
    with job_runtime.bind_caller_checkpoint(lambda: _check(cancel)):
        receipt = metrics_reader.read_catalog(mode="datasets")
    data = metrics_reader.snapshot(receipt)
    names = {entry["doc_key"]: entry["name"] for entry in data["documents"]}
    result, count = [], 0
    for item in data["datasets"]:
        _check(cancel)
        key, table = item["doc_key"], item["table"]
        proof = {"source_id": "tcdoc_history", "function_path": _BY_ID["tcdoc_history"][2],
                 "storage_mode": "account-generation", "catalog_stamp": data["catalog_stamp"],
                 "doc_key": key, "generation": item["generation"], "sequence": item["sequence"],
                 "table": table, "format": "SQLite"}
        label = "指标与采集 / " + names[key] + " / " + key + " / " + table
        target = _dataset("tcdoc_history", label, status="empty", format="SQLite", evidence=[proof])
        for index, original in enumerate(item["rows"]):
            if index % 100 == 0:
                _check(cancel)
                metrics_reader.check_identity(receipt)
            row = _unpack(original, strict=True, extra_json=_TCDOC_JSON_FIELDS)
            row["_source_context"] = {"文档ID": key, "文档名称": names[key],
                                      "采集代次": item["generation"]}
            row["_source_evidence"] = {**proof, "row": index + 1}
            target["rows"].append(row)
            count += 1
            if count > _MAX_ROWS:
                raise SourceError("文档指标超过来源读取上限，未返回不完整数据")
            if count % 100 == 0:
                metrics_reader.bounded_snapshot({"datasets": result, "current": target})
        if target["rows"]:
            target["status"] = "ready"
        result.append(target)
    metrics_reader.bounded_snapshot(result)
    metrics_reader.check_result(receipt)
    _check(cancel)
    return result


def _metrics_reference(cancel, progress, limit, offset):
    """Use existing receipt-bound windows; never request complete datasets."""
    from .. import job_runtime, metrics_reader
    _notify(progress, "正在读取文档指标参考目录")
    with job_runtime.bind_caller_checkpoint(lambda: _check(cancel)):
        catalog_receipt = metrics_reader.read_catalog(mode="summary")
    catalog_data = metrics_reader.snapshot(catalog_receipt)
    result = []

    def checkpoint():
        _check(cancel)
        metrics_reader.check_result(catalog_receipt)

    for entry in catalog_data["documents"]:
        checkpoint()
        key = entry["doc_key"]
        doc = {"key": key, **{name: entry[name] for name in ("name", "url", "kind")}}
        for table in ("daily", "snapshots", "browsers"):
            checkpoint()
            label = "指标与采集 / " + entry["name"] + " / " + key + " / " + table
            proof = {"source_id": "tcdoc_history", "function_path": _BY_ID["tcdoc_history"][2],
                     "storage_mode": "account-generation", "catalog_stamp": catalog_data["catalog_stamp"],
                     "doc_key": key, "generation": entry["generation"], "sequence": entry["sequence"],
                     "table": table, "format": "SQLite"}
            target = _dataset("tcdoc_history", label, format="SQLite", evidence=[proof])
            target.update(logical_key=label, reader_dataset_keys=[table], source_groups=[label.rsplit(" / ", 1)[0]],
                          formats=["SQLite"], reference_only=True, sample_limit=limit, sample_offset=offset)
            total = entry["browser_stats"]["total"] if table == "browsers" else entry["counts"][table]
            if table == "browsers":
                target.update(status="metadata", availability="unchecked",
                              message="已核实存在 " + str(total) + " 条浏览成员记录；现有安全读取接口未提供此类记录的参考窗口，尚未读取记录值。",
                              sample={"limit": limit, "offset": offset, "returned": 0, "total": total,
                                      "has_more": False, "coverage": "no_bounded_reader"})
                result.append(target)
                continue
            with job_runtime.bind_caller_checkpoint(checkpoint):
                receipt = metrics_reader.read_rows(doc, table, limit=limit if offset == 0 else 1)
                page = metrics_reader.snapshot(receipt)
                if offset and offset < total:
                    receipt = metrics_reader.read_rows(doc, table, limit=limit, offset=offset, previous=receipt)
                    page = metrics_reader.snapshot(receipt)
                elif offset:
                    page = {**page, "rows": []}
            if (page["doc_key"] != key or page["table"] != table
                    or page["generation"] != entry["generation"] or page["sequence"] != entry["sequence"]
                    or page["total"] != total or len(page["rows"]) > limit):
                raise SourceError("文档指标存档在参考读取期间发生变化，未返回部分样例；请重新读取")
            for index, original in enumerate(page["rows"]):
                checkpoint()
                metrics_reader.check_result(receipt)
                row = _unpack(original, strict=True, extra_json=_TCDOC_JSON_FIELDS)
                row["_source_context"] = {"文档ID": key, "文档名称": entry["name"], "采集代次": entry["generation"]}
                row["_source_evidence"] = {**proof, "row": offset + index + 1}
                target["rows"].append(row)
            target.update(status="ready" if target["rows"] else "empty",
                          sample={"limit": limit, "offset": offset, "returned": len(target["rows"]), "total": total,
                                  "has_more": total > offset + len(target["rows"]),
                                  "coverage": "reference_only"})
            metrics_reader.check_result(receipt)
            result.append(target)
            metrics_reader.bounded_snapshot(result)
    with job_runtime.bind_caller_checkpoint(checkpoint):
        refreshed = metrics_reader.read_catalog(mode="summary", previous=catalog_receipt)
    if metrics_reader.snapshot(refreshed)["catalog_stamp"] != catalog_data["catalog_stamp"]:
        raise SourceError("文档指标目录在参考读取期间发生变化，请重新读取")
    checkpoint()
    metrics_reader.check_result(refreshed)
    return result


def _unread_metrics_reference(limit, offset):
    target = _dataset("tcdoc_history", "指标与采集 / 尚未读取", status="metadata",
                      message="现代文档指标参考尚未读取：当前安全只读接口不可用或身份/存档校验未通过；此状态不表示指标库为空。已保存的本地导出仍独立读取。")
    target.update(availability="unchecked", reference_only=True, sample_limit=limit, sample_offset=offset,
                  sample={"limit": limit, "offset": offset, "returned": 0,
                          "has_more": False, "coverage": "not_read"})
    return [target]


def _resolve_reference_aliases(result):
    owners = {}
    for data in result:
        for alias in {data["id"], *data.get("legacy_dataset_ids", [])}:
            owners.setdefault(alias, set()).add(data["id"])
    for data in result:
        aliases = data.get("legacy_dataset_ids", [])
        ambiguous = [alias for alias in aliases if len(owners[alias]) > 1]
        if ambiguous:
            data["ambiguous_legacy_dataset_ids"] = ambiguous
            data["legacy_dataset_ids"] = [alias for alias in aliases if alias not in ambiguous]
            if data.get("legacy_dataset_id") in ambiguous:
                data.pop("legacy_dataset_id", None)


def load_source(source_id, *, roots=None, cancel=None, progress=None, lazy=False, batch=None, reference=False, locate=None,
                sample_limit=_REFERENCE_DEFAULT, sample_offset=0) -> list[dict]:
    """自动读取某一业务来源；全量记录留在数据集，UI 自行分页。

    roots 注入本地格式来源目录；账户指标始终走当前账户的受控 reader，不能
    用 roots 指定账户或历史代。取消抛出 InterruptedError。读取上限、损坏、
    不支持格式及缺依赖均明确返回状态，绝不把部分成果冒充完整空结果。
    已获取数据可用 lazy=True 只列批次，再用 batch 显式读取所选范围；默认
    完整读取的旧契约保持不变。批次目录不解析记录，也不表示零条业务数据。
    reference=True 默认每逻辑数据集总共 3 条，可显式补至 5 条；跨文件/格式
    共用窗口，sample_offset 用于换一组。ID 不随样例窗口变化。
    """
    sid = str(source_id or "")
    if sid not in _BY_ID:
        raise SourceError("未知业务来源，请重新选择软件功能")
    _check(cancel)
    try:
        if type(lazy) is not bool or type(reference) is not bool:
            raise SourceError("来源读取方式无效，请重新选择")
        if (type(sample_limit) is not int or sample_limit not in {3, 5}
                or type(sample_offset) is not int or not 0 <= sample_offset <= 10000
                or not reference and (sample_limit != _REFERENCE_DEFAULT or sample_offset)):
            raise SourceError("参考数量仅支持 3 或 5 条，位置须为 0 至 10000；完整读取不接收参考窗口")
        if locate is not None and (sid != "download_files" or not lazy or not isinstance(locate, str)):
            raise SourceError("此来源不支持保存位置定位")
        grouped = sid in {"collected_exports", "download_files"}
        if reference and grouped and not lazy and batch is None:
            raise SourceError("参考取样需先选择已获取数据分组")
        if (lazy or batch is not None) and (not grouped or lazy and batch is not None):
            raise SourceError("此来源不支持所选批次读取方式")
        if not reference and isinstance(batch, dict) and "total_file_count" in batch:
            raise SourceError("参考候选分组不能作为完整读取批次，请在原功能选择实际业务数据")
        if sid == "download_files" and not reference:
            raise SourceError("download 完整目录仅提供模板参考，请先选择参考分组")
        metrics = []
        if sid == "tcdoc_history":
            if reference:
                try:
                    metrics = _metrics_reference(cancel, progress, sample_limit, sample_offset)
                except InterruptedError:
                    raise
                except (ImportError, OSError, ValueError, TypeError, RuntimeError):
                    metrics = _unread_metrics_reference(sample_limit, sample_offset)
            else:
                metrics = _metrics_source(cancel, progress)
        r = _roots(roots)
        if sid == "download_files":
            from . import download_reference
            if lazy:
                result = download_reference.index(r["export"], cancel, progress,
                                                  folder=download_reference.locate_folder(locate),
                                                  sample_limit=sample_limit, sample_offset=sample_offset)
            elif isinstance(batch, dict) and "folder" in batch:
                result = download_reference.open_folder(r["export"], batch, cancel, progress,
                                                        sample_limit=sample_limit, sample_offset=sample_offset)
            else:
                if (not isinstance(batch, dict) or not isinstance(batch.get("files"), list)
                        or len(batch["files"]) > min(_EXPORT_BATCH_FILES, sample_offset + sample_limit + 1)):
                    raise SourceError("参考候选超过当前窗口上限，请重读来源分组")
                candidates = download_reference.inputs(r["export"], batch, cancel)
                inputs = _ReferenceInputs(_prefer(candidates), total=getattr(candidates, "total", len(candidates)),
                                          unread_groups=getattr(candidates, "unread_groups", ()))
                result = _read(sid, inputs, cancel, progress,
                               max_bytes=_MAX_EXPORT_BATCH_BYTES, row_limit=sample_limit, row_offset=sample_offset)
                descriptor_id = download_reference._identifier("g", batch["group"])
                for data in result:
                    data.setdefault("legacy_dataset_id", data["id"])
                    data["legacy_dataset_ids"] = list(dict.fromkeys([
                        *data.get("legacy_dataset_ids", []), data["id"],
                        *(descriptor_id + "/" + alias.rsplit("/", 1)[-1] for alias in data.get("legacy_dataset_ids", []))]))
                    data["id"] = descriptor_id + "/" + data["id"].rsplit("/", 1)[-1]
                    data["source_batch_id"] = descriptor_id
            fallback = []
        elif lazy or batch is not None:
            root = r["export"] / "已获取数据"
            if lazy:
                result = _export_batches(root, cancel, progress, reference=reference,
                                         sample_limit=sample_limit, sample_offset=sample_offset)
            else:
                if reference and (not isinstance(batch, dict) or not isinstance(batch.get("files"), list)
                                  or len(batch["files"]) > min(_EXPORT_BATCH_FILES, sample_offset + sample_limit + 1)):
                    raise SourceError("参考候选超过当前窗口上限，请重读来源分组")
                inputs = _export_batch_inputs(root, batch, cancel)
                result = _read(sid, inputs, cancel, progress, max_bytes=_MAX_EXPORT_BATCH_BYTES,
                               row_limit=sample_limit if reference else None, row_offset=sample_offset)
                if any(data.get("status") not in {"ready", "empty", "metadata"} for data in result):
                    raise SourceError("所选批次存在无法安全解析的文件，未返回部分记录；请检查原导出文件后重读")
                for data in result:
                    original_id = data["id"]
                    data.setdefault("legacy_dataset_id", original_id)
                    if reference:
                        prefix = _export_batch_id(batch["group"], batch["index"])
                        data["legacy_dataset_ids"] = list(dict.fromkeys([
                            *data.get("legacy_dataset_ids", []), original_id,
                            *(prefix + "/" + alias.rsplit("/", 1)[-1] for alias in data.get("legacy_dataset_ids", []))]))
                    data["id"] = _export_batch_id(batch["group"], batch["index"]) + "/" + original_id.rsplit("/", 1)[-1]
                    data["source_batch_id"] = _export_batch_id(batch["group"], batch["index"])
                    if reference:
                        data["reference_only"] = True
                        data["navigation_path"] = batch["group"].split(" / ")
                        data["message"] = (f"参考样本 {len(data['rows'])} 条（每类合计最多 {sample_limit} 条）；"
                                           "仅供配置和测试对应，实际录入由原页面选择数据。")
                    else:
                        data["navigation_path"] = batch["group"].split(" / ") + [f"第 {batch['index']} 批"]
                        data["message"] = (f"仅本批 {len(inputs)} 个文件；其它批次尚未载入。"
                                           + str(data.get("message") or ""))
            fallback = []
        else:
            primary, fallback = _plan(sid, r, cancel, progress)
            if reference:
                primary = _reference_inputs(primary, sample_limit, sample_offset)
            result = _read(sid, primary, cancel, progress,
                           row_limit=sample_limit if reference else None, row_offset=sample_offset)
        if fallback and not any(item["rows"] and item["status"] in {"ready", "metadata"} for item in result):
            selected = fallback() if callable(fallback) else fallback
            result += _read(sid, _reference_inputs(selected, sample_limit, sample_offset) if reference else selected, cancel, progress,
                            row_limit=sample_limit if reference else None, row_offset=sample_offset)
        if metrics:
            if sum(len(item["rows"]) for item in metrics + result) > _MAX_ROWS:
                raise SourceError("文档历史超过来源读取上限，未返回不完整数据")
            result = metrics + result
        _check(cancel)
        if reference:
            _resolve_reference_aliases(result)
            for data in result:
                data["reference_only"] = True
                data.update(sample_limit=sample_limit, sample_offset=sample_offset)
                if data.get("status") in {"ready", "metadata", "empty"}:
                    data["message"] = (f"参考样本 {len(data['rows'])} 条；每类业务记录合计最多 {sample_limit} 条；"
                                       "仅供配置和测试对应。" + str(data.get("message") or ""))
        if result:
            return result
        message = "请先在“" + _BY_ID[sid][2] + "”完成采集、保存或导出，再返回重新读取；不需要手动寻找文件。"
        if reference and not lazy:
            placeholders = []
            for entity in _EMPTY_REFERENCE_ENTITIES.get(sid, ("尚无已保存成果",)):
                data = _dataset(sid, entity, message=message)
                data.update(logical_key=entity, reference_only=True, sample_limit=sample_limit,
                            sample_offset=sample_offset, reader_dataset_keys=[], source_groups=[], formats=[],
                            sample={"limit": sample_limit, "offset": sample_offset, "returned": 0,
                                    "has_more": False, "coverage": "no_saved_samples",
                                    "files_read": 0, "candidate_files": 0})
                placeholders.append(data)
            return placeholders
        data = _dataset(sid, "尚无已保存成果", message=message)
        if reference:
            data.update(reference_only=True, sample_limit=sample_limit, sample_offset=sample_offset)
        return [data]
    except InterruptedError:
        raise
    except SourceError as exc:
        data = _dataset(sid, "来源读取未完成", status="error", message=str(exc))
        if reference is True:
            data["reference_only"] = True
        return [data]
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        data = _dataset(sid, "来源读取未完成", status="error",
                        message="业务数据暂时无法完整读取（" + type(exc).__name__ + "），请在原功能检查归档后重试。")
        if reference is True:
            data["reference_only"] = True
        return [data]
