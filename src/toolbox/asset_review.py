"""共用一份资源状态用于卡片、筛选和批量计划。输入是已核对的清单，不在筛选时读盘。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from .asset_archive import valid_date, work_key
from .asset_bili_archive import is_live_attachment, missing_covers, video_cover_inventory
from .platform_names import MEDIA_PLATFORM_NAMES


STATUSES = ("全部状态", "待整理", "有副本", "已完整", "缺少封面", "缺少视频", "图片不完整",
            "未下载", "纯文本", "手动不可下载", "无法确认归属", "缺少资料")
WORK_TYPES = ("全部类型", "视频", "图文", "实况图", "纯文本", "资源包", "其他")
FILE_TYPES = {"全部类型": "", "含视频": "video", "含图片": "image", "含音频": "audio", "含其他文件": "other"}
_COVER = re.compile(r"(?:_封面|[._]cover)$", re.I)


@dataclass(frozen=True)
class Review:
    status: str
    kind: str
    reason: str = ""
    copies: int = 0
    missing_covers: int = 0

    @property
    def blocked(self):
        return self.status in ("无法确认归属", "缺少资料") or self.kind == "资源包"

    @property
    def needs_review(self):
        return bool(self.copies) or self.status not in ("已完整", "纯文本", "手动不可下载")

    @property
    def repair_label(self):
        if self.missing_covers:
            return "补封面"
        if self.status == "缺少视频":
            return "补视频"
        if self.status == "图片不完整":
            return "补齐图集" if self.kind == "实况图" else "补图片"
        return ""

    def matches(self, status):
        if status == "待整理":
            return self.needs_review
        if status == "有副本":
            return bool(self.copies)
        return status in ("全部状态", self.status)


def assess(item, *, manual=False):
    files = item.get("media_files") or ()
    copies = len(item.get("archive_copies") or ())
    if item.get("archive_package"):
        return Review("已完整", "资源包")
    videos, photos, lives = [], [], 0
    for media in files:
        if media["type"] == "video":
            if is_live_attachment(media):
                lives += 1
            else:
                videos.append(media)
        elif media["type"] == "image" and (media.get("archive_literal_title")
                                           or not _COVER.search(Path(media["path"]).stem)):
            photos.append(media)
    expected = int(item.get("expected_imgs") or 0)
    expected_live = int(item.get("_live_n") or 0)
    vid = str(item.get("video_id") or "")
    platform = item.get("platform")
    video_source = (item.get("_video_source") or item.get("_raw_video")
                    or (platform == "douyin" and vid and not expected and not expected_live)
                    or (platform == "bilibili" and vid and not vid.startswith("dyn_")
                        and not item.get("is_dynamic")) or item.get("_archive_av"))
    if videos or video_source:
        kind = "视频"
    elif expected_live or lives:
        kind = "实况图"
    elif expected or photos or (item.get("cover_url") and not item.get("_text_only")):
        kind = "图文"
    elif not files and item.get("_text_only"):
        kind = "纯文本"
    else:
        kind = "其他"

    def result(status, reason="", missing=0):
        return Review(status, kind, reason, copies, missing)

    if item.get("archive_conflict"):
        return result("无法确认归属", item["archive_conflict"])
    if item.get("archive_metadata_issue"):
        return result("缺少资料", item["archive_metadata_issue"])
    if not work_key(item) or not str(item.get("file_path") or "").lower().endswith(".json"):
        return result("缺少资料", "缺少平台、作品 ID 或采集记录")
    if str(item.get("author") or "").strip() in ("", "未知"):
        return result("缺少资料", "缺少作者信息")
    if manual:
        return result("手动不可下载", "已手动标记")
    if kind == "纯文本":
        return result("纯文本")
    if not files:
        return result("未下载", "本地暂无媒体")
    if video_source and not videos:
        return result("缺少视频", "只找到图片或实况附件")
    if videos:
        _, missing = video_cover_inventory(files)
        if missing:
            return result("缺少封面", f"{len(missing)} 个视频缺同名封面", len(missing))
    if expected > len(photos) or expected_live > lives:
        gaps = []
        if expected > len(photos):
            gaps.append(f"图片 {len(photos)}/{expected}")
        if expected_live > lives:
            gaps.append(f"实况视频 {lives}/{expected_live}")
        return result("图片不完整", "，".join(gaps))
    return result("已完整")


def action_for(item, review, operation):
    """空值表示跳过。补封面不能降级成重下视频。"""
    if review.blocked:
        return ""
    if operation in ("核验", "上传"):
        return operation if item.get("platform") in MEDIA_PLATFORM_NAMES else ""
    if review.status in ("手动不可下载", "纯文本"):
        return ""
    if operation == "补封面":
        return "复核缺失封面" if review.missing_covers else ""
    if operation != "下载" or item.get("platform") not in MEDIA_PLATFORM_NAMES:
        return ""
    if review.missing_covers:
        return "仅补封面" if missing_covers([item]) else ""
    return {"缺少视频": "补视频", "图片不完整": "补图片或实况视频", "未下载": "下载资源"}.get(review.status, "")


def selection_plan(items, operation, review_for, busy=(), cover_busy=()):
    """按作品去重，返回可执行的 (作品, 动作) 和有理由的跳过项。"""
    seen, todo, skipped = set(), [], []
    for item in items:
        key = work_key(item)
        review = review_for(item)
        action = action_for(item, review, operation)
        if key and key in seen:
            reason = "同一作品已列入"
        elif operation in ("下载", "补封面") and item.get("file_path") in cover_busy:
            reason = "正在补封面"
        elif operation in ("下载", "补封面") and item.get("file_path") in busy:
            reason = "下载中"
        elif action:
            seen.add(key)
            todo.append((item, action))
            continue
        elif review.blocked:
            reason = review.reason or "资源包仅供浏览"
        elif operation == "补封面":
            reason = "没有待补的本地视频封面"
        elif item.get("platform") not in MEDIA_PLATFORM_NAMES:
            reason = "此平台仅供浏览"
        elif review.missing_covers:
            reason = "请用「补封面」单独复核"
        else:
            reason = review.status
        skipped.append((item, reason))
    return todo, skipped


def date_order(items, descending, *, groups=False):
    """正序倒序都把日期未知的放在最后，同一时间按原顺序展示。"""
    def key(item):
        if groups:
            day = valid_date(item.get("date"))
            return (bool(day) == descending, day, item.get("mtime") or "")
        digits = re.sub(r"\D", "", str(item.get("publish_time") or ""))
        stamp = digits[:14] if valid_date(digits[:8]) else valid_date(item.get("date_part"))
        return (bool(stamp) == descending, stamp.ljust(14, "0"))
    return sorted(items, key=key, reverse=descending)


def matches_text(item, keyword):
    if not keyword:
        return True
    if any(keyword in str(item.get(k) or "").casefold()
           for k in ("title", "author", "video_id", "description", "src_dir")):
        return True
    if any(keyword in Path(path).name.casefold()
           for path in (item.get("file_path"), *item.get("archive_records", ())) if path):
        return True
    return any(keyword in (m.get("name") or Path(m["path"]).name).casefold()
               for field in ("media_files", "archive_copies") for m in item.get(field) or ())


def filter_groups(groups, kind, keyword, descending):
    """按聚合条目筛选，命中后仍保留同一产物的所有附件。"""
    media_type = FILE_TYPES.get(kind)
    keyword = keyword.casefold().replace("\\", "/")
    def match(group):
        files = group.get("files") or ()
        if media_type and not any(f["type"] == media_type for f in files):
            return False
        return (not keyword or keyword in group["title"].casefold()
                or any(keyword in _relative_file(f) for f in files))
    return date_order((group for group in groups if match(group)), descending, groups=True)


def _relative_file(file):
    path = f"{file.get('rel_dir') or ''}/{file['name']}" if file.get("name") else file["path"]
    return path.replace("\\", "/").casefold()
