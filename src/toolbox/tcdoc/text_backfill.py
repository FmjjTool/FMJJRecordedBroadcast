"""官方动态已有行的文本字段回填规则与单条写入（Qt-free L4）。

字段归一统一复用校对层 post_fields（与「上传动态」同一套生成逻辑）：作品标题、
作品内容、发布账号、发布平台、动态类型、发布位置、发布时间、作品时长、
作品链接、动态链接(b站)。备注只允许手工输入，写入时保留云端原备注并另起一行
追加「自动推送程序更改YYYY-MM-DD HH:mm:ss」（北京时间，秒级）。
所有写入仍为单条 recordID、实时读取核对旧值与身份、写后读回逐字段校验。
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
import re
import unicodedata
from urllib.parse import urlsplit

from toolbox.tcdoc import backfill, bridge, field_maps
from toolbox.tcdoc.proofreading import matching, post_fields

DOC_KEY = "DRnd3bkhkQUR1aEJr"
TAB_ID = "ss_h2uh2s"
BEIJING_TZ = timezone(timedelta(hours=8))
AUTO_CHANGE_PREFIX = "自动推送程序更改"
MAX_MANUAL_REMARK = 1000
MAX_FIELD_TEXT = 20000
ALLOWED_WRITE_COLUMNS = frozenset({
    "作品标题", "作品内容", "发布账号", "发布时间", "发布平台", "动态类型",
    "发布位置", "作品时长", "作品链接", "动态链接(b站)", "备注信息", "备注",
})
CANONICAL_FIELDS = post_fields.CANONICAL_FIELDS
FIELD_LABELS = post_fields.FIELD_LABELS
TIME_MODES = ("exact", "date", "tolerance")
TIME_MODE_LABELS = {
    "exact": "完整时间",
    "date": "仅日期",
    "tolerance": "时间容差（±60 秒）",
}


class BackfillError(ValueError):
    """当前规则或云端实时核验不通过；不涉及已提交的云端写入。"""


@dataclass(frozen=True)
class FieldRule:
    fields: tuple[str, ...] = CANONICAL_FIELDS
    time_mode: str = "exact"

    def __post_init__(self):
        normalized = tuple(name for name in CANONICAL_FIELDS if name in self.fields)
        object.__setattr__(self, "fields", normalized)
        mode = self.time_mode if self.time_mode in TIME_MODES else "exact"
        object.__setattr__(self, "time_mode", mode)

    @property
    def selected(self) -> set[str]:
        return set(self.fields)

    def has(self, canonical: str) -> bool:
        return canonical in self.fields

    def toggle(self, canonical: str) -> "FieldRule":
        if canonical not in CANONICAL_FIELDS:
            return self
        names = [name for name in CANONICAL_FIELDS
                 if (name in self.fields) != (name == canonical)]
        return FieldRule(tuple(names), self.time_mode)

    def with_time_mode(self, time_mode: str) -> "FieldRule":
        return FieldRule(self.fields, time_mode)

    def next_time_mode(self) -> "FieldRule":
        index = TIME_MODES.index(self.time_mode) if self.time_mode in TIME_MODES else 0
        return self.with_time_mode(TIME_MODES[(index + 1) % len(TIME_MODES)])

    def signature(self, manual_remark: str = "") -> tuple:
        return (self.fields, self.time_mode, str(manual_remark or "").strip())


DEFAULT_RULE = FieldRule()


def rule_label(rule: FieldRule) -> str:
    names = "、".join(FIELD_LABELS[name] for name in rule.fields) or "未勾选字段"
    return f"{names}；发布时间={TIME_MODE_LABELS.get(rule.time_mode, rule.time_mode)}"


def normalize_text(value) -> str:
    """把云端单元格或本地字段转成可比较的纯文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.replace("\r\n", "\n").replace("\r", "\n")
    elif isinstance(value, list):
        if not value:
            return ""
        text_items = [item for item in value if isinstance(item, dict)]
        if text_items and len(text_items) == len(value) and all(
                item.get("type") == "text" and isinstance(item.get("text"), str)
                for item in text_items):
            text = "".join(item["text"] for item in text_items)
        else:
            parts = []
            for item in value:
                if isinstance(item, dict):
                    if isinstance(item.get("link"), str) and item["link"].strip():
                        parts.append(item["link"].strip())
                    elif isinstance(item.get("text"), str):
                        parts.append(item["text"])
                    elif isinstance(item.get("name"), str):
                        parts.append(item["name"])
                    elif item.get("id") is not None:
                        parts.append(str(item["id"]))
                else:
                    parts.append(normalize_text(item))
            text = "\n".join(part for part in parts if part)
    elif isinstance(value, dict):
        if isinstance(value.get("link"), str) and value["link"].strip():
            text = value["link"]
        elif isinstance(value.get("text"), str):
            text = value["text"]
        elif isinstance(value.get("name"), str):
            text = value["name"]
        else:
            text = str(value)
    else:
        text = str(value)
    text = text.replace("\u00a0", " ")
    lines = [line.rstrip() for line in text.split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def _fold(value) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", normalize_text(value))).strip()


def local_values(candidate, *, index: dict | None = None) -> "OrderedDict[str, str]":
    """按上传动态/校对层统一归一逻辑生成 10 个本地字段值。"""
    return post_fields.local_values_from_candidate(candidate, index=index)


def local_field_value(candidate, canonical: str, *,
                      values: dict | None = None) -> str:
    if canonical not in CANONICAL_FIELDS:
        return ""
    source = values if isinstance(values, dict) else local_values(candidate)
    return normalize_text(source.get(canonical, ""))


def target_field_title(platform: str, kind: str, canonical: str) -> str:
    column = post_fields.DEFAULT_COLUMNS.get(canonical, "")
    if not column:
        return ""
    return field_maps.target(DOC_KEY, TAB_ID, column) or column


def _cloud_field_text(values: dict, title: str) -> str:
    if not isinstance(values, dict) or not title:
        return ""
    return normalize_text(values.get(title))


def cloud_field_value(candidate, canonical: str, *, values: dict | None = None,
                      title: str | None = None) -> str:
    row = values if isinstance(values, dict) else (
        candidate.cloud_row if isinstance(candidate.cloud_row, dict) else {})
    if title is None:
        title = target_field_title(candidate.platform, candidate.kind, canonical)
    text = _cloud_field_text(row, title)
    default = post_fields.DEFAULT_COLUMNS.get(canonical, "")
    if not text and default and default != title:
        text = _cloud_field_text(row, default)
    return text


def local_link_valid(url: str) -> bool:
    text = str(url or "").strip()
    if not text or any(ord(ch) < 32 for ch in text) or "\\" in text:
        return False
    try:
        parts = urlsplit(text)
        if (parts.scheme.casefold() not in {"http", "https"} or not parts.hostname
                or parts.username is not None or parts.password is not None):
            return False
        parts.port
        return True
    except ValueError:
        return False


def _link_key(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
        if parts.scheme.casefold() in {"http", "https"} and parts.hostname:
            scheme = parts.scheme.casefold()
            host = parts.hostname.casefold()
            port = f":{parts.port}" if parts.port and parts.port not in {80, 443} else ""
            query = f"?{parts.query}" if parts.query else ""
            fragment = f"#{parts.fragment}" if parts.fragment else ""
            path = parts.path.rstrip("/") or ""
            return f"{scheme}://{host}{port}{path}{query}{fragment}"
    except ValueError:
        pass
    return re.sub(r"\s+", "", text).rstrip("/")


_DATETIME_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"
    r"(?:[ T]+(\d{1,2})(?:[:：时](\d{1,2})(?:[:：分](\d{1,2}))?秒?)?)?"
)


def parse_datetime_parts(value) -> tuple[str, str, datetime | None]:
    """返回 (YYYY-MM-DD, HH:MM[:SS] 或空, 北京时间 naive datetime 或 None)。"""
    raw = normalize_text(value).strip()
    if not raw:
        return "", "", None
    if re.fullmatch(r"-?\d{10,16}", raw):
        try:
            stamp = int(raw)
            if len(raw) > 10:
                stamp = stamp / 1000
            dt = datetime.fromtimestamp(stamp, BEIJING_TZ).replace(tzinfo=None)
            clock = dt.strftime("%H:%M:%S")
            return dt.date().isoformat(), clock, dt
        except (ValueError, OverflowError, OSError):
            return "", "", None
    match = _DATETIME_RE.search(unicodedata.normalize("NFKC", raw))
    if not match:
        return "", "", None
    year, month, day, hour, minute, second = match.groups()
    try:
        day_text = f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
        if hour is None:
            return day_text, "", datetime(int(year), int(month), int(day))
        dt = datetime(int(year), int(month), int(day), int(hour), int(minute or 0),
                      int(second or 0))
        clock = dt.strftime("%H:%M:%S" if second is not None else "%H:%M")
        return day_text, clock, dt
    except ValueError:
        return "", "", None


def _comparison_link_keys(value: str) -> set[str]:
    keys = set()
    text = str(value or "").strip()
    if not text:
        return keys
    try:
        identity = matching.link_key(text)
    except Exception:
        identity = None
    if identity:
        keys.add(f"id:{identity}")
    normalized = _link_key(text)
    if normalized:
        keys.add(f"url:{normalized}")
    return keys


def compare_field(canonical: str, local_value, cloud_value,
                  time_mode: str = "exact") -> dict:
    """比较单个字段，返回 tone（success/warning/danger/空）、actionable 与说明。"""
    local_text = normalize_text(local_value)
    cloud_text = normalize_text(cloud_value)
    if canonical == "published_at":
        return _compare_datetime(local_text, cloud_text, time_mode)
    if canonical == "platform":
        local_platform = bridge._platform_of(local_text)
        cloud_platform = bridge._platform_of(cloud_text)
        if not local_platform:
            return {"tone": "", "actionable": False, "note": "本地无值"}
        if not cloud_platform:
            return {"tone": "danger", "actionable": True, "note": "云端无值"}
        if local_platform == cloud_platform:
            return {"tone": "success", "actionable": False, "note": "相同"}
        return {"tone": "danger", "actionable": True, "note": "不同"}
    if canonical in ("kind", "position"):
        if not local_text:
            return {"tone": "", "actionable": False, "note": "本地无值"}
        if not cloud_text:
            return {"tone": "danger", "actionable": True, "note": "云端无值"}
        if _fold(local_text) == _fold(cloud_text):
            return {"tone": "success", "actionable": False, "note": "相同"}
        return {"tone": "danger", "actionable": True, "note": "不同"}
    if canonical == "duration":
        if not local_text:
            return {"tone": "", "actionable": False, "note": "本地无值"}
        local_seconds = post_fields.duration_compare_value(local_text)
        if local_seconds is None:
            return {"tone": "danger", "actionable": False,
                    "note": "本地时长无法识别，不能写入"}
        if not cloud_text:
            return {"tone": "danger", "actionable": True, "note": "云端无值"}
        cloud_seconds = post_fields.duration_compare_value(cloud_text)
        if cloud_seconds is not None and local_seconds == cloud_seconds:
            return {"tone": "success", "actionable": False, "note": "相同"}
        return {"tone": "danger", "actionable": True, "note": "不同"}
    if not local_text:
        return {"tone": "", "actionable": False, "note": "本地无值"}
    if canonical in ("link", "dyn_link"):
        if not local_link_valid(local_text):
            return {"tone": "danger", "actionable": False,
                    "note": "本地链接不是有效 http(s) 地址，不能写入"}
        if not cloud_text:
            return {"tone": "danger", "actionable": True, "note": "云端无值"}
        if _comparison_link_keys(local_text) & _comparison_link_keys(cloud_text):
            return {"tone": "success", "actionable": False, "note": "相同"}
        a, b = _link_key(local_text), _link_key(cloud_text)
        if a and b and (a in b or b in a):
            return {"tone": "warning", "actionable": True, "note": "部分相同"}
        return {"tone": "danger", "actionable": True, "note": "不同"}
    if not cloud_text:
        return {"tone": "danger", "actionable": True, "note": "云端无值"}
    a, b = _fold(local_text), _fold(cloud_text)
    if a == b:
        return {"tone": "success", "actionable": False, "note": "相同"}
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 2 and shorter in longer:
        return {"tone": "warning", "actionable": True, "note": "部分相同"}
    ratio = SequenceMatcher(None, a, b).ratio()
    if ratio >= 0.62:
        return {"tone": "warning", "actionable": True, "note": "部分相同"}
    return {"tone": "danger", "actionable": True, "note": "不同"}


def _compare_datetime(local_text: str, cloud_text: str, time_mode: str) -> dict:
    if not local_text:
        return {"tone": "", "actionable": False, "note": "本地无值"}
    local_day, local_clock, local_dt = parse_datetime_parts(local_text)
    cloud_day, cloud_clock, cloud_dt = parse_datetime_parts(cloud_text)
    if not local_day:
        return {"tone": "danger", "actionable": False,
                "note": "本地发布时间无法识别，不能写入"}
    if not cloud_day:
        return {"tone": "danger", "actionable": True, "note": "云端无值"}
    if local_day != cloud_day:
        return {"tone": "danger", "actionable": True, "note": "日期不同"}
    if time_mode == "date":
        return {"tone": "success", "actionable": False, "note": "仅日期模式：同日视为相同"}
    if not local_clock:
        if not cloud_clock:
            return {"tone": "success", "actionable": False, "note": "相同（均只有日期）"}
        return {"tone": "warning", "actionable": False,
                "note": "本地无时分，不能用仅日期覆盖云端具体时间"}
    if not cloud_clock:
        return {"tone": "warning", "actionable": True,
                "note": "云端只有日期，可补写完整时间"}
    if time_mode == "tolerance" and local_dt is not None and cloud_dt is not None:
        diff = abs((local_dt - cloud_dt).total_seconds())
        if diff <= 60:
            return {"tone": "success", "actionable": False,
                    "note": f"容差内（相差 {int(diff)} 秒）"}
        return {"tone": "warning", "actionable": True,
                "note": f"同日但相差 {int(diff)} 秒，超过容差"}
    if local_dt is not None and cloud_dt is not None and local_dt == cloud_dt:
        return {"tone": "success", "actionable": False, "note": "相同"}
    return {"tone": "warning", "actionable": True, "note": "同日不同时间"}


def field_changes(candidate, rule: FieldRule | None = None,
                  *, cloud_values: dict | None = None,
                  index: dict | None = None) -> "OrderedDict[str, dict]":
    rule = rule or DEFAULT_RULE
    changes: "OrderedDict[str, dict]" = OrderedDict()
    local_values_map = local_values(candidate, index=index)
    for canonical in CANONICAL_FIELDS:
        title = target_field_title(candidate.platform, candidate.kind, canonical)
        local = local_field_value(candidate, canonical, values=local_values_map)
        cloud = cloud_field_value(
            candidate, canonical, values=cloud_values, title=title)
        comparison = compare_field(canonical, local, cloud, rule.time_mode)
        selected = rule.has(canonical)
        changes[canonical] = {
            "canonical": canonical,
            "label": FIELD_LABELS[canonical],
            "target": title,
            "local": local,
            "cloud": cloud,
            "tone": comparison["tone"],
            "actionable": bool(selected and comparison["actionable"]),
            "selected": selected,
            "note": comparison["note"],
        }
    return changes


def actionable_changes(candidate, rule: FieldRule | None = None,
                       *, cloud_values: dict | None = None,
                       index: dict | None = None) -> list[dict]:
    result = []
    for change in field_changes(
            candidate, rule, cloud_values=cloud_values, index=index).values():
        if change["actionable"]:
            result.append(change)
    return result


def has_any_backfill_diff(candidate, *, index: dict | None = None) -> bool:
    """只读判断是否值得进入字段回填候选（默认全选、完整时间）。"""
    if candidate.cloud_row is None or not candidate.cloud_record_id:
        return False
    if int(candidate.cloud_match_count or 0) != 1:
        return False
    return bool(actionable_changes(candidate, DEFAULT_RULE, index=index))


def upload_plan_candidate_types():
    # 保留旧辅助名兼容；实际不再需要延迟类型判定。
    from toolbox.tcdoc.upload_plan import LocalUploadCandidate
    return LocalUploadCandidate


def auto_change_remark(now: datetime | None = None) -> str:
    dt = now or datetime.now(BEIJING_TZ)
    if dt.tzinfo is not None:
        dt = dt.astimezone(BEIJING_TZ)
    return f"{AUTO_CHANGE_PREFIX}{dt:%Y-%m-%d %H:%M:%S}"


def normalize_manual_remark(value) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in text):
        raise BackfillError("备注不能包含不可见控制字符")
    text = text.strip()
    if len(text) > MAX_MANUAL_REMARK:
        raise BackfillError(f"备注过长（最多 {MAX_MANUAL_REMARK} 字），请缩短后重试")
    return text


def compose_change_remark(existing, *, manual: str = "",
                          now: datetime | None = None) -> str:
    """保留云端原备注与手输内容，另起一行追加本次更改时间戳（相同时间戳不重复）。"""
    base = normalize_text(existing)
    manual_clean = normalize_manual_remark(manual)
    lines = []
    if base:
        lines.extend(base.split("\n"))
    if manual_clean:
        manual_lines = manual_clean.split("\n")
        # 同一条目重复执行相同手输备注时，已存在的完整备注行不重复追加。
        if not all(line in lines for line in manual_lines):
            lines.extend(manual_lines)
    stamp = auto_change_remark(now)
    if stamp not in lines:
        lines.append(stamp)
    return "\n".join(lines)


def find_field_by_title(fields: list[dict], title: str) -> dict:
    matches = [field for field in fields or [] if field.get("fieldTitle") == title]
    if len(matches) != 1:
        raise BackfillError(f"云端字段「{title}」缺失或不唯一，请重新读取后重试")
    return matches[0]


def find_remark_field(fields: list[dict]) -> dict:
    titles = {str(field.get("fieldTitle") or "") for field in fields or []
              if isinstance(field, dict)}
    targets = []
    for alias in bridge.REMARK_ALIASES:
        mapped = field_maps.target(DOC_KEY, TAB_ID, alias)
        if mapped and mapped in titles and mapped not in targets:
            targets.append(mapped)
        if alias in titles and alias not in targets:
            targets.append(alias)
    if not targets:
        raise BackfillError("云端官方动态缺少备注列，无法写入更改备注")
    if len(targets) > 1:
        raise BackfillError("云端官方动态存在多个备注列，无法确定写入哪一列")
    field = find_field_by_title(fields, targets[0])
    if int(field.get("fieldType") or 0) != 1:
        raise BackfillError("云端备注列不是文本类型，无法写入更改备注")
    return field


def _allowed_write_titles() -> set[str]:
    titles = {
        field_maps.target(DOC_KEY, TAB_ID, column) or column
        for column in post_fields.DEFAULT_COLUMNS.values()
    }
    for alias in ("备注信息", "备注"):
        titles.add(field_maps.target(DOC_KEY, TAB_ID, alias) or alias)
        titles.add(alias)
    return {title for title in titles if title}


def encode_field_value(field: dict, canonical: str, local_text: str) -> list:
    """按云端实时字段类型编码单个写入值（严格白名单）。"""
    title = str(field.get("fieldTitle") or "")
    if title not in _allowed_write_titles():
        raise BackfillError("目标列不在已授权的回填范围内，已停止")
    expected_title = target_field_title("", "", canonical)
    if expected_title and title != expected_title:
        raise BackfillError(f"字段「{title}」与回填字段「{canonical}」不匹配，已停止")
    ftype = int(field.get("fieldType") or 0)
    text = normalize_text(local_text)
    if canonical in ("content", "title", "remark"):
        if ftype not in {1, 7, 16} or not text:
            raise BackfillError(f"云端「{title}」不是可写的文本列，已停止")
        if len(text) > MAX_FIELD_TEXT:
            raise BackfillError(f"{FIELD_LABELS.get(canonical, title)}内容过长，已停止")
        return [{"type": "text", "text": text}]
    if canonical in ("author", "platform", "kind", "position"):
        if ftype in {9, 17}:
            from toolbox.tcdoc.import_local import field_options
            options = [option for option in field_options(field)
                       if option.get("text") == text and option.get("id")]
            if len(options) != 1:
                raise BackfillError(f"云端「{title}」没有与「{text}」匹配的唯一既有选项，未写入")
            option = options[0]
            return [{"id": str(option["id"]), "text": str(option.get("text") or text)}]
        if ftype in {1, 7, 16} and text:
            return [{"type": "text", "text": text}]
        raise BackfillError(f"云端「{title}」不是可写的文本或选项列，已停止")
    if canonical == "duration":
        if ftype not in {1, 7, 16} or not text:
            raise BackfillError(f"云端「{title}」不是可写的文本列，已停止")
        if len(text) > 64:
            raise BackfillError("本地作品时长格式异常，已停止")
        return [{"type": "text", "text": text}]
    if canonical == "published_at":
        day, _clock, dt = parse_datetime_parts(text)
        if not day or not dt or not re.search(r"\d{1,2}[:：时]\d{1,2}", unicodedata.normalize("NFKC", text)):
            raise BackfillError("本地发布时间缺少完整日期或时分，不能写入")
        if ftype == 4:
            aware = dt.replace(tzinfo=BEIJING_TZ)
            return str(int(aware.timestamp() * 1000))
        if ftype in {1, 7, 16}:
            return [{"type": "text", "text": text}]
        raise BackfillError(f"云端「{title}」不是可写的日期或文本列，已停止")
    if canonical in ("link", "dyn_link"):
        if not local_link_valid(text):
            raise BackfillError("本地链接不是有效 http(s) 地址，不能写入")
        if ftype == 8:
            return [{"type": "url", "text": text, "link": text}]
        if ftype in {1, 7, 16}:
            return [{"type": "text", "text": text}]
        raise BackfillError(f"云端「{title}」不是可写的链接列，已停止")
    raise BackfillError("字段不在已授权的回填范围内，已停止")


def _normalize_live_record(fields: list[dict], raw_values: dict) -> dict:
    """把接口实时值与上云快照按同一套字段类型归一化（日期保留时分）。"""
    if not isinstance(raw_values, dict):
        raise BackfillError("云端对应行格式异常，已停止")
    try:
        field_types, id_to_title = backfill._live_fields_index(fields)
        return backfill._normalize_live_values(raw_values, field_types, id_to_title)
    except BackfillError:
        raise
    except Exception:
        raise BackfillError("云端对应行内容无法解析，请重新比对") from None


def _snapshot_changed(canonical: str, live_norm: dict, snapshot_norm: dict, title: str) -> bool:
    live_value = live_norm.get(title)
    snapshot_value = snapshot_norm.get(title)
    if canonical == "published_at":
        live_day, _live_clock, live_dt = parse_datetime_parts(live_value)
        snapshot_day, snapshot_clock, snapshot_dt = parse_datetime_parts(snapshot_value)
        if not live_day or live_day != snapshot_day:
            return True
        # 旧快照只有日期时只能核对日期；新快照带时分后可同时核对具体时间。
        return bool(snapshot_clock and live_dt != snapshot_dt)
    return normalize_text(live_value) != normalize_text(snapshot_value)


def _verify_live_identity(candidate, values: dict) -> None:
    if not isinstance(values, dict):
        raise BackfillError("云端对应行格式异常，已停止")
    platform = bridge._platform_of(normalize_text(values.get("发布平台")))
    if platform != str(candidate.platform):
        raise BackfillError("云端对应行发布平台已变化，请重新比对")
    live_title = bridge._norm_title(normalize_text(values.get("作品标题")))
    snap_title = bridge._norm_title(normalize_text((candidate.cloud_row or {}).get("作品标题")))
    if snap_title:
        if live_title != snap_title:
            raise BackfillError("云端对应行标题已变化，请重新比对")
    elif live_title:
        raise BackfillError("云端对应行标题已变化，请重新比对")
    live_day = parse_datetime_parts(values.get("发布时间"))[0]
    snap_day = parse_datetime_parts((candidate.cloud_row or {}).get("发布时间"))[0]
    expect_day = parse_datetime_parts(candidate.publish_date)[0]
    if snap_day:
        if not live_day or live_day != snap_day or (
                expect_day and expect_day != live_day):
            raise BackfillError("云端对应行发布日期已变化，请重新比对")
    elif live_day:
        raise BackfillError("云端对应行发布日期已变化，请重新比对")


def _validate_target_candidate(plan, candidate) -> None:
    from toolbox.tcdoc.upload_plan import LocalUploadCandidate, LocalUploadPlan
    if not isinstance(plan, LocalUploadPlan):
        raise BackfillError("当前不是本地匹云端的上云比对计划，已停止操作")
    if getattr(plan, "direction", "local_to_cloud") != "local_to_cloud":
        raise BackfillError("当前不是本地匹云端的上云比对计划，已停止操作")
    if not isinstance(candidate, LocalUploadCandidate):
        raise BackfillError("当前条目不是上云候选，已停止操作")
    if candidate.cloud_row is None or not str(candidate.cloud_record_id or "").strip():
        raise BackfillError("缺少云端对应记录，不能回填字段")
    if int(candidate.cloud_match_count or 0) != 1:
        raise BackfillError(
            f"云端匹配到 {candidate.cloud_match_count} 条同身份记录，不能自动确定唯一行")
    # 允许 plan.candidates 与 plan.text_candidates 两类候选。
    pools = (plan.candidates, getattr(plan, "text_candidates", ()))
    from toolbox.tcdoc.upload_action import _candidate_key
    key = _candidate_key(candidate)
    if not any(_candidate_key(item) == key for pool in pools for item in pool):
        raise BackfillError("该条目不在当前上云比对计划中，请重新比对")


def _changed_field_titles(candidate, live_values: dict, rule: FieldRule) -> list[dict]:
    changes = field_changes(candidate, rule, cloud_values=live_values)
    return [change for change in changes.values() if change["actionable"]]


def apply_text_backfill(plan, candidate, *, rule: FieldRule | None = None,
                        manual_remark: str = "", cancel=None, client_factory=None,
                        progress=None, now: datetime | None = None,
                        queue_lock=None, queue_locked: bool = False,
                        force_change_remark: bool = False) -> dict:
    """单条回填文本字段并追加更改备注：实时核验 → 写前校验 → 写入 → 读回。"""
    _validate_target_candidate(plan, candidate)
    rule = rule or DEFAULT_RULE
    manual_clean = normalize_manual_remark(manual_remark)

    def check():
        if cancel is not None and cancel():
            raise InterruptedError("字段回填已取消")

    def emit(message: str):
        if progress is not None:
            try:
                progress({"phase": "checking", "message": message})
            except Exception:
                pass

    base_factory = client_factory
    if base_factory is None:
        from toolbox.tcdoc import cover_backfill
        base_factory = lambda: cover_backfill._client_from_cookie(DOC_KEY, TAB_ID)
    shared = {}

    def shared_client_factory():
        if "client" not in shared:
            shared["client"] = base_factory()
        return shared["client"]

    check()
    emit("正在实时核验云端该行并准备回填选中字段…")
    client = shared_client_factory()
    try:
        from toolbox.tcdoc.proofreading import dispatch
        connection = dispatch.connection(client)
    except Exception as exc:
        raise BackfillError(str(exc) or "无法核对当前腾讯文档连接，未写入腾讯文档") from None
    try:
        fields = client.get_fields()
        records = client.get_records()
    except Exception as exc:
        raise BackfillError(str(exc) or "读取云端字段失败，未写入腾讯文档") from None
    if not isinstance(fields, list) or not isinstance(records, list):
        raise BackfillError("云端字段或记录格式异常，未写入腾讯文档")
    rid = str(candidate.cloud_record_id)
    from toolbox.tcdoc.proofreading import changes as proof_changes
    try:
        row = proof_changes.unique(records, rid)
    except Exception as exc:
        raise BackfillError(str(exc) or "无法唯一核对云端记录，请重新比对") from None
    live_values = row.get("values") if isinstance(row.get("values"), dict) else {}
    live_norm = _normalize_live_record(fields, live_values)
    _verify_live_identity(candidate, live_norm)

    # 快照旧值必须与实时一致，避免覆盖其它端刚做的修改。
    snapshot_values = candidate.cloud_row if isinstance(candidate.cloud_row, dict) else {}
    snapshot_norm = _normalize_live_record(fields, snapshot_values)
    for canonical in rule.fields:
        title = target_field_title(candidate.platform, candidate.kind, canonical)
        if _snapshot_changed(canonical, live_norm, snapshot_norm, title):
            raise BackfillError(f"云端「{title}」在比对后已变化，请重新比对后再回填")

    live_changes = _changed_field_titles(candidate, live_norm, rule)
    update_values: "OrderedDict[str, list]" = OrderedDict()
    written_labels: list[str] = []
    for change in live_changes:
        title = change["target"]
        field = find_field_by_title(fields, title)
        if change["canonical"] == "published_at" and rule.time_mode == "exact":
            # 仅日期本地值不能覆盖云端带时分时间，compare_field 已标 actionable=False。
            pass
        encoded = encode_field_value(field, change["canonical"], change["local"])
        update_values[title] = encoded
        written_labels.append(change["label"])

    remark_field = find_remark_field(fields)
    remark_title = str(remark_field.get("fieldTitle"))
    old_remark_raw = live_values.get(remark_title)
    old_remark = normalize_text(old_remark_raw)
    new_remark = compose_change_remark(old_remark, manual=manual_clean, now=now)
    if not update_values and not manual_clean and not force_change_remark:
        return {
            "updated": 0, "skipped": 1, "record_ids": [], "fields_written": [],
            "remark_updated": False,
            "summary": "云端字段已与本地一致，无需回填",
            "action": "text",
        }
    if new_remark != old_remark or not update_values or force_change_remark:
        if new_remark == old_remark:
            # 同一秒重复执行且时间戳已存在时仍保证备注列写入值合法。
            new_remark = compose_change_remark(old_remark, manual=manual_clean, now=now)
        update_values[remark_title] = [{"type": "text", "text": new_remark}]
    if not update_values:
        return {
            "updated": 0, "skipped": 1, "record_ids": [], "fields_written": [],
            "remark_updated": False, "summary": "云端字段与备注均无需更改",
            "action": "text",
        }

    old_basis = {title: live_values.get(title) for title in update_values}
    signature = None
    try:
        signature = proof_changes.field_signature(fields)
    except Exception as exc:
        raise BackfillError(str(exc) or "云端字段结构异常，未写入腾讯文档") from None
    basis = {
        "columns": signature,
        "record_id": rid,
        "platform": str(candidate.platform),
        "title": bridge._norm_title(str(candidate.title or "")),
        "date": parse_datetime_parts(candidate.publish_date)[0],
        "old": old_basis,
        "update": update_values,
        "manual_remark": manual_clean,
        "remark": [old_remark, new_remark],
    }

    acquired = False
    if queue_lock is not None and not queue_locked:
        while not acquired:
            check()
            acquired = queue_lock.acquire(timeout=0.05)
    try:
        from toolbox import sync_refresh
        from toolbox.tcdoc.proofreading import dispatch
        from toolbox.tcdoc import data_protection, import_pending as pending
        from toolbox.tcdoc.import_local import ImportErrorDetail, UnknownWriteResult
        try:
            permit = dispatch.review(DOC_KEY, TAB_ID, "cover", basis)
        except Exception as exc:
            raise BackfillError(str(exc) or "无法生成写入校验凭证，未写入腾讯文档") from None

        with pending._write_lock():
            check()
            # 拿到提交锁后再次实时读取，核对字段结构、旧值与身份均未变化。
            try:
                fresh_fields = client.get_fields()
                fresh_records = client.get_records()
                fresh_row = proof_changes.unique(fresh_records, rid)
            except Exception as exc:
                raise BackfillError(str(exc) or "写前实时复核失败，未写入腾讯文档") from None
            if proof_changes.field_signature(fresh_fields) != signature:
                raise BackfillError("云端字段结构已变化，请重新比对后再回填")
            fresh_values = fresh_row.get("values") if isinstance(fresh_row.get("values"), dict) else {}
            fresh_norm = _normalize_live_record(fresh_fields, fresh_values)
            _verify_live_identity(candidate, fresh_norm)
            if {title: fresh_values.get(title) for title in update_values} != old_basis:
                raise BackfillError("云端该行字段已变化，请重新比对后再回填")
            payload = dispatch.row_update(rid, update_values)
            try:
                data_protection.validate_write(DOC_KEY, TAB_ID, payload, fields=fresh_fields)
                dispatch.check_connection(client, connection)
                permit.check(basis)
            except Exception as exc:
                raise BackfillError(str(exc) or "写入前校验未通过，未写入腾讯文档") from None
            try:
                sync_refresh.mark_live_verified(
                    DOC_KEY, TAB_ID, "官方动态单条字段回填实时校验通过")
            except ValueError as exc:
                raise BackfillError(
                    f"刷新云端校验凭证失败，未写入腾讯文档：{exc}") from None
            allowed, message = sync_refresh.upload_allowed(DOC_KEY, TAB_ID, allow_live=True)
            if not allowed:
                raise BackfillError(f"当前数据未刷新，暂不允许回填腾讯文档：{message}")
            sync_refresh.invalidate("字段回填即将提交")
            if sync_refresh.is_fresh(DOC_KEY, TAB_ID, allow_live=True)[0]:
                raise BackfillError("未能作废刷新凭证，已停止字段回填")
            attempted = False
            try:
                attempted = True
                with dispatch.sending(client, permit, basis, payload):
                    client.update_official_text_fields(rid, update_values)
                saved_records = client.get_records()
                saved = proof_changes.unique(saved_records, rid)["values"]
                for title, encoded in update_values.items():
                    if title == remark_title:
                        if normalize_text(saved.get(title)) != new_remark:
                            raise UnknownWriteResult("读回备注与本次写入内容不一致，请人工核对")
                        continue
                    field = find_field_by_title(fresh_fields, title)
                    ftype = int(field.get("fieldType") or 0)
                    if ftype == 4:
                        if normalize_text(saved.get(title)) != normalize_text(encoded):
                            raise UnknownWriteResult(f"读回「{title}」日期值与本次写入不一致，请人工核对")
                    elif ftype == 8:
                        saved_link = normalize_text(saved.get(title))
                        expected_link = encoded[0].get("link", "") if encoded else ""
                        if _link_key(saved_link) != _link_key(expected_link):
                            raise UnknownWriteResult(f"读回「{title}」链接与本次写入不一致，请人工核对")
                    elif ftype in {9, 17}:
                        saved_options = saved.get(title)
                        expected_id = str(encoded[0].get("id") or "")
                        saved_ids = []
                        if isinstance(saved_options, list):
                            saved_ids = [str(item.get("id") or "") for item in saved_options
                                         if isinstance(item, dict)]
                        elif isinstance(saved_options, dict):
                            saved_ids = [str(saved_options.get("id") or "")]
                        if expected_id and saved_ids != [expected_id]:
                            raise UnknownWriteResult(f"读回「{title}」选项与本次写入不一致，请人工核对")
                    else:
                        if normalize_text(saved.get(title)) != normalize_text(encoded):
                            raise UnknownWriteResult(f"读回「{title}」内容与本次写入不一致，请人工核对")
            except InterruptedError:
                raise
            except UnknownWriteResult:
                raise
            except dispatch.ProtectionError as exc:
                if attempted:
                    raise UnknownWriteResult(
                        f"字段回填未能确认（{exc}）；已停止且不会自动重试，请人工核对") from None
                raise BackfillError(str(exc) or "写入防护阻止，未写入腾讯文档") from None
            except (ImportErrorDetail, ValueError) as exc:
                if attempted:
                    raise UnknownWriteResult(
                        f"字段回填未能确认（{exc}）；已停止且不会自动重试，请人工核对") from None
                raise BackfillError(str(exc) or "字段回填未写入，请重试") from None
            except Exception as exc:
                if attempted:
                    raise UnknownWriteResult(
                        f"字段回填未能确认（{exc}）；已停止且不会自动重试，请人工核对") from None
                raise BackfillError(str(exc) or "字段回填未写入，请重试") from None
            sync_refresh.invalidate("字段回填已完成，需重新刷新后再写")
        return {
            "updated": 1,
            "skipped": 0,
            "record_ids": [rid],
            "fields_written": written_labels,
            "remark_updated": remark_title in update_values,
            "remark_text": new_remark,
            "summary": ("已回填 " + "、".join(written_labels) if written_labels else "已写入备注")
                       + ("并追加更改备注" if remark_title in update_values else "（备注已含本次时间戳）")
                       + "，读回校验通过",
            "action": "text",
        }
    finally:
        if acquired:
            queue_lock.release()


def apply_change_remark(plan, candidate, *, manual_remark: str = "", cancel=None,
                        client_factory=None, progress=None, now: datetime | None = None,
                        queue_locked: bool = False) -> dict:
    """只向已有云端行追加本次更改备注（用于纯补图/覆盖后自动留痕）。"""
    _validate_target_candidate(plan, candidate)
    manual_clean = normalize_manual_remark(manual_remark)

    def check():
        if cancel is not None and cancel():
            raise InterruptedError("备注追加已取消")

    base_factory = client_factory
    if base_factory is None:
        from toolbox.tcdoc import cover_backfill
        base_factory = lambda: cover_backfill._client_from_cookie(DOC_KEY, TAB_ID)
    check()
    client = base_factory()
    try:
        from toolbox.tcdoc.proofreading import dispatch
        connection = dispatch.connection(client)
    except Exception as exc:
        raise BackfillError(str(exc) or "无法核对当前腾讯文档连接，未写入备注") from None
    try:
        fields = client.get_fields()
        records = client.get_records()
    except Exception as exc:
        raise BackfillError(str(exc) or "读取云端字段失败，未写入备注") from None
    from toolbox.tcdoc.proofreading import changes as proof_changes
    rid = str(candidate.cloud_record_id)
    try:
        row = proof_changes.unique(records, rid)
    except Exception as exc:
        raise BackfillError(str(exc) or "无法唯一核对云端记录，请重新比对") from None
    live_values = row.get("values") if isinstance(row.get("values"), dict) else {}
    _verify_live_identity(candidate, _normalize_live_record(fields, live_values))
    remark_field = find_remark_field(fields)
    remark_title = str(remark_field.get("fieldTitle"))
    old_raw = live_values.get(remark_title)
    old_text = normalize_text(old_raw)
    new_text = compose_change_remark(old_text, manual=manual_clean, now=now)
    if new_text == old_text:
        return {
            "updated": 0, "skipped": 1, "record_ids": [], "fields_written": [],
            "remark_updated": False, "summary": "备注已包含本次更改记录，无需重复写入",
            "action": "remark",
        }
    update_values = {remark_title: [{"type": "text", "text": new_text}]}
    old_basis = {remark_title: old_raw}
    signature = proof_changes.field_signature(fields)
    basis = {
        "columns": signature,
        "record_id": rid,
        "platform": str(candidate.platform),
        "title": bridge._norm_title(str(candidate.title or "")),
        "date": parse_datetime_parts(candidate.publish_date)[0],
        "old": old_basis,
        "update": update_values,
        "manual_remark": manual_clean,
        "remark": [old_text, new_text],
    }
    from toolbox import sync_refresh
    from toolbox.tcdoc.proofreading import dispatch
    from toolbox.tcdoc import data_protection, import_pending as pending
    from toolbox.tcdoc.import_local import ImportErrorDetail, UnknownWriteResult
    permit = dispatch.review(DOC_KEY, TAB_ID, "cover", basis)
    with pending._write_lock():
        check()
        try:
            fresh_fields = client.get_fields()
            fresh_records = client.get_records()
            fresh_row = proof_changes.unique(fresh_records, rid)
        except Exception as exc:
            raise BackfillError(str(exc) or "写前实时复核失败，未写入备注") from None
        if proof_changes.field_signature(fresh_fields) != signature:
            raise BackfillError("云端字段结构已变化，请重新比对后再追加备注")
        fresh_values = fresh_row.get("values") if isinstance(fresh_row.get("values"), dict) else {}
        _verify_live_identity(candidate, _normalize_live_record(fresh_fields, fresh_values))
        if {title: fresh_values.get(title) for title in update_values} != old_basis:
            raise BackfillError("云端备注已变化，请重新比对后再追加备注")
        payload = dispatch.row_update(rid, update_values)
        try:
            data_protection.validate_write(DOC_KEY, TAB_ID, payload, fields=fresh_fields)
            dispatch.check_connection(client, connection)
            permit.check(basis)
        except Exception as exc:
            raise BackfillError(str(exc) or "写入前校验未通过，未写入备注") from None
        try:
            sync_refresh.mark_live_verified(DOC_KEY, TAB_ID, "官方动态更改备注实时校验通过")
        except ValueError as exc:
            raise BackfillError(f"刷新云端校验凭证失败，未写入备注：{exc}") from None
        allowed, message = sync_refresh.upload_allowed(DOC_KEY, TAB_ID, allow_live=True)
        if not allowed:
            raise BackfillError(f"当前数据未刷新，暂不允许写入备注：{message}")
        sync_refresh.invalidate("更改备注即将提交")
        attempted = False
        try:
            attempted = True
            with dispatch.sending(client, permit, basis, payload):
                client.update_official_text_fields(rid, update_values)
            saved = proof_changes.unique(client.get_records(), rid)["values"]
            if normalize_text(saved.get(remark_title)) != new_text:
                raise UnknownWriteResult("读回备注与本次写入内容不一致，请人工核对")
        except (InterruptedError, UnknownWriteResult):
            raise
        except (ImportErrorDetail, ValueError, dispatch.ProtectionError) as exc:
            if attempted:
                raise UnknownWriteResult(
                    f"备注追加未能确认（{exc}）；已停止且不会自动重试，请人工核对") from None
            raise BackfillError(str(exc) or "备注未写入") from None
        sync_refresh.invalidate("更改备注已完成，需重新刷新后再写")
    return {
        "updated": 1, "skipped": 0, "record_ids": [rid], "fields_written": [],
        "remark_updated": True, "remark_text": new_text,
        "summary": "已追加本次更改备注并读回校验通过", "action": "remark",
    }
