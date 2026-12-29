"""采集记录的归档字段解析。纯 L3，完整重建与局部更新共用。"""

import os
import re
from . import asset_archive, asset_index
from .asset_images import pic_urls_from_data
from .asset_records import norm_dy_source_link as _norm_dy_source_link


def parse_duration(text) -> int:
    """json「时长」字段 → 秒。兼容 'M:SS' / 'H:MM:SS' / 纯数字秒。"""
    s = str(text or "").strip()
    if not s:
        return 0
    if re.fullmatch(r"\d+", s):
        return int(s)
    parts = s.split(":")
    if len(parts) > 3 or not all(p.isdigit() for p in parts):
        return 0
    vals = [int(p) for p in parts]
    if len(vals) == 3:
        return vals[0] * 3600 + vals[1] * 60 + vals[2]
    if len(vals) == 2:
        return vals[0] * 60 + vals[1]
    return vals[0]


def build_entry(path, data, raw, *, has_raw):
    """解析单个 json → 条目（含缓存用派生字段）；解析失败/格式不符返回 None。"""
    name = os.path.basename(path)
    stem = name[:-5] if name.lower().endswith(".json") else os.path.splitext(name)[0]
    dir_name = os.path.basename(os.path.dirname(path))
    # 平台：子目录从目录名（新旧结构均可），根目录旧平铺从文件名末段
    platform = asset_archive.archive_platform(dir_name)
    if not platform:
        parts = stem.rsplit("_", 1)
        platform = asset_archive.archive_platform(parts[1]) if len(parts) == 2 else ""
        platform = platform or "unknown"
    date_part = asset_archive.valid_date(stem[:8])
    try:
        play = int(data.get("阅览量", 0) or 0) if platform == "weibo" else int(data.get("播放量", 0) or 0)
        title = str(data.get("标题") or "")
        entry = {
            "platform": platform,
            "video_id": str(data.get("视频ID") or "").strip(),
            "title": title,
            "description": str(data.get("正文") or ""),
            "author": str(data.get("作者") or ""),
            "play_count": play,
            "like_count": int(data.get("点赞数", 0) or 0),
            "comment_count": int(data.get("评论数", 0) or 0),
            "cover_url": str(data.get("封面URL") or ""),
            "duration": parse_duration(data.get("时长", "")),
            "publish_time": str(data.get("发布时间") or ""),
            "video_url": _norm_dy_source_link(platform,
                                              str(data.get("视频ID", "") or ""),
                                              str(data.get("链接") or "")),
            "raw_url": str(data.get("原始URL") or ""),
            "raw_data": {},     # 占 json 体积 95%，不进缓存；需要时 _ensure_raw 现读
            "fetched_at": str(data.get("获取时间") or ""),
            "date_part": date_part,
            "file_path": path,
            "media_files": [],
            "_v": asset_index.VER,
            "_record_schema": asset_archive.RECORD_SCHEMA,
        }
    except Exception:
        return None
    # 伴随文件和主记录使用相同的根目录、句柄、体积与解析限制。
    embedded = data.get("原始数据")
    embedded = embedded if isinstance(embedded, dict) else {}
    if raw is None:
        if has_raw:
            entry["archive_metadata_issue"] = "原始资料无法核对"
        raw = embedded
    # B站类型标记：动态 video_id=dyn_*（或 t.bilibili.com 链接），视频 BV/av 开头
    if platform == "bilibili":
        vid = str(entry["video_id"])
        link = entry["video_url"]
        entry["is_dynamic"] = (vid.startswith("dyn_") or "t.bilibili.com" in link)
        # 动态 json 内嵌原始数据里有它指向的投稿 bvid（AV 动态）：
        # 记下来供列表去重（同一条内容常被存成「动态」和「视频」两条）
        original = raw if raw.get("type") else embedded
        entry["_archive_av"] = str(original.get("type") or "").upper() == "DYNAMIC_TYPE_AV"
        archive = original
        for key in ("modules", "module_dynamic", "major", "archive"):
            archive = archive.get(key) if isinstance(archive, dict) else None
        bvid = archive.get("bvid") if isinstance(archive, dict) else None
        entry["_bili_bvid"] = vid if vid.startswith("BV") else str(bvid or "")
    # 派生字段一次算好、随缓存复用（旧实现每次加载都重读 *_raw.json 现算）
    pics, lives = pic_urls_from_data(raw)
    entry["expected_imgs"] = len(pics)
    entry["_pic_n"] = len(pics)
    entry["_live_n"] = len(lives)
    entry["_raw_video"] = raw_has_video(raw) or raw_has_video(embedded)
    entry["_video_source"] = known_video(entry)
    entry["_text_only"] = text_only(entry)
    return entry


def raw_has_video(raw) -> bool:
    """raw_data 里是否含视频直链（微博 page_info.media_info / fid playinfo）。"""
    if not isinstance(raw, dict):
        return False
    page = raw.get("page_info")
    mi = page.get("media_info") if isinstance(page, dict) else None
    if isinstance(mi, dict) and (mi.get("stream_url") or mi.get("stream_url_hd")):
        return True
    if isinstance(raw.get("urls"), dict) and raw.get("urls"):
        return True
    return bool(raw.get("stream_url"))


def known_video(entry):
    from media_downloader import _is_direct_media_url
    return bool(_is_direct_media_url(entry.get("video_url") or "") or entry.get("_raw_video"))


def text_only(entry):
    vid, platform = entry.get("video_id"), entry.get("platform")
    if (platform == "douyin" and vid) or (platform == "bilibili" and
            ((vid and not entry.get("is_dynamic")) or entry.get("_archive_av"))):
        return False
    if known_video(entry):
        return False
    if platform == "xiaohongshu" and any("xiaohongshu.com" in (entry.get(k) or "")
                                          for k in ("video_url", "raw_url")):
        return False
    cover = (entry.get("cover_url") or "").strip()
    if cover and not (platform == "weibo" and "pc.us.sinaimg.cn" in cover):
        return False
    return not entry.get("_pic_n") and not entry.get("_live_n")
