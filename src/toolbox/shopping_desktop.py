"""桌面购物工作流。获取只返回商品，显式入库复用各平台的归档入口。"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace


def save_douyin(products, *, log, cancelled):
    from platforms import douyin_shop
    saved = {}
    failed = missing = 0
    for index, product in enumerate(products, 1):
        if cancelled.is_set():
            break
        item = replace(product)
        log(f"正在入库 {index}/{len(products)}")
        try:
            result = douyin_shop.save_product(item, is_cancelled=cancelled.is_set)
        except InterruptedError:
            break
        except (OSError, ValueError):
            failed += 1
            continue
        if result["saved"]:
            saved[item.product_id] = item
            missing += bool(result["failures"])
        else:
            failed += 1
    return saved, failed, missing, True


def save_bili(products, *, shop, log, cancelled):
    from platforms import bili_shop
    items = [replace(product) for product in products]
    result = bili_shop.save_shop_items(replace(shop, items=items), progress=log,
                                       is_cancelled=cancelled.is_set)
    failed = {f["item_id"] for f in result["failures"] if f["stage"] == "save"}
    missing = {f["item_id"] for f in result["failures"] if f["stage"] == "image"}
    # 取消时只取已写完的记录。失败或打断的商品也可能已取得封面路径。
    completed = [item for item in items if item.item_id not in failed][:result["saved"]]
    saved = {item.item_id: item for item in completed}
    summary = False
    if saved and not cancelled.is_set():
        snapshot = replace(shop, items=[saved.get(row.item_id, row) for row in shop.items])
        try:
            bili_shop.save_shop_json(snapshot)
            summary = True
        except (OSError, ValueError):
            pass
    return saved, len(failed), len(missing & saved.keys()), summary


def taobao_directory():
    """沿用桌面淘宝、既有列表缓存和周边资料读取方共同使用的分类路径。"""
    from toolbox.config_manager import configured_export_root, export_named_category_path
    return export_named_category_path("淘宝商品", configured_export_root())


def fetch_taobao(url, *, single, log=None):
    import auth
    import shopping
    fetch = shopping.parse_taobao_item_url if single else shopping.parse_shopping_url
    return fetch(url, cookie=auth.get_cookie("taobao") or "", log=log)


def save_taobao(products, *, detail=None, cached=None, log, cancelled, latest=None):
    """单品复用已取详情，店铺只补选中商品。主资料与可重试的派生导出分开计数。"""
    import shopping
    from toolbox.shopping_archive import item_key
    if cancelled.is_set():
        return [], 0, 0
    base = taobao_directory()
    saved = []
    failed = optional = 0
    items = [detail] if detail is not None else products
    cached = cached or {}
    cookie = None
    for index, product in enumerate(items, 1):
        if cancelled.is_set():
            break
        if detail is None and product.item_id in cached:
            saved.append(cached[product.item_id])
            continue
        try:
            item_key(product.item_id)
            log(f"正在入库 {index}/{len(items)}")
            if detail is not None:
                item = deepcopy(detail)
            else:
                if cookie is None:
                    import auth
                    cookie = auth.get_cookie("taobao") or ""
                elif cancelled.wait(3):
                    break
                item = shopping.fetch_taobao_item_detail(product.item_id, cookie)
                if item.item_id != product.item_id:
                    raise ValueError("商品编号不一致")
            if cancelled.is_set():
                break
            shopping.download_item_images(item, base, strict_metadata=True)
        except Exception:
            failed += 1
            continue
        saved.append(item)
        try:
            shopping.export_item_xlsx(item, shopping.default_item_xlsx_path(item, base))
        except Exception:
            optional += 1
    if saved and latest and not cancelled.is_set():
        try:
            shopping.save_latest_products(*latest, base_dir=base)
        except (OSError, ValueError):
            log("店铺列表缓存未更新")
    return saved, failed, optional
