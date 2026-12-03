"""腾讯文档正文 Web 用例：共享本地存档、手动抓取与受控图片读取。

只读腾讯文档；正文与图片的唯一写入方仍是 collector/archive/body_images。
本模块不持有桌面状态，不接受任意 URL/本地路径，也不返回存储路径。
导入无文件或凭据操作；验证须使用独立程序副本与虚构夹具。
"""

from __future__ import annotations

MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_IMAGE_PIXELS = 80_000_000
_MIMES = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif",
          "WEBP": "image/webp", "BMP": "image/bmp", "AVIF": "image/avif"}


def _document(doc_key: str) -> dict:
    from toolbox.tcdoc import config
    key = str(doc_key or "").strip()
    if not key or len(key) > 256:
        raise ValueError("请选择文档")
    doc = next((dict(item) for item in config.load_docs()
                if item.get("key") == key), None)
    if doc is None:
        raise ValueError("文档不在当前清单中，请刷新后重试")
    if doc.get("kind") in ("sheet", "smartsheet"):
        raise ValueError("该文档是表格，请使用表格同步")
    return doc


def validate_document(doc_key: str) -> None:
    """后台排队前校验目标，非法文档不启动采集任务。"""
    _document(doc_key)


def cached(doc_key: str) -> dict:
    """返回可安全展示的本地正文；不会因读取而抓取或下载。"""
    return _cached(doc_key)


def _cached(doc_key: str) -> dict:
    from toolbox.tcdoc import body_cache
    return body_cache.read(doc_key)


def fetch(doc_key: str, on_status=None, is_cancelled=None) -> dict:
    """手动抓取复用桌面链路，只写本地正文/图片存档。"""
    from toolbox.tcdoc import http_api
    from toolbox.tcdoc.browser_identity import browser_step

    with http_api.job_identity_scope():
        return browser_step(_fetch)(doc_key, on_status, is_cancelled)


def _fetch(doc_key, on_status, is_cancelled):
    from toolbox.tcdoc import body_images, collector, http_api
    from toolbox.tcdoc.browser_identity import browser_step

    http_api.check_job_identity()
    doc = browser_step(_document)(doc_key)
    try:
        result = browser_step(collector.preview)(
            doc, on_status=browser_step(on_status) if on_status else None,
            is_cancelled=browser_step(is_cancelled) if is_cancelled else None)
    except http_api.SessionStopped:
        raise
    except body_images.BodyImagesCancelled:
        raise
    except collector.LoginRequired as exc:
        raise ValueError("抓取正文失败：需要登录，请稍后重试") from exc
    except Exception as exc:
        raise ValueError("抓取正文失败：网络或文档读取未完成，请重试") from exc
    from toolbox.tcdoc.body_preview import check_result
    check_result(result, doc)
    if result.get("outcome") == "cancelled":
        exc = body_images.BodyImagesCancelled("正文抓取已取消")
        exc.saved_pages = result.get("saved_pages")
        raise exc
    saved = result.get("archive")
    if saved is None or "readback" in saved.get("error", ""):
        raise ValueError("正文已读取，但本地存档失败，请检查可用空间后重试")
    # The worker already performed bounded readback. Projection has no owner
    # calls and cannot start a new read/budget after the one-shot delegation.
    from toolbox.tcdoc import body_cache
    outcome = body_cache.from_owner(doc, result["pages"], name=result["title"],
                                     snapshot=saved["artifact"] if saved["snapshot_saved"] else "")
    check_result(result, doc)
    outcome["capture"] = {
        "pages": int(saved.get("pages") or 0),
        "skipped": int(saved.get("skipped") or 0),
        "complete": bool(saved.get("complete", True)),
        "snapshot_failed": not saved["snapshot_saved"],
        "version_failed": not saved["version_saved"],
    }
    check_result(result, doc)
    return outcome


def read_image(doc_key: str, page_id: str, image_key: str, *,
               expected_stamp: str) -> tuple[bytes, str]:
    """只读取该文档/页面已经登记的图片，不接受客户端文件路径。"""
    from toolbox.tcdoc.local_access import LocalAccessError
    from toolbox.tcdoc.image_delivery import DeliveryBatch, safe_png
    from toolbox.tcdoc.preview_images import cached_body_resource
    try:
        batch = DeliveryBatch()
        pixels = cached_body_resource(doc_key, page_id, image_key, expected_stamp, batch)
        data = safe_png(pixels, check=batch.check)
        batch.check()
    except LocalAccessError:
        raise
    except (OSError, ValueError) as exc:
        raise ValueError("本地图片不可用，请重新抓取正文后重试") from exc
    return data, "image/png"
