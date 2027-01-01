"""批量补封面完成后的腾讯文档回填用例（Qt-free）。

目标表由上层选择，但当前授权只允许《封茗囧菌数据汇总库》的「官方动态」
（ss_h2uh2s）「封面图」字段。只追加图片，不新增、不删除、不覆盖已有图片
或其它字段。桌面端与 WebUI 共用本模块。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

from uuid import uuid4

from toolbox.tcdoc.proofreading import changes, dispatch

from toolbox import sync_refresh
from toolbox.tcdoc import bridge, data_protection
from toolbox.tcdoc import field_maps
from toolbox.tcdoc import import_pending as pending
from toolbox.tcdoc.import_local import (
    ImportErrorDetail,
    LocalImage,
    LocalImportClient,
    ManagedAuth,
    UnknownWriteResult,
)

DOC_KEY = "DRnd3bkhkQUR1aEJr"
TAB_ID = "ss_h2uh2s"
DOC_NAME = "封茗囧菌数据汇总库"
TAB_NAME = "官方动态"
FIELD_NAME = "封面图"
MAX_ITEMS = 1000
MAX_APPEND_IMAGES = 20
_REVIEWS = dispatch.PendingReviews()
_IMAGE_APPEND_REVIEWS = dispatch.PendingReviews()

# 图片追加字段与匹配字段集中定义，页面不复制目标表规则。
TARGET_SPECS = {
    (DOC_KEY, TAB_ID): {
        "profile": "posts", "tab_name": "官方动态", "field": "封面图",
        "title": "作品标题", "date": "发布时间",
    },
}


def _normalize_title(value: object) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"[（(【\[][^）)】\]]*[）)】\]]", "", text)
    text = re.sub(r"[\s\u3000]+", "", text)
    return re.sub(r"[^\w\u4e00-\u9fff]", "", text)


def _cell_text(value: object) -> str:
    if isinstance(value, list):
        return " ".join(part for part in (_cell_text(item) for item in value) if part)
    if isinstance(value, dict):
        return str(value.get("text") or value.get("link") or value.get("name") or "").strip()
    return str(value or "").strip()


def _day(value: object) -> str:
    text = _cell_text(value)
    if text.isdigit() and len(text) >= 12:
        return pending._ms_to_day(text)
    match = re.search(r"20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}", text)
    if not match:
        return text[:10]
    raw = match.group(0).replace("年", "-").replace("月", "-").replace("日", "")
    parts = re.split(r"[-/.]", raw)
    try:
        return f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
    except (IndexError, ValueError):
        return ""


def _target_spec(doc_key: str, tab_id: str) -> dict:
    key = (str(doc_key or "").strip(), str(tab_id or "").strip())
    from toolbox.tcdoc.import_local import validate_target
    try:
        validate_target(*key)
    except ImportErrorDetail:
        raise
    spec = TARGET_SPECS.get(key)
    if spec is None:
        raise ImportErrorDetail("该表未授权批量补封面；请选择《封茗囧菌数据汇总库》的官方动态")
    return {"doc_key": key[0], "tab_id": key[1], **spec}


def _authorized_specs() -> list[dict]:
    return [{"doc_key": key[0], "tab_id": key[1], **spec}
            for key, spec in TARGET_SPECS.items()]


def _field(fields: list[dict], semantic: str, doc_key: str, tab_id: str) -> dict:
    title = field_maps.target(doc_key, tab_id, semantic)
    if not title:
        raise ImportErrorDetail(f"字段已按映射配置为不写：{semantic}")
    hits = [item for item in fields if str(item.get("fieldTitle") or "") == title]
    if len(hits) != 1 or not hits[0].get("fieldID"):
        raise ImportErrorDetail(f"字段无法唯一匹配：{semantic}→{title}")
    return hits[0]


def _validate_root(root: Path) -> Path:
    value = Path(root).expanduser().resolve(strict=True)
    if not value.is_dir():
        raise ValueError("封面目录不存在，请重新扫描")
    return value


def _image(root: Path, value: object) -> LocalImage:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("生成结果缺少封面路径，请重新扫描")
    relative = Path(value)
    if relative.is_absolute() or relative.drive or ".." in relative.parts:
        raise ValueError("封面路径超出扫描目录，请重新扫描")
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("封面文件不存在，请重新生成后再回填")
    try:
        return LocalImage.inspect(path, root)
    except ImportErrorDetail as exc:
        raise ValueError(str(exc)) from exc


def _rows(rows: list[dict], root: Path) -> list[dict]:
    if not isinstance(rows, list) or not rows or len(rows) > MAX_ITEMS:
        raise ValueError(f"请提供 1 至 {MAX_ITEMS} 条已生成封面")
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("封面回填清单格式不正确，请重新生成")
        video = str(row.get("video") or "").strip()
        key = video.casefold()
        if not video or key in seen:
            raise ValueError("封面回填清单包含空路径或重复视频")
        seen.add(key)
        title = str(row.get("title") or "").strip()
        date = str(row.get("date") or "").strip()[:10]
        if not title:
            raise ValueError("封面标题为空，无法匹配腾讯文档")
        result.append({"video": video, "title": title, "date": date,
                       "cover": str(row.get("cover") or "").strip(),
                       "_image": _image(root, row.get("cover"))})
    return result


def _missing_row(root: Path, row: dict) -> dict:
    """校验单条缺少图片追加输入；只允许绑定一个云端记录与本地图片清单。"""
    if not isinstance(row, dict):
        raise ValueError("图片追加条目格式不正确，请重新比对")
    video = str(row.get("video") or "").strip()
    title = str(row.get("title") or "").strip()
    date = str(row.get("date") or "").strip()[:10]
    record_id = str(row.get("record_id") or "").strip()
    expected = row.get("expected_cloud_images")
    raw_images = row.get("images")
    if not video:
        raise ValueError("图片追加条目缺少本地标识，请重新比对")
    if not title:
        raise ValueError("图片追加标题为空，无法匹配腾讯文档")
    if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", date):
        raise ValueError("图片追加缺少有效发布日期，无法匹配腾讯文档")
    if not record_id:
        raise ValueError("图片追加缺少云端记录ID")
    if type(expected) is not int or expected < 0:
        raise ValueError("图片追加缺少云端图片数量基线，请重新比对")
    if not isinstance(raw_images, list) or not raw_images:
        raise ValueError("图片追加缺少本地图片文件")
    if len(raw_images) > MAX_APPEND_IMAGES:
        raise ValueError(f"单条最多上传 {MAX_APPEND_IMAGES} 张图片，请先减少图片数量")
    relative_paths = []
    for item in raw_images:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("本地图片路径为空")
        relative_paths.append(item.strip())
    if len(set(relative_paths)) != len(relative_paths):
        raise ValueError("本地图片文件清单包含重复路径")
    images = tuple(_image(root, relative) for relative in relative_paths)
    names = [image.upload_name.casefold() for image in images]
    if len(set(names)) != len(names):
        raise ValueError("本地图片文件名称重复，无法安全追加")
    return {
        "video": video, "title": title, "date": date,
        "record_id": record_id, "expected_cloud_images": expected,
        "relative_paths": tuple(relative_paths), "images": images,
    }


def _missing_cloud_record(cloud: list, local_row: dict,
                          title_title: str, date_title: str):
    if not isinstance(cloud, list):
        raise ValueError("云端记录清单格式异常，请重新读取")
    normalized = _normalize_title(local_row["title"])
    hits = []
    for record in cloud:
        if not isinstance(record, dict):
            continue
        values = record.get("values")
        if not isinstance(values, dict):
            continue
        if (_normalize_title(_cell_text(values.get(title_title))),
                _day(values.get(date_title))) == (normalized, local_row["date"]):
            hits.append(record)
    if len(hits) > 1:
        return None, "ambiguous", "标题和日期匹配到多条记录"
    if not hits:
        return None, "unmatched", "未找到标题和日期完全匹配的记录"
    record = hits[0]
    rid = str(record.get("recordID") or "").strip()
    if not rid:
        return None, "blocked", "腾讯文档记录缺少 recordID"
    if rid != local_row["record_id"]:
        return None, "blocked", "云端实时匹配到的记录与当前比对结果不一致，请重新比对后再确认"
    return record, "matched", ""


def _select_missing_indexes(images: tuple, existing_count: int,
                            existing_titles: list[str]) -> list[int]:
    need = len(images) - existing_count
    if need <= 0:
        return []
    existing_names = {
        str(name).strip().casefold() for name in existing_titles
        if str(name).strip()
    }
    indexes: list[int] = []
    for index in list(range(existing_count, len(images))) + list(range(0, existing_count)):
        image = images[index]
        if image.upload_name.casefold() in existing_names:
            continue
        indexes.append(index)
        if len(indexes) == need:
            break
    if len(indexes) != need:
        raise ValueError("云端已有同名图片且数量不足，无法安全确定缺少的图片，请核对云端图片")
    return indexes


def _missing_append_basis(fields: list, record_id: str, field_title: str,
                          old_entries: list, old_titles: list,
                          images: list, local_total: int) -> dict:
    return {
        "columns": changes.field_signature(fields),
        "record_id": record_id,
        "field": field_title,
        "old_entries": [{"imageID": str(entry.get("imageID") or "")} for entry in old_entries],
        "old_titles": [str(title) for title in old_titles],
        "local_total": int(local_total),
        "images": [
            {"path": str(image.path), "attachment": dispatch.attachment(image),
             "upload_name": image.upload_name}
            for image in images
        ],
    }


def _live_missing_state(cloud: list, state: dict, title_title: str,
                        date_title: str, field_title: str):
    if not isinstance(cloud, list):
        raise ValueError("云端记录清单格式异常，请重新读取")
    hits = [
        record for record in cloud
        if isinstance(record, dict) and record.get("recordID") == state["record_id"]
    ]
    if len(hits) != 1:
        raise ValueError("云端目标记录已变化，请重新比对后再确认")
    values = hits[0].get("values")
    if not isinstance(values, dict):
        raise ValueError("云端目标行内容异常，请重新比对后再确认")
    actual = (_normalize_title(_cell_text(values.get(title_title))),
              _day(values.get(date_title)))
    expected = (_normalize_title(state["title"]), state["date"])
    if actual != expected:
        raise ValueError("云端目标行标题或日期已变化，请重新比对后再确认")
    entries = pending._image_write_entries(values, field_title)
    titles = pending._image_titles(values, field_title)
    return entries, titles


def preview_missing_images(root: Path, row: dict, *, doc_key: str = DOC_KEY,
                           tab_id: str = TAB_ID,
                           client_factory: Callable[[], LocalImportClient] | None = None) -> dict:
    """单条云端缺图实时预览：按标题 + 日期唯一匹配并只选择需追加的本地图片。"""
    spec = _target_spec(doc_key, tab_id)
    root = _validate_root(root)
    local_row = _missing_row(root, row)
    client = client_factory() if client_factory else _client_from_cookie(spec["doc_key"], spec["tab_id"])
    fields = client.get_fields()
    field = _field(fields, spec["field"], spec["doc_key"], spec["tab_id"])
    title_field = _field(fields, spec["title"], spec["doc_key"], spec["tab_id"])
    date_field = _field(fields, spec["date"], spec["doc_key"], spec["tab_id"])
    if int(field.get("fieldType") or 0) != 5:
        raise ValueError(f"腾讯文档「{field.get('fieldTitle') or spec['field']}」字段不是图片类型，已停止回填")
    field_title = str(field.get("fieldTitle"))
    title_title = str(title_field.get("fieldTitle"))
    date_title = str(date_field.get("fieldTitle"))
    cloud = client.get_records()
    record, item_status, reason = _missing_cloud_record(
        cloud, local_row, title_title, date_title)
    item = {
        "video": local_row["video"], "title": local_row["title"],
        "date": local_row["date"], "record_id": local_row["record_id"],
        "field": field_title, "status": item_status, "reason": reason,
        "existing_images": 0, "local_images": len(local_row["images"]),
        "missing_images": 0, "missing_files": [],
    }
    preview_id = ""
    if record is not None:
        values = record.get("values") or {}
        try:
            existing = pending._image_write_entries(values, field_title)
        except ImportErrorDetail as exc:
            item.update(status="blocked", reason=str(exc))
        else:
            titles = pending._image_titles(values, field_title)
            existing_count = len(existing)
            item.update(status="matched", reason="",
                        remote_title=_cell_text(values.get(title_title)),
                        remote_date=_day(values.get(date_title)),
                        existing_images=existing_count)
            if existing_count >= len(local_row["images"]):
                item.update(status="skipped", reason="云端图片数量已不少于本地，无需追加")
            elif existing_count != local_row["expected_cloud_images"]:
                item.update(
                    status="blocked",
                    reason=(f"云端图片数量已变化（比对时 {local_row['expected_cloud_images']} 张，"
                            f"实时 {existing_count} 张），请重新比对后再确认"))
            else:
                try:
                    indexes = _select_missing_indexes(
                        local_row["images"], existing_count, titles)
                except ValueError as exc:
                    item.update(status="blocked", reason=str(exc))
                else:
                    selected = [local_row["images"][index] for index in indexes]
                    missing_files = [local_row["relative_paths"][index] for index in indexes]
                    basis = _missing_append_basis(
                        fields, local_row["record_id"], field_title,
                        existing, titles, selected, len(local_row["images"]))
                    review_id = uuid4().hex
                    state = {
                        "fields": fields, "field_title": field_title,
                        "title_field": title_title, "date_field": date_title,
                        "record_id": local_row["record_id"],
                        "title": local_row["title"], "date": local_row["date"],
                        "video": local_row["video"],
                        "expected_cloud_images": local_row["expected_cloud_images"],
                        "local_total": len(local_row["images"]),
                        "local_paths": list(local_row["relative_paths"]),
                        "old_entries": [dict(entry) for entry in existing],
                        "old_titles": list(titles),
                        "selected": [
                            {"relative": relative, "upload_name": image.upload_name,
                             "attachment": dispatch.attachment(image)}
                            for relative, image in zip(missing_files, selected)
                        ],
                    }
                    _IMAGE_APPEND_REVIEWS.remember(
                        review_id, dispatch.review(doc_key, tab_id, "cover", basis),
                        {"connection": dispatch.connection(client), "state": state})
                    preview_id = review_id
                    item.update(status="matched", missing_images=len(selected),
                                missing_files=missing_files)
    counts = {key: int(item.get("status") == key)
              for key in ("matched", "skipped", "ambiguous", "unmatched", "blocked")}
    return {
        "doc_name": DOC_NAME, "tab_name": spec["tab_name"],
        "doc_key": spec["doc_key"], "tab_id": spec["tab_id"],
        "preview_id": preview_id, "field": field_title,
        "record_id": local_row["record_id"], "items": [item],
        "local_images": len(local_row["images"]),
        "existing_images": item.get("existing_images", 0),
        "missing_images": item.get("missing_images", 0),
        "counts": counts,
        "ready": 1 if preview_id and item.get("status") == "matched" else 0,
        "refresh": status()["refresh"],
    }


def apply_missing_images(root: Path, row: dict, *, doc_key: str = DOC_KEY,
                         tab_id: str = TAB_ID, confirmed: bool = False,
                         preview_id="", cancel=None,
                         client_factory: Callable[[], LocalImportClient] | None = None,
                         reuse_preview_state: bool = False) -> dict:
    """单条追加缺少图片：写前实时核对，只追加本地缺图并读回旧图与新图顺序。"""
    if confirmed is not True or not isinstance(preview_id, str) or not preview_id:
        raise ValueError("请先校对并确认腾讯文档图片追加范围")
    checked, extra = _IMAGE_APPEND_REVIEWS.claim(preview_id)
    if not isinstance(extra, dict) or "connection" not in extra:
        raise ValueError("图片追加确认状态无效，请重新预览")
    connection = extra["connection"]
    state = extra.get("state")
    if not reuse_preview_state or not isinstance(state, dict):
        raise ValueError("请重新预览后再确认图片追加")
    spec = _target_spec(doc_key, tab_id)
    allowed, message = sync_refresh.upload_allowed(spec["doc_key"], spec["tab_id"],
                                                   allow_live=True)
    if not allowed:
        raise ValueError(f"当前数据未刷新，暂不允许回填腾讯文档：{message}。请先「同步前刷新」")
    root = _validate_root(root)
    local_row = _missing_row(root, row)
    if (local_row["video"] != state.get("video")
            or local_row["title"] != state.get("title")
            or local_row["date"] != state.get("date")
            or local_row["record_id"] != state.get("record_id")
            or local_row["expected_cloud_images"] != state.get("expected_cloud_images")
            or list(local_row["relative_paths"]) != list(state.get("local_paths") or [])):
        raise ValueError("待追加条目在预览后发生变化，请重新预览")
    by_relative = dict(zip(local_row["relative_paths"], local_row["images"]))
    selected_images = []
    for saved in state.get("selected") or []:
        if not isinstance(saved, dict):
            raise ValueError("图片追加预览状态无效，请重新预览")
        relative = saved.get("relative")
        if relative not in by_relative:
            raise ValueError("待追加图片在预览后发生变化，请重新预览")
        image = by_relative[relative]
        if (dispatch.attachment(image) != saved.get("attachment")
                or image.upload_name != saved.get("upload_name")):
            raise ValueError("本地图片在预览后发生变化，请重新预览")
        selected_images.append(image)
    if not selected_images:
        raise ValueError("没有可追加的缺少图片，请重新预览")
    client = client_factory() if client_factory else _client_from_cookie(spec["doc_key"], spec["tab_id"])
    dispatch.check_connection(client, connection)
    if (client.doc_key, client.tab_id) != (checked.doc, checked.tab):
        raise ValueError("图片追加目标已变化，请重新预览")
    fields = client.get_fields()
    image_field = _field(fields, spec["field"], doc_key, tab_id)
    title_field = _field(fields, spec["title"], doc_key, tab_id)
    date_field = _field(fields, spec["date"], doc_key, tab_id)
    if int(image_field.get("fieldType") or 0) != 5:
        raise ValueError("回填目标不是图片列")
    field_title = str(image_field.get("fieldTitle"))
    title_title = str(title_field.get("fieldTitle"))
    date_title = str(date_field.get("fieldTitle"))
    if (field_title != state.get("field_title")
            or title_title != state.get("title_field")
            or date_title != state.get("date_field")):
        raise ValueError("腾讯文档列已发生变化，请重新预览")
    current_basis = _missing_append_basis(
        fields, state["record_id"], field_title,
        state.get("old_entries") or [], state.get("old_titles") or [],
        selected_images, state["local_total"])
    checked.check(current_basis)
    attempted = False
    appended_ids: list[str] = []
    try:
        permit = dispatch.review(doc_key, tab_id, "cover", current_basis)
        with pending._write_lock():
            data_protection.validate_batch_count(1)
            placeholder = dispatch.row_update(
                state["record_id"],
                {field_title: [{"imageID": "pending-local-validation"}]})
            data_protection.validate_write(
                spec["doc_key"], spec["tab_id"], placeholder, fields=fields)
            allowed, message = sync_refresh.upload_allowed(
                doc_key, tab_id, allow_live=True)
            if not allowed:
                raise ValueError(message)
            sync_refresh.invalidate("图片追加即将提交")
            if sync_refresh.is_fresh(doc_key, tab_id, allow_live=True)[0]:
                raise ValueError("未能作废刷新凭证，已停止图片追加")
            attempted = True
            for image in selected_images:
                if cancel and cancel():
                    raise InterruptedError("图片追加已取消")
                image.read_verified()
                with dispatch.sending(client, permit, current_basis,
                                      dispatch.attachment(image), image=True):
                    image_id = client.upload_image(image)
                if (not isinstance(image_id, str) or not image_id.strip()
                        or any(entry.get("imageID") == image_id
                               for entry in (state.get("old_entries") or []))
                        or image_id in appended_ids):
                    raise UnknownWriteResult("图片回执无效或重复，请核对腾讯文档")
                appended_ids.append(image_id)
            latest = client.get_records()
            if cancel and cancel():
                raise InterruptedError("图片追加已取消")
            latest_entries, latest_titles = _live_missing_state(
                latest, state, title_title, date_title, field_title)
            latest_basis = _missing_append_basis(
                fields, state["record_id"], field_title,
                latest_entries, latest_titles, selected_images, state["local_total"])
            permit.check(latest_basis)
            new_entries = ([{"imageID": str(entry.get("imageID"))} for entry in latest_entries]
                           + [{"imageID": image_id} for image_id in appended_ids])
            payload = dispatch.row_update(
                state["record_id"], {field_title: new_entries})
            data_protection.validate_write(
                spec["doc_key"], spec["tab_id"], payload, fields=fields)
            with dispatch.sending(client, permit, latest_basis, payload):
                client.update_image_field(state["record_id"], field_title, new_entries)
            saved = client.get_records()
            saved_record = changes.unique(saved, state["record_id"])
            saved_values = saved_record.get("values") or {}
            saved_entries = pending._image_write_entries(saved_values, field_title)
            saved_titles = pending._image_titles(saved_values, field_title)
            expected_tail = [image.upload_name for image in selected_images]
            if (saved_entries != new_entries
                    or len(saved_titles) != len(new_entries)
                    or saved_titles[-len(expected_tail):] != expected_tail):
                raise UnknownWriteResult("读回图片与已确认的旧图、新增图不一致")
    except InterruptedError:
        raise
    except Exception as exc:
        if attempted and not isinstance(exc, (dispatch.ProtectionError, InterruptedError)):
            exc = UnknownWriteResult("图片追加未能确认，已停止且不会自动重试，请人工核对")
        if attempted:
            exc.receipt = {"updated": 0, "record_ids": [],
                           "unknown_record_outcome": isinstance(exc, UnknownWriteResult)}
        raise exc from None
    sync_refresh.invalidate("图片追加已完成，需重新刷新后再写")
    item = {
        "video": state["video"], "title": state["title"], "date": state["date"],
        "record_id": state["record_id"], "field": field_title,
        "status": "updated", "reason": "已追加缺少图片并读回核对",
        "existing_images": len(state.get("old_entries") or []),
        "appended_images": len(appended_ids),
        "total_images": len(saved_entries),
        "missing_files": [saved.get("relative") for saved in (state.get("selected") or [])],
    }
    return {
        "doc_name": DOC_NAME, "tab_name": spec["tab_name"],
        "doc_key": spec["doc_key"], "tab_id": spec["tab_id"],
        "field": field_title, "updated": 1, "skipped": 0, "failed": 0,
        "record_ids": [state["record_id"]], "items": [item],
        "appended_count": len(appended_ids), "total_images": len(saved_entries),
        "appended_files": [image.upload_name for image in selected_images],
        "summary": f"已追加 {len(appended_ids)} 张图片并读回核对",
    }


def _client_from_cookie(doc_key: str, tab_id: str) -> LocalImportClient:
    import auth as auth_module

    try:
        client = LocalImportClient(ManagedAuth(lambda: auth_module.get_cookie('tcdoc_openapi')), doc_key, tab_id)
        client.connect()
        return client
    except ImportErrorDetail as exc:
        raise ValueError(str(exc)) from exc


def _match(rows: list[dict], cloud: list[dict], field_title: str,
           title_title: str, date_title: str) -> list[dict]:
    index: dict[tuple[str, str], list[dict]] = {}
    for record in cloud:
        values = record.get("values") or {}
        key = (_normalize_title(_cell_text(values.get(title_title))),
               _day(values.get(date_title)))
        if all(key):
            index.setdefault(key, []).append(record)
    out = []
    for row in rows:
        key = (_normalize_title(row["title"]), row["date"])
        candidates = index.get(key, []) if re.fullmatch(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}", key[1]) else []
        item = {"video": row["video"], "cover": row["cover"], "title": row["title"],
                "date": row["date"], "status": "unmatched", "reason": "",
                "record_id": "", "remote_title": "", "remote_date": "",
                "existing_images": 0, "field": field_title}
        if len(candidates) == 1:
            record = candidates[0]
            values = record.get("values") or {}
            try:
                existing = pending._image_write_entries(values, field_title)
            except ImportErrorDetail as exc:
                item.update(status="blocked", reason=str(exc))
            else:
                names = pending._image_titles(values, field_title)
                item.update(status="matched", record_id=str(record.get("recordID") or ""),
                            remote_title=_cell_text(values.get(title_title)),
                            remote_date=_day(values.get(date_title)),
                            existing_images=len(existing),
                            duplicate=any(name.casefold() == row["_image"].upload_name.casefold()
                                           for name in names))
                if not item["record_id"]:
                    item.update(status="blocked", reason="腾讯文档记录缺少 recordID")
                elif item["duplicate"]:
                    item.update(status="skipped", reason="腾讯文档已有同名封面")
        elif len(candidates) > 1:
            item.update(status="ambiguous", reason="标题和日期匹配到多条记录")
        else:
            item.update(status="unmatched", reason="未找到标题和日期完全匹配的记录")
        out.append(item)
    return out


def list_targets() -> list[dict]:
    """返回当前本地快照中可用于图片追加的授权目标表。"""
    result = []
    try:
        candidates = bridge.list_targets()
    except Exception:
        candidates = []
    for target in candidates:
        try:
            spec = _target_spec(target.get("doc_key"), target.get("tab_id"))
        except ImportErrorDetail:
            continue
        names = {str(col.get("name") or col.get("fieldTitle") or "")
                 for col in target.get("columns") or []}
        image_name = field_maps.target(spec["doc_key"], spec["tab_id"], spec["field"])
        title_name = field_maps.target(spec["doc_key"], spec["tab_id"], spec["title"])
        date_name = field_maps.target(spec["doc_key"], spec["tab_id"], spec["date"])
        if not image_name or not title_name or not date_name:
            continue
        if names and not {image_name, title_name, date_name}.issubset(names):
            continue
        result.append({"doc_key": spec["doc_key"], "tab_id": spec["tab_id"],
                       "doc_name": target.get("doc_name") or DOC_NAME,
                       "tab_name": target.get("tab_name") or spec["tab_name"],
                       "n_rows": target.get("n_rows") or 0,
                       "field": image_name, "title_field": title_name,
                       "date_field": date_name, "profile": spec["profile"]})
    return result


def refresh_targets(doc_key: str = "", tab_id: str = "",
                    on_status: Callable[[str], None] | None = None) -> dict:
    """从云端重新拉取授权目标表的本地快照，并记录该目标的同步前刷新状态。

    只读取云端表格页面并更新本地快照与刷新记录，不写入腾讯文档；目标缺省时
    刷新全部已授权目标。远端失败时抛出带原因的 ValueError，不伪造成功。
    """
    specs = [_target_spec(doc_key, tab_id)] if (doc_key or tab_id) else _authorized_specs()
    if not specs:
        raise ValueError("没有可刷新到本地的授权腾讯文档表格")
    refreshed = []
    for spec in specs:
        label = str(spec.get("tab_name") or spec["tab_id"])
        result = sync_refresh.run_target(
            spec["doc_key"], spec["tab_id"], label, on_status=on_status) or {}
        if not result.get("ok"):
            step = (result.get("steps") or {}).get("tcdoc") or {}
            detail = str(step.get("msg") or result.get("message") or "读取云端失败").strip()
            raise ValueError(f"从云端刷新「{label}」失败：{detail[:160]}")
        refreshed.append({"doc_key": spec["doc_key"], "tab_id": spec["tab_id"],
                          "tab_name": label, "ts": str(result.get("ts") or "")})
    return {"targets": refreshed, "ts": refreshed[-1]["ts"] if refreshed else ""}


def status() -> dict:
    allowed, message = sync_refresh.upload_allowed(DOC_KEY, TAB_ID, allow_live=True)
    targets = list_targets()
    default = next((item for item in targets
                    if (item["doc_key"], item["tab_id"]) == (DOC_KEY, TAB_ID)),
                   targets[0] if targets else None)
    return {"doc_name": DOC_NAME, "tab_name": TAB_NAME, "doc_key": DOC_KEY,
            "tab_id": TAB_ID, "field": FIELD_NAME, "max_items": MAX_ITEMS,
            "targets": targets, "target": default,
            "refresh": {"allowed": bool(allowed), "message": str(message)},
            "bypass": bool(sync_refresh.bypass_enabled())}


def preview(root: Path, rows: list[dict], *, doc_key: str = DOC_KEY,
            tab_id: str = TAB_ID,
            client_factory: Callable[[], LocalImportClient] | None = None) -> dict:
    spec = _target_spec(doc_key, tab_id)
    root = _validate_root(root)
    local = _rows(rows, root)
    client = client_factory() if client_factory else _client_from_cookie(spec["doc_key"], spec["tab_id"])
    fields = client.get_fields()
    field = _field(fields, spec["field"], spec["doc_key"], spec["tab_id"])
    title_field = _field(fields, spec["title"], spec["doc_key"], spec["tab_id"])
    date_field = _field(fields, spec["date"], spec["doc_key"], spec["tab_id"])
    if int(field.get("fieldType") or 0) != 5:
        raise ValueError(f"腾讯文档「{field.get('fieldTitle') or spec['field']}」字段不是图片类型，已停止回填")
    cloud = client.get_records()
    items = _match(local, cloud, str(field.get("fieldTitle")),
                   str(title_field.get("fieldTitle")), str(date_field.get("fieldTitle")))
    counts = {key: sum(item.get("status") == key for item in items)
              for key in ("matched", "skipped", "ambiguous", "unmatched", "blocked")}
    review_id = uuid4().hex
    basis = changes.cover_basis(local, items, [field, title_field, date_field], cloud)
    preview_state = {"fields": fields, "items": items, "basis": basis}
    _REVIEWS.remember(review_id, dispatch.review(doc_key, tab_id, 'cover', basis),
                      {"connection": dispatch.connection(client), "state": preview_state})
    return {"doc_name": DOC_NAME, "tab_name": spec["tab_name"], "doc_key": spec["doc_key"],
            "preview_id": review_id, "tab_id": spec["tab_id"], "field": str(field.get("fieldTitle")),
            "title_field": str(title_field.get("fieldTitle")),
            "date_field": str(date_field.get("fieldTitle")), "items": items,
            "counts": counts, "refresh": status()["refresh"],
            "ready": counts["matched"]}


def apply(root: Path, rows: list[dict], *, doc_key: str = DOC_KEY,
          tab_id: str = TAB_ID, confirmed: bool = False, preview_id="", cancel=None,
          client_factory: Callable[[], LocalImportClient] | None = None,
          reuse_preview_state: bool = False) -> dict:
    if confirmed is not True or not isinstance(preview_id, str) or not preview_id:
        raise ValueError("请先校对并确认腾讯文档回填范围")
    checked, extra = _REVIEWS.claim(preview_id)
    if isinstance(extra, dict) and "connection" in extra:
        connection = extra["connection"]
        preview_state = extra.get("state")
    else:
        connection = extra
        preview_state = None
    spec = _target_spec(doc_key, tab_id)
    allowed, message = sync_refresh.upload_allowed(spec["doc_key"], spec["tab_id"],
                                                   allow_live=True)
    if not allowed:
        raise ValueError(f"当前数据未刷新，暂不允许回填腾讯文档：{message}。请先「同步前刷新」")
    root = _validate_root(root)
    local = _rows(rows, root)
    client = client_factory() if client_factory else _client_from_cookie(spec["doc_key"], spec["tab_id"])
    def read_state(batch):
        if cancel and cancel():
            raise InterruptedError('封面回填已取消')
        fields = client.get_fields()
        columns = [_field(fields, spec[k], doc_key, tab_id) for k in ('field', 'title', 'date')]
        if int(columns[0].get('fieldType') or 0) != 5:
            raise ValueError('回填目标不是图片列')
        cloud = client.get_records()
        items = _match(batch, cloud, *(col['fieldTitle'] for col in columns))
        return fields, items, changes.cover_basis(batch, items, columns, cloud)

    with pending._write_lock():
        if reuse_preview_state:
            # 仅由「比对窗口单条补封面」的内部原子动作使用：预览刚读取的字段与旧值
            # 作为写前基线，正式上传图片前仍会再次实时读取云端；本地图片变化则停止。
            if not preview_state:
                raise ValueError('预览状态不存在，请重新预览')
            fields = preview_state["fields"]
            items = list(preview_state["items"])
            basis = preview_state["basis"]
            if len(local) != len(items) or len(basis.get("records") or []) != len(local):
                raise ValueError('封面回填清单与核对内容不一致，请重新预览')
            for index, source in enumerate(local):
                if dispatch.attachment(source["_image"]) != basis["records"][index][1]:
                    raise ValueError('本地封面在预览后发生变化，请重新预览')
            checked.check(basis)
        else:
            fields, items, basis = read_state(local)
            checked.check(basis)
        dispatch.check_connection(client, connection)
        field_title = basis['columns'][0][1]
        if (client.doc_key, client.tab_id) != (checked.doc, checked.tab):
            raise ValueError('封面回填目标已变化，请重新预览')
        ready = [item for item in items if item["status"] == "matched" and not item.get("duplicate")]
        if ready:
            data_protection.validate_batch_count(len(ready))
            for item in ready:
                data_protection.validate_write(spec["doc_key"], spec["tab_id"], {
                    "updateRecords": {"records": [{"recordID": item["record_id"],
                        "values": {field_title: [{"imageID": "pending-local-validation"}]}}]}},
                    fields=fields)
        updated, skipped, errors = [], [], []
        attempted = False
        for index, (item, local_row) in enumerate(zip(items, local)):
            if item['status'] != 'matched':
                (skipped if item['status'] == 'skipped' else errors).append(item)
                continue
            rid = item['record_id']
            image = local_row['_image']
            single = {'columns': basis['columns'], 'records': [basis['records'][index]]}
            permit = dispatch.review(doc_key, tab_id, 'cover', single)
            try:
                if index:
                    permit.check(read_state([local_row])[2])
                checked.check(basis)
                entries = pending._image_write_entries({field_title: single['records'][0][3]}, field_title)
                image.read_verified()
                if not attempted:
                    allowed, message = sync_refresh.upload_allowed(
                        doc_key, tab_id, allow_live=True)
                    if not allowed:
                        raise ValueError(message)
                    sync_refresh.invalidate('封面回填即将提交')
                    if sync_refresh.is_fresh(doc_key, tab_id, allow_live=True)[0]:
                        raise ValueError('未能作废刷新凭证，已停止封面回填')
                    attempted = True
                with dispatch.sending(client, permit, single, dispatch.attachment(image), image=True):
                    image_id = client.upload_image(image)
                if (not isinstance(image_id, str) or not image_id.strip()
                        or {'imageID': image_id} in entries):
                    raise UnknownWriteResult('图片回执无效，请核对腾讯文档')
                new = entries + [{'imageID': image_id}]
                # 上传图片期间其他客户端可能修改旧图或动态，追加前再次核对。
                _, _, latest = read_state([local_row])
                with dispatch.sending(client, permit, latest, dispatch.row_update(rid, {field_title: new})):
                    client.update_image_field(rid, field_title, new)
                saved = changes.unique(client.get_records(), rid)['values']
                if (pending._image_write_entries(saved, field_title) != new or
                        pending._image_titles(saved, field_title)[-1:] != [image.upload_name]):
                    raise UnknownWriteResult('读回封面与已确认的旧图、新图不一致')
                item.update(status='updated', reason='已回填并读回核对', existing_images=len(entries))
                updated.append(item)
            except Exception as exc:
                if attempted and not isinstance(exc, (dispatch.ProtectionError, InterruptedError)):
                    exc = UnknownWriteResult('封面回填未能确认，已停止且不会自动重试，请人工核对')
                exc.receipt = {'updated': len(updated), 'record_ids': [r['record_id'] for r in updated],
                               'unknown_record_outcome': isinstance(exc, UnknownWriteResult)}
                raise exc from None
        if attempted:
            sync_refresh.invalidate('封面回填已完成，需重新刷新后再写')
    return {"doc_name": DOC_NAME, "tab_name": spec["tab_name"], "doc_key": spec["doc_key"],
            "tab_id": spec["tab_id"], "field": field_title, "updated": len(updated),
            "skipped": len(skipped), "failed": len(errors),
            "record_ids": [item["record_id"] for item in updated],
            "items": items,
            "summary": f"已回填 {len(updated)} 条，跳过 {len(skipped)} 条，失败 {len(errors)} 条"}
