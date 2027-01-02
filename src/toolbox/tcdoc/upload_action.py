"""单条上云动作：待上云新增整条、云端现有行追加缺少图片或覆盖封面图（Qt-free L3）。

只处理「本地匹云端」计划中的单个候选，不批量执行、不改本地已获取数据：
- 待上云：把本地条目转换为单条作品直传条目，交给既有 single_upload 实时核验、
  确认与写后读回流程（只允许一条）。
- 云端缺图 / 封面异常：按用户选择的 append（追加缺图、保留已有）或
  replace（用本地全部图片覆盖该行「封面图」）实时核验、逐条确认并读回；
  replace 不修改其它字段。
"""

from __future__ import annotations

import re
from pathlib import Path

from toolbox import sync_refresh
from toolbox.tcdoc import backfill, cover_backfill, field_maps, single_upload, upload_plan
from toolbox.tcdoc.import_local import ImportErrorDetail, UnknownWriteResult


class UploadActionError(ValueError):
    """当前候选不能执行或单条核验未通过；不涉及已提交的云端写入。"""


def _candidate_key(candidate) -> tuple:
    return (
        candidate.platform,
        candidate.local_index,
        candidate.video_id,
        candidate.local_relative_path,
        candidate.status,
        candidate.cloud_record_id,
    )


def _validate_candidate(plan, candidate) -> None:
    if not isinstance(plan, upload_plan.LocalUploadPlan):
        raise UploadActionError("当前不是本地匹云端的上云比对计划，已停止操作")
    if getattr(plan, "direction", "local_to_cloud") != "local_to_cloud":
        raise UploadActionError("当前不是本地匹云端的上云比对计划，已停止操作")
    if not isinstance(candidate, upload_plan.LocalUploadCandidate):
        raise UploadActionError("当前条目不是上云候选，已停止操作")
    key = _candidate_key(candidate)
    if not any(_candidate_key(item) == key for item in plan.candidates):
        raise UploadActionError("该条目不在当前上云比对计划中，请重新比对")


def _action_root(plan) -> Path:
    try:
        root = backfill._safe_export_root(plan.export_root)
    except backfill.BackfillError:
        raise UploadActionError("本地导出目录无效，已停止上云操作") from None
    if not root.is_dir():
        raise UploadActionError("本地导出目录不存在，已停止上云操作")
    return root


def _resolve_relative_path(root: Path, relative) -> Path:
    if not isinstance(relative, str) or not relative.strip():
        raise UploadActionError("本地图片路径为空")
    path = Path(relative)
    if path.is_absolute() or path.drive or ".." in path.parts:
        raise UploadActionError("本地图片路径无效，已停止操作")
    root_resolved = root.resolve()
    try:
        target = (root_resolved / path).resolve()
    except OSError:
        raise UploadActionError("本地图片路径无效，已停止操作") from None
    if not target.is_relative_to(root_resolved):
        raise UploadActionError("本地图片路径超出导出目录，已停止操作")
    return target


def _text(value) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return backfill._cell_text(value)


def _duration_seconds(value):
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        number = float(value)
        if 0 <= number <= 1_000_000_000:
            return int(number) if number.is_integer() else number
        return 0
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit() and len(text) <= 9:
            return int(text)
        match = re.fullmatch(r"(?:(\d+):)?(\d{1,3}):(\d{2})", text)
        if match:
            hours = int(match.group(1) or 0)
            minutes = int(match.group(2))
            seconds = int(match.group(3))
            total = hours * 3600 + minutes * 60 + seconds
            if total <= 1_000_000_000:
                return total
    return 0


def _cloud_value(candidate, semantic: str, fallback: str) -> str:
    cloud = candidate.cloud_row or {}
    name = field_maps.target(cover_backfill.DOC_KEY, cover_backfill.TAB_ID, semantic) or fallback
    value = cloud.get(name)
    if (value is None or value == "") and name != fallback:
        value = cloud.get(fallback)
    return _text(value).strip()


def _reason_upload(candidate, root: Path) -> str:
    if not candidate.identity_keys:
        return "本地缺少可核验的原帖链接或作品 ID，不能新增（不伪造身份）"
    if not str(candidate.page_url or "").strip():
        return "本地缺少可用于核验的原帖链接"
    if len(candidate.local_image_files) > single_upload.MAX_IMAGES:
        return f"本地图片超过单条上限 {single_upload.MAX_IMAGES} 张，请先减少图片数量"
    for relative in candidate.local_image_files:
        try:
            path = _resolve_relative_path(root, relative)
        except UploadActionError as exc:
            return str(exc)
        if not path.is_file():
            return f"本地图片文件不存在：{relative}"
    return ""


def _reason_cover(candidate, root: Path, mode: str = "append") -> str:
    if candidate.cloud_match_count > 1:
        return f"云端匹配到 {candidate.cloud_match_count} 条同身份记录，不能自动确定唯一行"
    if candidate.cloud_row is None or not str(candidate.cloud_record_id or "").strip():
        return "缺少云端对应记录，不能写封面图"
    if not candidate.local_image_files:
        return "本地无图片文件（仅图片链接），请先下载图片后再补图"
    if len(candidate.local_image_files) > single_upload.MAX_IMAGES:
        return f"本地图片超过单条上限 {single_upload.MAX_IMAGES} 张，请先减少图片数量"
    if mode == "append" and candidate.missing_image_count <= 0:
        return "云端图片数量已不少于本地，无需补图；如封面内容有误，请将「补图方式」切换为覆盖"
    for relative in candidate.local_image_files:
        try:
            path = _resolve_relative_path(root, relative)
        except UploadActionError as exc:
            return str(exc)
        if not path.is_file():
            return f"本地图片文件不存在：{relative}"
    if not _cloud_value(candidate, "作品标题", "作品标题"):
        return "云端对应行缺少标题，不能按标题与日期唯一匹配写封面图"
    raw_date = (candidate.cloud_row or {}).get(
        field_maps.target(cover_backfill.DOC_KEY, cover_backfill.TAB_ID, "发布时间") or "发布时间")
    if raw_date is None or raw_date == "":
        raw_date = (candidate.cloud_row or {}).get("发布时间")
    if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", cover_backfill._day(raw_date)):
        return "云端对应行缺少有效发布日期，不能写封面图"
    return ""


def upload_block_reason(plan, candidate, *, mode: str = "append") -> str:
    """返回当前候选不能执行单条上云动作的原因；空串表示可进入实时核验。"""
    try:
        _validate_candidate(plan, candidate)
        root = _action_root(plan)
        if candidate.status == upload_plan.STATUS_UPLOAD:
            return _reason_upload(candidate, root)
        if candidate.status in (upload_plan.STATUS_MISSING_COVER,
                                upload_plan.STATUS_COVER_MISMATCH):
            if mode not in ("append", "replace"):
                return "封面写入方式无效，请重新比对"
            return _reason_cover(candidate, root, mode)
        return "该条目状态不支持上云写操作"
    except UploadActionError as exc:
        return str(exc)
    except Exception:
        return "当前条目无法执行上云操作，请重新比对"


def entry_from_candidate(plan, candidate) -> dict:
    """转换待上云候选为 single_upload 单条作品条目（不下载、不改文件）。"""
    _validate_candidate(plan, candidate)
    if candidate.status != upload_plan.STATUS_UPLOAD:
        raise UploadActionError("只有「待上云」条目可以新增整条")
    root = _action_root(plan)
    reason = _reason_upload(candidate, root)
    if reason:
        raise UploadActionError(reason)
    if not isinstance(candidate.local_item, dict):
        raise UploadActionError("本地条目缺少原始字段，不能新增")

    item = candidate.local_item
    page_url = str(candidate.page_url or "").strip()
    link = _text(item.get("链接")).strip()
    raw = _text(item.get("原始URL")).strip()
    video_url = link or page_url or raw
    raw_url = raw or page_url or link
    media_files = []
    for relative in candidate.local_image_files:
        path = _resolve_relative_path(root, relative)
        if not path.is_file():
            raise UploadActionError(f"本地图片文件不存在：{relative}")
        media_files.append({"type": "image", "path": str(path)})

    title = _text(item.get("标题")).strip() or candidate.title
    description = _text(item.get("正文"))
    author = _text(item.get("作者")).strip()
    publish_time = _text(item.get("发布时间")).strip() or candidate.publish_date
    cover_url = _text(item.get("封面URL")).strip() or candidate.local_cover_url
    return {
        "title": title,
        "description": description,
        "author": author,
        "publish_time": publish_time,
        "platform": candidate.platform,
        "video_id": candidate.video_id,
        "video_url": video_url,
        "raw_url": raw_url,
        "cover_url": cover_url,
        "kind": candidate.kind,
        "duration": _duration_seconds(item.get("时长")),
        "media_files": media_files,
    }


def cover_row_from_candidate(plan, candidate, *, mode: str = "append") -> dict:
    """构造单条封面写入行；标题与日期取云端已有行用于唯一匹配。"""
    _validate_candidate(plan, candidate)
    if mode not in ("append", "replace"):
        raise UploadActionError("封面写入方式无效，请重新比对")
    if candidate.status not in (upload_plan.STATUS_MISSING_COVER,
                                upload_plan.STATUS_COVER_MISMATCH):
        raise UploadActionError(
            "只有「云端缺图」条目可以补缺少图片" if mode == "append"
            else "只有「云端缺图」或「封面异常」条目可以覆盖云端封面")
    root = _action_root(plan)
    reason = _reason_cover(candidate, root, mode)
    if reason:
        raise UploadActionError(reason)
    title = _cloud_value(candidate, "作品标题", "作品标题")
    raw_date = (candidate.cloud_row or {}).get(
        field_maps.target(cover_backfill.DOC_KEY, cover_backfill.TAB_ID, "发布时间") or "发布时间")
    if raw_date is None or raw_date == "":
        raw_date = (candidate.cloud_row or {}).get("发布时间")
    date = cover_backfill._day(raw_date)
    if not title or not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", date):
        raise UploadActionError("云端对应行缺少可匹配的标题或日期")
    return {
        "video": candidate.local_relative_path or f"{candidate.platform}-{candidate.local_index}",
        "title": title,
        "date": date,
        "cover": candidate.local_image_files[0],
        "record_id": str(candidate.cloud_record_id),
        "expected_cloud_images": int(candidate.cloud_image_count or 0),
        "images": list(candidate.local_image_files),
        "mode": mode,
    }


def _preview_failure_reason(preview: dict, mode: str = "append") -> str:
    items = preview.get("items") if isinstance(preview, dict) else None
    if isinstance(items, list) and items and isinstance(items[0], dict):
        item = items[0]
        reason = str(item.get("reason") or "").strip()
        status = str(item.get("status") or "")
        if status == "ambiguous":
            return ("云端实时匹配到多条同标题日期记录，不能自动追加图片"
                    if mode == "append"
                    else "云端实时匹配到多条同标题日期记录，不能自动覆盖图片")
        if status == "unmatched":
            return "云端实时未匹配到该行（标题或日期可能已变化），请重新打开或切换方向读取云端最新后重试"
        if status == "blocked" and reason:
            return reason
        if status == "skipped" and reason:
            return reason
    counts = preview.get("counts") if isinstance(preview, dict) else {}
    if counts:
        return f"图片核验未通过（可补 {counts.get('matched', 0)} 条）"
    return "图片核验未通过，未写入腾讯文档"


def apply_cover_candidate(plan, candidate, *, mode: str = "append", cancel=None,
                          client_factory=None, progress=None) -> dict:
    """单条封面写入：实时核验 → 刷新凭证 → 追加或覆盖 → 写后读回。"""
    _validate_candidate(plan, candidate)
    if mode not in ("append", "replace"):
        raise UploadActionError("封面写入方式无效，请重新比对")
    if candidate.status not in (upload_plan.STATUS_MISSING_COVER,
                                upload_plan.STATUS_COVER_MISMATCH):
        raise UploadActionError(
            "只有「云端缺图」条目可以补缺少图片" if mode == "append"
            else "只有「云端缺图」或「封面异常」条目可以覆盖云端封面")
    replace = mode == "replace"
    action_label = "封面覆盖" if replace else "图片追加"
    root = _action_root(plan)
    row = cover_row_from_candidate(plan, candidate, mode=mode)

    def check():
        if cancel is not None and cancel():
            raise InterruptedError(f"{action_label}已取消")

    # 单条预览、写前核验与读回共用同一连接：避免重复握手，也让分页读取复用总数提示。
    base_factory = client_factory or (
        lambda: cover_backfill._client_from_cookie(
            cover_backfill.DOC_KEY, cover_backfill.TAB_ID))
    shared = {}

    def shared_client_factory():
        if "client" not in shared:
            shared["client"] = base_factory()
        return shared["client"]

    check()
    try:
        preview = cover_backfill.preview_missing_images(
            root, row, doc_key=cover_backfill.DOC_KEY,
            tab_id=cover_backfill.TAB_ID, client_factory=shared_client_factory,
            progress=progress)
    except InterruptedError:
        raise
    except (ValueError, ImportErrorDetail) as exc:
        raise UploadActionError(str(exc) or "图片核验未通过，未写入腾讯文档") from None
    check()
    items = preview.get("items") if isinstance(preview, dict) else None
    if (not isinstance(preview, dict) or preview.get("ready") != 1
            or not isinstance(items, list) or len(items) != 1):
        raise UploadActionError(_preview_failure_reason(preview, mode))
    item = items[0]
    if item.get("status") != "matched":
        raise UploadActionError(_preview_failure_reason(preview, mode))
    if str(item.get("record_id") or "") != str(candidate.cloud_record_id):
        raise UploadActionError(
            "云端实时匹配到的记录与当前比对结果不一致，已停止；请重新打开或切换方向读取云端最新后重试")
    if not preview.get("preview_id"):
        raise UploadActionError("图片核验未生成确认凭证，未写入腾讯文档")

    try:
        # 预览已通过官方接口实时读取云端最新并核对唯一记录；登记仅限封面写入的
        # 实时凭证即可，不再拉取整表网页快照拖慢单条写入链路。
        sync_refresh.mark_live_verified(
            cover_backfill.DOC_KEY, cover_backfill.TAB_ID,
            "官方动态单条封面覆盖实时校验通过" if replace else "官方动态单条补图实时校验通过")
    except ValueError as exc:
        raise UploadActionError(f"刷新云端校验凭证失败，未写入腾讯文档：{exc}") from None
    check()
    try:
        result = cover_backfill.apply_missing_images(
            root, row, doc_key=cover_backfill.DOC_KEY, tab_id=cover_backfill.TAB_ID,
            confirmed=True, preview_id=preview["preview_id"], cancel=cancel,
            client_factory=shared_client_factory, reuse_preview_state=True,
            progress=progress)
    except InterruptedError:
        raise
    except UnknownWriteResult:
        raise
    except (ValueError, ImportErrorDetail) as exc:
        raise UploadActionError(
            str(exc) or ("封面覆盖未完成，请核对腾讯文档" if replace
                         else "图片补写未完成，请核对腾讯文档")) from None
    if isinstance(result, dict):
        record_ids = [str(value) for value in result.get("record_ids") or []]
        if (result.get("updated") == 1
                and record_ids == [str(candidate.cloud_record_id)]):
            return result
        if result.get("updated") and record_ids != [str(candidate.cloud_record_id)]:
            error = UploadActionError(
                "图片写入回执与目标记录不一致，请立即人工核对腾讯文档；不会自动重试")
            error.receipt = result  # type: ignore[attr-defined]
            raise error
        if result.get("updated") or result.get("record_ids"):
            return result
        return result
    raise UploadActionError("图片补写未返回可核对的结果，请人工核对腾讯文档；不会自动重试")


def is_unknown_write_error(err) -> bool:
    return isinstance(err, UnknownWriteResult)
