"""资产页作品核验、选中上传与独立校对兼容入口。"""

from __future__ import annotations

import re
import threading
from pathlib import Path

from toolbox import sync_refresh
from toolbox.output_privacy import clean_text
from toolbox.tcdoc import bridge, data_protection, field_maps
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
MAX_SELECTION = 1000
_LINKS = bridge.LINK_COLUMNS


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
    row, keys = _entry_row(entry, index)
    return [_with_media(entry, row, keys[0])]


def _canonical_link(link):
    # B 站同一条动态既有 t 链接，也有新版 opus 链接。
    match = re.fullmatch(r"https?://(?:(?:m|www)\.)?bilibili\.com/opus/(\d+)/?(?:[?#].*)?", link)
    return f"https://t.bilibili.com/{match[1]}" if match else link


def _link_key(link):
    try:
        key = pending.link_key(_canonical_link(link.strip()))
    except ValueError:
        return None
    return key.lower() if key and key.startswith("xiaohongshu:") else key


def _entry_row(entry, index):
    item = _item_from_entry(entry)
    row = bridge._row_from_group([item], index)
    if not any(row.get(name) for name in _LINKS):
        row["作品链接"] = bridge._norm_url(item["raw_url"])
    keys = []
    for name in _LINKS:
        if not row.get(name):
            continue
        row[name] = _canonical_link(row[name])
        key = _link_key(row[name])
        if not key or key.partition(":")[0] != item["platform"]:
            raise ImportErrorDetail("原帖链接无效或与平台不一致")
        if key not in keys:
            keys.append(key)
    if not keys:
        raise ImportErrorDetail("缺少可核验的原帖链接或作品 ID")
    # 导出的作品 ID 与原始链接若指向不同作品，不能任选其一作为新增依据。
    for url in (item["video_url"], item["raw_url"]):
        source = _link_key(str(url))
        if source and source not in keys and any(
                k.rpartition(":")[0] == source.rpartition(":")[0] for k in keys):
            raise ImportErrorDetail("原帖链接与作品 ID 不一致")
    return row, keys


def _with_media(entry, row, key):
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
    return record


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


def _cell_keys(cell):
    """兼容旧行直接保存的原帖文本和腾讯链接单元格。"""
    for part in cell if isinstance(cell, list) else [cell]:
        if isinstance(part, dict):
            part = part.get("link") or part.get("text")
        if part is None:
            continue
        if not isinstance(part, str):
            raise ImportErrorDetail("云端作品链接格式异常，请检查官方动态表")
        yield _link_key(part)


def _cloud_links(fields, rows):
    # 不能把缺列、错误映射或无效响应当成一张空表。
    names = [field_maps.target(OFFICIAL_DOC, OFFICIAL_POSTS_TAB, name) for name in _LINKS]
    for name in names:
        aliases = {name, "链接"} if name == "作品链接" else {name}
        hits = [f for f in fields if f.get("fieldTitle") in aliases]
        if not name or len(hits) != 1 or hits[0].get("fieldType") != 8:
            raise ImportErrorDetail("无法唯一核对作品链接和动态链接，请检查官方动态表的字段映射")
    if len(set(names)) != len(names) or not isinstance(rows, list) or any(
            not isinstance(r, dict) or not r.get("recordID") or not isinstance(r.get("values"), dict)
            for r in rows):
        raise ImportErrorDetail("官方动态记录或链接列异常，无法核验，请检查目标表")
    cloud = pending.remote_keys(rows, OFFICIAL_DOC, OFFICIAL_POSTS_TAB, cell_keys=_cell_keys)
    # 旧表可能只留作品 ID。必须由平台给 ID 定界，不能用裸数字跨平台匹配。
    id_col = field_maps.target(OFFICIAL_DOC, OFFICIAL_POSTS_TAB, "作品ID")
    platform_col = field_maps.target(OFFICIAL_DOC, OFFICIAL_POSTS_TAB, "发布平台")
    for row in rows:
        values = row["values"]
        if not id_col or not platform_col or not values.get(id_col):
            continue
        platform = bridge._cell_text(values.get(platform_col)).strip().lower()
        platform = bridge.CN_TO_PLATFORM.get(platform, platform)
        if platform not in bridge.PLATFORM_TO_CN:
            continue
        vid = bridge._cell_text(values[id_col]).strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", vid):
            continue
        item = {"platform": platform, "video_id": vid}
        key = _link_key(bridge._page_url(item) or bridge._dyn_url(item))
        if key:
            cloud.setdefault(key, []).append(row["recordID"])
    return cloud


def _client():
    validate_target(OFFICIAL_DOC, OFFICIAL_POSTS_TAB)
    client = LocalImportClient(ManagedAuth(_read_cookie), OFFICIAL_DOC, OFFICIAL_POSTS_TAB)
    client.connect()
    return client


class UploadReview:
    """把预览范围固定到本次操作，只能提交已核验的新增项一次。"""

    def __init__(self, *, single, bypass, cancel):
        self.rows = []
        self.new_options = {}
        self.bypass = bypass
        self._single = single
        self._cancel = cancel
        self._records = []
        self._keys = {}
        self._columns = []
        self._mapping = field_maps.signature(OFFICIAL_DOC, OFFICIAL_POSTS_TAB)
        self._submitted = threading.Lock()

    @property
    def count(self):
        return len(self._records)

    def check_cancelled(self):
        if self._cancel is not None and self._cancel():
            raise ImportErrorDetail("已停止，未继续处理后续作品")

    def check_target(self, client, records):
        validate_target(client.doc_key, client.tab_id)
        if ((client.doc_key, client.tab_id) != (OFFICIAL_DOC, OFFICIAL_POSTS_TAB)
                or records is not self._records or not self._submitted.locked()
                or [r["key"] for r in records] != list(self._keys)
                or [r["columns"] for r in records] != self._columns
                or any(r.get("_existing") for r in records)):
            raise ImportErrorDetail("上传范围已变化，请重新核验")
        self.check_cancelled()

    def known_keys(self, fields, rows, *, saved_key=None):
        if field_maps.signature(OFFICIAL_DOC, OFFICIAL_POSTS_TAB) != self._mapping:
            raise ImportErrorDetail("字段映射已变化，请重新核验")
        cloud = _cloud_links(fields, rows)
        known = set()
        for key, identities in self._keys.items():
            matches = {rid for identity in identities for rid in cloud.get(identity, ())}
            if key == saved_key and len(matches) != 1:
                raise ImportErrorDetail("读回时原帖链接未唯一匹配，已停止，请核对官方动态表")
            if matches:
                known.add(key)
        return known

    def check_choices(self, values, kinds):
        # 有同名但不唯一的选项时 make_plan 可能只返回文本，不可当成已批准的新选项。
        for title, kind in kinds.items():
            if kind not in (9, 17):
                continue
            for choice in values.get(title) or []:
                if not choice.get("id") and choice.get("text") not in self.new_options.get(title, ()):
                    raise ImportErrorDetail("下拉选项未唯一匹配，请检查官方动态表的选项")

    def begin_write(self):
        """在公共写入锁内、字段和数量校验后消费刷新状态，失败或未知结果也不复用。"""
        self.check_cancelled()
        if self.bypass:
            if not self._single or self.count != 1 or not sync_refresh.bypass_enabled():
                raise ImportErrorDetail("免校对状态已变化，请重新核验")
        elif not sync_refresh.is_fresh()[0]:
            raise ImportErrorDetail("同步前刷新已失效，请重新核验后上传")
        sync_refresh.invalidate("资产上传即将提交")
        if sync_refresh.is_fresh()[0]:
            raise ImportErrorDetail("刷新状态未能作废，本次未上传")

    def submit(self, *, confirmed, allow_new_options=False, emit=lambda _event: None):
        if confirmed is not True or not self.count:
            raise ImportErrorDetail("请先核验并确认要新增的作品")
        if self.new_options and allow_new_options is not True:
            raise ImportErrorDetail("请先确认本次需要新增的下拉选项")
        self.check_cancelled()
        if not self._submitted.acquire(blocking=False):
            raise ImportErrorDetail("本次核验已提交，请重新核对云端记录")
        receipt = pending.run(
            _client(), self._records, apply=True, verify_each=True, profile="posts",
            emit=emit, approved_options=self.new_options, post_review=self,
            allow_new_options=bool(self.new_options),
            source="资产页单条上传" if self._single else "资产页上传选中")
        receipt["bypass"] = self.bypass
        added = {item["key"] for item in receipt["added"]}
        receipt["created_options"] = {}
        for title, names in self.new_options.items():
            used = {record["columns"][title].strip() for record in self._records if record["key"] in added}
            created = [name for name in names if name in used]
            if created:
                receipt["created_options"][title] = created
        return receipt


def review_entries(entries, *, check_only=False, single=False, cancel=None,
                   emit=lambda _event: None) -> UploadReview:
    """核验只查实时云端。上传另外执行同步前刷新、准备附件和检查新增选项。"""
    if (not isinstance(entries, list) or not 1 <= len(entries) <= MAX_SELECTION
            or not all(isinstance(item, dict) for item in entries) or (single and len(entries) != 1)):
        raise ImportErrorDetail(f"请一次选择 1 至 {MAX_SELECTION} 条作品核验")
    bypass = bool(not check_only and single and sync_refresh.bypass_enabled())
    review = UploadReview(single=single, bypass=bypass, cancel=cancel)
    review.check_cancelled()
    target = OFFICIAL_DOC, OFFICIAL_POSTS_TAB
    if not check_only and not bypass:
        emit({"phase": "refresh"})

        def refresh_status(text):
            review.check_cancelled()
            for label in sync_refresh.STEP_LABELS.values():
                if text == f"刷新：{label}…":
                    emit({"phase": "refresh", "step": label})

        state = sync_refresh.run(on_status=refresh_status)
        review.check_cancelled()
        if not state.get("ok"):
            raise ImportErrorDetail(state.get("message") or "同步前刷新失败，请检查刷新结果")
        if not sync_refresh.is_fresh()[0]:
            raise ImportErrorDetail("刷新状态不可用，请检查同步前刷新结果")
    emit({"phase": "checking"})
    client = _client()
    review.check_cancelled()
    fields = client.get_fields()
    review.check_cancelled()
    cloud = _cloud_links(fields, client.get_records())
    review.check_cancelled()
    index = bridge._index_of([] if check_only else bridge.load_remote(*target), *target)
    seen = {}
    candidates = []
    for number, entry in enumerate(entries, 1):
        review.check_cancelled()
        result = {"title": clean_text(str(entry.get("title") or "无标题")),
                  "platform": clean_text(str(entry.get("platform") or "")), "key": "", "detail": ""}
        review.rows.append(result)
        try:
            row, keys = _entry_row(entry, index)
        except (ImportErrorDetail, ValueError, TypeError):
            result.update(status="无法核验", detail="请核对平台、原帖链接和作品 ID")
            continue
        result["key"] = clean_text(keys[0])
        matches = {rid for key in keys for rid in cloud.get(key, ())}
        previous = next((seen[key] for key in keys if key in seen), None)
        if matches:
            result.update(status="已上传", detail=f"云端匹配 {len(matches)} 条")
        elif previous:
            result.update(status="本批重复", detail=f"与第 {previous} 条相同")
        else:
            result.update(status="未查到")
            if not check_only:
                candidates.append((entry, row, keys, result))
        for key in keys:
            seen.setdefault(key, number)
    if not candidates:
        return review
    data_protection.validate_batch_count(len(candidates))
    for number, (entry, row, keys, result) in enumerate(candidates, 1):
        review.check_cancelled()
        emit({"phase": "preparing", "current": number, "total": len(candidates)})
        try:
            record = _with_media(entry, row, keys[0])
        except ImportErrorDetail:
            result.update(status="无法上传", detail="请检查本地图片、格式和数量（最多 20 张）")
            continue
        try:
            pending.make_plan(record, fields, allow_new_options=True, doc_key=target[0], tab_id=target[1])
        except ImportErrorDetail as exc:
            if str(exc) != "发布时间无法识别":
                raise
            result.update(status="无法上传", detail="请核对作品的发布时间")
            continue
        review.check_cancelled()
        pending.prepare_comment_images(record)
        review._records.append(record)
        review._columns.append(record["columns"].copy())
        review._keys[keys[0]] = keys
        result.update(status="待上传", detail=f"图片 {len(record['_images'])} 张，评论区图片 "
                      f"{len(record.get('_comment_images') or [])} 张")
    review.check_cancelled()
    review.new_options = pending.new_choice_options(review._records, fields, *target)
    if (any(title not in pending.CHOICE_COLUMNS or field_maps.target(*target, title) != title
            for title in review.new_options)
            or any(clean_text(name) != name or len(name.splitlines()) != 1
                   for names in review.new_options.values() for name in names)):
        raise ImportErrorDetail("新增选项不在官方动态允许的四列中，请检查字段映射")
    return review
