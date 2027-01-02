"""腾讯文档《封茗囧菌数据汇总库》官方动态「封面图」单条回填用例（Qt-free）。

目标固定为官方动态（ss_h2uh2s）的「封面图」字段；支持单条选择：
- append：保留云端已有图片，只追加缺少的本地图片；
- replace：用户明确选择覆盖时，用本地全部图片替换该行「封面图」。
两种方式都不修改其它字段，逐条确认、实时核验、写后读回，不自动重试。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener
from uuid import uuid4

from toolbox.tcdoc.proofreading import changes, dispatch

from toolbox import sync_refresh
from toolbox.tcdoc import bridge, data_protection
from toolbox.tcdoc import field_maps
from toolbox.tcdoc import import_pending as pending
from toolbox.tcdoc.import_local import (
    MAX_IMAGE_BYTES,
    ImportErrorDetail,
    LocalImage,
    LocalImportClient,
    ManagedAuth,
    NoRedirects,
    UnknownWriteResult,
    image_mime,
)

DOC_KEY = "DRnd3bkhkQUR1aEJr"
TAB_ID = "ss_h2uh2s"
DOC_NAME = "封茗囧菌数据汇总库"
TAB_NAME = "官方动态"
FIELD_NAME = "封面图"
MAX_ITEMS = 1000
MAX_APPEND_IMAGES = 20
MAX_PRESERVE_BYTES = 32 * 1024 * 1024
# 腾讯文档普通用户单张图片上传上限约 10 MiB；超限图片在内存中
# 保持原分辨率、从高质量档位逐档压缩后上传，不改动本地原文件。
MAX_UPLOAD_IMAGE_BYTES = 10 * 1024 * 1024
_UPLOAD_IMAGE_TARGET_BYTES = MAX_UPLOAD_IMAGE_BYTES - 16 * 1024
_FITTED_UPLOAD_CACHE = {}
_REVIEWS = dispatch.PendingReviews()
_IMAGE_APPEND_REVIEWS = dispatch.PendingReviews()

# 图片追加字段与匹配字段集中定义，页面不复制目标表规则。
TARGET_SPECS = {
    (DOC_KEY, TAB_ID): {
        "profile": "posts", "tab_name": "官方动态", "field": "封面图",
        "title": "作品标题", "date": "发布时间", "platform": "发布平台",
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


def _platform_key(value: object) -> str:
    """发布平台统一为内部标识；支持中文表格值和本地平台标识。"""
    if isinstance(value, list):
        for part in value:
            key = _platform_key(part)
            if key:
                return key
        return ""
    text = _cell_text(value).strip()
    if not text:
        return ""
    lowered = text.lower()
    if lowered in bridge.PLATFORM_TO_CN:
        return lowered
    return str(bridge._platform_of(text) or "").lower()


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
    platform = _platform_key(row.get("platform"))
    expected = row.get("expected_cloud_images")
    raw_images = row.get("images")
    mode = str(row.get("mode") or "append").strip().lower()
    if mode not in ("append", "replace"):
        raise ValueError("封面写入方式无效，请重新比对")
    if not video:
        raise ValueError("图片追加条目缺少本地标识，请重新比对")
    if not title:
        raise ValueError("图片追加标题为空，无法匹配腾讯文档")
    if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", date):
        raise ValueError("图片追加缺少有效发布日期，无法匹配腾讯文档")
    if not record_id:
        raise ValueError("图片追加缺少云端记录ID")
    if not platform:
        raise ValueError("图片追加条目缺少有效发布平台，无法核对云端目标行")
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
        "record_id": record_id, "platform": platform,
        "expected_cloud_images": expected,
        "mode": mode, "relative_paths": tuple(relative_paths), "images": images,
    }


def _missing_cloud_record(cloud: list, local_row: dict,
                          title_title: str, date_title: str,
                          platform_title: str):
    if not isinstance(cloud, list):
        raise ValueError("云端记录清单格式异常，请重新读取")
    normalized = _normalize_title(local_row["title"])
    expected_date = local_row["date"]
    expected_record_id = local_row["record_id"]
    expected_platform = local_row["platform"]
    target = None
    id_hits = []
    for record in cloud:
        if not isinstance(record, dict):
            continue
        values = record.get("values")
        if not isinstance(values, dict):
            continue
        rid = str(record.get("recordID") or "").strip()
        if not rid or rid != expected_record_id:
            continue
        id_hits.append(record)
        if _platform_key(values.get(platform_title)) != expected_platform:
            continue
        if target is not None:
            return None, "blocked", "云端存在多个相同记录ID的目标行，请重新比对后再确认"
        target = record
    if target is None:
        if id_hits:
            return None, "blocked", "云端目标行的发布平台与当前平台不一致或无法核对，请重新比对后再确认"
        return None, "blocked", "云端实时未找到当前平台和记录ID对应的目标行，请重新比对后再确认"
    # 平台和 recordID 共同定位目标行；同一作品同步到多个平台不算冲突记录。
    values = target.get("values") or {}
    actual = (_normalize_title(_cell_text(values.get(title_title))),
              _day(values.get(date_title)))
    if actual != (normalized, expected_date):
        return None, "blocked", "云端目标行的标题或日期已变化，请重新比对后再确认"
    return target, "matched", ""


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


def _download_cloud_image_bytes(url: str) -> bytes:
    """只读取回云端已有图片的临时链接内容；不携带任何 Cookie，不跟随重定向。"""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("云端已有图片缺少读取链接")
    try:
        parsed = urlsplit(url.strip())
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        raise ValueError("云端已有图片读取链接无效") from None
    if (parsed.scheme != "https" or parsed.username or parsed.password
            or port not in (None, 443)
            or not re.fullmatch(r"docimg\d*\.docs\.qq\.com", host)):
        raise ValueError("云端已有图片读取链接不在允许的腾讯文档图片域名内")
    request = Request(
        url.strip(),
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Referer": "https://docs.qq.com/",
            "Accept": "image/*",
        },
    )
    opener = build_opener(NoRedirects())
    try:
        with opener.open(request, timeout=30) as response:
            if getattr(response, "status", 200) != 200:
                raise ValueError(f"读取云端已有图片失败（HTTP {getattr(response, 'status', 0)}）")
            content_type = (response.headers.get_content_type() or "").lower()
            if not content_type.startswith("image/"):
                raise ValueError("读取云端已有图片失败（返回内容不是图片）")
            data = bytearray()
            while True:
                chunk = response.read(min(65536, MAX_IMAGE_BYTES + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_IMAGE_BYTES:
                    raise ValueError("云端已有图片超过 20 MiB 限额")
    except HTTPError as exc:
        raise ValueError(f"读取云端已有图片失败（HTTP {exc.code}）") from None
    except TimeoutError:
        raise ValueError("读取云端已有图片失败（请求超时）") from None
    except URLError as exc:
        reason = "请求超时" if isinstance(getattr(exc, "reason", None), TimeoutError) else "网络请求异常"
        raise ValueError(f"读取云端已有图片失败（{reason}）") from None
    except OSError:
        raise ValueError("读取云端已有图片失败（网络请求异常）") from None
    if not data:
        raise ValueError("云端已有图片为空")
    return bytes(data)


def _preserve_upload_name(title: str, index: int, mime: str) -> str:
    base = re.sub(r'[\r\n"]', "_", str(title or "").strip())
    base = re.split(r"[\\/]", base)[-1].strip()
    suffix = Path(base).suffix
    if not suffix:
        suffix = {
            "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
            "image/bmp": ".bmp", "image/webp": ".webp",
        }.get(mime, ".jpg")
    stem = (base[:-len(suffix)] if base.endswith(suffix) else base).strip()[:80]
    return (stem or f"preserved_{index + 1}") + suffix[:10]


def _preserve_image_from_url(title: str, index: int, url: str) -> LocalImage:
    data = _download_cloud_image_bytes(url)
    try:
        mime = image_mime(data)
    except ImportErrorDetail as exc:
        raise ValueError(str(exc)) from None
    name = _preserve_upload_name(title, index, mime)
    image = LocalImage(
        Path(name), len(data), hashlib.sha256(data).hexdigest(), mime,
        data=data, name=name)
    image.read_verified()
    return image


class _UploadLimitError(ValueError):
    """本地图片超过腾讯文档单张上传上限且无法自动适配。"""


class _CompressedCoverImage:
    """超过腾讯文档单张上传上限时，仅内存中保留压缩后的 JPEG 字节。"""

    __slots__ = ("path", "size", "digest", "mime", "data", "name", "original_size")

    def __init__(self, original: LocalImage, data: bytes):
        self.path = original.path
        self.size = len(data)
        self.digest = hashlib.sha256(data).hexdigest()
        self.mime = "image/jpeg"
        self.data = data
        self.name = original.upload_name
        self.original_size = original.size

    @property
    def upload_name(self) -> str:
        return self.name or self.path.name

    def read_verified(self) -> bytes:
        from toolbox.tcdoc.image_probe import ImageProbeError, MAX_SOURCE_PIXELS, probe_image
        if (len(self.data) != self.size
                or hashlib.sha256(self.data).hexdigest() != self.digest):
            raise ImportErrorDetail("压缩后的上传图片数据不一致，请重新预览")
        try:
            metadata = probe_image(self.data, max_bytes=MAX_UPLOAD_IMAGE_BYTES,
                                   max_pixels=MAX_SOURCE_PIXELS, timeout=10)
        except ImageProbeError:
            raise ImportErrorDetail("压缩后的上传图片校验未通过，请重新预览") from None
        if metadata.get("mime") != "image/jpeg":
            raise ImportErrorDetail("压缩后的上传图片格式异常，请重新预览")
        return self.data


def _fit_upload_image(image: LocalImage):
    """超过腾讯文档单张 10 MiB 的 JPEG 在内存中高画质压缩；不改本地原图。"""
    if image.size <= MAX_UPLOAD_IMAGE_BYTES:
        return image
    size_mib = image.size / (1024 * 1024)
    if image.mime != "image/jpeg":
        raise _UploadLimitError(
            f"{image.upload_name} 大小 {size_mib:.2f} MiB，超过腾讯文档单张约 10 MiB 上传上限；"
            "非 JPEG 图片无法自动压缩，请先手动压缩后再试")
    try:
        data = image.read_verified()
    except ImportErrorDetail as exc:
        raise _UploadLimitError(str(exc)) from None
    cache_key = (image.digest, image.size, MAX_UPLOAD_IMAGE_BYTES, _UPLOAD_IMAGE_TARGET_BYTES)
    cached = _FITTED_UPLOAD_CACHE.get(cache_key)
    if cached is not None:
        return _CompressedCoverImage(image, cached)
    from toolbox.tcdoc.image_probe import ImageProbeError, jpeg_image
    encoded_by_quality = {}

    def encode(quality):
        if quality in encoded_by_quality:
            return encoded_by_quality[quality]
        try:
            result = jpeg_image(
                data, max_bytes=len(data), max_pixels=160_000_000,
                max_side=32768, max_frames=256, max_total_pixels=160_000_000,
                width=32768, height=32768, quality=quality,
                jpeg_bytes=_UPLOAD_IMAGE_TARGET_BYTES, preserve_size=True,
                timeout=20)
        except ImageProbeError as exc:
            if exc.reason == "size":
                result = None
            else:
                raise _UploadLimitError(
                    f"{image.upload_name} 自动压缩失败（{exc.reason}），请先手动压缩后再试") from None
        encoded_by_quality[quality] = result
        return result

    def fit_highest(qualities):
        for quality in qualities:
            encoded = encode(quality)
            if encoded is not None:
                return encoded
        return None

    encoded = None
    # 先试接近原画质的高档位，向下找到不超上限的最高质量，避免过度压缩。
    if encode(98) is not None:
        encoded = (encode(100) or encode(99) or encoded_by_quality[98])
    elif encode(95) is not None:
        encoded = encode(97) or encode(96) or encoded_by_quality[95]
    else:
        low, high, best = 30, 94, None
        while low <= high:
            mid = (low + high) // 2
            candidate = encode(mid)
            if candidate is not None:
                best, low = candidate, mid + 1
            else:
                high = mid - 1
        if best is None:
            encoded = fit_highest((20, 15, 10))
        else:
            encoded = best
    if encoded is None:
        raise _UploadLimitError(
            f"{image.upload_name} 自动压缩后仍超过腾讯文档单张约 10 MiB 上传上限，请手动压缩后再试")
    if len(_FITTED_UPLOAD_CACHE) >= 2:
        _FITTED_UPLOAD_CACHE.clear()
    _FITTED_UPLOAD_CACHE[cache_key] = encoded
    return _CompressedCoverImage(image, encoded)


def _cloud_preserve_specs(values: dict, field_title: str,
                          existing_entries: list) -> list[dict]:
    raw = values.get(field_title)
    if not existing_entries:
        # 云端图片列为空时，腾讯文档返回值可能是缺失键、None、"" 或 []；
        # 与 pending._image_write_entries 的空值判定保持一致。
        if raw in (None, "", []):
            return []
        raise ValueError("云端已有图片列表格式异常，无法安全保留原图")
    if not isinstance(raw, list) or len(raw) != len(existing_entries):
        raise ValueError("云端已有图片列表格式异常，无法安全保留原图")
    specs = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError("云端已有图片内容格式异常，无法安全保留原图")
        image_id = str(item.get("id") or item.get("imageID") or "").strip()
        if not image_id or image_id != str(existing_entries[index].get("imageID") or ""):
            raise ValueError("云端已有图片标识不一致，无法安全保留原图")
        title = str(item.get("title") or f"preserved_{index + 1}").strip()
        url = str(item.get("imageUrl") or "").strip()
        if not url:
            raise ValueError(f"云端已有第 {index + 1} 张图片缺少临时读取链接，无法安全保留原图")
        specs.append({"id": image_id, "title": title, "imageUrl": url})
    return specs


def _missing_append_basis(fields: list, record_id: str, field_title: str,
                          old_entries: list, old_titles: list,
                          images: list, local_total: int,
                          preserve: list | None = None,
                          mode: str = "append") -> dict:
    return {
        "mode": mode,
        "columns": changes.field_signature(fields),
        "record_id": record_id,
        "field": field_title,
        "old_entries": [{"imageID": str(entry.get("imageID") or "")} for entry in old_entries],
        "old_titles": [str(title) for title in old_titles],
        "preserve": [
            {
                "title": str(item.get("title") or ""),
                "upload_name": str(item.get("upload_name") or ""),
                "attachment": item.get("attachment"),
            }
            for item in (preserve or [])
        ],
        "local_total": int(local_total),
        "images": [
            {"path": str(image.path), "attachment": dispatch.attachment(image),
             "upload_name": image.upload_name}
            for image in images
        ],
    }


def _live_missing_state(cloud: list, state: dict, title_title: str,
                        date_title: str, field_title: str,
                        platform_title: str):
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
    if _platform_key(values.get(platform_title)) != state["platform"]:
        raise ValueError("云端目标行发布平台已变化，请重新比对后再确认")
    actual = (_normalize_title(_cell_text(values.get(title_title))),
              _day(values.get(date_title)))
    expected = (_normalize_title(state["title"]), state["date"])
    if actual != expected:
        raise ValueError("云端目标行标题或日期已变化，请重新比对后再确认")
    entries = pending._image_write_entries(values, field_title)
    titles = pending._image_titles(values, field_title)
    return entries, titles


def _emit_progress(progress, **event):
    if progress is None:
        return
    try:
        progress(dict(event))
    except Exception:
        pass


def preview_missing_images(root: Path, row: dict, *, doc_key: str = DOC_KEY,
                           tab_id: str = TAB_ID,
                           client_factory: Callable[[], LocalImportClient] | None = None,
                           progress=None) -> dict:
    """单条云端缺图实时预览：按发布平台 + recordID 定位目标行并核对标题 + 日期后选择需追加的本地图片。"""
    spec = _target_spec(doc_key, tab_id)
    root = _validate_root(root)
    local_row = _missing_row(root, row)
    local_total = len(local_row["images"])
    _emit_progress(
        progress, phase="checking", step=1, steps=5, done=0, total=local_total,
        message="步骤 1/5 · 正在实时核验云端该行并读取云端已有图片…")
    client = client_factory() if client_factory else _client_from_cookie(spec["doc_key"], spec["tab_id"])
    fields = client.get_fields()
    field = _field(fields, spec["field"], spec["doc_key"], spec["tab_id"])
    title_field = _field(fields, spec["title"], spec["doc_key"], spec["tab_id"])
    date_field = _field(fields, spec["date"], spec["doc_key"], spec["tab_id"])
    platform_field = _field(fields, str(spec.get("platform") or "发布平台"),
                            spec["doc_key"], spec["tab_id"])
    if int(field.get("fieldType") or 0) != 5:
        raise ValueError(f"腾讯文档「{field.get('fieldTitle') or spec['field']}」字段不是图片类型，已停止回填")
    field_title = str(field.get("fieldTitle"))
    title_title = str(title_field.get("fieldTitle"))
    date_title = str(date_field.get("fieldTitle"))
    platform_title = str(platform_field.get("fieldTitle"))
    cloud = client.get_records()
    record, item_status, reason = _missing_cloud_record(
        cloud, local_row, title_title, date_title, platform_title)
    item = {
        "video": local_row["video"], "title": local_row["title"],
        "date": local_row["date"], "record_id": local_row["record_id"],
        "platform": local_row["platform"],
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
            mode = local_row["mode"]
            replace = mode == "replace"
            item["mode"] = mode
            if replace:
                if existing_count != local_row["expected_cloud_images"]:
                    item.update(
                        status="blocked",
                        reason=(f"云端图片数量已变化（比对时 {local_row['expected_cloud_images']} 张，"
                                f"实时 {existing_count} 张），请重新比对后再确认"))
                else:
                    try:
                        selected = [_fit_upload_image(image) for image in local_row["images"]]
                    except _UploadLimitError as exc:
                        item.update(status="blocked", reason=f"本地图片无法上传：{exc}")
                    else:
                        replacement_files = list(local_row["relative_paths"])
                        basis = _missing_append_basis(
                            fields, local_row["record_id"], field_title,
                            existing, titles, selected, local_total, [], mode="replace")
                        review_id = uuid4().hex
                        state = {
                            "fields": fields, "field_title": field_title,
                            "title_field": title_title, "date_field": date_title,
                            "platform_field": platform_title,
                            "record_id": local_row["record_id"],
                            "platform": local_row["platform"],
                            "title": local_row["title"], "date": local_row["date"],
                            "video": local_row["video"], "mode": "replace",
                            "expected_cloud_images": local_row["expected_cloud_images"],
                            "local_total": local_total,
                            "local_paths": list(local_row["relative_paths"]),
                            "old_entries": [dict(entry) for entry in existing],
                            "old_titles": list(titles),
                            "preserve": [],
                            "selected": [
                                {"relative": relative, "upload_name": image.upload_name,
                                 "attachment": dispatch.attachment(image)}
                                for relative, image in zip(replacement_files, selected)
                            ],
                        }
                        _IMAGE_APPEND_REVIEWS.remember(
                            review_id, dispatch.review(doc_key, tab_id, "cover", basis),
                            {"connection": dispatch.connection(client), "state": state})
                        preview_id = review_id
                        item.update(status="matched", missing_images=0,
                                    replacement_images=len(selected),
                                    replacement_files=replacement_files)
                        _emit_progress(
                            progress, phase="preview_ready", step=1, steps=5,
                            done=0, total=local_total,
                            message=(f"步骤 1/5 · 核验通过：云端现有 {existing_count} 张，"
                                     f"将用本地 {len(selected)} 张覆盖并读回核对"))
            elif existing_count >= len(local_row["images"]):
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
                    preserve = []
                    try:
                        selected = [_fit_upload_image(local_row["images"][index])
                                    for index in indexes]
                        missing_files = [local_row["relative_paths"][index] for index in indexes]
                        preserve_specs = _cloud_preserve_specs(values, field_title, existing)
                        preserve_bytes = 0
                        for index, preserve_spec in enumerate(preserve_specs):
                            _emit_progress(
                                progress, phase="preview_preserve", step=1, steps=5,
                                done=0, total=local_total,
                                message=(f"步骤 1/5 · 正在读取云端已有图片 {index + 1}/"
                                         f"{len(preserve_specs)}…"))
                            preserve_image = _preserve_image_from_url(
                                preserve_spec["title"], index, preserve_spec["imageUrl"])
                            preserve_bytes += preserve_image.size
                            if preserve_bytes > MAX_PRESERVE_BYTES:
                                raise ValueError("云端已有图片总大小超过 32 MiB 保留限额")
                            preserve.append({
                                "title": preserve_spec["title"],
                                "imageUrl": preserve_spec["imageUrl"],
                                "upload_name": preserve_image.upload_name,
                                "attachment": dispatch.attachment(preserve_image),
                            })
                            del preserve_image
                    except _UploadLimitError as exc:
                        item.update(status="blocked", reason=f"本地图片无法上传：{exc}")
                    except (ValueError, ImportErrorDetail) as exc:
                        item.update(status="blocked", reason=f"读取云端已有图片失败，无法保证保留原图：{exc}")
                    else:
                        basis = _missing_append_basis(
                            fields, local_row["record_id"], field_title,
                            existing, titles, selected, len(local_row["images"]),
                            preserve, mode="append")
                        review_id = uuid4().hex
                        state = {
                            "fields": fields, "field_title": field_title,
                            "title_field": title_title, "date_field": date_title,
                            "platform_field": platform_title,
                            "record_id": local_row["record_id"],
                            "platform": local_row["platform"],
                            "title": local_row["title"], "date": local_row["date"],
                            "video": local_row["video"], "mode": "append",
                            "expected_cloud_images": local_row["expected_cloud_images"],
                            "local_total": len(local_row["images"]),
                            "local_paths": list(local_row["relative_paths"]),
                            "old_entries": [dict(entry) for entry in existing],
                            "old_titles": list(titles),
                            "preserve": preserve,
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
                        _emit_progress(
                            progress, phase="preview_ready", step=1, steps=5,
                            done=0, total=local_total,
                            message=(f"步骤 1/5 · 核验通过：云端已有 {existing_count} 张，"
                                     f"待补 {len(selected)} 张（共上传 {local_total} 张）"))
    counts = {key: int(item.get("status") == key)
              for key in ("matched", "skipped", "ambiguous", "unmatched", "blocked")}
    return {
        "doc_name": DOC_NAME, "tab_name": spec["tab_name"],
        "doc_key": spec["doc_key"], "tab_id": spec["tab_id"],
        "preview_id": preview_id, "field": field_title,
        "record_id": local_row["record_id"], "items": [item],
        "local_images": len(local_row["images"]),
        "mode": local_row["mode"],
        "existing_images": item.get("existing_images", 0),
        "missing_images": item.get("missing_images", 0),
        "replacement_images": item.get("replacement_images", 0),
        "counts": counts,
        "ready": 1 if preview_id and item.get("status") == "matched" else 0,
        "refresh": status()["refresh"],
    }


def apply_missing_images(root: Path, row: dict, *, doc_key: str = DOC_KEY,
                         tab_id: str = TAB_ID, confirmed: bool = False,
                         preview_id="", cancel=None,
                         client_factory: Callable[[], LocalImportClient] | None = None,
                         reuse_preview_state: bool = False, progress=None) -> dict:
    """单条封面写入（追加或覆盖）：写前实时核对，写后读回图片数量和标题顺序。"""
    if confirmed is not True or not isinstance(preview_id, str) or not preview_id:
        raise ValueError("请先校对并确认腾讯文档图片写入范围")
    checked, extra = _IMAGE_APPEND_REVIEWS.claim(preview_id)
    if not isinstance(extra, dict) or "connection" not in extra:
        raise ValueError("图片写入确认状态无效，请重新预览")
    connection = extra["connection"]
    state = extra.get("state")
    if not reuse_preview_state or not isinstance(state, dict):
        raise ValueError("请重新预览后再确认图片写入")
    mode = str(state.get("mode") or "append").strip().lower()
    if mode not in ("append", "replace"):
        raise ValueError("封面写入方式无效，请重新预览")
    replace = mode == "replace"
    label = "封面覆盖" if replace else "图片追加"
    item_word = "覆盖条目" if replace else "追加条目"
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
            or local_row["platform"] != state.get("platform")
            or local_row["mode"] != mode
            or local_row["expected_cloud_images"] != state.get("expected_cloud_images")
            or list(local_row["relative_paths"]) != list(state.get("local_paths") or [])):
        raise ValueError(f"待{item_word}在预览后发生变化，请重新预览")
    by_relative = dict(zip(local_row["relative_paths"], local_row["images"]))
    selected_images = []
    for saved in state.get("selected") or []:
        if not isinstance(saved, dict):
            raise ValueError("图片写入预览状态无效，请重新预览")
        relative = saved.get("relative")
        if relative not in by_relative:
            raise ValueError("待写入图片在预览后发生变化，请重新预览")
        try:
            image = _fit_upload_image(by_relative[relative])
        except _UploadLimitError as exc:
            raise ValueError(f"本地图片无法上传：{exc}") from None
        if (dispatch.attachment(image) != saved.get("attachment")
                or image.upload_name != saved.get("upload_name")):
            raise ValueError("本地图片在预览后发生变化，请重新预览")
        selected_images.append(image)
    if not selected_images:
        raise ValueError("没有可覆盖的本地图片，请重新预览" if replace
                         else "没有可追加的缺少图片，请重新预览")
    preserve_state = state.get("preserve")
    old_entries_state = state.get("old_entries") or []
    if not isinstance(preserve_state, list):
        raise ValueError("云端已有图片预览状态无效，请重新预览")
    if replace:
        if preserve_state:
            raise ValueError("封面覆盖预览状态无效，请重新预览")
    else:
        if len(preserve_state) != len(old_entries_state):
            raise ValueError("云端已有图片预览状态无效，请重新预览")
        for saved in preserve_state:
            if (not isinstance(saved, dict) or not str(saved.get("imageUrl") or "").strip()
                    or not isinstance(saved.get("attachment"), dict)
                    or not str(saved.get("upload_name") or "").strip()):
                raise ValueError("云端已有图片预览状态无效，请重新预览")
    client = client_factory() if client_factory else _client_from_cookie(spec["doc_key"], spec["tab_id"])
    dispatch.check_connection(client, connection)
    if (client.doc_key, client.tab_id) != (checked.doc, checked.tab):
        raise ValueError("图片写入目标已变化，请重新预览")
    fields = client.get_fields()
    image_field = _field(fields, spec["field"], doc_key, tab_id)
    title_field = _field(fields, spec["title"], doc_key, tab_id)
    date_field = _field(fields, spec["date"], doc_key, tab_id)
    platform_field = _field(fields, str(spec.get("platform") or "发布平台"),
                            doc_key, tab_id)
    if int(image_field.get("fieldType") or 0) != 5:
        raise ValueError("回填目标不是图片列")
    field_title = str(image_field.get("fieldTitle"))
    title_title = str(title_field.get("fieldTitle"))
    date_title = str(date_field.get("fieldTitle"))
    platform_title = str(platform_field.get("fieldTitle"))
    if (field_title != state.get("field_title")
            or title_title != state.get("title_field")
            or date_title != state.get("date_field")
            or platform_title != state.get("platform_field")):
        raise ValueError("腾讯文档列已发生变化，请重新预览")
    preserve_images = []
    preserve_bytes = 0
    total_uploads = len(preserve_state) + len(selected_images)
    try:
        for index, saved in enumerate(preserve_state):
            _emit_progress(
                progress, phase="precheck", step=2, steps=5, done=0,
                total=total_uploads,
                message=(f"步骤 2/5 · 正在复核云端已有图片 {index + 1}/"
                         f"{len(preserve_state)}…"))
            image = _preserve_image_from_url(
                str(saved.get("title") or f"preserved_{index + 1}"),
                index, str(saved.get("imageUrl") or ""))
            if (dispatch.attachment(image) != saved.get("attachment")
                    or image.upload_name != saved.get("upload_name")):
                raise ValueError(f"云端已有第 {index + 1} 张图片在预览后发生变化，请重新预览")
            preserve_bytes += image.size
            if preserve_bytes > MAX_PRESERVE_BYTES:
                raise ValueError("云端已有图片总大小超过 32 MiB 保留限额")
            preserve_images.append(image)
    except (ValueError, ImportErrorDetail) as exc:
        raise ValueError(f"读取云端已有图片失败，无法保证保留原图：{exc}") from None
    current_basis = _missing_append_basis(
        fields, state["record_id"], field_title,
        old_entries_state, state.get("old_titles") or [],
        selected_images, state["local_total"], preserve_state, mode=mode)
    checked.check(current_basis)
    _emit_progress(
        progress, phase="precheck_ready", step=2, steps=5, done=0,
        total=total_uploads,
        message=f"步骤 2/5 · 写前核对通过，准备上传 {total_uploads} 张图片…")
    attempted = False
    update_started = False
    stage = "上传图片"
    appended_ids: list[str] = []
    preserved_ids: list[str] = []
    uploaded_count = 0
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
            sync_refresh.invalidate(f"{label}即将提交")
            if sync_refresh.is_fresh(doc_key, tab_id, allow_live=True)[0]:
                raise ValueError(f"未能作废刷新凭证，已停止{label}")
            attempted = True
            for index, image in enumerate(preserve_images, 1):
                if cancel and cancel():
                    raise InterruptedError(f"{label}已取消")
                stage = f"上传云端已有图片（第 {index}/{len(preserve_images)} 张：{image.upload_name}）"
                _emit_progress(
                    progress, phase="uploading", step=3, steps=5,
                    done=uploaded_count, total=total_uploads,
                    message=(f"步骤 3/5 · 正在上传第 {uploaded_count + 1}/"
                             f"{total_uploads} 张：{image.upload_name}"))
                image.read_verified()
                with dispatch.sending(client, permit, current_basis,
                                      dispatch.attachment(image), image=True):
                    image_id = client.upload_image(image)
                if not isinstance(image_id, str) or not image_id.strip():
                    raise ImportErrorDetail("云端已有图片重传回执为空")
                image_id = image_id.strip()
                if image_id in preserved_ids or image_id in appended_ids:
                    raise ImportErrorDetail("云端已有图片重传回执重复")
                preserved_ids.append(image_id)
                uploaded_count += 1
                _emit_progress(
                    progress, phase="uploaded", step=3, steps=5,
                    done=uploaded_count, total=total_uploads,
                    message=(f"步骤 3/5 · 已上传 {uploaded_count}/"
                             f"{total_uploads} 张：{image.upload_name}"))
            for index, image in enumerate(selected_images, 1):
                if cancel and cancel():
                    raise InterruptedError(f"{label}已取消")
                upload_stage_name = "上传替换图片" if replace else "上传缺少图片"
                stage = f"{upload_stage_name}（第 {index}/{len(selected_images)} 张：{image.upload_name}）"
                _emit_progress(
                    progress, phase="uploading", step=3, steps=5,
                    done=uploaded_count, total=total_uploads,
                    message=(f"步骤 3/5 · 正在上传第 {uploaded_count + 1}/"
                             f"{total_uploads} 张：{image.upload_name}"))
                image.read_verified()
                with dispatch.sending(client, permit, current_basis,
                                      dispatch.attachment(image), image=True):
                    image_id = client.upload_image(image)
                if (not isinstance(image_id, str) or not image_id.strip()
                        or any(entry.get("imageID") == image_id
                               for entry in old_entries_state)
                        or image_id in preserved_ids
                        or image_id in appended_ids):
                    raise ImportErrorDetail("新增图片上传回执无效或重复")
                appended_ids.append(image_id.strip())
                uploaded_count += 1
                _emit_progress(
                    progress, phase="uploaded", step=3, steps=5,
                    done=uploaded_count, total=total_uploads,
                    message=(f"步骤 3/5 · 已上传 {uploaded_count}/"
                             f"{total_uploads} 张：{image.upload_name}"))
            stage = "读取云端最新图片列表"
            _emit_progress(
                progress, phase="write_check", step=4, steps=5,
                done=uploaded_count, total=total_uploads,
                message=(f"步骤 4/5 · 已上传 {uploaded_count}/{total_uploads} 张，"
                         "正在写入前读取云端最新图片列表…"))
            latest = client.get_records()
            if cancel and cancel():
                raise InterruptedError(f"{label}已取消")
            stage = "核对云端旧图与写前状态"
            latest_entries, latest_titles = _live_missing_state(
                latest, state, title_title, date_title, field_title, platform_title)
            latest_basis = _missing_append_basis(
                fields, state["record_id"], field_title,
                latest_entries, latest_titles, selected_images, state["local_total"],
                preserve_state, mode=mode)
            permit.check(latest_basis)
            new_entries = ([{"imageID": image_id} for image_id in preserved_ids]
                           + [{"imageID": image_id} for image_id in appended_ids])
            payload = dispatch.row_update(
                state["record_id"], {field_title: new_entries})
            stage = "写入云端封面图字段"
            data_protection.validate_write(
                spec["doc_key"], spec["tab_id"], payload, fields=fields)
            _emit_progress(
                progress, phase="writing", step=4, steps=5,
                done=uploaded_count, total=total_uploads,
                message=(f"步骤 4/5 · 已上传 {uploaded_count}/{total_uploads} 张，"
                         f"正在{'覆盖' if replace else '写入'}腾讯文档「{field_title}」…"))
            with dispatch.sending(client, permit, latest_basis, payload):
                update_started = True
                if replace:
                    client.replace_image_field(state["record_id"], field_title, new_entries)
                else:
                    client.update_image_field(state["record_id"], field_title, new_entries)
            stage = "写后读回核对"
            _emit_progress(
                progress, phase="readback", step=5, steps=5,
                done=uploaded_count, total=total_uploads,
                message=(f"步骤 5/5 · 已上传 {uploaded_count}/{total_uploads} 张，"
                         "正在读回核对云端最新封面图…"))
            saved = client.get_records()
            saved_record = changes.unique(saved, state["record_id"])
            saved_values = saved_record.get("values") or {}
            saved_entries = pending._image_write_entries(saved_values, field_title)
            saved_titles = pending._image_titles(saved_values, field_title)
            expected_titles = ([image.upload_name for image in preserve_images]
                               + [image.upload_name for image in selected_images])
            # 腾讯文档写入后会把上传接口的临时 imageID 换成云端永久图片 id，
            # 读回不能直接比较两套 ID；按数量、标题顺序和唯一非空 id 核对。
            if len(saved_entries) != len(expected_titles) or saved_titles != expected_titles:
                raise UnknownWriteResult(
                    f"读回图片数量或标题顺序与预期不一致（预期 {len(expected_titles)} 张，"
                    f"云端读回 {len(saved_entries)} 张）")
            if replace:
                old_ids = {str(entry.get("imageID") or "").strip()
                           for entry in old_entries_state if entry.get("imageID")}
                saved_ids = {str(entry.get("imageID") or "").strip()
                             for entry in saved_entries if entry.get("imageID")}
                if len(saved_ids) != len(saved_entries) or old_ids & saved_ids:
                    raise UnknownWriteResult("读回仍包含覆盖前的旧图片或图片 ID 异常，未能确认覆盖结果")
    except InterruptedError:
        raise
    except dispatch.ProtectionError as exc:
        if attempted:
            exc.receipt = {"updated": 0, "record_ids": [],
                           "unknown_record_outcome": False}
        raise
    except Exception as exc:
        if attempted:
            detail = str(exc).strip() or exc.__class__.__name__
            if update_started:
                wrapped = UnknownWriteResult(
                    f"{label}未能确认（{stage}）：{detail}；已停止且不会自动重试，请人工核对")
            else:
                wrapped = ImportErrorDetail(
                    f"{label}未写入（{stage}）：{detail}；云端该行图片未改动，未自动重试")
            wrapped.receipt = {"updated": 0, "record_ids": [],
                               "unknown_record_outcome": isinstance(wrapped, UnknownWriteResult)}
            raise wrapped from None
        raise
    sync_refresh.invalidate(f"{label}已完成，需重新刷新后再写")
    _emit_progress(
        progress, phase="done", step=5, steps=5, done=uploaded_count,
        total=total_uploads,
        message=("全部完成 · 已覆盖 "
                 if replace else "全部完成 · 已上传 ")
                + f"{uploaded_count}/{total_uploads} 张并读回校验通过")
    item = {
        "video": state["video"], "title": state["title"], "date": state["date"],
        "record_id": state["record_id"], "field": field_title,
        "status": "updated",
        "reason": ("已覆盖为本地图片并读回核对" if replace else "已追加缺少图片并读回核对"),
        "mode": mode,
        "existing_images": len(old_entries_state),
        "appended_images": 0 if replace else len(appended_ids),
        "replaced_images": len(old_entries_state) if replace else 0,
        "total_images": len(saved_entries),
        "missing_files": [] if replace else [
            saved.get("relative") for saved in (state.get("selected") or [])],
        "replacement_files": ([saved.get("relative") for saved in (state.get("selected") or [])]
                              if replace else []),
    }
    if replace:
        return {
            "doc_name": DOC_NAME, "tab_name": spec["tab_name"],
            "doc_key": spec["doc_key"], "tab_id": spec["tab_id"],
            "field": field_title, "updated": 1, "skipped": 0, "failed": 0,
            "record_ids": [state["record_id"]], "items": [item], "mode": "replace",
            "appended_count": 0, "replaced_count": len(old_entries_state),
            "uploaded_count": uploaded_count, "total_images": len(saved_entries),
            "appended_files": [],
            "replacement_files": [image.upload_name for image in selected_images],
            "summary": f"已覆盖为本地 {len(saved_entries)} 张图片并读回核对",
        }
    return {
        "doc_name": DOC_NAME, "tab_name": spec["tab_name"],
        "doc_key": spec["doc_key"], "tab_id": spec["tab_id"],
        "field": field_title, "updated": 1, "skipped": 0, "failed": 0,
        "record_ids": [state["record_id"]], "items": [item], "mode": "append",
        "appended_count": len(appended_ids), "replaced_count": 0,
        "total_images": len(saved_entries),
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
