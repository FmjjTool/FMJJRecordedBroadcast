"""采集结果 WebUI 服务：分平台查询、筛选与导出。"""

from __future__ import annotations

import os
import time
import zipfile
from pathlib import Path

from exporters import export_per_video_flat
from toolbox import collected_store, download_ops, webui_collected
from toolbox.collected_urls import openable_url
from toolbox.config_manager import load_convert_config

PLATFORMS = (("douyin", "抖音"), ("bilibili", "B站"),
             ("weibo", "微博"), ("other", "其他"))
_FORMATS = ("json", "xlsx", "md")
_MAX_EXPORT = 20000


class CollectedService:
    def overview(self) -> dict:
        platforms = []
        for key, name in PLATFORMS:
            _items, total = collected_store.query_cards(key, limit=1)
            platforms.append({"key": key, "name": name, "total": int(total)})
        cfg = load_convert_config()
        formats = [fmt for fmt in cfg.get("export_formats") or []
                   if fmt in _FORMATS]
        try:
            revision = Path(collected_store.db_path()).stat().st_mtime_ns
        except OSError:
            revision = 0
        return {
            "platforms": platforms,
            "formats": formats or ["json", "xlsx", "md"],
            "comment_pages": int(cfg.get("weibo_comment_pages", 2) or 0),
            "revision": revision,
        }

    def items(self, platform: str, page: int, page_size: int,
              keyword: str = "") -> dict:
        page = max(1, int(page))
        page_size = max(1, min(200, int(page_size)))
        raw, total = collected_store.query_cards(
            platform, keyword, limit=page_size, offset=(page - 1) * page_size)
        items = []
        for row in raw:
            url = openable_url(
                row["platform"], row["video_id"], row["video_url"],
                row["raw_url"], row["kind"])
            items.append({
                "key": row["key"],
                "title": row["title"] or "-",
                "author": row["author"] or "-",
                "publish_time": row["publish_time"] or "",
                "kind": row["kind"] or "",
                "play": _num(row["play_count"]),
                "like": _num(row["like_count"]),
                "url": url,
            })
        pages = max(1, (total + page_size - 1) // page_size)
        return {"platform": platform, "page": page, "page_size": page_size,
                "pages": pages, "total": int(total), "items": items}

    def keys(self, platform: str, keyword: str = "") -> dict:
        """整栏条目键（用于全选 / 反选 / 全不选，与桌面端一致）。"""
        keys = collected_store.query_keys(
            str(platform or ""), str(keyword or ""), limit=_MAX_EXPORT)
        return {"platform": platform, "keys": keys, "total": len(keys)}

    def delete_selected(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or payload.get("confirmed") is not True:
            raise ValueError("请先确认删除操作")
        deleted = webui_collected.delete_selected(payload.get("keys"))
        return {"deleted": deleted}

    def clear(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or payload.get("confirmed") is not True:
            raise ValueError("请先确认清空操作")
        platform = payload.get("platform")
        if platform == "all":
            deleted = webui_collected.clear_all()
        else:
            deleted = webui_collected.clear_platform(platform)
        return {"platform": platform, "deleted": deleted}

    def export_job(self, job, payload: dict) -> dict:
        from toolbox.config_manager import EXPORT_CATEGORIES, get_export_dir_readonly
        from toolbox.export_output import ExportOutputs, MAX_TOTAL_BYTES

        # A Web task must supply the capability before data/config/output work.
        if (not callable(getattr(job, 'checkpoint', None))
                or not callable(getattr(job, 'open_output', None))):
            raise ValueError("导出资源保护不可用，请重新创建任务")
        job.checkpoint()
        if type(payload) is not dict:
            raise ValueError("导出参数无效")
        requested = payload.get('formats') or []
        selected = payload.get('keys') or []
        if (type(requested) is not list or len(requested) > 3
                or any(type(fmt) is not str for fmt in requested)
                or type(selected) is not list or len(selected) > _MAX_EXPORT
                or any(type(key) is not str or len(key) > 512 for key in selected)):
            raise ValueError("导出数量或参数超出限制")
        formats = list(dict.fromkeys(fmt for fmt in requested if fmt in _FORMATS))
        if not formats:
            raise ValueError("请至少选择一种导出格式")
        keys = [key for key in selected if key]
        platform = payload.get("platform") or ""
        keyword = payload.get("keyword") or ""
        if (type(platform) is not str or len(platform) > 128
                or type(keyword) is not str or len(keyword) > 2000):
            raise ValueError("导出参数无效")
        job.checkpoint()
        if not keys:
            keys = collected_store.query_keys(platform, keyword, limit=_MAX_EXPORT)
        if not keys:
            raise ValueError("没有可导出的条目")
        if len(keys) > _MAX_EXPORT:
            raise ValueError(f"一次最多导出 {_MAX_EXPORT} 条")
        job.checkpoint()
        items_map = collected_store.read_by_keys(keys, include_raw=True)
        job.checkpoint()
        items = [items_map[key] for key in keys if key in items_map]
        if not items:
            raise ValueError("条目已不存在，请刷新后重试")
        comments = payload.get("comment_pages")
        try:
            comments = max(0, min(50, int(comments if comments is not None else 2)))
        except (TypeError, ValueError):
            comments = 0
        # The mutating getter performs a legacy migration. Web exports only
        # create their own files through the shared, write-before capability.
        export_root = Path(get_export_dir_readonly()).absolute()
        out_dir = export_root / EXPORT_CATEGORIES['video_data']
        output = ExportOutputs(
            [Path(job.workspace).absolute(), export_root], workspace=job.workspace,
            open_output=job.open_output, checkpoint=job.checkpoint,
            is_cancelled=getattr(job, 'is_cancelled', None))
        job.update(f"正在导出 {len(items)} 条…", 0.05)
        paths, skipped = export_per_video_flat(
            items, output_dir=str(out_dir), formats=formats, skip_existing=True,
            comments_pages=comments, progress=lambda msg: job.log(str(msg)), output=output)
        files = [output.path(path) for path in paths]
        result = {"exported": len(files), "skipped": len(skipped),
                  "formats": formats}
        if files:
            stamp = time.strftime("%Y%m%d_%H%M%S")
            archive = job.workspace / f"采集结果_{stamp}.zip"
            job.update("正在打包导出文件…", 0.9)
            try:
                with output.open(archive, max_bytes=MAX_TOTAL_BYTES) as sink, \
                        zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED) as zf:
                    used: set[str] = set()
                    for path in files:
                        output.checkpoint()
                        path = output.path(path)
                        try:
                            arc = path.relative_to(out_dir).as_posix()
                        except ValueError:
                            output.reject()
                        if arc in used:
                            output.reject()
                        used.add(arc)
                        before = path.stat()
                        count = 0
                        with open(path, 'rb', buffering=0) as source, zf.open(arc, 'w') as entry:
                            if not os.path.samestat(before, os.fstat(source.fileno())):
                                output.reject()
                            while True:
                                output.checkpoint()
                                chunk = source.read(64 * 1024)
                                if not chunk:
                                    break
                                count += len(chunk)
                                if count > before.st_size:
                                    output.reject()
                                entry.write(chunk)
                            after = output.path(path).stat()
                            if (count != before.st_size or not os.path.samestat(before, after)
                                    or after.st_size != before.st_size
                                    or after.st_mtime_ns != before.st_mtime_ns
                                    or after.st_ctime_ns != before.st_ctime_ns):
                                output.reject()
                        output.checkpoint()
            except BaseException:
                output.remove_owned(archive)
                raise
            job.add_file(archive)
            result["archive"] = archive.name
        job.update("导出完成", 1.0)
        output.finish()
        return result

    def download_job(self, job, payload: dict) -> dict:
        keys = [str(key) for key in payload.get("keys") or [] if str(key)]
        if not keys:
            raise ValueError("请先勾选要下载的条目")
        if len(keys) > 500:
            raise ValueError("一次最多下载 500 条")
        items_map = collected_store.read_by_keys(keys, include_raw=True)
        items = [items_map[key] for key in keys if key in items_map]
        if not items:
            raise ValueError("条目已不存在，请刷新后重试")
        quality = str(payload.get("quality") or "最高画质")
        try:
            threads = max(1, min(16, int(payload.get("threads") or 4)))
        except (TypeError, ValueError):
            threads = 4
        job.update(f"正在下载 {len(items)} 条到服务端导出目录…")
        summary = download_ops.download_items_mixed(
            items, quality_label=quality, threads=threads,
            log=lambda line: job.log(str(line)))
        job.update("下载完成", 1.0)
        return {"count": len(items), "summary": summary or "下载完成"}


def _num(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
