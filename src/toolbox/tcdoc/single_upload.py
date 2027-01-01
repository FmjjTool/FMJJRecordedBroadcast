"""采集结果与资产作品直传、字段确认及独立校对兼容入口。"""

from __future__ import annotations

import re
import threading
import time
from copy import deepcopy
import unicodedata
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit


from toolbox.output_privacy import clean_text, public_payload
from toolbox.tcdoc import bridge, data_protection, field_maps, protection_rules, table_scope
from toolbox.tcdoc.proofreading import business, candidates, matching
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
_EDITABLE = (
    ("作品标题", "text", {1}), ("作品内容", "multiline", {1}),
    ("发布时间", "datetime", {1, 4}), ("发布账号", "choice", {1, 9, 17}),
    ("动态类型", "choice", {1, 9, 17}), ("发布位置", "choice", {1, 9, 17}),
)
_INPUT_URL = re.compile(r"(?:https?:)?//[^\s<>\"'\[\]()]+", re.IGNORECASE)
_INPUT_URL_START = re.compile(r"(?:https?:)?//", re.IGNORECASE)
_HIDDEN_INPUT = "[已隐藏敏感信息]"


def _input_inspection(value):
    """只建立识别视图，不修改用户准备上传的正文。"""
    return unicodedata.normalize("NFKC", "".join(
        char for char in value if char in "\n\r\t" or (
            unicodedata.category(char) not in {"Cc", "Cf"}
            and ord(char) != 0x034F and not 0xFE00 <= ord(char) <= 0xFE0F
            and not 0xE0100 <= ord(char) <= 0xE01EF)))


def _check_input_privacy(value):
    # clean_text 的 URL 参数裁剪是输出策略，不能据此丢弃公开正文。
    # 凭据形态和已登记秘密仍沿用其检测，URL 再单独检查认证部分。
    inspection = _input_inspection(value)
    if any(clean_text(text) == _HIDDEN_INPUT for text in (value, inspection)):
        raise ImportErrorDetail("字段内容格式、长度或敏感信息检查未通过")
    for match in _INPUT_URL.finditer(inspection):
        url = match.group()
        for _attempt in range(5):
            try:
                # 查询值中也可能嵌套 URL，逐个检查，不能让外层公开链接遮住认证部分。
                for index, start in enumerate(_INPUT_URL_START.finditer(url)):
                    if index >= 512:
                        raise ValueError
                    nested = _INPUT_URL.match(url, start.start())
                    if nested is None:
                        continue
                    parts = urlsplit(nested.group())
                    if (parts.scheme.lower() not in {"", "http", "https"}
                            or not parts.hostname or parts.username is not None
                            or parts.password is not None):
                        raise ValueError
                    parts.port  # 验证端口格式；不发起连接。
                    for section in (parts.query, parts.fragment.split("?")[-1]):
                        for key, _value in parse_qsl(section.replace(";", "&"),
                                                    keep_blank_values=True, max_num_fields=256):
                            key = _input_inspection(key)
                            if key not in public_payload({key: ""}):
                                raise ValueError
                decoded = _input_inspection(unquote(url, errors="strict"))
                if clean_text(decoded) == _HIDDEN_INPUT:
                    raise ValueError
            except (ValueError, UnicodeError):
                raise ImportErrorDetail(
                    "字段内容格式、长度或敏感信息检查未通过") from None
            if decoded == url:
                break
            url = decoded
        else:
            raise ImportErrorDetail("字段中的链接编码层数过多，请使用公开链接")


def entries_from_collected(items) -> list[dict]:
    """把已选采集 DTO 转为上传候选，不读取原始响应、下载文件或寻找图片。"""
    if not isinstance(items, (list, tuple)) or not 1 <= len(items) <= MAX_SELECTION:
        raise ImportErrorDetail(f"请一次选择 1 至 {MAX_SELECTION} 条作品核验")
    names = ("title", "description", "author", "publish_time", "platform",
             "video_id", "video_url", "raw_url", "cover_url", "kind")
    entries = []
    for item in items:
        row = {}
        for name in names:
            value = getattr(item, name, "")
            if type(value) is not str or len(value) > 100000:
                raise ImportErrorDetail("所选采集记录的字段格式或长度无效")
            row[name] = value
        duration = getattr(item, "duration", 0)
        if type(duration) not in (int, float) or not 0 <= duration <= 1000000000:
            raise ImportErrorDetail("所选采集记录的作品时长无效")
        row["duration"] = duration
        row["media_files"] = []
        entries.append(row)
    return entries


def _item_from_entry(entry: dict) -> dict:
    """资产管理条目 → bridge 的本地条目结构（供 _row_from_group 生成表格行）。"""
    platform = str(entry.get("platform") or "")
    video_id = str(entry.get("video_id") or "")
    url = str(entry.get("video_url") or "")
    if entry.get("kind") in {"video", "dynamic", "image", "note"}:
        kind = entry["kind"]
    elif platform == "bilibili":
        kind = "dynamic" if (video_id.startswith("dyn_") or "t.bilibili.com" in url) else "video"
    elif platform == "weibo":
        kind = "dynamic"
    elif entry.get("duration") or "[视频]" in str(entry.get("file_path") or ""):
        # 小红书视频条目的 duration 常为 0，文件名中的 [视频] 是可靠标记；
        # 只看 duration 会把它误判为图文。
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


def _looks_like_video(path: Path) -> bool:
    """识别扩展名写成 .jpg 的视频容器（小红书等平台下载常见缓存错位）。"""
    try:
        with path.open("rb") as handle:
            head = handle.read(16)
    except OSError:
        return False
    return ((len(head) >= 8 and head[4:8] == b"ftyp")
            or (head[:4] == b"RIFF" and head[8:12] == b"AVI ")
            or head[:4] == b"\x1a\x45\xdf\xa3")


def _selected_images(paths) -> list[Path]:
    picked, seen = [], set()
    candidates = 0
    for value in paths:
        path = _local_media_path(value)
        if path.suffix.lower() not in IMAGE_SUFFIXES or not path.is_file():
            raise ImportErrorDetail("本地图片缺失或格式无效，请重新获取资源后重试")
        candidates += 1
        if _looks_like_video(path):
            continue  # 视频文件误混进图片清单时跳过，不能当图片上传
        if path not in seen:
            seen.add(path)
            picked.append(path)
            if len(picked) > MAX_IMAGES:
                raise ImportErrorDetail(f"单条作品最多上传 {MAX_IMAGES} 张图片，请先减少图片数量")
    if candidates and not picked:
        raise ImportErrorDetail("本地图片缺失或格式无效，请重新获取资源后重试")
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
            if media["type"] != "image":
                continue
            raw = media.get("path")
            try:
                path = _local_media_path(raw)
            except ImportErrorDetail:
                paths.append(raw)
                continue
            # 重下后缓存可能仍记着旧的 .jpg；同 stem 已有视频文件时按视频处理跳过。
            if not path.is_file() and any(
                    path.with_suffix(ext).is_file() for ext in (".mp4", ".mov", ".webm")):
                continue
            paths.append(raw)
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
    if kind == "video" and platform != "weibo":
        # 视频条目不能被同平台历史「图文」投票带偏；云端选项就是「视频投稿」。
        row["动态类型"] = "视频投稿"
    elif not row.get("动态类型"):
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


_canonical_link = matching.canonical_link
_link_key = matching.link_key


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


def _cloud_links(fields, rows):
    try:
        names = matching.columns("posts", OFFICIAL_DOC, OFFICIAL_POSTS_TAB, fields, direct=True)
        return matching.index("posts", names, rows, explain=True, fields=fields)
    except ValueError as exc:
        raise ImportErrorDetail(str(exc)) from None


def _client():
    validate_target(OFFICIAL_DOC, OFFICIAL_POSTS_TAB)
    client = LocalImportClient(ManagedAuth(_read_cookie), OFFICIAL_DOC, OFFICIAL_POSTS_TAB)
    client.connect()
    return client


class UploadReview:
    """把预览范围固定到本次操作，只能提交已核验的新增项一次。"""

    def __init__(self, *, single, cancel):
        self.rows = []
        self.new_options = {}
        self.bypass = False
        self._single = single
        self._cancel = cancel
        self._records = []
        self._keys = {}
        self._columns = []
        self._record_row_indexes = []
        self._fields = None
        self._live_checked = False
        self._plan = None
        self._client = self._cloud = None
        self._attachments = {}
        self._selection = table_scope.selection_revision(OFFICIAL_DOC)
        self._expires = time.monotonic() + business.PLAN_TTL
        self._when = datetime.now(bridge.BEIJING_TZ)
        self._mapping = field_maps.signature(OFFICIAL_DOC, OFFICIAL_POSTS_TAB)
        self._submitted = threading.Lock()
        self._state_lock = threading.RLock()

    @property
    def plan_name(self):
        return (self._plan or {}).get('name') or '官方动态内置规则'

    @property
    def remark(self):
        return bridge.auto_remark(self._when)

    def rule_plan(self):
        if self._plan != candidates.rules(OFFICIAL_DOC, OFFICIAL_POSTS_TAB, 'direct'):
            raise ImportErrorDetail('关联的上传方案已变化，请重新核验')
        return deepcopy(self._plan)

    @property
    def count(self):
        return len(self._records)

    def _check_editable(self):
        validate_target(OFFICIAL_DOC, OFFICIAL_POSTS_TAB)
        self.check_cancelled()
        if self._submitted.locked():
            raise ImportErrorDetail("本次核验已提交，请重新核对云端记录")
        if (time.monotonic() >= self._expires
                or table_scope.selection_revision(OFFICIAL_DOC) != self._selection
                or field_maps.signature(OFFICIAL_DOC, OFFICIAL_POSTS_TAB) != self._mapping):
            raise ImportErrorDetail('校对已过期、字段映射或子表勾选已变化，请重新核验')

    def _record_at(self, row_index):
        self._check_editable()
        if type(row_index) is not int or row_index not in self._record_row_indexes:
            raise ImportErrorDetail("请选择本次待上传作品")
        position = self._record_row_indexes.index(row_index)
        record = self._records[position]
        if (record.get("_existing") or record.get("key") != list(self._keys)[position]
                or record.get("columns") != self._columns[position]):
            raise ImportErrorDetail("上传范围已变化，请重新核验")
        return position, record

    def _edit_specs(self):
        if not isinstance(self._fields, list):
            raise ImportErrorDetail("缺少本次核验的目标字段，请重新核验")
        protected = {field_maps.target(OFFICIAL_DOC, OFFICIAL_POSTS_TAB, name)
                     for name in (*_LINKS, "发布平台", "封面图", "评论区图片", "作品时长")}
        specs = []
        for internal, kind, allowed in _EDITABLE:
            title = field_maps.target(OFFICIAL_DOC, OFFICIAL_POSTS_TAB, internal)
            hits = [field for field in self._fields if field.get("fieldTitle") == title]
            if not title or title in protected or len(hits) != 1:
                continue
            field = hits[0]
            if type(field.get("fieldType")) is not int or field["fieldType"] not in allowed:
                continue
            options = [option["text"] for option in pending.field_options(field)
                       if type(option.get("text")) is str and option.get("id")]
            specs.append((internal, title, kind if field["fieldType"] != 1 else
                          ("text" if kind == "choice" else kind), list(dict.fromkeys(options))))
        _value, _kind, remark_title = pending._remark_plan({}, self._fields, {},
                                                        OFFICIAL_DOC, OFFICIAL_POSTS_TAB)
        if remark_title and remark_title not in protected:
            specs.append((bridge.REMARK_ALIASES[0], remark_title, "multiline", []))
        titles = [spec[1] for spec in specs]
        return [spec for spec in specs if titles.count(spec[1]) == 1]

    @staticmethod
    def _edit_value(value, kind):
        if (type(value) is not str or len(value) > 100000
                or any(ord(char) < 32 and char not in "\n\r\t" for char in value)):
            raise ImportErrorDetail("字段内容格式、长度或敏感信息检查未通过")
        _check_input_privacy(value)
        if kind in {"choice", "datetime"} and any(char in value for char in "\n\r\t"):
            raise ImportErrorDetail("选项和发布时间必须填写单行内容")
        if kind == "datetime" and value.strip():
            try:
                parsed = datetime.fromisoformat(value.strip())
                if parsed.tzinfo is not None:
                    parsed = parsed.astimezone(bridge.BEIJING_TZ)
                return parsed.strftime("%Y-%m-%d %H:%M:%S")
            except (ValueError, OverflowError):
                raise ImportErrorDetail("发布时间无法识别，请填写有效日期和时间") from None
        return value.strip() if kind in {"choice", "datetime"} else value

    def editable_fields(self, row_index) -> list[dict]:
        """返回本条可改的最终字段；平台、链接、作品身份和媒体始终只读。"""
        with self._state_lock:
            _position, record = self._record_at(row_index)
            result = []
            for internal, title, kind, options in self._edit_specs():
                value = record["columns"].get(internal, "")
                if kind == "datetime":
                    try:
                        value = self._edit_value(value, kind)
                    except ImportErrorDetail:
                        value = ""
                else:
                    value = self._edit_value(value, kind)
                result.append({"name": title, "label": title, "kind": kind,
                               "value": value, "choices": options,
                               "source": self.rows[row_index].get('source', {}).get(internal, ''),
                               "suffix": self.remark if internal in bridge.REMARK_ALIASES else ''})
            return result

    def _validate_record(self, record, *, allow_incomplete=False):
        columns = dict(record["columns"])
        published = self._edit_value(record["columns"].get("发布时间", ""), "datetime")
        if not published and not allow_incomplete:
            raise ImportErrorDetail("请补齐作品的发布时间")
        for internal, title, kind, _choices in self._edit_specs():
            value = self._edit_value(record["columns"].get(internal, ""), kind)
            if not value.strip():
                if allow_incomplete:
                    # 只给已验证可编辑的空字段建立计划校验候选，真实草稿保持空。
                    # 此候选不进入新增选项计算、用户批准或实际写入。
                    columns[internal] = ("2000-01-01 00:00:00" if kind == "datetime" else "待")
                elif kind == "choice":
                    raise ImportErrorDetail(f"请补齐作品的{title}")
        candidate = {**record, "columns": columns}
        values, _kinds, _skipped = pending.make_plan(
            candidate, self._fields, allow_new_options=True,
            doc_key=OFFICIAL_DOC, tab_id=OFFICIAL_POSTS_TAB)
        if candidate.get("_proofread_overrides"):
            values, _kinds, _skipped = candidates.merge_values(
                values, _kinds, _skipped, candidate["_proofread_overrides"], self._fields)
        # 预览尚未上传图片，没有云端 imageID；只延后图片必填项，
        # 其余新增必填、类型、长度及敏感字段均使用当前防护规则校验。
        rules = dict(data_protection.describe()["rules"])
        images = {field.get("fieldTitle") for field in self._fields
                  if field.get("fieldType") == 5}
        rules["required_official"] = [title for title in rules["required_official"]
                                       if title not in images]
        protection_rules.validate_payload(
            OFFICIAL_DOC, OFFICIAL_POSTS_TAB,
            {"addRecords": {"records": [{"values": values}]}},
            fields=self._fields, rules=rules)

    def _options_for(self, records):
        options = pending.new_choice_options(records, self._fields,
                                             OFFICIAL_DOC, OFFICIAL_POSTS_TAB)
        by_title = {f.get("fieldTitle"): f for f in self._fields if f.get("fieldTitle")}
        raw_targets = {column for column, source in field_maps.mapping(
            OFFICIAL_DOC, OFFICIAL_POSTS_TAB).items()
            if isinstance(source, str) and source.startswith("@")}
        override_options = {}
        for record in records:
            for title, encoded in (record.get("_proofread_overrides") or {}).items():
                field = by_title.get(title)
                if (field is None or field.get("fieldType") not in (9, 17)
                        or not isinstance(encoded, list)):
                    continue
                for value in encoded:
                    if (isinstance(value, dict) and not value.get("id")
                            and isinstance(value.get("text"), str) and value["text"]):
                        bucket = override_options.setdefault(title, [])
                        if value["text"] not in bucket:
                            bucket.append(value["text"])
        if (any(title not in pending.CHOICE_COLUMNS
                or field_maps.target(OFFICIAL_DOC, OFFICIAL_POSTS_TAB, title) != title
                for title in options)
                or any(title not in pending.CHOICE_COLUMNS or title not in raw_targets
                       for title in override_options)):
            raise ImportErrorDetail("新增选项不在官方动态允许的四列中，请检查字段映射")
        for title, values in override_options.items():
            bucket = options.setdefault(title, [])
            for value in values:
                if value not in bucket:
                    bucket.append(value)
        if any(self._edit_value(name, "choice") != name or len(name.splitlines()) != 1
               for names in options.values() for name in names):
            raise ImportErrorDetail("新增选项不在官方动态允许的四列中，请检查字段映射")
        return options

    def edit_fields(self, row_index, values: dict) -> None:
        """原子更新本条允许字段；直接调用同样校验范围、映射、内容与写入计划。"""
        with self._state_lock:
            position, record = self._record_at(row_index)
            if type(values) is not dict or len(values) > 8:
                raise ImportErrorDetail("请只修改本条允许的字段")
            specs = {title: (internal, kind) for internal, title, kind, _options
                     in self._edit_specs()}
            if any(type(name) is not str or name not in specs for name in values):
                raise ImportErrorDetail("本次只能修改显示的内容字段，作品身份和媒体保持不变")
            columns = dict(record["columns"])
            for name, value in values.items():
                internal, kind = specs[name]
                columns[internal] = self._edit_value(value, kind)
            candidate = {**record, "columns": columns}
            self._validate_record(candidate, allow_incomplete=True)
            records = list(self._records)
            records[position] = candidate
            options = self._options_for(records)
            self._records[position] = candidate
            self._columns[position] = columns.copy()
            self.new_options = options
            self.rows[row_index]["title"] = clean_text(columns.get("作品标题", ""))
            self.rows[row_index]["detail"] = ("待补齐发布时间；" if not columns.get("发布时间", "").strip()
                                                else "") + (
                f"图片 {len(candidate.get('_images') or [])} 张，评论区图片 "
                f"{len(candidate.get('_comment_images') or [])} 张")

    def row_error(self, row_index) -> str:
        """返回本条尚不能提交的原因，不触发网络或修改候选。"""
        with self._state_lock:
            try:
                _position, record = self._record_at(row_index)
                self._validate_record(record)
            except (ImportErrorDetail, ValueError) as exc:
                return str(exc)
            return ""

    def new_options_for_selection(self, row_indexes) -> dict:
        with self._state_lock:
            self._check_editable()
            if not isinstance(row_indexes, (list, tuple, set)) or len(row_indexes) > MAX_SELECTION:
                raise ImportErrorDetail("请选择本次待上传作品")
            picked = []
            for row_index in row_indexes:
                _position, record = self._record_at(row_index)
                picked.append(record)
            return self._options_for(picked)

    def set_selection(self, row_indexes) -> None:
        """只保留用户勾选的待上传行；必须至少保留一条。"""
        with self._state_lock:
            options = self.new_options_for_selection(row_indexes)
            selected = set(row_indexes)
            pairs = [(record, column, row_index)
                     for record, column, row_index in zip(
                         self._records, self._columns, self._record_row_indexes)
                     if row_index in selected]
            if not pairs:
                raise ValueError("请至少勾选一条待上传作品")
            self._records = [record for record, _column, _row_index in pairs]
            self._columns = [column for _record, column, _row_index in pairs]
            self._record_row_indexes = [row_index for _record, _column, row_index in pairs]
            self._keys = {record["key"]: self._keys[record["key"]] for record in self._records}
            self.new_options = options

    def check_cancelled(self):
        if self._cancel is not None and self._cancel():
            raise ImportErrorDetail("已停止，未继续处理后续作品")

    def _attachment_state(self, record):
        return [(key, business._image_origin(i.path, self._cancel, root=i.media_root), i.upload_name, i.digest)
                for key in ('_images', '_comment_images') for i in record.get(key, ())]

    def checked_snapshot(self, client, records):
        validate_target(client.doc_key, client.tab_id)
        if (not self._live_checked or self._client is not client or records is not self._records
                or (client.doc_key, client.tab_id) != (OFFICIAL_DOC, OFFICIAL_POSTS_TAB)
                or not self._submitted.locked() or time.monotonic() >= self._expires
                or table_scope.selection_revision(OFFICIAL_DOC) != self._selection
                or field_maps.signature(OFFICIAL_DOC, OFFICIAL_POSTS_TAB) != self._mapping
                or [r['key'] for r in records] != list(self._keys)
                or [r['columns'] for r in records] != self._columns
                or any(self._attachment_state(r) != self._attachments.get(r['key']) for r in records)):
            raise ImportErrorDetail('本次核验范围、字段或附件已变化，请重新核对后上传')
        self.check_cancelled()
        self.rule_plan()
        return self._fields, self._cloud

    def submit(self, *, confirmed, allow_new_options=False, emit=lambda _event: None):
        with self._state_lock:
            self._check_editable()
            if confirmed is not True or not self.count:
                raise ImportErrorDetail("请先核验并确认要新增的作品")
            for row_index in self._record_row_indexes:
                _position, record = self._record_at(row_index)
                self._validate_record(record)
            options = self._options_for(self._records)
            if options != self.new_options:
                raise ImportErrorDetail("本批新增下拉选项已变化，请重新核验")
            if options and allow_new_options is not True:
                raise ImportErrorDetail("请先确认本次需要新增的下拉选项")
            if not self._submitted.acquire(blocking=False):
                raise ImportErrorDetail("本次核验已提交，请重新核对云端记录")
        payload, preview = pending.prepare_upload(
            {'doc_key': OFFICIAL_DOC, 'tab_id': OFFICIAL_POSTS_TAB, 'tab_name': '官方动态'},
            self._records, profile='posts', origin='direct', client=self._client,
            emit=emit, direct_review=self, cancel=self._cancel,
            source='作品直传' if self._single else '作品批量直传')
        receipt = pending.run_proofread(
            payload, preview, [a['source_id'] for a in preview['actions']],
            client=self._client, emit=emit, approved_options=self.new_options, cancel=self._cancel)
        receipt['bypass'] = self.bypass
        return receipt


def review_entries(entries, *, check_only=False, single=False, cancel=None,
                   emit=lambda _event: None) -> UploadReview:
    """点击时实时读取目标表字段与记录做对比；上传只在同一批实时核验结果上提交。"""
    if (not isinstance(entries, list) or not 1 <= len(entries) <= MAX_SELECTION
            or not all(isinstance(item, dict) for item in entries) or (single and len(entries) != 1)):
        raise ImportErrorDetail(f"请一次选择 1 至 {MAX_SELECTION} 条作品核验")
    review = UploadReview(single=single, cancel=cancel)
    review.check_cancelled()
    target = OFFICIAL_DOC, OFFICIAL_POSTS_TAB
    emit({"phase": "checking"})
    client = _client()
    review.check_cancelled()
    fields = client.get_fields()
    review._fields = fields
    review.check_cancelled()
    records = client.get_records()
    review.check_cancelled()
    cloud, reasons = _cloud_links(fields, records)
    review.check_cancelled()
    review._client, review._cloud = client, records
    review._live_checked = True
    index = bridge._index_of(records, *target)
    seen = {}
    todo = []
    for number, entry in enumerate(entries, 1):
        review.check_cancelled()
        result = {"title": clean_text(str(entry.get("title") or "无标题")),
                  "platform": clean_text(str(entry.get("platform") or "")), "key": "", "detail": ""}
        review.rows.append(result)
        try:
            row, keys = _entry_row(entry, index)
        except (ImportErrorDetail, ValueError, TypeError):
            result.update(status="无法核验",
                          detail="请核对平台、原帖链接或作品 ID（发布者名称不参与核验）")
            continue
        result["key"] = clean_text(keys[0])
        matches = {rid for key in keys for rid in cloud.get(key, ())}
        previous = next((seen[key] for key in keys if key in seen), None)
        if matches:
            reason = '、'.join(dict.fromkeys(reasons[key] for key in keys if key in cloud))
            result.update(status='已上传', detail=f'按{reason}匹配 {len(matches)} 条' if len(matches) == 1
                          else f'按{reason}匹配多条，请人工核对')
        elif previous:
            result.update(status="本批重复", detail=f"与第 {previous} 条相同")
        else:
            result.update(status="未查到")
            if not check_only:
                todo.append((entry, row, keys, result, len(review.rows) - 1))
        for key in keys:
            seen.setdefault(key, number)
    if not todo:
        return review
    data_protection.validate_batch_count(len(todo))
    rule_target = {'doc_key': OFFICIAL_DOC, 'tab_id': OFFICIAL_POSTS_TAB, 'tab_name': '官方动态'}
    planned = []
    for number, (entry, row, keys, result, row_index) in enumerate(todo, 1):
        review.check_cancelled()
        emit({"phase": "preparing", "current": number, "total": len(todo)})
        # 原始日期先过内容防护，避免桥接归一化或下方待补齐路径隐藏不安全内容。
        review._edit_value(entry.get("publish_time") or "", "choice")
        try:
            record = _with_media(entry, row, keys[0])
        except ImportErrorDetail:
            result.update(status="无法上传", detail="请检查本地图片、格式和数量（最多 20 张）")
            continue
        planned.append((record, keys, result, row_index))
    if not planned:
        return review
    with field_maps.snapshot(*target) as pairs:
        mapped, review._plan, overrides = candidates.apply([item[0] for item in planned], rule_target,
                                                           business._fields(fields), 'posts', 'direct', pairs,
                                                           cancel=cancel)
    for record, override, (original, keys, result, row_index) in zip(mapped, overrides, planned):
        review.check_cancelled()
        if review._plan and review._plan['row_policy']['unmatched'] == 'skip':
            result.update(status='已跳过', detail='关联方案已选择跳过未匹配的作品')
            continue
        if override:
            record['_proofread_overrides'] = override
        record['_remark_time'] = review._when
        result['title'] = clean_text(record['columns'].get('作品标题', ''))
        result['source'] = {k: clean_text(v) for k, v in original['columns'].items()}
        initial_date = review._edit_value(record["columns"].get("发布时间", ""), "choice")
        if initial_date:
            try:
                parsed = datetime.fromisoformat(initial_date)
                if parsed.tzinfo is not None:
                    parsed.astimezone(bridge.BEIJING_TZ)
            except (ValueError, OverflowError):
                # 只处理来源候选的不可解析日期；用户编辑仍必须填写有效日期。
                record["columns"]["发布时间"] = ""
        missing_date = not record["columns"].get("发布时间", "").strip()
        review._validate_record(record, allow_incomplete=True)
        review.check_cancelled()
        pending.prepare_comment_images(record)
        review._attachments[record['key']] = review._attachment_state(record)
        review._records.append(record)
        review._columns.append(record["columns"].copy())
        review._record_row_indexes.append(row_index)
        review._keys[keys[0]] = keys
        result.update(status="待上传", detail=("待补齐发布时间；" if missing_date else "") +
                      f"图片 {len(record['_images'])} 张，评论区图片 "
                      f"{len(record.get('_comment_images') or [])} 张")
    review.check_cancelled()
    review.new_options = review._options_for(review._records)
    return review
