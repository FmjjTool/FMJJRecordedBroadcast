"""Private, bounded shopping-result snapshots and offline Excel exports (L3).

ShoppingExports is the sole owner of these derived, process-local snapshots:
schema 1, at most three results / 16 MiB in total, expiring after 30 minutes.
No database, credential reader or persistent cache is used. Only models captured
by the server's current parse operation can become a snapshot. Export files are
created below the job workspace, then published atomically as one attachment.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import stat
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, fields
from pathlib import Path

TTL_SECONDS = 30 * 60
MAX_RESULTS = 3
MAX_ROWS = 2000
MAX_MEMORY = 16 * 1024 * 1024
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_CELL_TEXT = 32767
_ID = re.compile(r"[A-Za-z0-9_-]{32}")
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_PLATFORMS = {"douyin": "抖音商城", "bili": "B站小店"}


class ShoppingExportError(ValueError):
    """A safe, user-facing export failure; never contains a raw path/error."""


@dataclass(frozen=True)
class _Snapshot:
    created: float
    platform: str
    count: int
    models: bytes
    images: tuple[tuple[int, bytes], ...]
    size: int


def _cancel(callback):
    if callback and callback():
        raise InterruptedError("已取消商品导出")


def _regular(path: Path):
    state = path.lstat()
    if stat.S_ISLNK(state.st_mode) or getattr(state, "st_file_attributes", 0) & _REPARSE:
        raise OSError("unsupported link")
    return state


def _plain_chain(path: Path):
    """Reject symbolic links and Windows junction/reparse ancestors."""
    if not path.is_absolute() or ".." in path.parts:
        raise OSError("invalid path")
    for part in (*reversed(path.parents), path):
        _regular(part)


def _local_image(model, root: Path | None, remaining: int, *, pictures=None,
                 is_cancelled=None):
    """Freeze a pinned local picture as worker-generated PNG, entirely in memory."""
    from platforms.shopping_workbook_images import (ShoppingWorkbookImages,
        ShoppingWorkbookError, local_image_path)

    if root is None:
        return None
    path = local_image_path(model, root)
    if path is None:
        return None
    if pictures is None:
        pictures = ShoppingWorkbookImages(lambda: _cancel(is_cancelled))
    try:
        return pictures.snapshot(path, remaining=remaining)
    except ShoppingWorkbookError:
        if pictures.callback_failed:
            raise
        raise ShoppingExportError("本次商品图片资源或安全校验失败，无法导出，请减少数量后重试") from None


def _flat_model(model, expected, budget, is_cancelled, *, numbers=(), integers=(),
                booleans=(), omit=()):
    """Known export models are flat; reject arbitrary graphs before copying."""
    if type(model) is not expected:
        raise ShoppingExportError("本次商品信息格式不支持导出，请重新解析")
    result = {}
    for field in fields(expected):
        _cancel(is_cancelled)
        if field.name in omit:
            continue
        value = getattr(model, field.name)
        if field.name in numbers:
            if (type(value) not in (int, float) or abs(value) > 10 ** 15
                    or not math.isfinite(value)):
                raise ShoppingExportError("本次商品数值格式不支持导出，请重新解析")
        elif field.name in integers:
            if type(value) is not int or abs(value) > 10 ** 15:
                raise ShoppingExportError("本次商品数值格式不支持导出，请重新解析")
        elif field.name in booleans:
            if type(value) is not bool:
                raise ShoppingExportError("本次商品状态格式不支持导出，请重新解析")
        else:
            if type(value) is not str or len(value) > MAX_CELL_TEXT:
                raise ShoppingExportError("本次商品文本格式或长度不支持完整导出")
            budget[0] += len(value.encode("utf-8"))
            if budget[0] > MAX_MEMORY:
                raise ShoppingExportError("本次商品信息超过 16 MB，无法导出，请减少本次解析数量")
        result[field.name] = value
    return result


def _snapshot(platform, models, root, created, is_cancelled):
    from platforms import bili_shop as bs, douyin_shop as ds

    if platform == "douyin":
        if type(models) is not list:
            raise ShoppingExportError("本次商品信息格式不支持导出，请重新解析")
        count = len(models)
    elif platform == "bili":
        if type(models) is not bs.BiliShop or type(models.items) is not list:
            raise ShoppingExportError("本次商品信息格式不支持导出，请重新解析")
        count = len(models.items)
    else:
        raise ShoppingExportError("该平台暂不支持本次结果导出")
    if count == 0:
        raise ShoppingExportError("本次没有可导出的商品，请重新解析")
    if count > MAX_ROWS:
        raise ShoppingExportError("本次商品超过 2000 件，无法导出，请减少本次解析数量")
    budget = [0]
    if platform == "douyin":
        values = [_flat_model(model, ds.DouyinProduct, budget, is_cancelled,
                              numbers=("min_price", "max_price"), integers=("sales",))
                  for model in models]
        for value in values:
            value.update(local_dir="", image_file="")
    else:
        values = _flat_model(models, bs.BiliShop, budget, is_cancelled, omit=("items",))
        values["local_dir"] = ""
        values["items"] = [_flat_model(item, bs.BiliShopItem, budget, is_cancelled,
                                      integers=("content_type",), booleans=("sell_out",))
                           for item in models.items]
        for value in values["items"]:
            value.update(local_dir="", image_file="")
    _cancel(is_cancelled)
    raw = json.dumps(values, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    size = len(raw)
    if size > MAX_MEMORY:
        raise ShoppingExportError("本次商品信息超过 16 MB，无法导出，请减少本次解析数量")
    from platforms.shopping_workbook_images import ShoppingWorkbookImages
    image_budget = ShoppingWorkbookImages(lambda: _cancel(is_cancelled))
    pictures = []
    image_models = models if platform == "douyin" else models.items
    for index, model in enumerate(image_models):
        _cancel(is_cancelled)
        picture = _local_image(model, root, MAX_MEMORY - size, pictures=image_budget)
        if picture is not None:
            size += len(picture)
            pictures.append((index, picture))
    return _Snapshot(created, platform, count, raw, tuple(pictures), size)


def _finish_workbook(workbook, snapshot: _Snapshot, output):
    """Prepare the same in-memory workbook before its sole bounded save."""
    for sheet in workbook.worksheets:
        output.checkpoint()
        for row in sheet.iter_rows():
            output.checkpoint()
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                    cell.hyperlink = None
    metadata = workbook.create_sheet("_export_meta")
    metadata.append(["schema_version", 1])
    metadata.append(["platform", snapshot.platform])
    metadata.append(["count", snapshot.count])
    metadata.sheet_state = "hidden"


class ShoppingExports:
    """One ShoppingService owns one cache and one nonblocking export mutex."""

    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.RLock()
        self._export_lock = threading.Lock()
        self._results = OrderedDict()

    def _expire(self):
        now = self._clock()
        for key in list(self._results):
            if now - self._results[key].created >= TTL_SECONDS:
                del self._results[key]

    @staticmethod
    def validate_payload(payload):
        if (type(payload) is not dict or set(payload) != {"result_id"}
                or type(payload.get("result_id")) is not str
                or _ID.fullmatch(payload["result_id"]) is None):
            raise ShoppingExportError("导出参数无效，请重新解析商品后导出")
        return {"result_id": payload["result_id"]}

    def parse(self, payload, on_log=None, is_cancelled=None, on_taobao_models=None, *,
              on_progress=None):
        from toolbox import webui_shopping

        callback_failed = False
        original_cancel = is_cancelled
        if original_cancel is not None:
            def is_cancelled():
                nonlocal callback_failed
                try:
                    return original_cancel()
                except BaseException:
                    callback_failed = True
                    raise
        _cancel(is_cancelled)
        captured = []
        message = "该平台暂不支持本次结果导出"

        def capture(platform, models, root):
            nonlocal message
            try:
                captured.append(_snapshot(platform, models, root, self._clock(), is_cancelled))
            except InterruptedError:
                raise
            except ShoppingExportError as error:
                if callback_failed:
                    raise
                message = str(error)
            except Exception:
                if callback_failed:
                    raise
                message = "本次商品信息暂不能导出，请重新解析后重试"

        result = webui_shopping._parse_raw(payload, on_log=on_log, is_cancelled=is_cancelled,
                                      on_models=capture, on_taobao_models=on_taobao_models,
                                      on_progress=on_progress)
        if result.get("platform") == "xianyu" and (result.get("cancelled")
                or is_cancelled and is_cancelled()):
            # Let the service publish completed files/counts before it marks
            # cancellation, including a request arriving just as parse returns.
            return webui_shopping._public_result(dict(result, cancelled=True))
        _cancel(is_cancelled)
        result.update(export_available=False, export_result_id="",
                      export_message=message, expires_in=TTL_SECONDS)
        if len(captured) != 1:
            return webui_shopping._public_result(result)
        snapshot = captured[0]
        if snapshot.platform != result.get("platform") or snapshot.count != result.get("total"):
            result["export_message"] = "本次商品信息不完整，请重新解析后导出"
            return webui_shopping._public_result(result)
        key = secrets.token_urlsafe(24)
        with self._lock:
            self._expire()
            while self._results and (len(self._results) >= MAX_RESULTS
                    or sum(item.size for item in self._results.values()) + snapshot.size > MAX_MEMORY):
                self._results.popitem(last=False)
            self._results[key] = snapshot
        result.update(export_available=True, export_result_id=key, export_message="")
        return webui_shopping._public_result(result)

    def export(self, payload, output_dir, *, is_cancelled=None, on_progress=None,
               open_output=None, checkpoint=None):
        from toolbox.export_output import ExportOutputs

        callback_failed = False
        original_cancel, original_check = is_cancelled, checkpoint
        if original_cancel is not None:
            def is_cancelled():
                nonlocal callback_failed
                try:
                    return original_cancel()
                except BaseException:
                    callback_failed = True
                    raise
        if original_check is not None:
            def checkpoint():
                nonlocal callback_failed
                try:
                    return original_check()
                except BaseException:
                    callback_failed = True
                    raise
        _cancel(is_cancelled)
        workspace = Path(output_dir).absolute()
        output = ExportOutputs([workspace], workspace=workspace, open_output=open_output,
                               checkpoint=checkpoint, is_cancelled=is_cancelled)
        body = self.validate_payload(payload)
        with self._lock:
            self._expire()
            snapshot = self._results.get(body["result_id"])
        if snapshot is None:
            raise ShoppingExportError("解析结果已失效或不存在，请重新解析商品后导出")
        if not self._export_lock.acquire(blocking=False):
            raise ShoppingExportError("已有商品导出任务正在执行，请稍后重试")
        staging, published = None, None
        try:
            _cancel(is_cancelled)
            _plain_chain(workspace)
            if not stat.S_ISDIR(_regular(workspace).st_mode):
                raise ShoppingExportError("导出任务目录不可用，请重新导出")
            workspace = workspace.resolve(strict=True)
            staging = output.mkdir_exclusive(workspace / ("shopping-export-" + secrets.token_hex(12)))
            target = staging / "result.xlsx"
            if on_progress:
                on_progress("正在生成完整商品 Excel", 0.1)
            values = json.loads(snapshot.models)
            images = dict(snapshot.images)
            prepare = lambda workbook: _finish_workbook(workbook, snapshot, output)
            if snapshot.platform == "douyin":
                from platforms import douyin_shop as ds
                models = [ds.DouyinProduct(**value) for value in values]
                generated = ds.export_products_xlsx(models, target, output=output,
                    images=images, prepare_workbook=prepare)
            else:
                from platforms import bili_shop as bs
                items = [bs.BiliShopItem(**item) for item in values.pop("items")]
                model = bs.BiliShop(**values, items=items)
                generated = bs.export_items_xlsx(model, target, output=output,
                    images=images, prepare_workbook=prepare)
            _cancel(is_cancelled)
            if (Path(generated) != target or not stat.S_ISREG(_regular(target).st_mode)
                    or not 0 < target.stat().st_size <= MAX_OUTPUT_BYTES):
                raise ShoppingExportError("商品 Excel 未完整生成，请重新导出")
            if on_progress:
                on_progress("正在核对 Excel 文本与完整性", 0.75)
            _cancel(is_cancelled)
            if not 0 < _regular(target).st_size <= MAX_OUTPUT_BYTES:
                raise ShoppingExportError("商品 Excel 内容过大，请减少本次解析数量")
            destination = workspace / f"购物解析_{_PLATFORMS[snapshot.platform]}.xlsx"
            if destination.exists() or destination.is_symlink():
                raise ShoppingExportError("任务目录已有导出文件，请重新创建导出任务")
            output.replace(target, destination, overwrite=False)
            published = destination
            _cancel(is_cancelled)
            outcome = {"schema_version": 1, "count": snapshot.count,
                       "platform": snapshot.platform,
                       "summary": f"已导出本次全部 {snapshot.count} 件{_PLATFORMS[snapshot.platform]}商品，可下载 Excel"}
            if on_progress:
                on_progress("商品 Excel 已生成", 1.0)
            _cancel(is_cancelled)
            output.finish()
            return outcome, published
        except Exception as error:
            if published is not None:
                try:
                    output.remove_owned(published)
                except OSError:
                    pass
            if callback_failed:
                raise
            _cancel(is_cancelled)
            if isinstance(error, (InterruptedError, ShoppingExportError)):
                raise
            raise ShoppingExportError("商品 Excel 导出失败，请重新解析后重试") from None
        finally:
            try:
                if staging is not None:
                    output.remove_tree_owned(staging)
            finally:
                self._export_lock.release()
