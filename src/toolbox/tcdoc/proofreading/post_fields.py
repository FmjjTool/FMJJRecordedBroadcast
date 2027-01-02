"""官方动态上传/回填共用的字段归一（校对层单一来源）。

「上传动态」和「已有行字段回填」都通过这里生成同一套表格字段：
标题、正文、作者、平台、类型、发布位置、发布时间、时长、作品链接、动态链接。
不再由比对窗口或回填模块各自拼一套原始本地字段。
"""
from __future__ import annotations

from collections import OrderedDict
import re

from .. import bridge
from . import matching

# 与校对层 service._POST_AUTOMATIC_FIELDS 保持同一组列；仅本地可计算的上传动态字段。
UPLOAD_COLUMNS = (
    "作品标题", "发布时间", "发布平台", "发布账号", "作品时长", "作品内容",
    "发布位置", "动态类型", "动态链接(b站)", "作品链接",
)

DEFAULT_COLUMNS = OrderedDict((
    ("content", "作品内容"),
    ("author", "发布账号"),
    ("published_at", "发布时间"),
    ("link", "作品链接"),
    ("title", "作品标题"),
    ("platform", "发布平台"),
    ("kind", "动态类型"),
    ("position", "发布位置"),
    ("duration", "作品时长"),
    ("dyn_link", "动态链接(b站)"),
))
CANONICAL_FIELDS = tuple(DEFAULT_COLUMNS)
FIELD_LABELS = {
    "content": "正文",
    "author": "作者",
    "published_at": "发布时间",
    "link": "链接",
    "title": "标题",
    "platform": "平台",
    "kind": "类型",
    "position": "发布位置",
    "duration": "时长",
    "dyn_link": "动态链接",
}
COLUMN_TO_CANONICAL = {column: canonical for canonical, column in DEFAULT_COLUMNS.items()}


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def duration_seconds(value) -> int:
    """本地「时长」导出值 → 秒；支持 m:ss / h:mm:ss / X小时Y分Z秒 / 纯数字。"""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (int, float)):
        number = float(value)
        if 0 <= number <= 1_000_000_000:
            return int(number)
        return 0
    text = str(value).strip()
    if not text:
        return 0
    if text.isdigit() and len(text) <= 9:
        return int(text)
    match = re.fullmatch(r"(?:(\d+):)?(\d{1,3}):(\d{2})", text)
    if match:
        hours = int(match.group(1) or 0)
        minutes = int(match.group(2))
        seconds = int(match.group(3))
        total = hours * 3600 + minutes * 60 + seconds
        return total if total <= 1_000_000_000 else 0
    match = re.fullmatch(r"(?:(\d+)\s*小时)?\s*(?:(\d+)\s*分)?\s*(?:(\d+)\s*秒)?",
                         text)
    if match and any(match.groups()):
        hours, minutes, seconds = (int(part or 0) for part in match.groups())
        total = hours * 3600 + minutes * 60 + seconds
        return total if total <= 1_000_000_000 else 0
    return 0


def duration_compare_value(value) -> int | None:
    """把云端/本地作品时长归一成秒；无法识别时返回 None。"""
    text = _text(value)
    if not text:
        return None
    if text in {"0", "0秒"}:
        return 0
    if text.isdigit():
        return int(text)
    parsed = duration_seconds(text)
    if parsed:
        return parsed
    if re.fullmatch(r"0+\s*秒", text):
        return 0
    return None


def fill_type_defaults(row: dict, platform: str, kind: str, has_images: bool) -> None:
    """表里投票算不出「动态类型 / 发布位置」时按内容兜底（上传与回填共用）。"""
    if kind == "video" and platform != "weibo":
        # 视频条目不能被同平台历史「图文」投票带偏；云端选项就是「视频投稿」。
        row["动态类型"] = "视频投稿"
    elif not row.get("动态类型"):
        if platform == "weibo":
            row["动态类型"] = "图文" if has_images else "文字"
        elif kind == "video":
            row["动态类型"] = "视频投稿"
        else:
            row["动态类型"] = "图文" if has_images else "动态"
    if not row.get("发布位置"):
        row["发布位置"] = "动态" if (kind == "dynamic" or platform == "weibo") else "主页"


def normalize_upload_links(row: dict, item: dict) -> None:
    """按上传动态口径补齐并规范化作品链接 / 动态链接(b站)。"""
    if not any(row.get(name) for name in bridge.LINK_COLUMNS):
        row["作品链接"] = bridge._norm_url(item.get("raw_url") or "")
    for name in bridge.LINK_COLUMNS:
        if row.get(name):
            row[name] = matching.canonical_link(row[name])


def local_item_for_upload(local_item: dict, platform: str, kind: str,
                          cover_url: str = "") -> dict:
    """本地中文导出条目 → bridge._row_from_group 使用的上传条目结构。"""
    item = local_item if isinstance(local_item, dict) else {}
    return {
        "platform": str(platform or ""),
        "kind": str(kind or ""),
        "video_id": _text(item.get("视频ID")),
        "title": _text(item.get("标题")),
        "description": _text(item.get("正文") or item.get("作品内容")),
        "author": _text(item.get("作者") or item.get("发布账号")),
        "publish_time": _text(item.get("发布时间")),
        "video_url": _text(item.get("链接")),
        "raw_url": _text(item.get("原始URL")),
        "cover_url": _text(cover_url or item.get("封面URL")),
        "images": [],
        "duration": duration_seconds(item.get("时长")),
    }


def upload_values_for_local(local_item: dict, platform: str, kind: str, *,
                            index: dict | None = None,
                            cover_url: str = "",
                            has_images: bool | None = None) -> OrderedDict:
    """按上传动态逻辑生成本地归一后的 10 个回填字段（canonical → 文本）。"""
    item = local_item_for_upload(local_item, platform, kind, cover_url=cover_url)
    if not isinstance(index, dict) or "votes" not in index:
        index = bridge._remote_index([], "", "")
    row = bridge._row_from_group([item], index)
    normalize_upload_links(row, item)
    if has_images is None:
        has_images = bool(item.get("cover_url"))
    fill_type_defaults(row, item["platform"], item["kind"], bool(has_images))
    values = OrderedDict()
    for canonical, column in DEFAULT_COLUMNS.items():
        values[canonical] = _text(row.get(column))
    return values


def local_values_from_candidate(candidate, *, index: dict | None = None) -> OrderedDict:
    """候选条目的归一值：优先使用计划阶段按同一份云端索引算出的结果。"""
    stored = getattr(candidate, "upload_values", ()) or ()
    if stored:
        values = dict(stored)
        return OrderedDict((canonical, _text(values.get(canonical, "")))
                           for canonical in CANONICAL_FIELDS)
    local_item = getattr(candidate, "local_item", None)
    if not isinstance(local_item, dict):
        return OrderedDict((canonical, "") for canonical in CANONICAL_FIELDS)
    local_copy = dict(local_item)
    if not _text(local_copy.get("视频ID")) and _text(getattr(candidate, "video_id", "")):
        local_copy["视频ID"] = candidate.video_id
    if not _text(local_copy.get("标题")) and _text(getattr(candidate, "title", "")):
        local_copy["标题"] = candidate.title
    if not _text(local_copy.get("链接")) and _text(getattr(candidate, "page_url", "")):
        local_copy["链接"] = candidate.page_url
    if not _text(local_copy.get("发布时间")) and _text(getattr(candidate, "publish_date", "")):
        local_copy["发布时间"] = candidate.publish_date
    cover_url = getattr(candidate, "local_cover_url", "") or ""
    files = getattr(candidate, "local_image_files", ()) or ()
    return upload_values_for_local(
        local_copy, getattr(candidate, "platform", ""), getattr(candidate, "kind", ""),
        index=index, cover_url=cover_url, has_images=bool(files))


def stored_upload_values(values: OrderedDict | dict) -> tuple[tuple[str, str], ...]:
    """转成 frozen dataclass 可保存的不可变二元组。"""
    return tuple((canonical, _text((values or {}).get(canonical, "")))
                 for canonical in CANONICAL_FIELDS)
