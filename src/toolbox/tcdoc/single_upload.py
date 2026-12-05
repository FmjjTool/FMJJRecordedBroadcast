"""资产页单条作品直传与独立校对兼容入口。"""

from __future__ import annotations

import re
from pathlib import Path

from toolbox import sync_refresh
from toolbox.tcdoc import bridge
from toolbox.tcdoc import import_pending as pending
from toolbox.tcdoc.import_local import (
    ImportErrorDetail, LocalImage, LocalImportClient, ManagedAuth, validate_target,
)

MEDIA_ROOT = pending.ROOT / "download/已获取数据"
# 写回白名单里的「官方动态」表（与中间层批量上传同一个目标）
OFFICIAL_DOC = "DRnd3bkhkQUR1aEJr"
OFFICIAL_POSTS_TAB = "ss_h2uh2s"
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp",
                  ".tif", ".tiff", ".avif", ".heic", ".heif"}
MAX_IMAGES = 20


def _item_from_entry(entry: dict) -> dict:
    """资产管理条目 → bridge 的本地条目结构（供 _row_from_group 生成表格行）。"""
    platform = str(entry.get("platform") or "")
    video_id = str(entry.get("video_id") or "")
    url = str(entry.get("video_url") or "")
    if platform == "bilibili":
        kind = "dynamic" if (video_id.startswith("dyn_") or "t.bilibili.com" in url) else "video"
    elif platform == "weibo":
        kind = "dynamic"
    elif entry.get("duration"):
        kind = "video"
    else:
        kind = "image"
    return {
        "platform": platform,
        "kind": kind,
        "video_id": video_id,
        "title": entry.get("title") or "",
        "description": entry.get("description") or "",
        "author": entry.get("author") or "",
        "publish_time": entry.get("publish_time") or "",
        "video_url": url,
        "raw_url": entry.get("raw_url") or "",
        "cover_url": entry.get("cover_url") or "",
        "duration": entry.get("duration") or 0,
        "images": [],
    }


def _trailing_number(path: Path) -> int:
    match = re.search(r"_(\d+)$", path.stem)
    return int(match.group(1)) if match else 0


def _local_media_path(value) -> Path:
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ImportErrorDetail("本地媒体路径无效")
    path, root = Path(value), MEDIA_ROOT
    if ".." in path.parts or ".." in root.parts:
        raise ImportErrorDetail("本地媒体路径无效")
    path, root = path.absolute(), root.absolute()
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise ImportErrorDetail("本地图片缺失或越出媒体目录") from None
    if not relative.parts:
        raise ImportErrorDetail("本地媒体路径无效")
    return path


def _selected_images(paths) -> list[Path]:
    picked, seen = [], set()
    for value in paths:
        path = _local_media_path(value)
        if path.suffix.lower() not in IMAGE_SUFFIXES or not path.is_file():
            raise ImportErrorDetail("本地图片缺失或格式无效，请重新获取资源后重试")
        if path not in seen:
            seen.add(path)
            picked.append(path)
            if len(picked) > MAX_IMAGES:
                raise ImportErrorDetail(f"单条作品最多上传 {MAX_IMAGES} 张图片，请先减少图片数量")
    return picked


def pick_local_images(entry: dict) -> list[Path]:
    """沿用详情中的媒体清单；旧条目才按同名图片、序号或封面回退。"""
    media_files = entry.get("media_files")
    if media_files is not None:
        if not isinstance(media_files, list):
            raise ImportErrorDetail("作品媒体清单无效，请刷新资产列表后重试")
        paths = []
        for media in media_files:
            if not isinstance(media, dict) or not isinstance(media.get("type"), str):
                raise ImportErrorDetail("作品媒体清单无效，请刷新资产列表后重试")
            if media["type"] == "image":
                paths.append(media.get("path"))
        return _selected_images(paths)

    source = entry.get("file_path")
    if not source:
        return []
    json_path = _local_media_path(source)
    folder = json_path.parent
    if not folder.is_dir():
        return []
    from toolbox.media_file_guard import locked_directory
    try:
        with locked_directory(MEDIA_ROOT), locked_directory(folder):
            files = [p for p in folder.iterdir()
                     if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES]
    except (OSError, ValueError):
        raise ImportErrorDetail("本地媒体目录不可读或路径不安全") from None
    stem = json_path.stem.lower()
    number_pattern = re.compile(re.escape(stem) + r"_\d+")
    numbers = sorted((p for p in files if number_pattern.fullmatch(p.stem.lower())),
                     key=lambda p: (_trailing_number(p), p.name.lower()))
    covers = sorted(p for p in files if p.stem.lower() == stem + "_封面")
    plain = sorted(p for p in files if p.stem.lower() == stem)
    return _selected_images(numbers or covers or plain)


def _fill_type_defaults(row: dict, item: dict, has_images: bool) -> None:
    """表里投票算不出「动态类型 / 发布位置」时按内容兜底，避免整条被卡住。"""
    platform, kind = item["platform"], item["kind"]
    if not row.get("动态类型"):
        if platform == "weibo":
            row["动态类型"] = "图文" if has_images else "文字"
        elif kind == "video":
            row["动态类型"] = "视频投稿"
        else:
            row["动态类型"] = "图文" if has_images else "动态"
    if not row.get("发布位置"):
        row["发布位置"] = "动态" if (kind == "dynamic" or platform == "weibo") else "主页"


def _read_cookie() -> str:
    import auth as auth_module
    return auth_module.get_cookie("tcdoc_openapi") or ""


def prepare_entry(entry: dict, doc_key: str, tab_id: str) -> list[dict]:
    """只读本地快照和媒体，生成沿用旧构造规则的单条候选，不刷新、不联网。"""
    validate_target(doc_key, tab_id)
    if (doc_key, tab_id) != (OFFICIAL_DOC, OFFICIAL_POSTS_TAB):
        raise ImportErrorDetail("资产作品只能交接到官方动态表")
    entry = dict(entry or {})
    remote = bridge.load_remote(doc_key, tab_id)
    index = bridge._index_of(remote, doc_key, tab_id)
    row = bridge._row_from_group([_item_from_entry(entry)], index)
    link = row.get("作品链接") or row.get("动态链接(b站)")
    if not link:
        fallback = bridge._norm_url(str(entry.get("raw_url") or ""))
        if fallback:
            row["作品链接"] = fallback
            link = fallback
    key = pending.link_key(link) if link else None
    if not key:
        raise ImportErrorDetail(
            "这条作品缺少可确定身份的原帖链接（需要原始链接或视频 ID），无法保证不重复写入")

    paths = pick_local_images(entry)
    _fill_type_defaults(row, _item_from_entry(entry), bool(paths))
    record = {
        "key": key,
        "columns": {name: str(row.get(name) or "") for name in bridge.COLUMNS},
        "images": [path.relative_to(pending.ROOT).as_posix() for path in paths],
        "expected_images": len(paths),
        "missing_slots": [],
        "_raw": dict(row.get("_raw") or {}),
        "_images": [LocalImage.inspect(path, MEDIA_ROOT) for path in paths],
    }
    return [record]


def prepare_request(entry: dict, target: dict, *, cancel=None,
                    emit=lambda _event: None) -> dict:
    """准备附件并只读核对云端字段，返回可交给独立校对窗口的业务请求。"""
    from toolbox.tcdoc.proofreading import business

    def check():
        if cancel is not None and cancel():
            raise InterruptedError("已取消校对准备")

    check()
    target = dict(target or {})
    doc_key = str(target.get("doc_key") or "")
    tab_id = str(target.get("tab_id") or "")
    records = prepare_entry(entry, doc_key, tab_id)
    check()
    emit({"phase": "fields"})
    client = LocalImportClient(ManagedAuth(_read_cookie), doc_key, tab_id)
    client.connect()
    check()
    fields = client.get_fields()
    for record in records:
        check()
        emit({"phase": "comment_prepare"})
        pending.prepare_comment_images(record)
    check()
    target.setdefault("doc_name", "封茗囧菌数据汇总库")
    target.setdefault("tab_name", "官方动态")
    target.setdefault("function_path", "资产管理 → 已获取资源")
    target.setdefault("source_name", "资产管理单条作品")
    return business.create_request(target, records, profile="posts",
                                   source="资产页单条上传", fields=fields, cancel=cancel)


def prepare_direct(entry: dict, *, doc_key: str, tab_id: str, refresh: bool = True,
                   emit=lambda _event: None) -> dict:
    """只读准备直传记录；需要新增的选项由调用界面逐项确认。"""
    validate_target(doc_key, tab_id)
    if refresh:
        emit({"phase": "refresh"})
        state = sync_refresh.run(on_status=lambda text: emit({"phase": "refresh_status", "text": text}))
        if not state.get("ok"):
            raise ImportErrorDetail("同步前刷新未完成，本次未上传；请检查刷新结果后重试")
    records = prepare_entry(entry, doc_key, tab_id)
    client = LocalImportClient(ManagedAuth(_read_cookie), doc_key, tab_id)
    client.connect()
    fields = client.get_fields()
    for record in records:
        pending.make_plan(record, fields, allow_new_options=True, doc_key=doc_key, tab_id=tab_id)
        pending.prepare_comment_images(record)
    return {"records": records,
            "new_options": pending.new_choice_options(records, fields, doc_key, tab_id)}


def upload_entry(entry: dict, *, doc_key: str, tab_id: str, refresh: bool = True,
                 emit=lambda _event: None, allow_new_options: bool = False,
                 approved_options=None) -> dict:
    """单条直传；精确校验新增选项，写入后必须读回。"""
    prepared = prepare_direct(entry, doc_key=doc_key, tab_id=tab_id, refresh=refresh, emit=emit)
    client = LocalImportClient(ManagedAuth(_read_cookie), doc_key, tab_id)
    client.connect()
    receipt = pending.run(client, prepared["records"], apply=True, available_only=False,
                          verify_each=True, emit=emit, profile="posts",
                          allow_new_options=allow_new_options,
                          approved_options=approved_options, source="资产页单条上传")
    if receipt.get("added"):
        sync_refresh.invalidate("单条上传完成")
    return receipt
