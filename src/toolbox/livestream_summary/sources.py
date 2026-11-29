"""Qt-free transcript grouping shared by desktop and WebUI summary entry points.

Only the existing transcript scan is used for discovery. Explicit handoffs never
discover neighbouring files. Source files are read-only and group snapshots must
still match when the complete text is read for a model request.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from toolbox import livestream_summary_rule as rule


def _check_cancel(cancel):
    if cancel is not None and (cancel() if callable(cancel) else cancel.is_set()):
        from .client import CancelledError
        raise CancelledError("已停止")


def _natural(value):
    return tuple((1, int(piece)) if piece.isdigit() else (0, piece.casefold())
                 for piece in re.split(r"(\d+)", str(value)))


def _linked(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _root_path(root):
    if not str(root or "").strip():
        raise ValueError("尚未设置工作目录")
    try:
        original = Path(root).absolute()
        if _linked(original):
            raise ValueError("工作目录不能是符号链接或目录联接")
        resolved = original.resolve(strict=True)
        if not resolved.is_dir():
            raise ValueError("工作目录不存在")
        return resolved
    except (OSError, RuntimeError, TypeError):
        raise ValueError("工作目录无法读取") from None


def _source_path(root, value):
    try:
        path = Path(value)
        if not str(value or "").strip() or ".." in path.parts:
            raise ValueError("转录文件路径无效")
        path = path if path.is_absolute() else root / path
        try:
            relative = path.relative_to(root)
        except ValueError:
            raise ValueError("转录文件不在工作目录内") from None
        if any(":" in part for part in relative.parts):
            raise ValueError("转录文件路径无效")
        current = root
        for part in relative.parts:
            current = current / part
            if _linked(current):
                raise ValueError("转录文件不能经过符号链接或目录联接")
        resolved = path.resolve(strict=True)
        try:
            resolved.relative_to(root)
        except ValueError:
            raise ValueError("转录文件不在工作目录内") from None
        if not resolved.is_file() or resolved.suffix.lower() not in rule.TRANSCRIPT_SUFFIXES:
            raise ValueError("请选择工作目录内的 TXT / SRT 转录文件")
        return resolved
    except (OSError, RuntimeError):
        raise ValueError("转录文件不存在或无法读取") from None
    except TypeError:
        raise ValueError("转录文件路径无效") from None


def _date_context(root, path, body):
    folder = ""
    current = path.parent
    while True:
        value, _ = rule.extract_date("", "", str(current))
        if value:
            folder = str(current)
            break
        if current == root:
            break
        current = current.parent
    filename_date, _ = rule.extract_date(path.name, "")
    folder_date, _ = rule.extract_date("", "", folder)
    strong_dates = {value for value in (filename_date, folder_date) if value}
    # Ordinary historical dates in speech must not contradict the filename.
    # An explicit statement of today's date is a strong source, however.
    today = rule._TODAY_DATE.search(body[:300])
    if today:
        explicit_date, _ = rule.extract_date("", today.group(0))
        if explicit_date:
            strong_dates.add(explicit_date)
    if len(strong_dates) > 1:
        raise ValueError("转录日期存在冲突，请核对文件名、日期目录和正文日期后重新选择")
    return rule.extract_date(path.name, body, folder)


@dataclass(frozen=True)
class _Source:
    path: Path
    rel: str
    name: str
    format: str
    size: int
    mtime_ns: int
    device: int
    inode: int
    digest: str
    chars: int
    date: str
    date_source: str

    def manifest(self):
        return {"rel": self.rel, "name": self.name, "format": self.format,
                "size": self.size, "chars": self.chars, "date": self.date,
                "date_source": self.date_source, "sha256": self.digest}


def _stat_identity(stat):
    return (stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ino)


def _capture(root, value, cancel=None):
    _check_cancel(cancel)
    path = _source_path(root, value)
    rel = path.relative_to(root).as_posix()
    try:
        before = path.stat()
        text = rule.read_transcript(path)
        after = path.stat()
        _source_path(root, path)
    except OSError:
        raise ValueError(f"转录文件读取失败：{rel}") from None
    _check_cancel(cancel)
    if _stat_identity(before) != _stat_identity(after):
        raise ValueError("转录文件读取期间发生变化，请重新选择")
    body = rule.strip_srt(text) if path.suffix.lower() == ".srt" else text.strip()
    try:
        when, origin = _date_context(root, path, body)
    except ValueError:
        raise ValueError(f"转录日期存在冲突：{rel}，请核对文件名、日期目录和正文日期") from None
    source = _Source(path, rel, path.name, path.suffix.lower()[1:],
                     before.st_size, before.st_mtime_ns, before.st_dev, before.st_ino,
                     hashlib.sha256(text.encode("utf-8")).hexdigest(),
                     len(body), when or "", origin)
    return source, body


@dataclass(frozen=True)
class SourceGroup:
    key: str
    date: str
    date_source: str
    source_name: str
    label: str
    paths: tuple[Path, ...]
    rels: tuple[str, ...]
    manifest: tuple[dict, ...]
    input_rels: tuple[str, ...]
    excluded: tuple[dict, ...]
    fingerprint: str
    _root: Path = field(repr=False)
    _candidates: tuple[_Source, ...] = field(repr=False)
    _discovered: bool = field(default=False, repr=False)
    _extra_paths: tuple[str, ...] = field(default=(), repr=False)

    @property
    def sources(self):
        return self.manifest

    def to_dict(self):
        return {"key": self.key, "date": self.date, "date_source": self.date_source,
                "source_name": self.source_name, "label": self.label,
                "rels": list(self.rels), "input_rels": list(self.input_rels),
                "sources": [dict(item) for item in self.manifest],
                "source_count": len(self.paths),
                "excluded": [dict(item) for item in self.excluded],
                "selection_mode": "scan" if self._discovered else "handoff",
                "fingerprint": self.fingerprint}


@dataclass(frozen=True)
class GroupRead:
    text: str
    source_name: str
    sources: tuple[dict, ...]
    stats: dict


def _identity(source):
    return str(Path(source.rel).with_suffix("")).replace("\\", "/").casefold()


def _source_order(source):
    # A directory label must not put a later recording before an earlier one.
    return _natural(source.name), _natural(source.rel), source.rel


def _groups(root, paths, cancel=None, *, discovered=False, extra_paths=()):
    if isinstance(paths, (str, bytes, Path)):
        raise ValueError("转录文件列表无效")
    try:
        paths = iter(paths)
    except TypeError:
        raise ValueError("转录文件列表无效") from None
    pairs = {}
    seen = set()
    for value in paths:
        source, _body = _capture(root, value, cancel)
        if source.path in seen:
            continue
        seen.add(source.path)
        pairs.setdefault(_identity(source), []).append(source)
    buckets = {}
    for identity, pair in pairs.items():
        usable = [item for item in pair if item.chars]
        if not usable:
            raise ValueError(f"转录文件没有可用正文：{pair[0].rel}")
        if len({item.date for item in usable if item.date}) > 1:
            names = "、".join(item.rel for item in usable)
            raise ValueError(f"同源 TXT / SRT 日期存在冲突：{names}，请核对后重新选择")
        usable.sort(key=lambda item: (item.format != "txt", _source_order(item)))
        chosen = usable[0]
        key = ("date:" + chosen.date if chosen.date else
               "unknown:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20])
        bucket = buckets.setdefault(key, {"chosen": [], "all": [], "excluded": []})
        bucket["chosen"].append(chosen)
        bucket["all"].extend(pair)
        for item in pair:
            if item is not chosen:
                bucket["excluded"].append({**item.manifest(),
                    "reason": "正文为空，使用同源可用转录" if not item.chars else
                              "与同目录同主干转录重复，优先 TXT"})
    groups = []
    for key, bucket in buckets.items():
        chosen = sorted(bucket["chosen"], key=_source_order)
        candidates = tuple(sorted(bucket["all"], key=_source_order))
        date = chosen[0].date
        date_source = (chosen[0].date_source if len(chosen) == 1 else "同日多文件")
        name = (chosen[0].name if len(chosen) == 1 else f"{date}_合并转录.txt")
        label = (f"{date} · {len(chosen)} 份转录" if date else
                 f"日期未识别 · {chosen[0].rel}")
        payload = {"candidates": [dict(item.manifest(), mtime_ns=item.mtime_ns,
                                         device=item.device, inode=item.inode)
                                   for item in candidates],
                   "selected": [item.rel for item in chosen]}
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True,
            ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
        groups.append(SourceGroup(key, date, date_source, name, label,
            tuple(item.path for item in chosen), tuple(item.rel for item in chosen),
            tuple(item.manifest() for item in chosen), tuple(item.rel for item in candidates),
            tuple(bucket["excluded"]), fingerprint, root, candidates, discovered,
            tuple(str(value) for value in extra_paths)))
    return sorted(groups, key=lambda group: (group.date, _natural(group.label)), reverse=True)


def group_sources(root, paths, *, cancel=None):
    """Group only the explicit handoff list; never discover neighbouring files."""
    return _groups(_root_path(root), paths, cancel)


def _checked_scan(root, cancel):
    """Keep the old scan boundary while refusing its suppressed I/O failures."""
    expected = []

    def failed(_error):
        raise ValueError("转录目录无法完整扫描，请检查目录可用性与访问权限后重试")

    try:
        for entry in root.iterdir():
            _check_cancel(cancel)
            if _linked(entry):
                if (entry.suffix.lower() in rule.TRANSCRIPT_SUFFIXES or
                        rule.extract_date("", "", str(entry))[0]):
                    raise ValueError("转录目录或文件不能经过符号链接或目录联接")
                continue
            entry.stat()
            if entry.is_file() and entry.suffix.lower() in rule.TRANSCRIPT_SUFFIXES:
                expected.append(entry)
            elif (entry.is_dir() and not entry.name.startswith(".") and
                  rule.extract_date("", "", str(entry))[0]):
                if _linked(entry):
                    raise ValueError("转录目录不能经过符号链接或目录联接")
                for folder, directories, filenames in os.walk(
                        entry, followlinks=False, onerror=failed):
                    _check_cancel(cancel)
                    for name in directories:
                        if _linked(Path(folder) / name):
                            raise ValueError("转录目录不能经过符号链接或目录联接")
                    for name in filenames:
                        path = Path(folder) / name
                        if path.suffix.lower() in rule.TRANSCRIPT_SUFFIXES:
                            if _linked(path):
                                raise ValueError("转录文件不能经过符号链接或目录联接")
                            path.stat()
                            if path.is_file():
                                expected.append(path)
        found = rule.scan_transcripts(root)
    except OSError:
        failed(None)
    if set(found) != set(expected):
        raise ValueError("转录目录扫描结果已变化或不完整，请重新选择后重试")
    return found


def discover_groups(root, extra_paths=(), *, cancel=None):
    """Group the existing root/date-folder scan plus exact additional sources."""
    root = _root_path(root)
    if isinstance(extra_paths, (str, bytes, Path)):
        raise ValueError("附加转录文件列表无效")
    extras = tuple(extra_paths)
    _check_cancel(cancel)
    paths = list(_checked_scan(root, cancel)) + list(extras)
    return _groups(root, paths, cancel, discovered=True, extra_paths=extras)


def resolve_group(root, paths, *, expected_key=None, expected_fingerprint=None, cancel=None):
    """Resolve exactly one explicit group, rejecting stale browser selections."""
    groups = group_sources(root, paths, cancel=cancel)
    if len(groups) != 1:
        raise ValueError("请选择同一日期的一组转录；未知日期文件须分别总结")
    group = groups[0]
    if ((expected_key is not None and group.key != expected_key) or
            (expected_fingerprint is not None and group.fingerprint != expected_fingerprint)):
        raise ValueError("转录来源已变化，请重新选择后再开始总结")
    return group


def read_group(group, cancel=None):
    """Read every selected source in full and reject any changed source set."""
    if not isinstance(group, SourceGroup):
        raise ValueError("请选择有效的转录来源组")
    _check_cancel(cancel)
    if group._discovered:
        current = next((item for item in discover_groups(group._root, group._extra_paths,
                            cancel=cancel) if item.key == group.key), None)
    else:
        current = resolve_group(group._root, group.input_rels, cancel=cancel)
    if current is None or current.fingerprint != group.fingerprint:
        raise ValueError("转录来源已变化，请重新选择后再开始总结")
    originals = {item.rel: item for item in group._candidates}
    bodies = []
    for rel in group.rels:
        source, body = _capture(group._root, rel, cancel)
        if source != originals[rel]:
            raise ValueError("转录来源已变化，请重新选择后再开始总结")
        bodies.append(body)
    for original in group._candidates:
        path = _source_path(group._root, original.path)
        try:
            stat = path.stat()
        except OSError:
            raise ValueError("转录来源已变化，请重新选择后再开始总结") from None
        if _stat_identity(stat) != (original.size, original.mtime_ns,
                                    original.device, original.inode):
            raise ValueError("转录来源已变化，请重新选择后再开始总结")
    _check_cancel(cancel)
    if len(bodies) == 1:
        text = bodies[0]
    else:
        manifest = "\n".join(f"{index}. {rel}" for index, rel in enumerate(group.rels, 1))
        sections = [f"【转录来源 {index}/{len(bodies)}：{rel}】\n{body}\n【该来源结束】"
                    for index, (rel, body) in enumerate(zip(group.rels, bodies), 1)]
        text = ("本次转录来源清单（文件名仅标识来源，不是直播事实）：\n" + manifest +
                "\n\n" + "\n\n".join(sections))
    sources = tuple(dict(item) for item in group.manifest)
    stats = {"sources": list(sources), "source_count": len(sources),
             "date": group.date, "date_source": group.date_source,
             "source_group_key": group.key, "source_fingerprint": group.fingerprint,
             "excluded_sources": [dict(item) for item in group.excluded]}
    return GroupRead(text, group.source_name, sources, stats)
