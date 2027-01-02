"""腾讯文档「官方动态」已有条目 → 本地「已获取数据」回录。

只读腾讯文档云端实时记录与本地已导出主记录，不修改腾讯文档；用户确认后
只向本地 ``已获取数据/{平台}_文件`` 新增标准 JSON / XLSX / Markdown 记录。
有稳定身份时按链接 / 平台作品 ID 精确匹配；无链接且无作品 ID 的旧行先按
「标题 / 正文 + 日期 ±1 天」做保守相似匹配，仍未匹配的按规范化内容指纹回录。
内容指纹只作为本地回录身份，不伪造平台作品 ID 或原帖链接。
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
import hashlib
import json
import re
from pathlib import Path
from typing import Callable

from toolbox.config_manager import export_category_path, get_export_dir_readonly
from toolbox.tcdoc import bridge
from toolbox.tcdoc.import_local import ImportErrorDetail
from toolbox.tcdoc.proofreading.matching import identities
from toolbox.utils import DATA_DIR_SUFFIX, platform_cn

DOC_KEY = "DRnd3bkhkQUR1aEJr"
TAB_ID = "ss_h2uh2s"
PLATFORMS = ("weibo", "kuaishou", "xiaohongshu", "douyin", "bilibili")
PLATFORM_FOLDERS = {
    platform: platform_cn(platform) + DATA_DIR_SUFFIX for platform in PLATFORMS
}
PLATFORM_LABELS = {
    "weibo": "微博",
    "kuaishou": "快手",
    "xiaohongshu": "小红书",
    "douyin": "抖音",
    "bilibili": "B站",
}
_IDENTITY_NAMES = {
    "作品链接": "作品链接",
    "动态链接(b站)": "动态链接(b站)",
    "发布平台": "发布平台",
    "作品ID": "作品ID",
}
_MAX_LOCAL_JSON_BYTES = 32 * 1024 * 1024
_WEIBO_B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
_FUZZY_MIN_CHARS = 12
_FUZZY_RATIO = 0.90
_FUZZY_MAX_CHARS = 160
_FINGERPRINT_PREFIX = "tcdoc_"


class BackfillError(Exception):
    """可直接向用户说明的回录失败，不携带本地绝对路径。"""


@dataclass(frozen=True)
class BackfillCandidate:
    platform: str
    row_no: int
    record_id: str
    title: str
    publish_date: str
    video_id: str
    kind: str
    page_url: str
    identity_keys: tuple[str, ...]
    raw_row: dict = field(repr=False, compare=False)
    content_fingerprint: bool = False


@dataclass(frozen=True)
class PlatformSummary:
    platform: str
    label: str
    cloud_count: int = 0
    local_existing: int = 0
    importable: int = 0
    duplicate_rows: int = 0
    no_identity: int = 0
    fingerprint_importable: int = 0


@dataclass(frozen=True)
class BackfillPlan:
    # 字段名保留兼容，值为本次从腾讯文档云端实时读取的时间
    snapshot_time: str
    export_root: Path
    summaries: tuple[PlatformSummary, ...]
    candidates: tuple[BackfillCandidate, ...]

    def summary_for(self, platform: str) -> PlatformSummary | None:
        return next((s for s in self.summaries if s.platform == platform), None)

    def candidates_for(self, platforms=None) -> list[BackfillCandidate]:
        allowed = _selected_platforms(platforms)
        return [c for c in self.candidates if c.platform in allowed]

    @property
    def total_cloud(self) -> int:
        return sum(s.cloud_count for s in self.summaries)

    @property
    def total_existing(self) -> int:
        return sum(s.local_existing for s in self.summaries)

    @property
    def total_importable(self) -> int:
        return sum(s.importable for s in self.summaries)

    @property
    def total_duplicate(self) -> int:
        return sum(s.duplicate_rows for s in self.summaries)

    @property
    def total_no_identity(self) -> int:
        return sum(s.no_identity for s in self.summaries)

    @property
    def total_fingerprint_importable(self) -> int:
        return sum(s.fingerprint_importable for s in self.summaries)


@dataclass(frozen=True)
class BackfillResult:
    requested: int
    completed: int
    skipped_existing: int
    cancelled: bool
    files_written: int


@dataclass
class _LocalIndex:
    keys: set[str] = field(default_factory=set)
    by_date: dict[str, list[tuple[str, str]]] = field(default_factory=lambda: defaultdict(list))


def _selected_platforms(platforms) -> set[str]:
    if platforms is None:
        return set(PLATFORMS)
    if isinstance(platforms, str):
        raise BackfillError("所选平台无效，已停止回录")
    try:
        chosen = set(platforms)
    except TypeError as exc:
        raise BackfillError("所选平台无效，已停止回录") from exc
    if not chosen or not chosen <= set(PLATFORMS):
        raise BackfillError("所选平台无效，已停止回录")
    return chosen


def _default_export_root() -> Path:
    try:
        return export_category_path("video_data", get_export_dir_readonly())
    except Exception as exc:
        raise BackfillError("本地导出目录无效，已停止回录") from exc


def _safe_export_root(path) -> Path:
    configured = _default_export_root()
    raw = Path(path) if path is not None else configured
    if any(part == ".." for part in raw.parts):
        raise BackfillError("本地导出目录无效，已停止回录")
    if not raw.is_absolute():
        raise BackfillError("本地导出目录无效，已停止回录")
    try:
        root = raw.resolve()
        allowed = configured.resolve()
    except OSError as exc:
        raise BackfillError("本地导出目录无效，已停止回录") from exc
    if root != allowed or root == Path(root.anchor):
        raise BackfillError("本地导出目录无效，已停止回录")
    if root.exists() and not root.is_dir():
        raise BackfillError("本地导出目录无效，已停止回录")
    return root


def _cell_text(value) -> str:
    try:
        return bridge._cell_text(value)
    except Exception:
        return ""


def _parse_date(value) -> date | None:
    key = bridge._date_key(_cell_text(value))
    if not key:
        return None
    try:
        return date.fromisoformat(key)
    except ValueError:
        return None


def _weibo_mid(value: str) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.isdigit():
        number = str(int(text))
        return number if number != "0" else None
    if len(text) > 12 or any(ch not in _WEIBO_B62 for ch in text):
        return None
    chunks = []
    for end in range(len(text), 0, -4):
        part = 0
        for ch in text[max(0, end - 4):end]:
            part = part * 62 + _WEIBO_B62.index(ch)
        chunks.append(str(part).zfill(7))
    number = str(int("".join(reversed(chunks))))
    return number if number != "0" else None


def _platform_id_key(platform: str, video_id: str) -> str | None:
    vid = str(video_id or "").strip()
    if not vid:
        return None
    if platform == "weibo":
        mid = _weibo_mid(vid)
        return f"weibo:{mid}" if mid else None
    if platform == "bilibili":
        if re.fullmatch(r"dyn_\d+", vid):
            return f"bilibili:dynamic:{vid[4:]}"
        if re.fullmatch(r"BV[0-9A-Za-z]+", vid):
            return f"bilibili:video:{vid}"
        if re.fullmatch(r"av\d+", vid, re.I):
            return f"bilibili:video:{vid.lower()}"
        return None
    if platform in ("douyin", "kuaishou"):
        return f"{platform}:{vid}" if re.fullmatch(r"[A-Za-z0-9_-]+", vid) else None
    if platform == "xiaohongshu":
        return f"xiaohongshu:{vid.lower()}" if re.fullmatch(r"[A-Fa-f0-9]+", vid) else None
    return None


def _local_identity_keys(platform: str, item: dict) -> set[str]:
    keys: set[str] = set()
    own = _platform_id_key(platform, str(item.get("视频ID") or "").strip())
    if own:
        keys.add(own)
    for field_name in ("链接", "原始URL"):
        key = _link_key_for(platform, _cell_text(item.get(field_name)).strip())
        if key:
            keys.add(key)
    raw = item.get("原始数据")
    if isinstance(raw, dict):
        stored = raw.get("回录身份键")
        if isinstance(stored, list):
            for key in stored[:16]:
                if isinstance(key, str) and key.startswith(platform + ":"):
                    keys.add(key)
    return keys


def _link_key_for(platform: str, url: str) -> str | None:
    from toolbox.tcdoc.proofreading.matching import link_key
    key = link_key(str(url or "").strip())
    return key if key and key.startswith(platform + ":") else None


def _load_local_index(export_root: Path, platform: str,
                      cancel: Callable[[], bool] | None = None) -> _LocalIndex:
    index = _LocalIndex()
    folder = export_root / PLATFORM_FOLDERS[platform]
    if not folder.is_dir():
        return index
    for path in sorted(folder.rglob("*.json")):
        if cancel and cancel():
            raise InterruptedError("回录已取消")
        name = path.name
        relative_parts = path.relative_to(folder).parts
        if (name.startswith(".") or name.startswith("_")
                or name.endswith("_raw.json") or name.endswith("_comments.json")
                or any(part.startswith(".") for part in relative_parts)):
            continue
        try:
            if path.is_symlink() or not path.is_file():
                continue
            if path.stat().st_size > _MAX_LOCAL_JSON_BYTES:
                raise BackfillError("读取本地已获取数据失败，已停止回录以避免重复")
            data = json.loads(path.read_text(encoding="utf-8"))
        except BackfillError:
            raise
        except Exception as exc:
            raise BackfillError("读取本地已获取数据失败，已停止回录以避免重复") from exc
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            index.keys.update(_local_identity_keys(platform, item))
            title = bridge._norm_title(_cell_text(item.get("标题")))[:_FUZZY_MAX_CHARS]
            body = bridge._norm_title(_cell_text(item.get("正文")))[:_FUZZY_MAX_CHARS]
            parsed = _parse_date(item.get("发布时间"))
            if parsed is not None and (title or body):
                index.by_date[parsed.isoformat()].append((title, body))
    return index


def _fuzzy_text_similar(left: str, right: str) -> bool:
    """较长文本的保守相似匹配，只用于无稳定身份旧行的本地去重。"""
    if len(left) < _FUZZY_MIN_CHARS or len(right) < _FUZZY_MIN_CHARS:
        return False
    a = left[:_FUZZY_MAX_CHARS]
    b = right[:_FUZZY_MAX_CHARS]
    if abs(len(a) - len(b)) > max(80, max(len(a), len(b)) // 2):
        return False
    matcher = SequenceMatcher(None, a, b)
    if matcher.real_quick_ratio() < _FUZZY_RATIO or matcher.quick_ratio() < _FUZZY_RATIO:
        return False
    return matcher.ratio() >= _FUZZY_RATIO


def _title_similar(cloud_title: str, local_title: str, local_body: str) -> bool:
    if not cloud_title:
        return False
    for local_text in (local_title, local_body):
        if not local_text:
            continue
        if cloud_title == local_text and len(local_text) >= 4:
            return True
        if len(local_text) >= 8 and (
                cloud_title.startswith(local_text[:20]) or local_text[:20] in cloud_title):
            return True
        if len(cloud_title) >= 12 and (
                cloud_title[:20] in local_text or local_text[:20] in cloud_title):
            return True
        if _fuzzy_text_similar(cloud_title, local_text):
            return True
    return False


def _text_matches_local(index: _LocalIndex, cloud_title: str,
                        cloud_day: date | None) -> bool:
    title = bridge._norm_title(cloud_title)
    if not title or cloud_day is None:
        return False
    for delta in (-1, 0, 1):
        bucket = index.by_date.get((cloud_day + timedelta(days=delta)).isoformat(), ())
        if any(_title_similar(title, lt, lb) for lt, lb in bucket):
            return True
    return False


def _matches_local(index: _LocalIndex, identity_keys: set[str], cloud_title: str,
                   cloud_day: date | None) -> bool:
    """有稳定身份时只认身份键；无身份的旧行按标题/正文和日期 ±1 天保守匹配。"""
    if identity_keys:
        return bool(index.keys & identity_keys)
    return _text_matches_local(index, cloud_title, cloud_day)


def _row_identity_keys(platform: str, row: dict) -> set[str]:
    try:
        found = identities("posts", _IDENTITY_NAMES, row)
    except Exception as exc:
        raise BackfillError("腾讯文档官方动态快照中的链接格式异常，已停止回录") from exc
    keys = {key for key in found if isinstance(key, str) and key.startswith(platform + ":")}
    if platform == "weibo" and not any(key.startswith("weibo:") for key in keys):
        mid = _weibo_mid(_cell_text(row.get("作品ID")).strip())
        if mid:
            keys.add(f"weibo:{mid}")
    return keys


def _parse_duration(value) -> int:
    text = _cell_text(value).strip()
    if not text:
        return 0
    match = re.fullmatch(r"(\d+):(\d{1,2})(?::(\d{1,2}))?", text)
    if match:
        first, second, third = match.groups()
        if third is None:
            return int(first) * 60 + int(second)
        return int(first) * 3600 + int(second) * 60 + int(third)
    hours = re.search(r"(\d+)\s*小时", text)
    minutes = re.search(r"(\d+)\s*分", text)
    seconds = re.search(r"(\d+)\s*秒", text)
    if not (hours or minutes or seconds):
        return 0
    return ((int(hours.group(1)) if hours else 0) * 3600
            + (int(minutes.group(1)) if minutes else 0) * 60
            + (int(seconds.group(1)) if seconds else 0))


def _first_url(value) -> str:
    match = re.search(r"https?://[^\s<>\"']+", _cell_text(value))
    return match.group(0) if match else ""


def _weibo_uid(row: dict) -> str:
    link = _cell_text(row.get("作品链接")).strip()
    match = re.search(r"weibo\.(?:com|cn)/(?:u/)?(\d{5,15})(?:/|$)", link)
    return match.group(1) if match else ""


def _content_fingerprint(platform: str, row: dict, publish_day: date) -> tuple[str, str] | None:
    """无原始链接和作品 ID 时，用平台 + 日期 + 账号 + 规范化文本生成内容指纹。"""
    raw_title = _cell_text(row.get("作品标题")).strip()
    normalized_title = bridge._norm_title(raw_title)
    text_key = normalized_title or re.sub(r"\s+", " ", raw_title).strip().lower()
    author_key = re.sub(r"\s+", " ", _cell_text(row.get("发布账号")).strip()).lower()
    if not text_key and not author_key:
        return None
    payload = "\x1f".join((platform, publish_day.isoformat(), author_key, text_key))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"{platform}:tcdoc:{digest}", f"{_FINGERPRINT_PREFIX}{digest}"


def _fingerprint_kind(platform: str, raw_type: str) -> str:
    if platform == "bilibili":
        return "dynamic"
    if "图文" in raw_type:
        return "image"
    if "视频" in raw_type:
        return "video"
    return "dynamic"


def _fingerprint_candidate(platform: str, row_no: int, record_id: str, row: dict,
                           publish_day: date) -> BackfillCandidate | None:
    """为没有链接 / 平台作品 ID 的旧行生成明确标记的内容指纹候选。"""
    identity = _content_fingerprint(platform, row, publish_day)
    if identity is None:
        return None
    identity_key, video_id = identity
    raw_title = _cell_text(row.get("作品标题")).strip()
    raw_type = _cell_text(row.get("动态类型")).strip()
    title = raw_title or f"未命名动态（{publish_day.isoformat()}）"
    return BackfillCandidate(
        platform=platform,
        row_no=row_no,
        record_id=record_id,
        title=title,
        publish_date=publish_day.isoformat(),
        video_id=video_id,
        kind=_fingerprint_kind(platform, raw_type),
        page_url="",
        identity_keys=(identity_key,),
        raw_row=dict(row),
        content_fingerprint=True,
    )


def _candidate_from_row(platform: str, row_no: int, record_id: str, row: dict,
                        identity_keys: set[str]) -> BackfillCandidate | None:
    if not identity_keys:
        return None
    preferred = None
    if platform == "bilibili":
        preferred = next((k for k in sorted(identity_keys)
                          if k.startswith("bilibili:video:")), None)
        if preferred is None:
            preferred = next((k for k in sorted(identity_keys)
                              if k.startswith("bilibili:dynamic:")), None)
    else:
        preferred = sorted(identity_keys)[0]
    if not preferred:
        return None
    if platform == "bilibili":
        try:
            _prefix, subtype, identity = preferred.split(":", 2)
        except ValueError:
            return None
    else:
        subtype = ""
        identity = preferred.split(":", 1)[1]
    if not identity:
        return None

    raw_title = _cell_text(row.get("作品标题")).strip()
    raw_type = _cell_text(row.get("动态类型")).strip()
    raw_link = _cell_text(row.get("作品链接")).strip()
    publish_day = bridge._date_key(_cell_text(row.get("发布时间")))
    if not publish_day:
        return None

    if platform == "bilibili":
        if subtype == "video":
            video_id, kind = identity, "video"
            page_url = f"https://www.bilibili.com/video/{video_id}"
        elif subtype == "dynamic":
            video_id, kind = f"dyn_{identity}", "dynamic"
            page_url = f"https://t.bilibili.com/{identity}"
        else:
            return None
    elif platform == "weibo":
        video_id = identity
        kind = {"图文": "image", "文字": "dynamic", "转发": "dynamic",
                "系统消息": "dynamic", "专栏文章": "dynamic"}.get(raw_type, "video")
        page_url = f"https://m.weibo.cn/detail/{video_id}"
    elif platform == "douyin":
        video_id = identity
        kind = "image" if ("图文" in raw_type or "/note/" in raw_link) else "video"
        page_url = f"https://www.douyin.com/{'note' if kind == 'image' else 'video'}/{video_id}"
    elif platform == "kuaishou":
        video_id, kind = identity, "video"
        page_url = f"https://www.kuaishou.com/short-video/{video_id}"
    elif platform == "xiaohongshu":
        video_id = identity.lower()
        kind = "image" if "图文" in raw_type else "video"
        page_url = f"https://www.xiaohongshu.com/explore/{video_id}"
    else:
        return None
    title = raw_title or f"未命名作品（{video_id}）"
    return BackfillCandidate(
        platform=platform,
        row_no=row_no,
        record_id=record_id,
        title=title,
        publish_date=publish_day,
        video_id=video_id,
        kind=kind,
        page_url=page_url,
        identity_keys=tuple(sorted(identity_keys)),
        raw_row=dict(row),
    )


def _openapi_client():
    """只读连接官方动态表：仅调用字段/记录读取接口，不写入、不更新本地快照。"""
    import auth as auth_module
    from toolbox.tcdoc.import_local import LocalImportClient, ManagedAuth

    client = LocalImportClient(
        ManagedAuth(lambda: auth_module.get_cookie("tcdoc_openapi")),
        DOC_KEY, TAB_ID)
    client.connect()
    return client


def _live_date_text(value) -> str:
    text = _cell_text(value).strip()
    if text.isdigit() and len(text) in (10, 13):
        try:
            seconds = int(text) / (1000 if len(text) == 13 else 1)
            dt = datetime.fromtimestamp(seconds, tz=timezone(timedelta(hours=8)))
            # 保留具体时分，供上云比对展示与时间模式比较；整分钟不补秒。
            return dt.strftime("%Y-%m-%d %H:%M") if dt.second == 0 else dt.strftime(
                "%Y-%m-%d %H:%M:%S")
        except (OverflowError, OSError, ValueError):
            return text
    return text


def _live_image_text(value) -> str:
    urls: list[str] = []

    def walk(item):
        if isinstance(item, str):
            if item.strip():
                urls.append(item.strip())
        elif isinstance(item, list):
            for part in item:
                walk(part)
        elif isinstance(item, dict):
            for key in ("imageUrl", "imageURL", "url", "link", "src"):
                raw = item.get(key)
                if isinstance(raw, str) and raw.strip():
                    urls.append(raw.strip())
                    return
            for key in ("text", "name", "title", "imageID", "id"):
                raw = item.get(key)
                if isinstance(raw, str) and raw.strip():
                    urls.append(raw.strip())
                    return

    walk(value)
    if urls:
        return " ".join(dict.fromkeys(urls))
    return "" if value in (None, "", [], {}) else "[图片]"


def _image_value_count(value) -> int:
    """统计云端图片字段的实际图片条数，不依赖拼接后的展示文本。"""
    if value is None:
        return 0
    if isinstance(value, list):
        return sum(1 for item in value if item not in (None, "", [], {}))
    if isinstance(value, dict):
        return 1 if value else 0
    if isinstance(value, str):
        return 1 if value.strip() else 0
    return 1


def _live_fields_index(fields):
    if not isinstance(fields, list) or not fields:
        raise BackfillError("腾讯文档云端字段清单为空或格式异常，请稍后重试")
    field_types: dict[str, object] = {}
    id_to_title: dict[str, str] = {}
    for field in fields:
        if not isinstance(field, dict):
            raise BackfillError("腾讯文档云端字段清单格式异常，请稍后重试")
        title = field.get("fieldTitle")
        if not isinstance(title, str) or not title.strip():
            raise BackfillError("腾讯文档云端字段清单缺少字段标题，请稍后重试")
        if title in field_types:
            raise BackfillError("腾讯文档云端字段清单存在重复标题，请重新读取")
        field_types[title] = field.get("fieldType")
        fid = field.get("fieldID")
        if isinstance(fid, str) and fid:
            id_to_title[fid] = title
    return field_types, id_to_title


def _normalize_live_values(values, field_types: dict, id_to_title: dict,
                           image_counts: dict[str, int] | None = None,
                           image_titles: dict[str, list[str]] | None = None) -> dict:
    out: dict[str, str] = {}
    for key, raw in values.items():
        if not isinstance(key, str):
            raise BackfillError("腾讯文档云端记录字段格式异常，请稍后重试")
        title = id_to_title.get(key, key)
        kind = field_types.get(title)
        if kind == 4:
            text = _live_date_text(raw)
        elif kind == 5:
            text = _live_image_text(raw)
            if image_counts is not None:
                image_counts[title] = _image_value_count(raw)
            if image_titles is not None:
                image_titles[title] = _image_value_titles(raw)
        elif kind == 8:
            text = bridge._live_link_value(raw) or _cell_text(raw)
        else:
            text = _cell_text(raw)
        out[title] = text
    return out


def _image_value_titles(value) -> list[str]:
    """只读提取云端图片字段各条目标题，供比对识别历史混图；不解码图片。"""
    if isinstance(value, list):
        titles = []
        for item in value:
            if isinstance(item, dict):
                title = item.get("title") or item.get("name") or ""
                titles.append(str(title).strip() if isinstance(title, str) else "")
            elif isinstance(item, str):
                titles.append(item.strip())
        return titles
    if isinstance(value, dict):
        title = value.get("title") or value.get("name") or ""
        return [str(title).strip() if isinstance(title, str) else ""]
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    return []


def read_live_cloud_rows(*, client=None,
                         cancel: Callable[[], bool] | None = None,
                         include_image_counts: bool = False,
                         include_image_titles: bool = False):
    """实时读取官方动态表（只读接口），返回（读取时间，[(行序, recordID, values)]）。

    include_image_counts=True 时每条记录为 (行序, recordID, values, 图片字段计数)，
    计数取云端原始图片字段条目数，供上云比对判断本地与云端图片数量差异。
    include_image_titles=True 时每条记录额外附带图片字段标题清单，返回五元组
    (行序, recordID, values, 图片字段计数, 图片字段标题)，供只读检查云端混图。

    不读取本地 tables.db 快照，也不刷新快照/同步凭证；每次比对都以云端当前记录为准。
    """
    def check_cancel():
        if cancel and cancel():
            raise InterruptedError("读取腾讯文档云端最新记录已取消")

    check_cancel()
    try:
        if client is None:
            client = _openapi_client()
        check_cancel()
        fields = client.get_fields()
        check_cancel()
        records = client.get_records()
        check_cancel()
    except InterruptedError:
        raise
    except BackfillError:
        raise
    except ImportErrorDetail as exc:
        raise BackfillError(f"读取腾讯文档云端最新记录失败：{exc}") from None
    except Exception:
        raise BackfillError("读取腾讯文档云端最新记录失败，请检查网络或腾讯文档官方授权后重试") from None

    if not isinstance(records, list):
        raise BackfillError("腾讯文档云端记录清单格式异常，请稍后重试")
    field_types, id_to_title = _live_fields_index(fields)
    rows = []
    seen: set[str] = set()
    for row_no, record in enumerate(records, 1):
        check_cancel()
        if not isinstance(record, dict):
            raise BackfillError("腾讯文档云端记录格式异常，请稍后重试")
        record_id = record.get("recordID")
        values = record.get("values")
        if (not isinstance(record_id, str) or not record_id.strip()
                or record_id in seen or not isinstance(values, dict)):
            raise BackfillError("腾讯文档云端记录身份缺失或重复，已停止比对")
        seen.add(record_id)
        counts: dict[str, int] = {}
        titles: dict[str, list[str]] = {}
        try:
            normalized = _normalize_live_values(
                values, field_types, id_to_title,
                image_counts=counts if (include_image_counts or include_image_titles) else None,
                image_titles=titles if include_image_titles else None)
        except BackfillError:
            raise
        except Exception:
            raise BackfillError("腾讯文档云端记录内容无法解析，已停止比对") from None
        if include_image_titles:
            rows.append((row_no, record_id, normalized, counts, titles))
        elif include_image_counts:
            rows.append((row_no, record_id, normalized, counts))
        else:
            rows.append((row_no, record_id, normalized))
    read_time = datetime.now(bridge.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    return read_time, rows


def load_plan(*, export_root=None, client=None,
              cancel: Callable[[], bool] | None = None) -> BackfillPlan:
    """只读比对腾讯文档云端实时记录与本地已获取数据，返回逐平台汇总和可回录候选。"""
    root = _safe_export_root(export_root)
    # 云端读取与本地索引扫描互不依赖，并行执行以缩短打开窗口的等待时间。
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tcdoc-cloud")
    cloud_future = pool.submit(read_live_cloud_rows, client=client, cancel=cancel)
    try:
        local_indexes = {}
        for platform in PLATFORMS:
            if cancel and cancel():
                raise InterruptedError("回录已取消")
            local_indexes[platform] = _load_local_index(root, platform, cancel)
        cloud_read_time, rows = cloud_future.result()
    finally:
        pool.shutdown(wait=True)

    counts = {p: {"cloud": 0, "existing": 0, "importable": 0, "duplicate": 0,
                  "no_identity": 0, "fingerprint": 0}
              for p in PLATFORMS}
    candidates: list[BackfillCandidate] = []
    seen: dict[str, set[str]] = {p: set() for p in PLATFORMS}
    for row_no, record_id, row in rows:
        if cancel and cancel():
            raise InterruptedError("回录已取消")
        platform = bridge._platform_of(_cell_text(row.get("发布平台")))
        if platform not in counts:
            continue
        bucket = counts[platform]
        bucket["cloud"] += 1
        keys = _row_identity_keys(platform, row)
        cloud_day = _parse_date(row.get("发布时间"))
        cloud_title = _cell_text(row.get("作品标题")).strip()
        if _matches_local(local_indexes[platform], keys, cloud_title, cloud_day):
            bucket["existing"] += 1
            continue
        if not keys:
            if cloud_day is None:
                bucket["no_identity"] += 1
                continue
            identity = _content_fingerprint(platform, row, cloud_day)
            if identity is None:
                bucket["no_identity"] += 1
                continue
            identity_key, _video_id = identity
            if identity_key in local_indexes[platform].keys:
                bucket["existing"] += 1
                continue
            if identity_key in seen[platform]:
                bucket["duplicate"] += 1
                continue
            candidate = _fingerprint_candidate(
                platform, row_no, record_id, row, cloud_day)
            if candidate is None:
                bucket["no_identity"] += 1
                continue
            seen[platform].add(identity_key)
            bucket["importable"] += 1
            bucket["fingerprint"] += 1
            candidates.append(candidate)
            continue
        if any(key in seen[platform] for key in keys):
            bucket["duplicate"] += 1
            continue
        candidate = _candidate_from_row(platform, row_no, record_id, row, keys)
        if candidate is None:
            bucket["no_identity"] += 1
            continue
        seen[platform].update(keys)
        bucket["importable"] += 1
        candidates.append(candidate)

    summaries = tuple(
        PlatformSummary(
            platform=platform,
            label=PLATFORM_LABELS[platform],
            cloud_count=counts[platform]["cloud"],
            local_existing=counts[platform]["existing"],
            importable=counts[platform]["importable"],
            duplicate_rows=counts[platform]["duplicate"],
            no_identity=counts[platform]["no_identity"],
            fingerprint_importable=counts[platform]["fingerprint"],
        )
        for platform in PLATFORMS
    )
    return BackfillPlan(snapshot_time=cloud_read_time, export_root=root,
                        summaries=summaries, candidates=tuple(candidates))


def _candidate_matches_index(candidate: BackfillCandidate, index: _LocalIndex) -> bool:
    keys = set(candidate.identity_keys)
    if any(key in index.keys for key in keys):
        return True
    return _matches_local(index, keys, candidate.title, _parse_date(candidate.publish_date))


def _candidate_to_info(candidate: BackfillCandidate, *, fetched_at: str, cloud_read_time: str):
    from platforms.base import VideoInfo
    row = candidate.raw_row
    title = candidate.title
    description = _cell_text(row.get("作品内容")).strip() or title
    raw_fields = {str(name): value for name, value in row.items()
                  if value not in (None, "")}
    raw_data = {
        "来源": "腾讯文档官方动态（云端实时读取）",
        "云端记录ID": candidate.record_id,
        "云端行号": candidate.row_no,
        "腾讯文档读取时间": cloud_read_time,
        "回录身份键": list(candidate.identity_keys),
        "腾讯文档字段": raw_fields,
    }
    if candidate.content_fingerprint:
        raw_data["身份来源"] = "内容指纹"
        raw_data["无原始链接"] = True

        class _NoLinkVideoInfo(VideoInfo):
            """内容指纹条目没有原帖链接，导出时禁止按平台/ID 反向合成 URL。"""

            def public_url(self) -> str:
                return ""

        info_cls = _NoLinkVideoInfo
    else:
        info_cls = VideoInfo
    return info_cls(
        platform=candidate.platform,
        kind=candidate.kind,
        video_id=candidate.video_id,
        title=title,
        description=description,
        author=_cell_text(row.get("发布账号")).strip(),
        author_id=_weibo_uid(row) if candidate.platform == "weibo" else "",
        duration=_parse_duration(row.get("作品时长")),
        cover_url=_first_url(row.get("封面图")),
        video_url=candidate.page_url,
        publish_time=bridge._datetime_text(candidate.publish_date),
        raw_url=candidate.page_url,
        raw_data=raw_data,
        fetched_at=fetched_at,
    )


_VERIFY_FAILED = "回录写入后校验失败，本条已写入文件保留；请核对后再处理下一条"


def _validate_candidate(candidate: BackfillCandidate) -> None:
    """单条写入前的候选完整性校验，防止绕过计划直接构造异常候选。"""
    if not isinstance(candidate, BackfillCandidate):
        raise BackfillError("回录条目校验失败，已停止回录")
    if candidate.platform not in PLATFORMS:
        raise BackfillError("回录条目校验失败，已停止回录")
    if not isinstance(candidate.row_no, int) or isinstance(candidate.row_no, bool) or candidate.row_no <= 0:
        raise BackfillError("回录条目校验失败，已停止回录")
    if not str(candidate.record_id).strip() or not str(candidate.title).strip():
        raise BackfillError("回录条目校验失败，已停止回录")
    if _parse_date(candidate.publish_date) is None:
        raise BackfillError("回录条目校验失败，已停止回录")
    if candidate.kind not in ("video", "dynamic", "image"):
        raise BackfillError("回录条目校验失败，已停止回录")
    if not candidate.identity_keys or not all(
            isinstance(key, str) and key.startswith(candidate.platform + ":")
            for key in candidate.identity_keys):
        raise BackfillError("回录条目校验失败，已停止回录")
    if candidate.content_fingerprint:
        if candidate.page_url or not candidate.video_id.startswith(_FINGERPRINT_PREFIX):
            raise BackfillError("回录条目校验失败，已停止回录")
        digest = candidate.video_id[len(_FINGERPRINT_PREFIX):]
        if not digest or f"{candidate.platform}:tcdoc:{digest}" not in candidate.identity_keys:
            raise BackfillError("回录条目校验失败，已停止回录")
    else:
        if not candidate.page_url.startswith(("http://", "https://")):
            raise BackfillError("回录条目校验失败，已停止回录")
        own = _platform_id_key(candidate.platform, candidate.video_id)
        if not own or own not in candidate.identity_keys:
            raise BackfillError("回录条目校验失败，已停止回录")


def _verify_written_single(root: Path, results: dict,
                           info, candidate: BackfillCandidate) -> None:
    """单条写入后按实际返回路径读回，逐字段核对后再允许进入下一条。"""
    matched = 0
    try:
        for paths in results.values():
            for raw_path in paths:
                path = Path(raw_path)
                if not path.resolve().is_relative_to(root) or not path.is_file():
                    raise BackfillError(_VERIFY_FAILED)
                if path.suffix.lower() != ".json" or path.name.endswith("_raw.json"):
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
                item = data[0] if isinstance(data, list) and data else data
                if not isinstance(item, dict):
                    raise BackfillError(_VERIFY_FAILED)
                if (str(item.get("平台") or "") != info.platform
                        or str(item.get("视频ID") or "") != str(info.video_id)):
                    raise BackfillError(_VERIFY_FAILED)
                matched += 1
                if str(item.get("标题") or "") != str(info.title):
                    raise BackfillError(_VERIFY_FAILED)
                written_link = str(item.get("链接") or "")
                if candidate.content_fingerprint:
                    if written_link:
                        raise BackfillError(_VERIFY_FAILED)
                elif written_link != candidate.page_url:
                    # 写入器会把部分平台链接规范化为站内标准形式（如抖音图文转 /video/），
                    # 但必须仍能解析出本条的身份键，不能指向另一作品。
                    try:
                        written_keys = set(identities(
                            "posts", _IDENTITY_NAMES, {"作品链接": written_link}))
                    except Exception:
                        written_keys = set()
                    if not written_keys or not written_keys.intersection(candidate.identity_keys):
                        raise BackfillError(_VERIFY_FAILED)
                if str(item.get("原始URL") or "") != candidate.page_url:
                    raise BackfillError(_VERIFY_FAILED)
                if not str(item.get("发布时间") or "").startswith(candidate.publish_date):
                    raise BackfillError(_VERIFY_FAILED)
                raw = item.get("原始数据")
                if not isinstance(raw, dict):
                    raise BackfillError(_VERIFY_FAILED)
                if raw.get("来源") != "腾讯文档官方动态快照":
                    raise BackfillError(_VERIFY_FAILED)
                if list(raw.get("回录身份键") or []) != list(candidate.identity_keys):
                    raise BackfillError(_VERIFY_FAILED)
                if candidate.content_fingerprint:
                    if raw.get("身份来源") != "内容指纹" or raw.get("无原始链接") is not True:
                        raise BackfillError(_VERIFY_FAILED)
    except BackfillError:
        raise
    except Exception as exc:
        raise BackfillError(_VERIFY_FAILED) from exc
    if matched != 1:
        raise BackfillError(_VERIFY_FAILED)


def apply_candidate(plan: BackfillPlan, candidate: BackfillCandidate, *,
                    cancel: Callable[[], bool] | None = None,
                    now: datetime | None = None) -> BackfillResult:
    """逐条回录一条候选：校验候选 → 复核本地 → 单条写入 → 读回校验。

    不接受批量平台或批量候选；每条调用最多写入一条，读回校验通过才返回完成。
    """
    if not isinstance(plan, BackfillPlan):
        raise BackfillError("回录计划无效，请重新打开回录窗口")
    if not isinstance(candidate, BackfillCandidate) or not any(
            item is candidate for item in plan.candidates):
        raise BackfillError("回录条目校验失败，已停止回录")
    _validate_candidate(candidate)
    if cancel and cancel():
        return BackfillResult(1, 0, 0, True, 0)
    root = _safe_export_root(plan.export_root)
    try:
        fresh = _load_local_index(root, candidate.platform, cancel)
    except InterruptedError:
        return BackfillResult(1, 0, 0, True, 0)
    if cancel and cancel():
        return BackfillResult(1, 0, 0, True, 0)
    if _candidate_matches_index(candidate, fresh):
        return BackfillResult(1, 0, 1, False, 0)
    if cancel and cancel():
        return BackfillResult(1, 0, 0, True, 0)

    stamp = now or datetime.now(bridge.BEIJING_TZ)
    fetched_at = stamp.strftime("%Y-%m-%d %H:%M:%S")
    info = _candidate_to_info(candidate, fetched_at=fetched_at,
                              cloud_read_time=plan.snapshot_time)
    from exporters import writer
    try:
        results, _skipped_files = writer.export_per_video(
            [info], output_dir=str(root), formats=["json", "xlsx", "md"],
            skip_existing=True)
    except BackfillError:
        raise
    except Exception as exc:
        raise BackfillError(
            "回录写入失败，本条未通过校验；请检查导出目录可写后重试") from exc
    _verify_written_single(root, results, info, candidate)
    return BackfillResult(1, 1, 0, False,
                          sum(len(paths) for paths in results.values()))


def format_summary(plan: BackfillPlan) -> str:
    """给窗口使用的纯文本汇总（不含本地路径）。"""
    fingerprint = plan.total_fingerprint_importable
    fingerprint_text = (f"（其中无原链接按内容指纹 {fingerprint:,} 条）"
                        if fingerprint else "")
    return (f"云端 {plan.total_cloud:,} 条；已在本地 {plan.total_existing:,} 条；"
            f"可回录 {plan.total_importable:,} 条{fingerprint_text}；"
            f"缺身份 {plan.total_no_identity:,} 条；"
            f"云端重复 {plan.total_duplicate:,} 条")
