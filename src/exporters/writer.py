"""
导出模块 - 支持 JSON / XLSX / MD 格式。

单条资产 JSON 的唯一写入 owner；它是资产磁盘视图的源数据，asset_index 为派生缓存。
指数回填只修改已有单条导出的指标和来源元数据，保持原导出格式/schema 不变。
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import tempfile
import time
import threading
from datetime import datetime
from typing import Callable, Optional
from toolbox.durable_io import exclusive_file_lock

_metric_patch_lock = threading.Lock()


class _RenderBudget:
    """Web exports validate primitive input before rendering or expansion."""
    def __init__(self, output):
        self.output = output
        self.nodes = self.bytes = self.rows = 0
        self.infos = set()
        self.comments = set()
        self.lock = threading.RLock()
        self.public_models = {}
        self.public_comments = {}
        self.public_ids = set()
        try:
            from toolbox import output_privacy
            if (not callable(output_privacy.clean_text)
                    or not callable(output_privacy._secret_key)):
                output.reject()
            self.privacy = output_privacy
        except Exception:
            output.reject()

    def text(self, value):
        self.output.checkpoint()
        try:
            if self.privacy._URL.fullmatch(value):
                value = self.privacy._public_url(value)
            cleaned = self.privacy.clean_text(value)
            if type(cleaned) is not str:
                self.output.reject()
            self.graph(cleaned)
            return cleaned
        except Exception:
            self.output.reject()

    def public_value(self, value):
        """Copy the validated primitive graph; never redact caller-owned data."""
        self.graph(value)

        def walk(item):
            self.output.checkpoint()
            kind = type(item)
            if kind is str:
                return self.text(item)
            if kind is list:
                return [walk(child) for child in item]
            if kind is dict:
                result = {}
                for key, child in item.items():
                    try:
                        hidden = self.privacy._secret_key(key)
                    except Exception:
                        self.output.reject()
                    if hidden:
                        continue
                    cleaned_key = self.text(key)
                    if cleaned_key in result:
                        self.output.reject()
                    result[cleaned_key] = walk(child)
                return result
            return item

        return walk(value)

    def models(self, values):
        from platforms.base import VideoInfo
        self.info_list(values)
        result = []
        with self.lock:
            for info in values:
                if id(info) in self.public_ids:
                    result.append(info)
                    continue
                saved = self.public_models.get(id(info))
                if saved is None:
                    fields = {name: getattr(info, name)
                              for name in VideoInfo.__dataclass_fields__}
                    cleaned = self.public_value(fields)
                    # Public identities remain exact; a credential-shaped ID is
                    # rejected rather than turned into another network target.
                    if (cleaned.get('video_id') != info.video_id
                            or cleaned.get('platform') != info.platform):
                        self.output.reject()
                    safe = VideoInfo(**cleaned)
                    saved = self.public_models[id(info)] = (info, safe)
                    self.public_ids.add(id(safe))
                    self.infos.add(id(safe))
                result.append(saved[1])
        return result

    def safe_comments(self, values):
        self.comment_list(values)
        with self.lock:
            saved = self.public_comments.get(id(values))
            if saved is None:
                safe = self.public_value(values)
                saved = self.public_comments[id(values)] = (values, safe)
                self.public_comments[id(safe)] = (safe, safe)
                self.comments.add(id(safe))
            return saved[1]

    def graph(self, value):
        with self.lock:
            stack = [(value, 0, frozenset())]
            while stack:
                self.output.checkpoint()
                value, depth, ancestors = stack.pop()
                self.nodes += 1
                if depth > 16 or self.nodes > 200000:
                    self.output.reject()
                kind = type(value)
                if kind is str:
                    if len(value) > 1024 * 1024:
                        self.output.reject()
                    self.bytes += len(value.encode('utf-8'))
                    if self.bytes > 32 * 1024 * 1024:
                        self.output.reject()
                elif value is None or kind is bool:
                    pass
                elif kind is int:
                    if value.bit_length() > 64:
                        self.output.reject()
                elif kind is float:
                    if not math.isfinite(value):
                        self.output.reject()
                elif kind in (dict, list):
                    if len(value) > 10000 or id(value) in ancestors:
                        self.output.reject()
                    nested = ancestors | {id(value)}
                    if kind is dict:
                        for key, item in value.items():
                            if type(key) is not str:
                                self.output.reject()
                            stack.append((key, depth + 1, nested))
                            stack.append((item, depth + 1, nested))
                    else:
                        stack.extend((item, depth + 1, nested) for item in value)
                else:
                    self.output.reject()

    def info_list(self, values):
        from platforms.base import VideoInfo
        if type(values) is not list or len(values) > 20000:
            self.output.reject()
        with self.lock:
            for info in values:
                self.output.checkpoint()
                if type(info) is not VideoInfo:
                    self.output.reject()
                if id(info) in self.infos:
                    continue
                fields = vars(info)
                for name, definition in VideoInfo.__dataclass_fields__.items():
                    value = fields.get(name)
                    if name in ('raw_data',):
                        if type(value) is not dict:
                            self.output.reject()
                    elif name in ('tags', 'images', 'live_photos'):
                        if (type(value) is not list or len(value) > 10000
                                or any(type(item) is not str for item in value)):
                            self.output.reject()
                    elif definition.type is int:
                        if type(value) is not int:
                            self.output.reject()
                    elif type(value) is not str:
                        self.output.reject()
                self.graph(fields)
                self.rows += 1
                if self.rows > 50000:
                    self.output.reject()
                self.infos.add(id(info))

    def comment_list(self, comments):
        with self.lock:
            self.output.checkpoint()
            if type(comments) is not list or len(comments) > 10000:
                self.output.reject()
            if id(comments) not in self.comments:
                self.graph(comments)
                self.rows += len(comments)
                if self.rows > 50000:
                    self.output.reject()
                self.comments.add(id(comments))


def _budget_for(output, info_list, budget=None):
    if output is None:
        return None
    output.checkpoint()
    budget = budget or _RenderBudget(output)
    budget.info_list(info_list)
    return budget


def _public_inputs(output, info_list, budget=None):
    budget = _budget_for(output, info_list, budget)
    return (info_list, budget) if budget is None else (budget.models(info_list), budget)


def _public_lines(lines, budget):
    return lines if budget is None else [budget.text(line) for line in lines]


def _markdown_text(value, budget):
    """Render untrusted DTO text as inert inline Markdown in the bounded path."""
    if budget is None:
        return value
    value = budget.text(value).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    value = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    value = re.sub(r"([\\`*_{}\[\]()#+\-.!|>~])", r"\\\1", value)
    return value.replace(":", "&#58;")


def _checkpoint(output):
    if output is not None:
        output.checkpoint()


def _mkdir(path, output):
    if output is None:
        os.makedirs(path, exist_ok=True)
    else:
        output.mkdir(path)


def _path(path, output):
    return output.path(path, missing=True) if output is not None else path


class _Utf8Sink:
    def __init__(self, stream, output):
        self.stream, self.output = stream, output

    def write(self, value):
        if type(value) is not str:
            self.output.reject()
        for start in range(0, len(value), 16384):
            self.output.checkpoint()
            self.stream.write(value[start:start + 16384].encode('utf-8'))
        return len(value)


class _JsonScan:
    """Bound JSON lexical expansion before the standard decoder allocates it."""
    def __init__(self, output):
        self.output = output
        self.quoted = self.escaped = self.atom = False
        self.depth = self.nodes = self.string_bytes = 0

    def feed(self, chunk):
        self.output.checkpoint()
        for char in chunk:
            if self.quoted:
                self.string_bytes += 1
                if self.string_bytes > 6 * 1024 * 1024:
                    self.output.reject()
                if self.escaped:
                    self.escaped = False
                elif char == 92:
                    self.escaped = True
                elif char == 34:
                    self.quoted = False
                continue
            if char == 34:
                self.quoted = True
                self.string_bytes = 0
                self.nodes += 1
                self.atom = False
            elif char in (123, 91):
                self.depth += 1
                self.nodes += 1
                self.atom = False
            elif char in (125, 93):
                self.depth -= 1
                self.atom = False
            elif char in (9, 10, 13, 32, 44, 58):
                self.atom = False
            elif not self.atom:
                self.nodes += 1
                self.atom = True
            if self.depth > 16 or self.nodes > 200000:
                self.output.reject()
        self.output.checkpoint()


def patch_existing_video_json(patches, output_dir) -> dict:
    """只补充受控「已获取数据」目录里的已有抖音条目，不重建其他导出格式。

    扫描根目录旧平铺和抖音数据一级子目录，不跟随链接/junction；跳过汇总、
    原始响应和评论。缺失目录正常返回 0；changed_paths 用于使派生资产缓存失效。
    """
    from pathlib import Path
    from toolbox.douyin_index_metrics import (
        merge_existing_metrics, metric_patch_result, metric_patch_status)
    from toolbox.utils import norm_platform_dir, MEDIA_DIR_SUFFIX
    result = metric_patch_result(changed_paths=True)
    if not isinstance(patches, dict) or not patches:
        return result
    root = Path(output_dir).absolute()

    def linked(path):
        return path.is_symlink() or getattr(os.path, "isjunction", lambda _p: False)(path)

    if not root.is_dir() or any(linked(path) for path in (root, *root.parents)):
        return result

    def candidates():
        for directory in (root, *[path for path in root.iterdir()
                                   if path.is_dir() and not linked(path)
                                   and norm_platform_dir(path.name) == "douyin"
                                   and not path.name.endswith(MEDIA_DIR_SUFFIX)]):
            for path in directory.iterdir():
                lower = path.name.lower()
                if (path.is_file() and not linked(path) and lower.endswith(".json")
                        and not lower.startswith(("_", "数据库导出_", "video_info_"))
                        and "汇总" not in path.stem
                        and not lower.endswith(("_raw.json", "_comments.json"))):
                    yield path

    try:
        with _metric_patch_lock:
            for path in candidates():
                try:
                    with exclusive_file_lock(path.parent / ".asset-json.lock"):
                        original = path.read_bytes()
                        payload = json.loads(original.decode("utf-8-sig"))
                        if isinstance(payload, list):
                            if len(payload) != 1 or not isinstance(payload[0], dict):
                                continue  # 多记录导出/汇总不是单条资产条目。
                            record = payload[0]
                        elif isinstance(payload, dict):
                            record = payload
                        else:
                            continue
                        if record.get("平台") != "douyin":
                            continue
                        video_id = str(record.get("视频ID") or "")
                        if video_id not in patches:
                            continue
                        result["matched"] += 1
                        if video_id not in result["matched_ids"]:
                            result["matched_ids"].append(video_id)
                        status = metric_patch_status(record, patches[video_id], localized=True)
                        if status != "ready":
                            result[status] += 1
                            if status == "stale" and video_id not in result["stale_ids"]:
                                result["stale_ids"].append(video_id)
                            if status == "invalid" and video_id not in result["invalid_ids"]:
                                result["invalid_ids"].append(video_id)
                            continue
                        merged, changed = merge_existing_metrics(record, patches[video_id], localized=True)
                        if not changed:
                            continue
                        # 外部采集可能同时重写导出，发现变化就保留外部新版，留待下次补丁。
                        if linked(path) or not path.is_file() or path.read_bytes() != original:
                            result["errors"].append({"store": "asset_json", "error": "ConcurrentChange"})
                            continue
                        output = [merged] if isinstance(payload, list) else merged
                        _atomic_write(str(path), lambda stream, value=output:
                                      json.dump(value, stream, ensure_ascii=False, indent=2))
                        result["updated"] += 1
                        if video_id not in result["updated_ids"]:
                            result["updated_ids"].append(video_id)
                        result["changed_paths"].append(str(path))
                except (OSError, ValueError, TypeError, UnicodeError) as exc:
                    result["errors"].append({"store": "asset_json", "error": type(exc).__name__})
    except OSError as exc:
        result["errors"].append({"store": "asset_json", "error": type(exc).__name__})
    return result

def _sanitize_filename(name: str, max_len: int = 60) -> str:
    """安全文件名（统一实现见 toolbox.utils.sanitize_filename）"""
    from toolbox.utils import sanitize_filename
    return sanitize_filename(name, max_len, "untitled")

def _atomic_write(path: str, write: Callable, output=None) -> None:
    """先写同目录唯一临时文件再 os.replace：并行导出同名文件时永不交错写坏。"""
    if output is not None:
        path = output.path(path, missing=True)
        output.mkdir(path.parent)
        temporary = path.with_name('.' + secrets.token_hex(12) + '.tmp')
        try:
            with output.open(temporary) as sink:
                write(_Utf8Sink(sink, output))
            output.replace(temporary, path)
        except OSError:
            output.reject()
        finally:
            output.remove_owned(temporary)
        return
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            write(f)
        os.replace(tmp, path)
        if os.path.splitext(path)[1].lower() == '.json':
            from toolbox.asset_source_changes import record_published
            record_published(path)
    except Exception:
        try: os.remove(tmp)
        except OSError: pass
        raise

def _read_json(path, output):
    """Read a bounded existing artifact without silently accepting unsafe paths."""
    path = output.path(path)
    if path.stat().st_size == 0:
        raise json.JSONDecodeError('empty artifact', '', 0)
    before = output.account_existing(path, max_bytes=32 * 1024 * 1024)
    data = bytearray()
    scanner = _JsonScan(output)
    with open(path, 'rb', buffering=0) as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            output.reject()
        while True:
            output.checkpoint()
            chunk = stream.read(64 * 1024)
            if not chunk:
                break
            if len(data) + len(chunk) > before.st_size:
                output.reject()
            scanner.feed(chunk)
            data.extend(chunk)
        after = output.path(path).stat()
        if (not os.path.samestat(before, after) or after.st_size != before.st_size
                or after.st_mtime_ns != before.st_mtime_ns
                or after.st_ctime_ns != before.st_ctime_ns):
            output.reject()
    output.checkpoint()
    return json.loads(data.decode('utf-8-sig'))


def _existing_video_id(path: str, output=None) -> Optional[str]:
    """读取已导出 json 的视频ID。文件缺失/损坏（旧版并发写坏）/无ID 返回 None。"""
    if output is not None:
        path = output.path(path, missing=True)
        if not path.exists():
            return None
        # Read/path/quota/deadline errors are never classified as a corrupt old JSON.
        try:
            data = _read_json(path, output)
        except (json.JSONDecodeError, UnicodeError, RecursionError):
            return None
        if type(data) is list:
            data = data[0] if data else {}
        if type(data) is not dict or type(data.get('视频ID', '')) not in (str, int):
            return None
        value = data.get('视频ID')
        if type(value) is int and value.bit_length() > 64:
            return None
        return str(value or '')[:1024] or None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            data = data[0] if data else {}
        return str(data.get("视频ID") or "") or None
    except Exception:
        return None


def _fmt_duration(sec: int) -> str:
    if not sec: return ""
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"


def _content_category(info) -> str:
    """导出文件名用的内容类别：视频 / 图文 / 动态 / 文本。

    只按导出数据里能静态判断的信息分类，判断不了的按平台默认（视频）。
    """
    plat = (info.platform or "").lower()
    vid = str(info.video_id or "")
    raw = info.raw_data if isinstance(info.raw_data, dict) else {}
    if plat == "bilibili":
        # 动态采集 vs 视频采集：动态 ID 统一是 dyn_*（图文动态和 AV 动态都有）
        return "动态" if vid.startswith("dyn_") else "视频"
    if plat == "weibo":
        pi = raw.get("page_info") or {}
        if pi.get("media_info") or raw.get("urls") or raw.get("stream_url"):
            return "视频"
        if info.images or raw.get("pics") or raw.get("pic_ids"):
            return "图文"
        return "文本"
    if plat == "douyin":
        return "图文" if raw.get("images") else "视频"
    if plat == "xiaohongshu":
        return "图文" if (raw.get("images") or raw.get("image_list")) else "视频"
    if info.images and not info.video_url:
        return "图文"
    return "视频"


def _build_stem(info, with_category: bool = True) -> str:
    """导出文件主名：{日期}_{平台}_[类别]_{标题}。

    with_category=False 返回旧命名（{日期}_{平台}_{标题}），仅用于兼容历史文件。
    """
    date_str = ""
    raw_date = info.publish_time or info.fetched_at or ""
    if raw_date: date_str = re.sub(r'[^0-9]', '', raw_date[:10])
    if not date_str or len(date_str) < 8: date_str = datetime.now().strftime("%Y%m%d")
    platform_part = info.platform or "unknown"
    if not with_category:
        title_part = _sanitize_filename(info.title) if info.title else "untitled"
        return f"{date_str}_{platform_part}_{title_part}"
    title_part = _sanitize_filename(info.title, 80) if info.title else "untitled"
    return f"{date_str}_{platform_part}_[{_content_category(info)}]_{title_part}"


def _prepare_data(info_list: list) -> list[dict]:
    return [info.to_dict() for info in info_list]


# ========== 微博评论（帖子导出附带聊天记录） ==========

def _comment_rows(comments: list, output=None, budget=None) -> list[dict]:
    """原始评论 dict → 导出用精简行（中文字段）。"""
    from toolbox import weibo_comments as wc
    if output is not None:
        budget = budget or _RenderBudget(output)
        comments = budget.safe_comments(comments)
    rows = []
    for c in comments or []:
        _checkpoint(output)
        if not isinstance(c, dict):
            continue
        rows.append({
            "用户": wc.comment_user(c),
            "内容": wc.comment_text(c),
            "点赞": wc.comment_likes(c),
            "时间": wc.comment_time(c),
            "图片数": len(wc.image_urls(c)),
        })
    return budget.public_value(rows) if output is not None else rows


def _comments_by_id(info_list: list, comments_by_id: Optional[dict],
                    output=None, budget=None) -> Optional[dict]:
    """按条目筛出评论（键为视频ID），无评论返回 None。"""
    if output is not None and comments_by_id is not None and (
            type(comments_by_id) is not dict or len(comments_by_id) > 20000):
        output.reject()
    if not comments_by_id:
        return None
    out = {}
    for info in info_list:
        cid = str(getattr(info, "video_id", "") or "")
        comments = comments_by_id.get(cid)
        if comments:
            out[cid] = _comment_rows(comments, output, budget)
    return out or None


# ========== JSON ==========

def export_json(info_list: list, output_path: Optional[str] = None, pretty: bool = True,
                comments_by_id: Optional[dict] = None, *, output=None, _budget=None) -> str:
    info_list, _budget = _public_inputs(output, info_list, _budget)
    data = _prepare_data(info_list)
    rows_by_id = _comments_by_id(info_list, comments_by_id, output, _budget)
    if rows_by_id:
        for d, info in zip(data, info_list):
            rows = rows_by_id.get(str(getattr(info, "video_id", "") or ""))
            if rows:
                d["评论记录"] = rows
    if output is not None:
        data = _budget.public_value(data)
    if not output_path:
        output_path = f"video_info_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    lock_path = os.path.join(os.path.dirname(os.path.abspath(output_path)), ".asset-json.lock")
    identity = output.prepare_lock(lock_path) if output is not None else None
    with exclusive_file_lock(lock_path):
        if output is not None:
            output.verify_lock(lock_path, identity)
        _atomic_write(output_path, lambda f: json.dump(
            data, f, ensure_ascii=False, allow_nan=output is None,
            indent=2 if pretty else None), output)
        if output is not None:
            output.verify_lock(lock_path, identity)
    return os.path.abspath(output_path)


# ========== XLSX ==========

def export_xlsx(info_list: list, output_path: Optional[str] = None,
                comments_by_id: Optional[dict] = None, *, output=None, _budget=None) -> str:
    info_list, _budget = _public_inputs(output, info_list, _budget)
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook(); ws = wb.active; ws.title = "视频信息"

    headers = ["序号","平台","视频ID","标题","正文","作者","作者ID",
               "播放/阅览","点赞","评论","分享","收藏",
               "时长","封面URL","链接","发布时间","标签","原始URL","获取时间"]

    # 样式定义
    hf = Font(name="微软雅黑", bold=True, color="FFFFFF", size=11)
    hfill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    ha = Alignment(horizontal="center", vertical="center", wrap_text=True)
    tb = Border(left=Side(style="thin", color="D9D9D9"), right=Side(style="thin", color="D9D9D9"),
                top=Side(style="thin", color="D9D9D9"), bottom=Side(style="thin", color="D9D9D9"))
    even_fill = PatternFill(start_color="F2F7FC", end_color="F2F7FC", fill_type="solid")
    num_fmt = '#,##0'
    center_al = Alignment(horizontal="center", vertical="center")
    left_al = Alignment(horizontal="left", vertical="center", wrap_text=True)
    right_al = Alignment(horizontal="right", vertical="center")

    # 数字列（右对齐+千分位）和链接列
    num_cols = {8, 9, 10, 11, 12}  # 播放/点赞/评论/分享/收藏
    center_cols = {1, 2, 13}  # 序号/平台/时长
    link_cols = {14, 15, 18}  # 封面URL/链接/原始URL

    # 写表头
    for ci, h in enumerate(headers, 1):
        c = ws.cell(row=1, column=ci, value=h)
        c.font = hf; c.fill = hfill; c.alignment = ha; c.border = tb
    ws.row_dimensions[1].height = 28

    # 写数据
    for ri, info in enumerate(info_list, 2):
        _checkpoint(output)
        vals = [ri-1, info.platform, info.video_id, info.title or "",
                (info.description or "")[:500],
                info.author or "", info.author_id or "",
                info.play_count, info.like_count,
                info.comment_count, info.share_count, info.favorite_count,
                _fmt_duration(info.duration), info.cover_url, info.public_url(),
                info.publish_time or "", ", ".join(info.tags) if info.tags else "",
                info.raw_url or "", info.fetched_at or ""]
        row_fill = even_fill if ri % 2 == 0 else PatternFill()
        for ci, v in enumerate(vals, 1):
            c = ws.cell(row=ri, column=ci, value=v)
            c.border = tb; c.fill = row_fill
            if ci in num_cols:
                c.alignment = right_al
                if isinstance(v, (int, float)) and v > 0:
                    c.number_format = num_fmt
            elif ci in center_cols:
                c.alignment = center_al
            elif ci in link_cols and v and str(v).startswith("http"):
                c.alignment = left_al
                c.hyperlink = str(v)
                c.font = Font(color="0563C1", underline="single", name="微软雅黑")
            else:
                c.alignment = left_al
        ws.row_dimensions[ri].height = 22

    # 列宽
    widths = [5, 8, 16, 36, 30, 14, 14, 12, 10, 10, 10, 10, 7, 30, 30, 16, 18, 30, 16]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    # 微博评论聊天记录（第二个 Sheet）
    rows_by_id = _comments_by_id(info_list, comments_by_id, output, _budget)
    if rows_by_id:
        cs = wb.create_sheet("评论记录")
        cheaders = ["序号", "帖子ID", "用户", "评论内容", "点赞", "时间"]
        for ci, h in enumerate(cheaders, 1):
            c = cs.cell(row=1, column=ci, value=h)
            c.font = hf; c.fill = hfill; c.alignment = ha; c.border = tb
        cs.row_dimensions[1].height = 28
        r = 2
        for info in info_list:
            cid = str(getattr(info, "video_id", "") or "")
            for row in rows_by_id.get(cid, []):
                _checkpoint(output)
                vals = [r - 1, cid, row["用户"], row["内容"], row["点赞"], row["时间"]]
                for ci, v in enumerate(vals, 1):
                    c = cs.cell(row=r, column=ci, value=v)
                    c.border = tb
                    if ci == 5:
                        c.alignment = right_al
                    elif ci == 1:
                        c.alignment = center_al
                    else:
                        c.alignment = left_al
                cs.row_dimensions[r].height = 22
                r += 1
        for i, w in enumerate([5, 16, 18, 60, 8, 16], 1):
            cs.column_dimensions[get_column_letter(i)].width = w
        cs.freeze_panes = "A2"
        cs.auto_filter.ref = cs.dimensions

    if not output_path:
        output_path = f"video_info_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    if output is not None:
        from toolbox.export_output import save_workbook
        # Inspect final joins/truncation and prevent Excel formula inference.
        for sheet in wb.worksheets:
            for row in sheet.iter_rows():
                output.checkpoint()
                for cell in row:
                    if type(cell.value) is str:
                        cell.value = _budget.text(cell.value)
                        cell.data_type = 's'
                    if cell.hyperlink is not None:
                        target = _budget.text(cell.hyperlink.target or '')
                        if target.startswith(('https://', 'http://')):
                            cell.hyperlink = target
                        else:
                            cell.hyperlink = None
        path = output.path(output_path, missing=True)
        output.mkdir(path.parent)
        temporary = path.with_name('.' + secrets.token_hex(12) + '.tmp')
        try:
            with output.open(temporary) as sink:
                save_workbook(wb, sink, output.checkpoint)
            output.replace(temporary, path)
        except OSError:
            output.reject()
        finally:
            wb.close()
            output.remove_owned(temporary)
        return str(path)
    d = os.path.dirname(output_path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".xlsx")
    os.close(fd)
    try:
        wb.save(tmp)
        os.replace(tmp, output_path)
    except Exception:
        try: os.remove(tmp)
        except OSError: pass
        raise
    return os.path.abspath(output_path)


# ========== Markdown ==========

def export_md(info_list: list, output_path: Optional[str] = None,
              comments_by_id: Optional[dict] = None, *, output=None, _budget=None) -> str:
    info_list, _budget = _public_inputs(output, info_list, _budget)
    if not output_path:
        output_path = f"video_info_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
    rows_by_id = _comments_by_id(info_list, comments_by_id, output, _budget) or {}
    lines = ["# 视频信息报告",
             f"\n> 导出时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
             f"> 总计: {len(info_list)} 条\n"]
    groups: dict[str, list] = {}
    for info in info_list: groups.setdefault(info.platform, []).append(info)
    lines.append("## 目录\n")
    for plat, items in groups.items():
        lines.append(f"- **{_markdown_text(plat.upper(), _budget)}** ({len(items)} 条)")
    lines.append("")
    for plat, items in groups.items():
        lines.append("---\n"); lines.append(f"## {_markdown_text(plat.upper(), _budget)} ({len(items)} 条)\n")
        for i, info in enumerate(items, 1):
            _checkpoint(output)
            view_label = "阅览量" if info.platform == "weibo" else "播放量"
            lines.append(f"### {i}. {_markdown_text(info.title or '无标题', _budget)}\n")
            lines.append("| 属性 | 值 |"); lines.append("|------|-----|")
            rows = [("平台", info.platform), ("视频ID", info.video_id),
                    ("作者", f"@{info.author} (ID: {info.author_id})")]
            if info.description: rows.append(("正文", info.description[:500]))
            rows.extend([(view_label, _fmt(info.play_count)),
                         ("点赞数", _fmt(info.like_count)),
                         ("评论数", _fmt(info.comment_count)),
                         ("分享数", _fmt(info.share_count)),
                         ("收藏数", _fmt(info.favorite_count))])
            if info.duration: rows.append(("时长", _fmt_duration(info.duration)))
            rows.append(("发布时间", info.publish_time))
            if info.tags: rows.append(("标签", ", ".join(info.tags)))
            if info.category: rows.append(("分类/地区", info.category))
            if info.music: rows.append(("音乐", info.music))
            rows.extend([("封面URL", info.cover_url), ("链接", info.public_url()), ("原始URL", info.raw_url)])
            for k, v in rows:
                lines.append(f"| {k} | {_markdown_text(str(v), _budget)} |")
            comments = rows_by_id.get(str(getattr(info, "video_id", "") or "")) or []
            if comments:
                lines.append("")
                lines.append(f"**评论记录（{len(comments)} 条）**")
                lines.append("")
                for ci, c in enumerate(comments, 1):
                    _checkpoint(output)
                    text = (c["内容"] or "").replace("\n", " ")
                    extra = " ".join(x for x in (c["时间"], f"赞{c['点赞']}" if c["点赞"] else "") if x)
                    suffix = f"（{extra}）" if extra else ""
                    combined = f"{c['用户']}：{text}{suffix}"
                    lines.append(f"{ci}. {_markdown_text(combined, _budget)}")
            lines.append("")
    content = "\n".join(_public_lines(lines, _budget))
    _atomic_write(output_path, lambda f: f.write(content), output)
    return os.path.abspath(output_path)


def _fmt(n: int) -> str:
    if n >= 10000: return f"{n/10000:.1f}万 ({n:,})"
    return f"{n:,}"


# ========== 批量导出 ==========



# ========== 按视频独立导出 ==========

EXPORT_DIR = "video_data"

def export_per_video(info_list: list, output_dir: Optional[str] = None, formats: Optional[list[str]] = None,
                     skip_existing: bool = True, comments_pages: int = 0,
                     progress: Optional[Callable] = None, *, output=None) -> tuple[dict[str, list[str]], list[str]]:
    """按视频独立导出。skip_existing=True 时已存在文件跳过不覆盖。

    并行导出（ThreadPoolExecutor，上限 8 线程）：单条导出是 xlsx 渲染/磁盘 IO 密集型，
    条目多时串行极慢，并行后总耗时 ≈ 最慢单条。
    comments_pages > 0 时，微博帖子额外抓取前 N 页评论（聊天记录）：
    评论串行抓取（避免并发触发风控），存为 {stem}_comments.json/_comments.txt，
    并写入同一次导出的 JSON/XLSX/MD；首次补评论会强制重写已存在的帖子文件。
    返回 (results, skipped)：results 为新导出的路径分组，skipped 为已存在被跳过的路径。
    文件被移走/删除/改名后（路径不存在），会重新保存。
    """
    info_list, budget = _public_inputs(output, info_list)
    if formats is None: formats = ["json","xlsx","md"]
    if output is not None:
        if (type(formats) is not list or not 1 <= len(formats) <= 3
                or any(type(fmt) is not str or fmt not in ('json','xlsx','md')
                       for fmt in formats)
                or type(comments_pages) is not int or not 0 <= comments_pages <= 50):
            output.reject()
        formats = list(dict.fromkeys(formats))
    base_dir = output_dir or EXPORT_DIR
    _path(base_dir, output)
    from toolbox.utils import platform_cn, DATA_DIR_SUFFIX

    # 批内同名预分配：不同条目撞同一 stem（B站动态与视频同日同标题最典型——
    # 动态正文常与视频标题一致）时，后到者追加视频ID后缀，
    # 否则并行导出会写同一文件互相覆盖/交错损坏
    taken: dict[str, str] = {}   # stem → 首个占用者的视频ID
    jobs: list[dict] = []
    for info in info_list:
        _checkpoint(output)
        my_id = str(info.video_id or "")
        # 按平台分文件夹: video_data/抖音_文件/, video_data/B站_文件/ ...（媒体在对应 {平台}_媒体/）
        plat_dir = os.path.join(base_dir, platform_cn(info.platform) + DATA_DIR_SUFFIX)
        _path(plat_dir, output)
        # 历史文件兼容：旧命名（无 [类别]、标题 60 字符）的 json 已存在且视频ID一致
        # → 继续沿用旧 stem，避免老条目被重新导出成一份新命名的重复文件
        legacy_stem = _build_stem(info, with_category=False)
        legacy_path = os.path.join(plat_dir, f"{legacy_stem}.json")
        _path(legacy_path, output)
        if os.path.exists(legacy_path) and _existing_video_id(legacy_path, output) == my_id:
            stem = legacy_stem
        else:
            stem = _build_stem(info)
        if output is not None:
            stem = _sanitize_filename(budget.text(stem), 180)
        owner = taken.get(stem)
        if owner is not None and owner != my_id:
            stem = f"{stem}_{_sanitize_filename(my_id, 24) or 'x'}"
        elif owner is None:
            taken[stem] = my_id
        if output is not None:
            stem = _sanitize_filename(budget.text(stem), 180)
        # 磁盘同名占位：{stem}.json 属于另一条目（视频ID不同）→ 追加自身ID后缀
        # （分批导出时批内预分配管不到的历史文件）
        jpath = os.path.join(plat_dir, f"{stem}.json")
        _path(jpath, output)
        if os.path.exists(jpath):
            other = _existing_video_id(jpath, output)
            if other is not None and other != my_id:
                stem = f"{stem}_{_sanitize_filename(my_id, 24) or 'x'}"
                if output is not None:
                    stem = _sanitize_filename(budget.text(stem), 180)
                jpath = os.path.join(plat_dir, f"{stem}.json")
                if output is not None:
                    _path(jpath, output)
                    if os.path.exists(jpath):
                        occupant = _existing_video_id(jpath, output)
                        if occupant is not None and occupant != my_id:
                            output.reject()
        jobs.append({"info": info, "stem": stem, "plat_dir": plat_dir,
                     "jpath": jpath, "comments": None, "force": False})

    _mkdir(base_dir, output)
    if comments_pages > 0:
        _attach_weibo_comments(jobs, comments_pages, skip_existing, progress, output, budget)

    def _export_one(job):
        _checkpoint(output)
        info, stem, plat_dir = job["info"], job["stem"], job["plat_dir"]
        paths: list[str] = []
        skipped_local: list[str] = []
        _mkdir(plat_dir, output)
        if job["force"]:
            paths.extend(p for p in (
                os.path.join(plat_dir, f"{stem}_comments.json"),
                os.path.join(plat_dir, f"{stem}_comments.txt"),
            ) if os.path.exists(p))
        my_id = str(info.video_id or "")
        jpath = job["jpath"]
        # json 健康且同ID才整体跳过；损坏的旧文件（历史并发写坏）覆盖重写自愈
        same_saved = _existing_video_id(jpath, output) == my_id
        comments_by_id = ({my_id: job["comments"]}
                          if job["comments"] is not None else None)
        for fmt in formats:
            _checkpoint(output)
            path = os.path.join(plat_dir, f"{stem}.{fmt}")
            _path(path, output)
            if (skip_existing and os.path.exists(path)
                    and (fmt != "json" or same_saved) and not job["force"]):
                if output is not None:
                    output.account_existing(path, max_bytes=32 * 1024 * 1024)
                skipped_local.append(path)
                continue
            if fmt == "json":
                export_json([info], path, comments_by_id=comments_by_id, output=output, _budget=budget)
                raw_path = os.path.join(plat_dir, f"{stem}_raw.json")
                _export_raw_json(info, raw_path, output, budget)
                paths.append(raw_path)
            elif fmt == "xlsx":
                export_xlsx([info], path, comments_by_id=comments_by_id, output=output, _budget=budget)
            elif fmt == "md":
                export_md([info], path, comments_by_id=comments_by_id, output=output, _budget=budget)
            paths.append(path)
        return info.platform, paths, skipped_local

    if len(jobs) > 4:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as ex:
            outcomes = list(ex.map(_export_one, jobs))
    else:
        outcomes = [_export_one(job) for job in jobs]

    results: dict[str, list[str]] = {}
    skipped: list[str] = []
    for plat, paths, skipped_local in outcomes:
        _checkpoint(output)
        results.setdefault(plat, []).extend(paths)
        skipped.extend(skipped_local)
    return results, skipped


def _attach_weibo_comments(jobs: list[dict], pages: int, skip_existing: bool,
                           progress: Optional[Callable] = None, output=None, budget=None) -> None:
    """串行抓取微博评论：已存在评论文件直接复用，否则抓取并落盘。

    评论抓取是网络请求，不能放进 8 线程并行导出里（容易触发微博风控）；
    某帖抓取失败只影响该帖（打印日志 + 落一份错误说明），帖子本身照常导出。
    """
    from toolbox import weibo_comments as wc
    weibo_jobs = [j for j in jobs if getattr(j["info"], "platform", "") == "weibo"]
    for idx, job in enumerate(weibo_jobs):
        _checkpoint(output)
        info = job["info"]
        _mkdir(job["plat_dir"], output)
        cpath = os.path.join(job["plat_dir"], f"{job['stem']}_comments.json")
        saved, saved_pages = None, 0
        if skip_existing and os.path.exists(cpath):
            saved, saved_pages = _load_comments_json(cpath, str(info.video_id or ""), output, budget)
            # 已抓页数够用才复用；用户把页数调大时重新抓取并重写帖子文件
            if saved is not None and saved_pages >= pages:
                job["comments"] = saved
                continue
        if progress:
            progress(f"抓取评论 {idx + 1}/{len(weibo_jobs)}" if output is not None else
                     f"抓取评论 {idx + 1}/{len(weibo_jobs)}：{(info.title or info.video_id)[:24]}")
        try:
            if output is None:
                comments = wc.fetch_comments(str(info.video_id or ""), pages=pages)
            else:
                def checkpoint_stop():
                    output.checkpoint()
                    return False
                comments = wc.fetch_comments(str(info.video_id or ""), pages=pages,
                                             should_stop=checkpoint_stop)
                output.checkpoint()
        except Exception as e:
            if output is not None:
                # Sticky deadline/cancel/quota failures must escape this optional-fetch branch.
                if output.failed:
                    raise
                output.checkpoint()
                error = "评论服务暂不可用，请稍后重试。"
                if progress:
                    progress(error)
            else:
                print(f"[导出] 微博评论抓取失败 {info.video_id}: {e}")
                error = str(e)
            if saved is not None:
                job["comments"] = saved  # 保留已有评论记录，不因补抓失败丢失
            else:
                _write_comments_error(info, job["stem"], job["plat_dir"], error, output)
        else:
            if output is not None:
                budget.comment_list(comments)
            job["comments"] = comments
            job["force"] = True
            _write_weibo_comments(info, comments, job["stem"], job["plat_dir"], pages, output, budget)
        if idx < len(weibo_jobs) - 1:
            _checkpoint(output)
            time.sleep(0.4)
            _checkpoint(output)


def _load_comments_json(path: str, expected_id: str = "", output=None, budget=None) -> tuple[Optional[list], int]:
    """读取评论文件 → (评论列表, 已抓页数)。评论文件损坏/帖子ID不符返回 (None, 0)。"""
    if output is not None:
        try:
            data = _read_json(path, output)
        except (json.JSONDecodeError, UnicodeError, RecursionError):
            return None, 0
        budget.graph(data)
    else:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None, 0
    if isinstance(data, list):
        if output is not None:
            budget.comment_list(data)
        # 旧格式无页数记录，视为已够用（避免每次导出都重抓）
        return data, 10 ** 9
    if isinstance(data, dict):
        meta = data.get("帖子") if isinstance(data.get("帖子"), dict) else {}
        # 同目录同名 stem 可能被另一帖子占用过：帖子ID 对不上就不复用，重新抓
        if expected_id and str(meta.get("帖子ID") or "") not in ("", expected_id):
            return None, 0
        if isinstance(data.get("评论"), list):
            if output is not None:
                budget.comment_list(data['评论'])
            try:
                pages = int(meta.get("抓取页数") or 0)
            except (TypeError, ValueError):
                pages = 0
            return data["评论"], pages
    return None, 0


def _write_weibo_comments(info, comments: list, stem: str, plat_dir: str,
                          pages: int, output=None, budget=None) -> None:
    """评论原始数据 + 聊天记录文本落盘（与帖子同目录）。"""
    from toolbox import weibo_comments as wc
    if output is not None:
        values, budget = _public_inputs(output, [info], budget)
        info = values[0]
        comments = budget.safe_comments(comments)
    meta = {
        "帖子ID": str(info.video_id or ""),
        "标题": info.title or "",
        "链接": info.public_url(),
        "作者": info.author or "",
        "抓取时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "抓取页数": int(pages),
        "评论数": len(comments),
    }
    document = {"帖子": meta, "评论": comments}
    if output is not None:
        document = budget.public_value(document)
    _atomic_write(os.path.join(plat_dir, f"{stem}_comments.json"),
                  lambda f: json.dump(document,
                                      f, ensure_ascii=False, allow_nan=output is None, indent=2), output)
    lines = [
        "# 微博评论聊天记录",
        f"帖子：{info.title or info.video_id}",
        f"作者：{info.author or '-'}",
        f"链接：{info.public_url()}",
        f"抓取：{meta['抓取时间']} · 共 {len(comments)} 条",
        "",
    ]
    for c in comments:
        _checkpoint(output)
        if not isinstance(c, dict):
            continue
        text = wc.comment_text(c).replace("\n", " ")
        ts = wc.comment_time(c)
        likes = wc.comment_likes(c)
        prefix = f"[{ts}] " if ts else ""
        suffix = f"（赞{likes}）" if likes else ""
        lines.append(f"{prefix}{wc.comment_user(c)}：{text}{suffix}")
    _atomic_write(os.path.join(plat_dir, f"{stem}_comments.txt"),
                  lambda f: f.write("\n".join(_public_lines(lines, budget)) + "\n"), output)


def _write_comments_error(info, stem: str, plat_dir: str, error: str, output=None) -> None:
    """抓取失败留一份说明（不写 _comments.json，下次导出会重试）。"""
    budget = None
    if output is not None:
        values, budget = _public_inputs(output, [info])
        info = values[0]
    lines = [
        "# 微博评论聊天记录",
        f"帖子：{info.title or info.video_id}",
        f"链接：{info.public_url()}",
        "状态：抓取失败",
        f"原因：{error}",
        "",
        ("请稍后重新导出重试。" if output is not None else
         "可到「Cookie 管理」登录微博后重新导出重试。"),
    ]
    _atomic_write(os.path.join(plat_dir, f"{stem}_comments.txt"),
                  lambda f: f.write("\n".join(_public_lines(lines, budget)) + "\n"), output)


def _export_raw_json(info, path: str, output=None, budget=None):
    values, budget = _public_inputs(output, [info], budget)
    info = values[0]
    raw = info.raw_data if isinstance(info.raw_data, dict) else {}
    if output is not None:
        raw = budget.public_value(raw)
    _atomic_write(path, lambda f: json.dump(raw, f, ensure_ascii=False,
                                          allow_nan=output is None, indent=2), output)


def export_per_video_flat(info_list: list, output_dir: Optional[str] = None, formats: Optional[list[str]] = None,
                          skip_existing: bool = True, comments_pages: int = 0,
                          progress: Optional[Callable] = None, *, output=None) -> tuple[list[str], list[str]]:
    """按视频独立导出并展平。返回 (paths, skipped_paths)。"""
    grouped, skipped = export_per_video(info_list, output_dir, formats, skip_existing,
                                        comments_pages=comments_pages, progress=progress, output=output)
    flat: list[str] = []
    for paths in grouped.values(): flat.extend(paths)
    return flat, skipped
