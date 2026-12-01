"""Bounded Taobao detail batches for the WebUI (L3, without Qt).

This owner keeps at most three process-local shop snapshots (schema 1, 4 MiB,
30 minutes). Selection uses only their server-captured numeric product IDs.
The existing shopping engine remains the owner of per-product directories and
item.json sidecars. Completed products are retained in the shared export tree;
only an atomic ZIP of completed Excel files is published in the job workspace.
No credential, persistent cache, second settings file or scheduled task is kept.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import threading
import time
import zipfile
from collections import OrderedDict
from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from platforms.taobao_media import (TaobaoImageDownloader, TaobaoMediaError,
                                    below as _below, cdn_url as _cdn_url,
                                    plain_chain as _plain_chain, regular as _regular,
                                    validate_picture)

TTL_SECONDS = 30 * 60
MAX_RESULTS = 3
MAX_ROWS = 2000
MAX_MEMORY = 4 * 1024 * 1024
MAX_SELECTED = 30
MAX_DETAIL_BYTES = 2 * 1024 * 1024
MAX_CELL_TEXT = 32767
MAX_IMAGES = 120
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_MEDIA_BYTES = 64 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_JSON_BYTES = 64 * 1024 * 1024
MAX_RENDER_NODES = 100_000
MAX_RENDER_DEPTH = 16
MAX_CONTAINER_ITEMS = 4096
REQUEST_INTERVAL = 3.0
_RESULT_ID = re.compile(r"[A-Za-z0-9_-]{32}")
_ITEM_ID = re.compile(r"[0-9]{1,32}")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_SHEETS = ("商品信息", "参数信息(全部)", "选购参数", "主图", "图文详情")
_BEIJING = timezone(timedelta(hours=8))


class TaobaoExportError(ValueError):
    """A safe message, never a raw platform exception or filesystem path."""

    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = result


class TaobaoCancelled(InterruptedError):
    def __init__(self, result):
        super().__init__("已取消淘宝商品详情导出，已完成的文件保留在导出目录")
        self.result = result


@dataclass(frozen=True)
class Prepared:
    result_id: str
    item_ids: tuple[str, ...]


@dataclass(frozen=True)
class _Snapshot:
    created: float
    models: bytes
    item_ids: tuple[str, ...]


def _text(value):
    if type(value) is not str or len(value) > MAX_CELL_TEXT or _CONTROL.search(value):
        raise TaobaoExportError("商品文本格式不支持完整导出，本项已跳过")


def _texts(value, max_bytes, *, checkpoint=None):
    """Bound exact primitive structures before rendering or serialization."""
    size, nodes = 0, 0
    active = set()

    def visit(item, depth):
        nonlocal size, nodes
        if checkpoint is not None:
            checkpoint()
        nodes += 1
        if nodes > MAX_RENDER_NODES or depth > MAX_RENDER_DEPTH:
            raise TaobaoExportError("商品信息展开超过上限，请减少数量后重试")
        if type(item) is str:
            _text(item)
            size += len(item.encode("utf-8"))
            if size > max_bytes:
                raise TaobaoExportError("商品信息超过大小上限，暂不能完整导出")
            return
        if type(item) not in (dict, list, tuple):
            raise TaobaoExportError("商品信息格式无效，本项已跳过")
        if len(item) > MAX_CONTAINER_ITEMS or id(item) in active:
            raise TaobaoExportError("商品信息展开超过上限，请减少数量后重试")
        active.add(id(item))
        try:
            if type(item) is dict:
                for key, child in item.items():
                    if type(key) is not str:
                        raise TaobaoExportError("商品信息格式无效，本项已跳过")
                    visit(key, depth + 1)
                    visit(child, depth + 1)
            else:
                for child in item:
                    visit(child, depth + 1)
        finally:
            active.remove(id(item))

    visit(value, 0)


def _model_values(value, model, *, list_fields=()):
    if type(value) is not model:
        raise TaobaoExportError("商品信息格式无效，本项已停止")
    result = {}
    for field in fields(model):
        child = getattr(value, field.name)
        if field.name in list_fields:
            if type(child) is not list or len(child) > MAX_CONTAINER_ITEMS:
                raise TaobaoExportError("商品信息展开超过上限，请减少数量后重试")
        elif type(child) is not str:
            raise TaobaoExportError("商品文本格式无效，本项已停止")
        result[field.name] = child
    return result


def _detail(value, item_id, *, checkpoint=None):
    import shopping

    if type(value) is not shopping.TaobaoItemDetail:
        raise TaobaoExportError("商品详情与所选商品不一致，本项已停止")
    raw = _model_values(value, shopping.TaobaoItemDetail, list_fields=(
        "main_images", "skus", "sku_props", "params", "desc_images", "desc_text",
        "local_main", "local_sku", "local_desc"))
    if value.item_id != item_id:
        raise TaobaoExportError("商品详情与所选商品不一致，本项已停止")
    if value.local_main or value.local_sku or value.local_desc or value.image_dir:
        raise TaobaoExportError("商品详情包含无效本地文件，本项已停止")
    if (type(value.skus) is not list
            or any(type(sku) is not shopping.ItemSku for sku in value.skus)
            or type(value.sku_props) is not list or type(value.params) is not list
            or type(value.main_images) is not list or type(value.desc_images) is not list
            or type(value.desc_text) is not list):
        raise TaobaoExportError("商品详情格式无效，本项已停止")
    raw["skus"] = [_model_values(sku, shopping.ItemSku) for sku in value.skus]
    _texts(raw, MAX_DETAIL_BYTES, checkpoint=checkpoint)
    if len(json.dumps(raw, ensure_ascii=False).encode("utf-8")) > MAX_DETAIL_BYTES:
        raise TaobaoExportError("商品详情超过大小上限，本项已停止")
    for pair in value.params:
        if (type(pair) not in (list, tuple) or len(pair) != 2
                or any(type(part) is not str for part in pair)):
            raise TaobaoExportError("商品参数格式无效，本项已停止")
    if any(type(text) is not str for text in value.desc_text):
        raise TaobaoExportError("商品详情文本格式无效，本项已停止")
    count = len(value.main_images) + len(value.desc_images)
    value.main_images = [_cdn_url(url) for url in value.main_images]
    value.desc_images = [_cdn_url(url) for url in value.desc_images]
    for group in value.sku_props:
        if (type(group) is not dict or type(group.get("values", [])) is not list
                or type(group.get("name", "")) is not str):
            raise TaobaoExportError("商品规格格式无效，本项已停止")
        names = []
        for option in group.get("values") or []:
            if (type(option) is not dict or type(option.get("name", "")) is not str
                    or type(option.get("image", "")) is not str):
                raise TaobaoExportError("商品规格格式无效，本项已停止")
            names.append(option.get("name") or "")
            if option.get("image"):
                option["image"] = _cdn_url(option["image"])
                count += 1
        _text(" / ".join(names))
    if count > MAX_IMAGES:
        raise TaobaoExportError("商品图片超过 120 张上限，本项已停止")
    return value


def _finish_workbook(path, detail, downloaded, output):
    from openpyxl import load_workbook

    workbook = load_workbook(path, data_only=False, keep_links=False)
    try:
        if tuple(workbook.sheetnames) != _SHEETS:
            raise TaobaoExportError("商品 Excel 结构校验失败，本项已停止")
        for name, urls in (("主图", detail.main_images), ("图文详情", detail.desc_images)):
            sheet = workbook[name]
            # The desktop exporter lists URLs only when every image failed.
            # Keep partial failures visible as well, without changing its columns.
            if any(url in downloaded for url in urls):
                for url in urls:
                    if url not in downloaded:
                        sheet.append(["图片未下载", url])
        for sheet in workbook.worksheets:
            output.checkpoint()
            if sheet.sheet_state != "visible":
                raise TaobaoExportError("商品 Excel 结构校验失败，本项已停止")
            for row in sheet.iter_rows():
                output.checkpoint()
                for cell in row:
                    if isinstance(cell.value, str):
                        cell.data_type = "s"
                        cell.hyperlink = None
        from toolbox.export_output import save_workbook
        temporary = path.with_name("." + secrets.token_hex(12) + ".xlsx")
        try:
            with output.open(temporary, max_bytes=MAX_OUTPUT_BYTES) as stream:
                save_workbook(workbook, stream, output.checkpoint)
            output.replace(temporary, path)
        finally:
            output.remove_owned(temporary)
    finally:
        workbook.close()


def _credential():
    from auth import get_cookie
    return get_cookie("taobao") or ""


def _safe_shop_url(value):
    if type(value) is not str or not value or len(value) > 2048:
        return ""
    try:
        parsed = urlsplit(value.strip())
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError:
        return ""
    if (parsed.scheme.lower() not in {"http", "https"} or not host
            or parsed.username or parsed.password or port not in (None, 80, 443)
            or not any(host == domain or host.endswith("." + domain)
                       for domain in ("taobao.com", "tmall.com"))):
        return ""
    path = parsed.path if parsed.path.startswith("/") else "/"
    return "https://" + host + path


def _fallback_product(value, item_id, message):
    value = value if type(value) is dict else {}
    image = value.get("pic") or ""
    try:
        image = _cdn_url(image) if image else ""
    except (TaobaoMediaError, TypeError, ValueError):
        image = ""
    price = value.get("price") or ""
    row = {
        "商品ID": item_id, "标题": value.get("title") or "", "价格": price,
        "销量": value.get("sales") or "", "图片": image,
        "链接": f"https://item.taobao.com/item.htm?id={item_id}",
        "获取时间": datetime.now(_BEIJING).strftime("%Y-%m-%d %H:%M:%S"),
        "详情获取失败": message,
    }
    reserve_price = value.get("reserve_price") or ""
    if reserve_price and reserve_price != price:
        row["原价"] = reserve_price
    if value.get("coupon"):
        row["优惠券"] = value["coupon"]
    return row


def _export_root():
    from toolbox.config_manager import get_export_dir_readonly
    return Path(get_export_dir_readonly()) / "淘宝商品"


def _summary(item_ids, rows, *, cancelled=False, stopped=False, reason=""):
    known = {row["item_id"] for row in rows}
    rows = list(rows) + [{"item_id": item_id, "status": "skipped",
                         "message": reason or ("任务已取消" if cancelled else "本次未执行")}
                        for item_id in item_ids if item_id not in known]
    succeeded = sum(row["status"] == "completed" for row in rows)
    failed = sum(row["status"] == "failed" for row in rows)
    skipped = len(rows) - succeeded - failed
    if cancelled:
        message = f"任务已取消：完成 {succeeded} 件，失败 {failed} 件，未执行 {skipped} 件；已完成的文件保留在导出目录"
    elif stopped:
        message = f"任务已停止：完成 {succeeded} 件，失败 {failed} 件，未执行 {skipped} 件。{reason}"
    elif failed:
        state = "部分完成" if succeeded else "失败"
        message = f"商品详情导出{state}：完成 {succeeded} 件，失败 {failed} 件"
    else:
        message = f"商品详情导出完成：共 {succeeded} 件"
    return {"platform": "taobao", "requested": len(item_ids), "succeeded": succeeded,
            "failed": failed, "skipped": skipped, "cancelled": cancelled,
            "stopped": stopped, "message": message, "rows": rows}


class TaobaoExports:
    def __init__(self, *, clock=time.monotonic, credential_reader=None, export_root=None, waiter=None):
        self._clock = clock
        self._credential_reader = credential_reader or _credential
        self._export_root = export_root or _export_root
        self._waiter = waiter or threading.Event().wait
        self._lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._results = OrderedDict()

    def _expire(self):
        now = self._clock()
        for key in list(self._results):
            if now - self._results[key].created >= TTL_SECONDS:
                del self._results[key]

    def capture(self, shop, products, is_cancelled=None):
        import shopping

        try:
            def checkpoint():
                if is_cancelled and is_cancelled():
                    raise InterruptedError("已取消商品解析")

            checkpoint()
            if (type(shop) is not shopping.ShopInfo or type(products) is not list
                    or not products or len(products) > MAX_ROWS
                    or any(type(product) is not shopping.ShopProduct for product in products)):
                raise TaobaoExportError("本次商品列表暂不支持详情导出，请重新解析")
            values = {"schema_version": "1",
                      "shop": _model_values(shop, shopping.ShopInfo),
                      "products": [_model_values(product, shopping.ShopProduct)
                                   for product in products]}
            _texts(values, MAX_MEMORY, checkpoint=checkpoint)
            ids = tuple(dict.fromkeys(product.item_id for product in products))
            if any(_ITEM_ID.fullmatch(item_id) is None for item_id in ids):
                raise TaobaoExportError("本次商品编号无效，请重新解析")
            raw = json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(raw) > MAX_MEMORY:
                raise TaobaoExportError("本次商品列表超过大小上限，请减少解析数量")
            with self._lock:
                self._expire()
                while self._results and (len(self._results) >= MAX_RESULTS
                        or sum(len(value.models) for value in self._results.values()) + len(raw) > MAX_MEMORY):
                    self._results.popitem(last=False)
                result_id = secrets.token_urlsafe(24)
                self._results[result_id] = _Snapshot(self._clock(), raw, ids)
            return {"taobao_available": True, "taobao_result_id": result_id,
                    "taobao_count": len(ids), "taobao_expires_in": TTL_SECONDS,
                    "taobao_message": "勾选商品后抓取详情与图片，每件商品生成一个 Excel"}
        except InterruptedError:
            raise
        except Exception as error:
            message = str(error) if isinstance(error, TaobaoExportError) else "本次商品列表暂不能导出，请重新解析"
            return {"taobao_available": False, "taobao_message": message}

    def prepare(self, payload):
        if (type(payload) is not dict or set(payload) != {"result_id", "item_ids"}
                or type(payload.get("result_id")) is not str
                or _RESULT_ID.fullmatch(payload["result_id"]) is None
                or type(payload.get("item_ids")) is not list
                or not 1 <= len(payload["item_ids"]) <= MAX_SELECTED
                or any(type(value) is not str or _ITEM_ID.fullmatch(value) is None
                       for value in payload["item_ids"])
                or len(set(payload["item_ids"])) != len(payload["item_ids"])):
            raise TaobaoExportError("请选择本次解析结果中的 1 至 30 件商品")
        prepared = Prepared(payload["result_id"], tuple(payload["item_ids"]))
        self._snapshot(prepared)
        return prepared

    def _snapshot(self, prepared):
        if (type(prepared) is not Prepared or type(prepared.result_id) is not str
                or _RESULT_ID.fullmatch(prepared.result_id) is None
                or type(prepared.item_ids) is not tuple
                or not 1 <= len(prepared.item_ids) <= MAX_SELECTED
                or any(type(value) is not str or _ITEM_ID.fullmatch(value) is None for value in prepared.item_ids)
                or len(set(prepared.item_ids)) != len(prepared.item_ids)):
            raise TaobaoExportError("商品导出参数无效，请重新选择")
        with self._lock:
            self._expire()
            snapshot = self._results.get(prepared.result_id)
            if snapshot is None:
                raise TaobaoExportError("商品结果已过期，请重新解析后选择商品")
            if not set(prepared.item_ids).issubset(snapshot.item_ids):
                raise TaobaoExportError("所选商品不属于本次解析结果，请重新选择")
            return snapshot

    def run(self, prepared, workspace, on_log=None, on_progress=None, is_cancelled=None, *,
            open_output=None, checkpoint=None):
        from toolbox.export_output import ExportOutputs

        if not callable(open_output) or not callable(checkpoint):
            raise TaobaoExportError("导出资源保护不可用，请重新创建任务")
        task_checkpoint = checkpoint
        if not self._run_lock.acquire(blocking=False):
            raise TaobaoExportError("已有淘宝商品详情任务正在执行，请等待完成")
        rows, completed = [], []
        stopped, reason = False, ""
        archive_temp = None
        archive_created = False
        outputs = None
        try:
            self._snapshot(prepared)
            ids = prepared.item_ids

            def guard():
                task_checkpoint()
                if is_cancelled and is_cancelled():
                    raise TaobaoCancelled(_summary(ids, rows, cancelled=True))

            def checkpoint():
                outputs.checkpoint() if outputs is not None else guard()

            checkpoint()
            credential = self._credential_reader()
            if not credential:
                raise TaobaoExportError("抓取淘宝商品详情需要登录")

            def identity():
                checkpoint()
                if self._credential_reader() != credential:
                    raise TaobaoExportError("登录状态已变化，本次任务已停止，请重新解析后重试")

            output = Path(self._export_root()).absolute()
            workspace = Path(workspace).absolute()
            outputs = ExportOutputs([workspace, output], workspace=workspace,
                                    open_output=open_output, checkpoint=guard,
                                    max_file_bytes=MAX_OUTPUT_BYTES)
            outputs.mkdir(output)
            outputs.mkdir(workspace)
            import shopping

            total_bytes = 0
            download = TaobaoImageDownloader(
                output, checkpoint=identity, max_file_bytes=MAX_IMAGE_BYTES,
                max_total_bytes=MAX_MEDIA_BYTES, max_pixels=MAX_IMAGE_PIXELS, output=outputs)
            for index, item_id in enumerate(ids):
                checkpoint()
                try:
                    identity()
                    if index:
                        remaining = REQUEST_INTERVAL
                        while remaining > 0:
                            identity()
                            step = min(0.2, remaining)
                            self._waiter(step)
                            remaining -= step
                    if on_log:
                        on_log(f"正在抓取商品 {item_id} 的详情（{index + 1}/{len(ids)}）")
                    if on_progress:
                        on_progress(f"抓取商品详情 {index + 1}/{len(ids)}", index / len(ids))
                    detail = _detail(shopping.fetch_taobao_item_detail(item_id, credential, log=None),
                                     item_id, checkpoint=checkpoint)
                    identity()
                    detail = shopping.download_item_images(detail, output, log=None, threads=1,
                                                           downloader=download, output=outputs)
                    identity()
                    directory = _below(Path(detail.image_dir), output)
                    if not directory.is_dir():
                        raise TaobaoExportError("商品输出目录无效，本项已停止")
                    for name in ("local_main", "local_sku", "local_desc"):
                        paths = getattr(detail, name)
                        if type(paths) is not list:
                            raise TaobaoExportError("商品图片结果格式无效，本项已停止")
                        for path in paths:
                            validate_picture(_below(Path(path), directory),
                                             max_bytes=MAX_IMAGE_BYTES, max_pixels=MAX_IMAGE_PIXELS)
                    target = _below(Path(shopping.default_item_xlsx_path(detail, output, output=outputs)), directory)
                    if target.exists():
                        # A new Web export must not replace an earlier desktop
                        # or Web workbook in the shared stable product archive.
                        target = _below(target.with_name(
                            target.stem + "_网页_"
                            + datetime.now(_BEIJING).strftime("%Y%m%d_%H%M%S_")
                            + secrets.token_hex(4) + ".xlsx"), directory)
                    if target.exists():
                        raise TaobaoExportError("商品 Excel 已存在，本项未覆盖")
                    temporary = target.with_name("." + secrets.token_hex(8) + ".xlsx")
                    try:
                        shopping.export_item_xlsx(detail, str(temporary), output=outputs)
                        identity()
                        _finish_workbook(temporary, detail, download.downloaded, outputs)
                        identity()
                        state = _regular(temporary)
                        if not stat.S_ISREG(state.st_mode) or not 0 < state.st_size <= MAX_OUTPUT_BYTES:
                            raise TaobaoExportError("商品 Excel 超过 32 MB 上限，本项已停止")
                        if total_bytes + state.st_size > MAX_ARCHIVE_BYTES - 65536:
                            raise TaobaoExportError("本批 Excel 超过 64 MB 附件上限，请减少选择数量")
                        outputs.replace(temporary, target)
                    finally:
                        outputs.remove_owned(temporary)
                    total_bytes += state.st_size
                    filename = f"商品_{item_id}.xlsx"
                    completed.append((target, filename))
                    expected = set(detail.main_images + detail.desc_images)
                    expected.update(option["image"] for group in detail.sku_props
                                    for option in group.get("values") or [] if option.get("image"))
                    missing = len(expected - download.downloaded)
                    message = "详情与 Excel 已保存"
                    if missing:
                        message += f"；{missing} 张图片未下载，可稍后重试"
                    rows.append({"item_id": item_id, "status": "completed",
                                 "message": message, "filename": filename, "missing_images": missing})
                    if on_log:
                        on_log(f"商品 {item_id} 导出完成")
                except TaobaoCancelled:
                    raise
                except Exception as error:
                    message = str(error) if isinstance(error, (TaobaoExportError, TaobaoMediaError)) else "商品详情抓取或导出失败，请稍后重试"
                    rows.append({"item_id": item_id, "status": "failed", "message": message})
                    # Never retry a risk challenge or silently switch identities.
                    raw = str(error).lower()
                    if (isinstance(error, TaobaoExportError) and ("登录状态" in message or "附件上限" in message)
                            or any(word in raw for word in ("cookie", "token", "登录", "captcha", "rgv", "风控", "验证", "429", "403"))):
                        stopped = True
                        reason = message if isinstance(error, TaobaoExportError) else "平台暂未允许继续抓取详情，请稍后重试"
                    if on_log:
                        on_log(f"商品 {item_id}：{message}")
                    if stopped:
                        break
            checkpoint()
            result = _summary(ids, rows, stopped=stopped, reason=reason)
            if not completed:
                raise TaobaoExportError(result["message"] + "；没有生成可下载文件", result=result)
            archive = workspace / ("淘宝商品详情_" + secrets.token_hex(6) + ".zip")
            archive_temp = archive.with_suffix(".partial")
            with outputs.open(archive_temp, max_bytes=MAX_ARCHIVE_BYTES) as output_stream:
                archive_created = True
                with zipfile.ZipFile(output_stream, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=False) as bundle:
                    for path, filename in completed:
                        checkpoint()
                        _plain_chain(path)
                        bundle.write(path, filename)
                    bundle.writestr("结果清单.json", json.dumps({"schema_version": 1, **result}, ensure_ascii=False, indent=2))
            if _regular(archive_temp).st_size > MAX_ARCHIVE_BYTES:
                raise TaobaoExportError("本批附件超过 64 MB 上限，请减少选择数量；已完成的 Excel 保留在导出目录")
            checkpoint()
            if archive.exists():
                raise TaobaoExportError("附件已存在，请重新导出")
            outputs.replace(archive_temp, archive)
            archive_temp = None
            if on_progress:
                on_progress(result["message"], 1.0)
            outputs.finish()
            return result, archive
        except (TaobaoCancelled, TaobaoExportError):
            raise
        except TaobaoMediaError as error:
            raise TaobaoExportError(str(error)) from None
        except Exception:
            raise TaobaoExportError("淘宝商品详情导出失败，请稍后重试；已完成的文件保留在导出目录") from None
        finally:
            try:
                if archive_created and archive_temp is not None:
                    try:
                        outputs.remove_owned(archive_temp)
                    except OSError:
                        if on_log:
                            on_log("部分临时文件未能清理，已完成的本地文件仍保留")
            finally:
                self._run_lock.release()

    def run_json(self, prepared, workspace, on_log=None, on_progress=None, is_cancelled=None, *,
                 open_output=None, checkpoint=None):
        """Export selected full detail DTOs as a bounded JSON attachment."""
        from toolbox.export_output import ExportOutputs

        if not callable(open_output) or not callable(checkpoint):
            raise TaobaoExportError("导出资源保护不可用，请重新创建任务")
        task_checkpoint = checkpoint
        if not self._run_lock.acquire(blocking=False):
            raise TaobaoExportError("已有淘宝商品详情任务正在执行，请等待完成")
        rows, product_rows = [], {}
        stopped, reason = False, ""
        temporary = None
        outputs = None
        try:
            snapshot = self._snapshot(prepared)
            captured = json.loads(snapshot.models.decode("utf-8"))
            ids = prepared.item_ids
            products = {item.get("item_id"): item for item in captured.get("products", [])
                        if type(item) is dict}
            shop = captured.get("shop")
            if type(shop) is not dict:
                raise TaobaoExportError("店铺结果无效，请重新解析")
            shop_output = {"店铺名": shop.get("shop_name") or "",
                           "卖家ID": shop.get("seller_id") or "",
                           "店铺ID": shop.get("shop_id") or ""}
            shop_url = _safe_shop_url(shop.get("url"))
            if shop_url:
                shop_output["店铺链接"] = shop_url
            shop_output = {key: value for key, value in shop_output.items() if value}

            def guard():
                task_checkpoint()
                if is_cancelled and is_cancelled():
                    raise TaobaoCancelled(_summary(ids, rows, cancelled=True))

            def checkpoint():
                outputs.checkpoint() if outputs is not None else guard()

            checkpoint()
            credential = self._credential_reader()
            if not credential:
                raise TaobaoExportError("抓取淘宝商品详情需要登录")

            def identity():
                checkpoint()
                if self._credential_reader() != credential:
                    raise TaobaoExportError("登录状态已变化，本次任务已停止，请重新解析后重试")

            workspace = Path(workspace).absolute()
            outputs = ExportOutputs([workspace], workspace=workspace,
                                    open_output=open_output, checkpoint=guard)
            outputs.mkdir(workspace)
            _plain_chain(workspace)
            import shopping

            for index, item_id in enumerate(ids):
                checkpoint()
                try:
                    identity()
                    if index:
                        remaining = REQUEST_INTERVAL
                        while remaining > 0:
                            identity()
                            step = min(0.2, remaining)
                            self._waiter(step)
                            remaining -= step
                    if on_log:
                        on_log(f"正在抓取商品 {item_id} 的详情（{index + 1}/{len(ids)}）")
                    if on_progress:
                        on_progress(f"抓取商品详情 {index + 1}/{len(ids)}", index / len(ids))
                    detail = _detail(shopping.fetch_taobao_item_detail(item_id, credential, log=None),
                                     item_id, checkpoint=checkpoint)
                    identity()
                    item = detail.to_dict()
                    if type(item) is not dict:
                        raise TaobaoExportError("商品详情格式无效，本项已停止")
                    # This attachment contains remote image URLs, never server-local paths.
                    item.pop("本地图片目录", None)
                    item.pop("本地图片", None)
                    item["链接"] = f"https://item.taobao.com/item.htm?id={item_id}"
                    _texts(item, MAX_DETAIL_BYTES, checkpoint=checkpoint)
                    product_rows[item_id] = item
                    rows.append({"item_id": item_id, "status": "completed",
                                 "message": "商品完整详情已加入 JSON"})
                    if on_log:
                        on_log(f"商品 {item_id} 详情已加入 JSON")
                except TaobaoCancelled:
                    raise
                except Exception as error:
                    message = "商品详情获取失败，以下保留解析列表信息"
                    product_rows[item_id] = _fallback_product(products.get(item_id), item_id, message)
                    rows.append({"item_id": item_id, "status": "failed", "message": message})
                    raw = str(error).lower()
                    if (isinstance(error, TaobaoExportError) and "登录状态" in str(error)
                            or any(word in raw for word in ("cookie", "token", "登录", "captcha",
                                                            "rgv", "风控", "验证", "429", "403"))):
                        stopped = True
                        reason = (str(error) if isinstance(error, TaobaoExportError)
                                  else "平台暂未允许继续抓取详情，请稍后重试")
                    if on_log:
                        on_log(f"商品 {item_id} 详情未获取，已保留解析列表信息")
                    if stopped:
                        break

            checkpoint()
            for item_id in ids:
                if item_id not in product_rows:
                    product_rows[item_id] = _fallback_product(
                        products.get(item_id), item_id, "未抓取详情，以下保留解析列表信息")
            result = _summary(ids, rows, stopped=stopped, reason=reason)
            payload = {"店铺": shop_output, "商品数": len(ids),
                       "商品": [product_rows[item_id] for item_id in ids]}
            warnings = [f"商品 {row['item_id']}：{row['message']}" for row in rows
                        if row["status"] != "completed"]
            if warnings:
                payload["导出告警"] = warnings
            _texts(shop_output, MAX_DETAIL_BYTES, checkpoint=checkpoint)
            _texts(payload["商品"], MAX_JSON_BYTES, checkpoint=checkpoint)
            data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            if not data or len(data) > MAX_JSON_BYTES:
                raise TaobaoExportError("所选商品 JSON 超过 64 MB 上限，请减少选择数量")

            target = _below(workspace / ("淘宝商品详情_" + secrets.token_hex(6) + ".json"), workspace)
            if target.exists():
                raise TaobaoExportError("JSON 附件已存在，请重新导出")
            temporary_candidate = target.with_name("." + secrets.token_hex(8) + ".partial")
            temporary = temporary_candidate
            with outputs.open(temporary, max_bytes=MAX_JSON_BYTES) as output_stream:
                output_stream.write(data)
                output_stream.flush()
            if _regular(temporary).st_size != len(data):
                raise TaobaoExportError("JSON 附件写入校验失败，请稍后重试")
            checkpoint()
            try:
                os.link(temporary, target)
            except FileExistsError:
                raise TaobaoExportError("JSON 附件已存在，请重新导出") from None
            except OSError:
                raise TaobaoExportError("JSON 附件无法安全发布，请稍后重试") from None
            try:
                temporary.unlink()
            except OSError:
                # The linked target is complete; finally retries this owned temp path.
                pass
            else:
                temporary = None
            if on_progress:
                on_progress(result["message"], 1.0)
            outputs.path(target)
            outputs.finish()
            return result, target
        except (TaobaoCancelled, TaobaoExportError):
            raise
        except Exception:
            raise TaobaoExportError("淘宝商品 JSON 导出失败，请稍后重试") from None
        finally:
            try:
                if temporary is not None:
                    outputs.remove_owned(temporary)
            except OSError:
                if on_log:
                    on_log("JSON 临时附件未能清理")
            self._run_lock.release()
