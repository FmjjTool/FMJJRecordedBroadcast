"""闲鱼购物用例与本地商品资料库的唯一写入方（Qt-free）。

存储：统一导出目录/闲鱼商品/<北京时间_标题_稳定ID>/资料/item.json + 图片/主图/。
schema=1；旧 <稳定ID>/item.json + images/ 原位兼容，不迁移或改名。
primary 为平台详情的本地资料快照；assets 与 Web 产物列表只是扫描派生视图。
去重键为 item_id，已有完整资料默认跳过；失败图片允许重试补全，不迁移旧库。
不写 collected.db / increment.db，不触碰腾讯文档，不保存任何会话或原始响应。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import httpx

from platforms import xianyu
from toolbox.durable_io import atomic_write_json
from toolbox.shopping_archive import (archive_dir, archive_lock, find_archive,
                                      inside as _inside, layout, metadata_path)

MAX_IMAGE_BYTES = 20 * 1024 * 1024


class _Progress:
    """只发送固定字段和本地计数；观察者故障不能改变下载/落盘结果。"""
    _COUNTS = ("item_index", "item_total", "image_index", "image_total",
               "image_completed", "image_failed", "bytes_done", "bytes_total")

    def __init__(self, callback):
        self.callback = callback
        self.value = None

    def emit(self, phase, message, value=None, **counts):
        if value is not None:
            value = max(0.0, min(1.0 if phase == "done" else 0.99, float(value)))
            self.value = max(self.value or 0.0, value)
        event = {"phase": phase, "message": message, "progress": self.value}
        event.update((key, counts[key]) for key in self._COUNTS
                     if isinstance(counts.get(key), (int, float))
                     and not isinstance(counts[key], bool) and counts[key] >= 0)
        if callable(self.callback):
            try:
                self.callback(event)
            except Exception:
                pass


def _byte_text(value):
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MiB"
    if value >= 1024:
        return f"{value / 1024:.1f} KiB"
    return f"{value} B"


def _credential():
    # get_cookie 的读取链无保存/迁移/刷新调用；请求前选定当前有效登录快照。
    import auth
    return auth.get_cookie("xianyu") or ""


class _TaskCredential:
    """任务一旦使用某登录态，账号变化/关闭后停止，不能切换身份继续。"""
    def __init__(self):
        self.snapshot = None

    def __call__(self):
        current = _credential()
        if self.snapshot is not None and current != self.snapshot:
            raise xianyu.AuthRequired("闲鱼登录状态已变化，请重新开始本次任务")
        self.snapshot = current
        return current

    def check(self):
        if self.snapshot is not None:
            self()


def _image_urls(item):
    sources = item.get("images")
    return list(dict.fromkeys(
        url for source in (sources[:30] if isinstance(sources, list) else [])
        if (url := xianyu.image_url(source))))


def _row(item, *, image_scope="detail"):
    images = _image_urls(item)
    return {key: str(item.get(key) or "") for key in
            ("item_id", "title", "price", "sales", "seller", "location", "url", "status")} | {
                "description": str(item.get("description") or "")[:30000],
                "images": images,
                "image": bool(images),
                "image_scope": image_scope,
                "image_count": len(images)}


def search(text, limit=30, on_log=None, is_cancelled=None, *, page=1):
    page = xianyu.validate_search_page(page)
    try:
        limit = int(limit)
    except (ValueError, TypeError) as exc:
        raise ValueError("搜索数量须为 1–30") from exc
    if not 1 <= limit <= xianyu.MAX_ITEMS:
        raise ValueError("搜索数量须为 1–30")
    keyword = str(text or "").strip()
    result = xianyu.search_page(keyword, limit, page=page, credential=_TaskCredential(),
                               on_log=on_log, is_cancelled=is_cancelled)
    items = result["items"]
    return result | {"platform": "xianyu", "kind": "search", "keyword": keyword,
                     "items": [_row(item, image_scope="search") for item in items], "total": len(items),
                     "summary": f"闲鱼搜索已完成：第 {page} 页 · {len(items)} 件商品"}


def fetch_detail(text, on_log=None, is_cancelled=None):
    """桌面预览单品，只有后续确认入库才调用 save_detail。"""
    item = xianyu.fetch_item(text, credential=_TaskCredential(),
                             on_log=on_log, is_cancelled=is_cancelled)
    return {"platform": "xianyu", "kind": "item", "items": [_row(item)],
            "total": 1, "summary": "已获取闲鱼商品详情"}


def parse(text, on_log=None, is_cancelled=None, *, on_progress=None):
    """解析单品链接后立即归档详情与图片；关键词搜索仍由单独用例只读处理。"""
    credential = _TaskCredential()
    progress = _Progress(on_progress)
    progress.emit("initial", "准备解析闲鱼商品", item_index=1, item_total=1)
    progress.emit("detail", "正在获取商品详情", item_index=1, item_total=1)
    try:
        item = xianyu.fetch_item(text, credential=credential,
                                 on_log=on_log, is_cancelled=is_cancelled)
    except xianyu.Cancelled:
        progress.emit("cancelled", "已取消获取商品详情", item_index=1, item_total=1)
        raise
    except Exception:
        progress.emit("error", "商品详情获取失败，任务已结束", item_index=1, item_total=1)
        raise
    result = save_detail(item, on_log=on_log, is_cancelled=is_cancelled,
                         credential=credential, on_progress=on_progress)
    saved_item = (result.get("items") or [{}])[0]
    row = _row(item) | {"saved": bool(saved_item.get("saved") or saved_item.get("skipped"))}
    summary = result["summary"]
    if result.get("failures"):
        summary += "；" + result["failures"][0]["error"]
    return {"platform": "xianyu", "kind": "item", "items": [row], "total": 1,
            "failures": result.get("failures", []),
            "cancelled": bool(result.get("cancelled")), "summary": summary}


def is_item_reference(text: str) -> bool:
    """判断输入是否为规范化商品 ID / 官方商品链接，供 UI 入口路由使用。"""
    try:
        xianyu.item_id(text)
    except (TypeError, ValueError):
        return False
    return True


def normalize_items(items):
    """只接受 ID/官方链接，忽略客户端图片地址和其他业务字段。"""
    if not isinstance(items, list) or not 1 <= len(items) <= xianyu.MAX_ITEMS:
        raise ValueError("请勾选 1–30 件闲鱼商品")
    result = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("商品格式无效，请重新搜索后勾选")
        value = xianyu.item_id(item.get("item_id") or item.get("url") or "")
        if value not in result:
            result.append(value)
    return result


def _root(*, readonly=False):
    from toolbox.config_manager import export_output_dir
    return export_output_dir("xianyu_shop", create=not readonly)


def _image_bytes(url, cancel, *, on_bytes=None):
    """无账户头的独立客户端；每次重定向重新检查 CDN 白名单。"""
    with httpx.Client(timeout=httpx.Timeout(20, connect=8), follow_redirects=False) as client:
        for _ in range(4):
            xianyu.check_cancel(cancel)
            url = xianyu.image_url(url)
            if not url:
                raise ValueError("商品图片来源不受支持，已停止下载")
            with client.stream("GET", url, headers={"User-Agent": xianyu.UA}) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers.get("location", ""))
                    continue
                if response.status_code != 200:
                    raise ValueError("商品图片暂时无法下载，请稍后重试")
                if not response.headers.get("content-type", "").lower().startswith("image/"):
                    raise ValueError("商品图片返回了其他内容，已停止保存")
                length = response.headers.get("content-length", "")
                total = (int(length) if len(length) <= 12 and length.isascii() and length.isdigit()
                         and response.headers.get("content-encoding", "").strip().lower() in {"", "identity"}
                         and not response.headers.get("transfer-encoding") else None)
                total = total if total is not None and 0 < total <= MAX_IMAGE_BYTES else None
                last_time, last_fraction = time.monotonic(), 0.0

                def notify(done, *, force=False):
                    nonlocal last_time, last_fraction
                    if on_bytes is None:
                        return
                    now = time.monotonic()
                    fraction = done / total if total else 0.0
                    if force or now - last_time >= 0.15 or fraction - last_fraction >= 0.05:
                        on_bytes(done, total)
                        last_time, last_fraction = now, fraction

                notify(0, force=True)
                body = bytearray()
                for block in response.iter_bytes(65536):
                    xianyu.check_cancel(cancel)
                    body.extend(block)
                    if len(body) > MAX_IMAGE_BYTES:
                        raise ValueError("商品图片超过 20 MB，已停止下载")
                    if total is not None and len(body) > total:
                        total = None
                    notify(len(body))
                if total is not None and len(body) != total:
                    total = None
                notify(len(body), force=True)
                return bytes(body)
    raise ValueError("商品图片跳转过多，请稍后重试")


def preview_image(item_id, image_url, is_cancelled=None):
    """只读商品缩略图；优先使用已下载图片，不读取账户或写入缓存。"""
    from PIL import Image

    value = xianyu.item_id(item_id)
    url = xianyu.image_url(image_url)
    if not url:
        raise ValueError("商品图片来源不受支持")
    xianyu.check_cancel(is_cancelled)
    root = _root(readonly=True)
    name = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24] + ".jpg"
    folder = find_archive(root, value)
    path = None
    if folder is not None:
        for image_folder in (layout(folder)["main"], _inside(folder / "images", folder)):
            candidate = _inside(image_folder / name, folder)
            if candidate.is_file():
                path = candidate
                break
    try:
        if path is not None:
            with path.open("rb") as stream:
                raw = stream.read(MAX_IMAGE_BYTES + 1)
        else:
            raw = _image_bytes(url, is_cancelled)
        if len(raw) > MAX_IMAGE_BYTES:
            raise ValueError("商品图片超过 20 MB，无法预览")
        xianyu.check_cancel(is_cancelled)
        with Image.open(io.BytesIO(raw)) as source:
            if source.width * source.height > 40_000_000:
                raise ValueError("商品图片像素过大，无法预览")
            source.draft("RGB", (480, 300))
            source.thumbnail((480, 300), Image.Resampling.LANCZOS)
            converted = source.convert("RGBA" if "A" in source.getbands() else "RGB")
            try:
                output = io.BytesIO()
                converted.save(output, "PNG")
                return output.getvalue()
            finally:
                converted.close()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("商品图片损坏，无法预览") from exc


def _download_image(url, folder, cancel, *, archive_root, on_event=None):
    from PIL import Image
    name = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24] + ".jpg"
    path = _inside(folder / name, folder)
    relative = _inside(path, archive_root).relative_to(archive_root).as_posix()
    if path.is_file():
        if on_event is not None:
            on_event("cached")
        return relative
    raw = (_image_bytes(url, cancel, on_bytes=lambda done, total: on_event("bytes", done, total))
           if on_event is not None else _image_bytes(url, cancel))
    # 统一转 RGB JPEG，去除元数据；显式像素上限避免解压炸弹。
    try:
        with Image.open(io.BytesIO(raw)) as source:
            if source.width * source.height > 40_000_000:
                raise ValueError("商品图片像素过大，已停止保存")
            source.load()
            converted = source.convert("RGB")
            try:
                output = io.BytesIO()
                converted.save(output, "JPEG", quality=95)
                data = output.getvalue()
            finally:
                converted.close()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("商品图片格式损坏，已停止保存") from exc
    xianyu.check_cancel(cancel)
    fd, temporary = tempfile.mkstemp(prefix=".image-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return relative


def _existing(folder, item_id=None):
    path = metadata_path(folder, "item.json")
    if not path.is_file() or path.stat().st_size > xianyu.MAX_BODY:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("schema_version") != 1
                or data.get("kind") != "xianyu_item" or not data.get("download_complete")):
            return None
        value = xianyu.item_id(data.get("item_id") or "")
        if item_id is not None and value != item_id:
            return None
        if not isinstance(data.get("local_images"), list):
            return None
        if any(not isinstance(rel, str) or not _inside(folder / rel, folder).is_file()
               for rel in data.get("local_images", [])):
            return None
        return data
    except (OSError, ValueError, TypeError):
        return None


def list_saved(limit=200):
    """本地资料只读列表，不创建闲鱼目录、不发平台请求。"""
    root = _root(readonly=True)
    rows = []
    seen = set()
    if root.is_dir():
        for folder in sorted(root.iterdir()):
            if not folder.is_dir() or folder.name.startswith("."):
                continue
            try:
                record = _existing(_inside(folder, root))
            except (ValueError, OSError):
                continue
            if record and record["item_id"] not in seen:
                seen.add(record["item_id"])
                rows.append(_row(record) | {"saved": True})
                if len(rows) >= max(1, min(500, int(limit))):
                    break
    return {"platform": "xianyu", "items": rows, "total": len(rows),
            "summary": f"已读取 {len(rows)} 件本地闲鱼商品资料"}


def _save_items(items, on_log=None, is_cancelled=None, *, details=None, credential=None,
                on_progress=None):
    ids = normalize_items(items)
    progress = _Progress(on_progress)
    total = len(ids)
    progress.emit("initial", f"准备保存 {total} 件闲鱼商品", 0.0,
                  item_index=0, item_total=total)
    try:
        root = _root()
    except Exception:
        progress.emit("error", "保存目录暂不可用，任务已结束", item_index=0, item_total=total)
        raise
    saved, skipped, failures, results = 0, 0, [], []
    cancelled = False
    credential = credential or _TaskCredential()
    counts = {"item_index": 0, "item_total": total}
    for index, value in enumerate(ids, 1):
        counts = {"item_index": index, "item_total": total}
        item_progress = lambda fraction: (index - 1 + fraction) / total
        try:
            xianyu.check_cancel(is_cancelled)
            credential.check()
            if on_log:
                on_log(f"保存闲鱼商品 {index}/{len(ids)}")
            progress.emit("detail", f"检查商品 {index}/{total} 的本地资料",
                          item_progress(0.0), **counts)
            with archive_lock(root, value):
                folder = find_archive(root, value)
                existing = _existing(folder, value) if folder is not None else None
                detail = (details or {}).get(value) if details is not None else None
                if detail is not None and (not isinstance(detail, dict)
                        or xianyu.item_id(detail.get("item_id") or "") != value):
                    raise ValueError("闲鱼返回了其他商品，已停止保存")
                # 单品解析已取得新详情时，旧完整档案仍可能只有较早的一张图。
                # 只补存本次详情缺少的图片；仅 ID 批量入库继续沿用完整档案跳过语义。
                if existing and (detail is None
                        or set(_image_urls(detail)).issubset(_image_urls(existing))):
                    results.append(_row(existing) | {"saved": True, "skipped": True})
                    skipped += 1
                    count = len(_image_urls(existing))
                    progress.emit("item_done", f"商品 {index}/{total} 已完整保存，跳过",
                                  item_progress(1.0), **counts, image_index=count,
                                  image_total=count, image_completed=count, image_failed=0)
                    continue
                if detail is None:
                    progress.emit("detail", f"正在获取商品 {index}/{total} 的详情",
                                  item_progress(0.0), **counts)
                    detail = xianyu.fetch_item(value, credential=credential,
                                               on_log=on_log, is_cancelled=is_cancelled)
                if not isinstance(detail, dict) or xianyu.item_id(detail.get("item_id") or "") != value:
                    raise ValueError("闲鱼返回了其他商品，已停止保存")
                credential.check()
                xianyu.check_cancel(is_cancelled)
                images = _image_urls(detail)
                counts.update(image_index=0, image_total=len(images),
                              image_completed=0, image_failed=0)
                progress.emit("detail", f"商品 {index}/{total} 详情已获取，共 {len(images)} 张图片",
                              item_progress(0.05), **counts)
                folder = archive_dir(root, value, detail.get("title") or "")
                record_path = metadata_path(folder, "item.json")
                image_folder = (_inside(folder / "images", folder)
                                if record_path.parent == folder else layout(folder)["main"])
                image_folder.mkdir(exist_ok=True)
                local, image_failures = [], 0
                for image_index, url in enumerate(images, 1):
                    xianyu.check_cancel(is_cancelled)
                    counts.update(image_index=image_index)
                    state = {"cached": False}
                    download_failed = False
                    prefix = f"商品 {index}/{total} · 图片 {image_index}/{len(images)}"
                    image_progress = lambda fraction: item_progress(
                        0.05 + 0.85 * (image_index - 1 + fraction) / len(images))
                    progress.emit("image", prefix + f"：准备下载；已保存 {len(local)} 张，失败 {image_failures} 张",
                                  image_progress(0.0), **counts)

                    def image_event(kind, done=0, byte_total=None):
                        if kind == "cached":
                            state["cached"] = True
                            return
                        suffix = f"已接收 {_byte_text(done)}"
                        if byte_total:
                            suffix += f" / {_byte_text(byte_total)}"
                        fraction = min(1.0, done / byte_total) * 0.95 if byte_total else 0.0
                        progress.emit("image", prefix + "：" + suffix
                                      + f"；已保存 {len(local)} 张，失败 {image_failures} 张",
                                      image_progress(fraction), **counts,
                                      bytes_done=done, bytes_total=byte_total)

                    try:
                        options = {"archive_root": folder}
                        if on_progress is not None:
                            options["on_event"] = image_event
                        local.append(_download_image(url, image_folder, is_cancelled,
                                                     **options))
                    except xianyu.Cancelled:
                        raise
                    except (ValueError, OSError, httpx.HTTPError):
                        image_failures += 1
                        download_failed = True
                    counts.update(image_completed=len(local), image_failed=image_failures)
                    outcome = ("图片下载失败，可重试补全" if download_failed else
                               ("已复用本地图片" if state["cached"] else "图片已保存"))
                    progress.emit("image", prefix + "：" + outcome
                                  + f"；已保存 {len(local)} 张，失败 {image_failures} 张",
                                  image_progress(1.0), **counts)
                # 仅白名单字段落盘，服务器按 ID 回取，客户端不能注入路径/正文。
                record = {key: detail.get(key, "") for key in (
                    "item_id", "title", "price", "sales", "seller", "location", "status", "url", "description")}
                record.update({"kind": "xianyu_item", "schema_version": 1, "platform": "xianyu",
                               "images": images, "local_images": local,
                               "download_complete": image_failures == 0,
                               "saved_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")})
                xianyu.check_cancel(is_cancelled)
                progress.emit("write", f"正在写入商品 {index}/{total} 的资料",
                              item_progress(0.95), **counts)
                xianyu.check_cancel(is_cancelled)
                atomic_write_json(record_path, record)
                results.append(_row(record) | {"saved": not image_failures})
                if image_failures:
                    failures.append({"item_id": value, "error": f"资料已保存，{image_failures} 张图片下载失败，可重试补全"})
                else:
                    saved += 1
                progress.emit("item_done",
                              f"商品 {index}/{total} " + (f"资料已写入，含 {image_failures} 张失败图片"
                                                          if image_failures else "保存成功"),
                              item_progress(1.0), **counts)
        except xianyu.Cancelled:
            cancelled = True
            break
        except (xianyu.AuthRequired, xianyu.Blocked, xianyu.RateLimited) as exc:
            failures.append({"item_id": value, "error": str(exc)})
            progress.emit("item_done", f"商品 {index}/{total} 处理失败，已停止后续商品",
                          item_progress(1.0), **counts)
            break  # 认证/风控不继续逐件请求。
        except (ValueError, OSError, httpx.HTTPError):
            failures.append({"item_id": value, "error": "商品保存失败，请检查网络与保存目录后重试"})
            progress.emit("item_done", f"商品 {index}/{total} 保存失败",
                          item_progress(1.0), **counts)
    remaining = max(0, len(ids) - saved - skipped - len(failures))
    state = '已取消' if cancelled else ('任务已停止' if remaining else '已完成')
    summary = f"{state}：闲鱼商品入库 {saved} 件，已存在 {skipped} 件，失败 {len(failures)} 件"
    if remaining:
        summary += f"，未处理 {remaining} 件"
    if cancelled:
        progress.emit("cancelled", summary, **counts)
    else:
        message = (f"任务已停止：失败 {len(failures)} 件，未处理 {remaining} 件" if remaining else
                   (f"已完成（含失败）：入库 {saved} 件，已存在 {skipped} 件，失败 {len(failures)} 件"
                    if failures else f"已完成：成功 {saved} 件，已存在 {skipped} 件"))
        progress.emit("done", message, (total - remaining) / total, **counts)
    return {"platform": "xianyu", "saved": saved, "skipped": skipped, "failed": len(failures),
            "failures": failures, "items": results, "cancelled": cancelled,
            "remaining": remaining,
            "summary": summary + "；资料与图片位于「闲鱼商品」目录"}


def save_items(items, on_log=None, is_cancelled=None, *, on_progress=None):
    return _save_items(items, on_log=on_log, is_cancelled=is_cancelled, on_progress=on_progress)


def save_detail(detail, on_log=None, is_cancelled=None, *, credential=None, on_progress=None):
    """保存已经解析的详情 DTO，避免单品解析成功后再次请求商品详情。"""
    if not isinstance(detail, dict):
        raise ValueError("闲鱼商品资料格式无效，无法保存")
    value = xianyu.item_id(detail.get("item_id") or "")
    if on_log:
        on_log("正在保存商品详情并下载图片")
    return _save_items([{"item_id": value}], on_log=on_log,
                       is_cancelled=is_cancelled, details={value: detail},
                       credential=credential, on_progress=on_progress)
