"""WebUI 采集工具执行：评论区抓取（抖音 / B站 / 微博）与公众号解析导出。

复用桌面端同一套 L4 引擎（`toolbox.bili_comments` / `douyin_comments` /
`weibo_comments` / `platforms.wechat_article` / `exporters.wechat_writer`），
输出目录与桌面一致（`<导出目录>/评论区/<平台>/<视频ID>/`、公众号分类目录）。
评论区长图与原始数据按勾选生成；PDF 公众号导出依赖桌面 Qt 渲染，Web 端不提供。
本模块 Qt-free。
"""

from __future__ import annotations

import importlib
import json
import math
import time
from pathlib import Path

from .output_privacy import (
    MAX_RESPONSE_BYTES, MAX_RESPONSE_DEPTH, MAX_RESPONSE_NODES, MAX_TEXT_BYTES,
    clean_text, json_bytes, public_payload,
)

_COMMENT_BACKENDS = {
    "douyin": ("toolbox.douyin_comments", "抖音"),
    "bili": ("toolbox.bili_comments", "B站"),
    "weibo": ("toolbox.weibo_comments", "微博"),
}
_PLATFORM_DIRS = {"douyin": "抖音", "bili": "B站", "weibo": "微博"}
_IMAGE_MODES = ("all", "has", "text")
_SORTS = ("default", "likes", "time")
_WECHAT_FORMATS = {"html": "HTML", "docx": "Word", "md": "Markdown"}


class CollectToolCancelled(Exception):
    """抓取任务被取消。"""


def _public_text(value):
    try:
        cleaned = clean_text(value)
        if type(cleaned) is not str or json.loads(json_bytes(cleaned)) != cleaned:
            raise ValueError
        return cleaned
    except Exception:
        raise ValueError() from None

def _require_control(original, public, path):
    if not path:
        if (type(original) not in (str, int, float, bool, type(None))
                or type(public) is not type(original) or public != original):
            raise ValueError
        return
    key, *rest = path
    if key == "*":
        if (type(original) is not list or type(public) is not list
                or len(public) != len(original)):
            raise ValueError
        for before, after in zip(original, public):
            _require_control(before, after, rest)
        return
    if (type(original) is not dict or type(public) is not dict
            or key not in original or key not in public):
        raise ValueError
    _require_control(original[key], public[key], rest)

def _public_response(value, controls=()):
    try:
        result = json.loads(json_bytes(public_payload(value)))
        if type(result) is not dict:
            raise ValueError
        for path in controls:
            _require_control(value, result, path)
        return result
    except Exception:
        raise ValueError() from None

class _OutputCallback:
    def __init__(self, consumer, emit):
        self._consumer = consumer
        self._emit = emit

    def __bool__(self):
        return bool(self._consumer)

    def __call__(self, *args):
        return self._emit(*args)

def _public_log(consumer):
    if consumer is None:
        return None

    def log(message):
        try:
            text = _public_text(message)
            if len(text.encode("utf-8")) > 16 * 1024:
                return
            output = _public_response({"message": text})
            final = output["message"]
            if type(final) is not str or final != text:
                return
        except Exception:
            return
        consumer(final)
    return _OutputCallback(consumer, log)

def _public_progress(consumer):
    if consumer is None:
        return None

    def progress(done, total, message):
        try:
            if (type(done) not in (int, float) or type(total) not in (int, float)
                    or type(done) is float and not math.isfinite(done)
                    or type(total) is float and not math.isfinite(total)):
                return
            text = _public_text(message)
            if len(text.encode("utf-8")) > 16 * 1024:
                return
            output = _public_response({"done": done, "total": total, "text": text})
            values = output["done"], output["total"], output["text"]
            if (type(values[0]) is not type(done) or values[0] != done
                    or type(values[1]) is not type(total) or values[1] != total
                    or type(values[2]) is not str or values[2] != text):
                return
        except Exception:
            return
        consumer(*values)
    return _OutputCallback(consumer, progress)

def _emoji_snapshot(value):
    """Freeze only bounded built-in JSON output, without object protocols."""
    nodes = size = 0
    active = set()
    def walk(item, depth=0):
        nonlocal nodes, size
        nodes += 1
        if nodes > MAX_RESPONSE_NODES or depth > MAX_RESPONSE_DEPTH:
            raise ValueError()
        kind = type(item)
        if kind is str:
            if len(item) > MAX_TEXT_BYTES:
                raise ValueError()
            encoded_size = len(item.encode("utf-8"))
            size += encoded_size
            if encoded_size > MAX_TEXT_BYTES or size > MAX_RESPONSE_BYTES:
                raise ValueError()
            return item
        if item is None or kind is bool:
            return item
        if kind is int and item.bit_length() <= 4096:
            return item
        if kind is float and math.isfinite(item):
            return item
        if kind not in (dict, list) or id(item) in active:
            raise ValueError()
        if len(item) * (2 if kind is dict else 1) > MAX_RESPONSE_NODES - nodes:
            raise ValueError()
        active.add(id(item))
        try:
            if kind is list:
                return [walk(child, depth + 1) for child in item]
            result = {}
            for key, child in item.items():
                if type(key) is not str:
                    raise ValueError()
                result[walk(key, depth + 1)] = walk(child, depth + 1)
            return result
        finally:
            active.remove(id(item))
    return walk(value)


def _same_emoji_output(before, after, path=()):
    if type(before) is not type(after):
        return False
    kind = type(before)
    if kind is dict:
        return (list(before) == list(after) and
                all(_same_emoji_output(before[key], after[key], path + (key,))
                    for key in before))
    if kind is list:
        return (len(before) == len(after) and
                all(_same_emoji_output(left, right, path + (index,))
                    for index, (left, right) in enumerate(zip(before, after))))
    if kind is str and (path == ("describe",) or
            len(path) == 3 and path[0] == "items" and
            type(path[1]) is int and path[2] == "name"):
        return True
    if kind is float and before == 0 and after == 0:
        return math.copysign(1.0, before) == math.copysign(1.0, after)
    return before == after


def _emoji_response(value):
    try:
        snapshot = _emoji_snapshot(value)
        public = json.loads(json_bytes(public_payload(snapshot)))
        if type(public) is not dict or not _same_emoji_output(snapshot, public):
            raise ValueError()
        return public
    except Exception:
        raise ValueError() from None


def _comments_mode(payload: dict, platform: str) -> str:
    """兼容旧客户端自动识别；显式模式只接受当前平台支持的值。"""
    mode = str(payload.get("mode") or "").strip()
    if mode not in ("", "video", "author"):
        raise ValueError("不支持的抓取模式，请选择视频或作者")
    if mode == "author" and platform != "douyin":
        raise ValueError("当前平台仅支持视频模式")
    return mode


def ensure_comments(payload: dict) -> None:
    """抓取前校验（请求线程执行，失败直接 400）。"""
    platform = str(payload.get("platform") or "douyin").strip()
    if platform not in _COMMENT_BACKENDS:
        raise ValueError("未知平台，只支持抖音 / B站 / 微博")
    mode = _comments_mode(payload, platform)
    if not str(payload.get("url") or "").strip():
        raise ValueError("请输入作者主页链接或 sec_uid" if mode == "author"
                         else "请输入视频链接或 ID")
    if not payload.get("png", True) and not payload.get("raw", True):
        raise ValueError("请至少选择一种导出内容（长图 / 原始数据）")


def ensure_wechat(payload: dict) -> list[str]:
    """公众号解析前校验：识别链接与导出格式。"""
    from platforms.wechat_article import extract_urls

    urls = extract_urls(str(payload.get("text") or ""))
    if not urls:
        raise ValueError("未识别到公众号文章链接（需 mp.weixin.qq.com 链接）")
    if len(urls) > 30:
        raise ValueError("单次最多 30 篇文章，请分批")
    formats = [str(item) for item in (payload.get("formats") or [])
               if str(item) in _WECHAT_FORMATS]
    if not formats:
        raise ValueError("请至少选择一种导出格式（HTML / Word / Markdown）")
    return urls


def comments_run(payload: dict, on_progress=None, on_log=None,
                 is_cancelled=None, *, output=None) -> dict:
    """抓取评论区并按勾选导出长图 / 原始数据。"""
    if output is None or not callable(getattr(output, "checkpoint", None)):
        raise ValueError("导出资源保护不可用，请从任务服务启动") from None
    output.checkpoint()
    from toolbox.config_manager import export_category_path, get_export_dir_readonly

    platform = str(payload.get("platform") or "douyin").strip()
    if platform not in _COMMENT_BACKENDS:
        raise ValueError("未知平台，只支持抖音 / B站 / 微博")
    mode = _comments_mode(payload, platform)
    text = str(payload.get("url") or "").strip()
    if not text:
        raise ValueError("请输入作者主页链接或 sec_uid" if mode == "author"
                         else "请输入视频链接或 ID")
    try:
        pages = int(payload.get("pages") or 5)
    except (TypeError, ValueError):
        pages = 5
    pages = max(1, min(pages, 50))
    save_png = bool(payload.get("png", True))
    save_raw = bool(payload.get("raw", True))
    if not (save_png or save_raw):
        raise ValueError("请至少选择一种导出内容（长图 / 原始数据）")
    keyword = str(payload.get("keyword") or "").strip()
    user = str(payload.get("user") or "").strip()
    image_mode = str(payload.get("image_mode") or "all")
    if image_mode not in _IMAGE_MODES:
        image_mode = "all"
    sort_by = str(payload.get("sort_by") or "default")
    if sort_by not in _SORTS:
        sort_by = "default"
    try:
        min_likes = int(payload.get("min_likes") or 0)
    except (TypeError, ValueError):
        min_likes = 0
    min_likes = max(0, min(min_likes, 10 ** 8))

    module_name, platform_name = _COMMENT_BACKENDS[platform]
    be = importlib.import_module(module_name)
    kind, vid = be.parse_input(text)
    if not kind or not vid:
        raise ValueError("无法识别输入（需要视频链接或 ID）")
    if mode == "author" and kind != "sec_uid":
        raise ValueError("作者模式需要抖音作者主页链接或 sec_uid")
    if mode == "video" and kind == "sec_uid":
        raise ValueError("视频模式需要视频链接或 ID；作者主页请切换为作者模式")
    _log(on_log, f"{platform_name} · 识别到 {kind}：{vid}")

    plan = []
    if kind == "sec_uid" and hasattr(be, "fetch_author_videos"):
        try:
            count = int(payload.get("count") or 3)
        except (TypeError, ValueError):
            count = 3
        count = max(1, min(count, 20))
        _log(on_log, f"获取作者视频列表（最多 {count} 个）…")
        targets = be.fetch_author_videos(vid, count)
        if not targets:
            raise RuntimeError("未获取到作者视频列表（链接无效或被风控拦截）")
        plan = [(item[0], item[1], None) for item in targets]
    elif kind == "dynamic" and hasattr(be, "fetch_dynamic_info"):
        _log(on_log, "校验动态…")
        info = be.fetch_dynamic_info(vid)
        if not info.get("exists") and not info.get("unknown"):
            raise RuntimeError(f"动态不存在（ID {vid}）")
        plan = [(info.get("comment_id") or vid, info.get("desc") or "",
                 info.get("comment_type") or 17)]
    else:
        _log(on_log, "校验视频…")
        info = be.fetch_video_info(vid) if hasattr(be, "fetch_video_info") else {}
        if isinstance(info, dict) and not info.get("exists", True) \
                and not info.get("unknown"):
            raise RuntimeError(f"视频不存在（ID {vid}）")
        desc = info.get("desc") if isinstance(info, dict) else ""
        plan = [(vid, desc or "", None)]

    total = len(plan)
    output.checkpoint()
    export_root = Path(get_export_dir_readonly()).absolute()
    root = export_category_path("video_comments", export_root)
    videos = []
    files = []
    for index, (fetch_id, desc, ctype) in enumerate(plan, 1):
        _check_cancelled(is_cancelled)
        _progress(on_progress, index - 1, total,
                  f"视频 {index}/{total}：{desc or fetch_id}")
        _log(on_log, f"[{index}/{total}] 抓取评论：{desc or fetch_id}")
        display_id = str(vid if kind == "dynamic" else fetch_id)
        if (not display_id or len(display_id) > 128 or display_id in {".", ".."}
                or display_id.endswith((".", " "))
                or any(ch in display_id for ch in "\\/:*?\"<>|\x00\r\n")
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in display_id)):
            raise ValueError("平台对象标识不符合安全策略")
        kwargs = {"pages": pages, "progress": lambda msg, cur=0, tot=0:
                  _log(on_log, str(msg))}
        if ctype is not None:
            kwargs["ctype"] = ctype
        comments = list(be.fetch_comments(fetch_id, **kwargs) or [])
        filtered = comments
        if keyword or user or image_mode != "all" or min_likes \
                or sort_by != "default":
            filtered = list(be.filter_comments(
                comments, keyword=keyword, user=user, image_mode=image_mode,
                min_likes=min_likes, sort_by=sort_by) or [])
        image_count = sum(len(be.image_urls(item)) for item in comments) \
            if hasattr(be, "image_urls") else 0
        out_dir = root / _PLATFORM_DIRS.get(platform, platform) / display_id
        produced = []
        output.checkpoint()
        if save_raw and filtered:
            be.save_raw(filtered, out_dir,
                        progress=lambda msg, cur=0, tot=0: None,
                        output=output)
            produced.append("原始数据")
        if save_png and filtered:
            meta = {
                "platform": platform_name,
                "video_desc": desc or display_id,
                "filter_desc": _filter_desc(keyword, user, image_mode,
                                            min_likes, sort_by),
                "stats": {"total": len(comments)},
            }
            out_png = out_dir / f"评论区_{display_id}.png"
            be.export_comments_png(filtered, meta, out_png,
                                   output=output)
            produced.append(out_png.name)
        if produced:
            files.append({"video": display_id,
                          "dir": _rel(out_dir, export_root),
                          "items": produced})
        videos.append({"id": display_id, "desc": desc or "",
                       "total": len(comments), "exported": len(filtered),
                       "images": image_count})
        _log(on_log, f"  共 {len(comments)} 条评论，导出 {len(filtered)} 条")
    _progress(on_progress, total, total, "抓取完成")
    comment_total = sum(item["total"] for item in videos)
    exported_total = sum(item["exported"] for item in videos)
    return _public_response({
        "platform": platform,
        "platform_name": platform_name,
        "videos": videos,
        "files": files,
        "total": comment_total,
        "exported": exported_total,
        "summary": (f"{platform_name} · {len(videos)} 个视频 / {comment_total} 条评论，"
                    f"导出 {exported_total} 条"
                    + ("（可在「产物浏览」查看）" if files else "")),
        "note": "抓取依赖登录态与网络；长图与原始数据写入评论区导出目录。",
    }, controls=(('platform',), ('total',), ('exported',),
                 ('videos', '*', 'id'), ('videos', '*', 'total'),
                 ('videos', '*', 'exported'), ('videos', '*', 'images'),
                 ('files', '*', 'video'), ('files', '*', 'dir'),
                 ('files', '*', 'items', '*')))


def douyin_emoji_fetch(payload: dict, *, workflow) -> dict:
    """Thin L2 delegation; the L3 owner retains trusted URLs and identity."""
    return _emoji_response(workflow.fetch(payload))


def douyin_emoji_download(payload: dict, *, workflow, submit) -> dict:
    """Download the selected server snapshot; never refetch from room input."""
    return _emoji_response(workflow.start_download(payload, submit=submit))


def _filter_desc(keyword, user, image_mode, min_likes, sort_by) -> str:
    parts = []
    if keyword:
        parts.append(f"关键词「{keyword}」")
    if user:
        parts.append(f"昵称「{user}」")
    if image_mode != "all":
        parts.append("仅带图" if image_mode == "has" else "仅纯文字")
    if min_likes:
        parts.append(f"点赞≥{min_likes}")
    if sort_by != "default":
        parts.append("按点赞排序" if sort_by == "likes" else "按时间排序")
    return "、".join(parts) or "未筛选"


def wechat_run(payload: dict, on_progress=None, on_log=None,
               is_cancelled=None) -> dict:
    """兼容原公众号导出入口，复用同一归档/导出用例。"""
    from toolbox import wechat_library
    ensure_wechat(payload)
    formats = [str(f) for f in payload.get("formats", [])
               if str(f) in _WECHAT_FORMATS]
    result = wechat_library.export_links(
        str(payload.get("text") or ""), formats,
        on_progress=_public_progress(on_progress), on_log=_public_log(on_log),
        is_cancelled=is_cancelled)
    if result.get("cancelled"):
        raise CollectToolCancelled("任务已取消")
    return _public_response({key: result[key] for key in ("ok", "failed", "summary")}, controls=(('ok',), ('failed',)))


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix() + "/"
    except ValueError:
        return path.name + "/"


def _check_cancelled(is_cancelled) -> None:
    if is_cancelled and is_cancelled():
        raise CollectToolCancelled("任务已取消")


def _log(on_log, text) -> None:
    if on_log and text:
        _public_log(on_log)(str(text))


def _progress(on_progress, done, total, text) -> None:
    if on_progress:
        _public_progress(on_progress)(done, total, text)
