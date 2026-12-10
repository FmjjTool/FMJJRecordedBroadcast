"""自动整理引擎 - 按日期整理文件到文件夹"""
import os
import hashlib
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Tuple

from .date_folders import date_folder_value, format_date_range, split_date_range
from .utils import (
    extract_date_from_filename, extract_date_range_from_filename, video_end_date,
)


VIDEO_EXTS = {".mp4", ".flv", ".mkv", ".ts", ".mov", ".avi", ".webm",
              ".m4v", ".mpeg", ".mpg", ".mts", ".m2ts", ".wmv", ".ogv"}

# 跟录制视频同场、同名主干的附属文件（录播姬 / 本软件直播录制都会生成）
COMPANION_EXTS = {".jsonl", ".xml", ".ass", ".srt", ".vtt", ".txt", ".json",
                  ".jpg", ".jpeg", ".png", ".webp", ".gif", ".log", ".lrc"}

# 日期文件夹里明确属于录制的附属文件；孤儿文件（视频已删/已改名）也能按整日补搬
SESSION_SIDECAR_SUFFIXES = (
    "_弹幕.jsonl", "_弹幕.txt", "_弹幕.xml", "_时间轴.json",
    "_封面.jpg", "_封面.jpeg", "_封面.png", "_封面.webp",
    "_音轨1.srt", "_音轨1.txt", "_统计.json",
)


def _snapshot(path):
    stat = os.stat(path)
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            "inode": stat.st_ino, "device": stat.st_dev}


def companion_candidates(video_path, *, include_timeline_temps=False):
    """同场附属文件：`<视频主干>_弹幕.jsonl` / `_封面.jpg` / `_时间轴.json` 等。

    只认同一目录、同一主干前缀、且不是视频的文件；分段 `_001.ts` 仍是视频，
    不会被当成附属文件。
    """
    video_path = Path(video_path)
    stem = os.path.normcase(video_path.stem)
    try:
        entries = list(video_path.parent.iterdir())
    except OSError:
        return []
    found = []
    for item in entries:
        try:
            if not item.is_file() or item == video_path:
                continue
        except OSError:
            continue
        suffix = item.suffix.lower()
        legacy_timeline = (include_timeline_temps
                           and item.name.endswith("_时间轴.json.tmp"))
        if suffix in VIDEO_EXTS or (suffix not in COMPANION_EXTS and not legacy_timeline):
            continue
        candidate = os.path.normcase(item.name)
        if (candidate.startswith(stem + "_") or os.path.normcase(item.stem) == stem
                or (suffix == ".log" and candidate.startswith(stem + "."))):
            found.append(item)
    return sorted(found)


def is_session_sidecar(name: str) -> bool:
    """是否为录制附属文件；用于整日补搬时识别没对上主干的孤儿文件。"""
    low = str(name).lower()
    return (low.endswith(".ffmpeg.log") or low.endswith(".xml")
            or any(low.endswith(suffix) for suffix in SESSION_SIDECAR_SUFFIXES))


def sidecar_base(name: str) -> str:
    """附属文件对应的场次主干；`<主干>.ts.ffmpeg.log` 要剥掉日志与视频后缀两层。"""
    low = str(name).lower()
    for suffix in SESSION_SIDECAR_SUFFIXES:
        if low.endswith(suffix):
            return str(name)[: -len(suffix)]
    if low.endswith(".ffmpeg.log"):
        return os.path.splitext(str(name)[: -len(".ffmpeg.log")])[0]
    return os.path.splitext(str(name))[0]


def scan_sources(sources, work_dir, recursive=False, stable_seconds=30):
    """多来源视频迁移计划；工作目录子树、链接、近期仍在写入的文件不迁移。"""
    target = Path(work_dir).resolve()
    seen, plan, skipped = set(), [], []
    for directory in sources:
        source = Path(directory).resolve()
        if not source.is_dir():
            skipped.append(f"来源目录不存在：{source}")
            continue
        if source == target or source.is_relative_to(target):
            skipped.append(f"来源已在工作目录：{source}")
            continue
        for folder, dirs, names in os.walk(source, followlinks=False):
            dirs[:] = [name for name in dirs
                       if not (Path(folder) / name).is_symlink()
                       and not getattr(Path(folder) / name, "is_junction", lambda: False)()
                       and not (Path(folder) / name).resolve().is_relative_to(target)] if recursive else []
            for name in sorted(names):
                path = Path(folder) / name
                if path.suffix.lower() not in VIDEO_EXTS or path.is_symlink():
                    continue
                resolved = path.resolve()
                if resolved in seen or not resolved.is_relative_to(source) or resolved.is_relative_to(target):
                    continue
                seen.add(resolved)
                try:
                    snapshot = _snapshot(resolved)
                    if not snapshot["size"] or time.time_ns() - snapshot["mtime_ns"] < stable_seconds * 10**9:
                        skipped.append(f"暂缓（空文件或最近仍有写入）：{path}")
                        continue
                    date = extract_date_from_filename(name) or ""
                    companions = [item.name for item in companion_candidates(
                        resolved, include_timeline_temps=True)]
                    plan.append({"name": name, "path": str(resolved), "source_root": str(source),
                                 "date": date, "ext": path.suffix.lower(),
                                 "companions": companions, **snapshot})
                except OSError as error:
                    skipped.append(f"无法读取：{path}（{type(error).__name__}）")
    return sorted(plan, key=lambda item: (item["date"], item["name"], item["path"])), skipped


@contextmanager
def _locked_reader(path):
    if os.name != "nt":
        with open(path, "rb") as stream:
            yield stream
        return
    # Windows 拒绝共享写入：录制器仍持有写句柄时无法打开，整个复制期间也禁止新增写句柄。
    import ctypes
    import msvcrt
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x80000000, 1 | 4, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_last_error(), "文件正被使用或没有读取权限", str(path))
    descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    with os.fdopen(descriptor, "rb") as stream:
        yield stream


def move_video(item, work_dir, date=None):
    """先复制到目标磁盘的临时文件、校验，再无覆盖发布并删除来源。"""
    source = Path(item["path"])
    root = Path(work_dir).resolve()
    if source.suffix.lower() not in VIDEO_EXTS or source.is_symlink():
        raise ValueError("仅允许普通视频文件")
    allowed = Path(item.get("source_root") or source.parent).resolve()
    if not source.resolve().is_relative_to(allowed):
        raise ValueError("文件已离开所选来源目录")
    target_dir = (root / (date if date is not None else item.get("date", ""))).resolve()
    if not target_dir.is_relative_to(root):
        raise ValueError("目标不在工作目录")
    target_dir.mkdir(parents=True, exist_ok=True)
    temporary = target_dir / (".fmjj-" + uuid.uuid4().hex + ".part")
    expected = {key: item[key] for key in ("size", "mtime_ns", "inode", "device") if key in item}
    try:
        with _locked_reader(source) as reader:
            before = _snapshot(source)
            if any(before[key] != value for key, value in expected.items()):
                raise ValueError("文件已变化，请重新扫描")
            if time.time_ns() - before["mtime_ns"] < 30 * 10**9:
                raise ValueError("文件近期仍有写入，稍后再试")
            digest = hashlib.sha256()
            with open(temporary, "xb") as writer:
                while chunk := reader.read(4 * 1024 * 1024):
                    writer.write(chunk)
                    digest.update(chunk)
                writer.flush()
                os.fsync(writer.fileno())
            with open(temporary, "rb") as check:
                verified = hashlib.file_digest(check, "sha256").digest()
            if temporary.stat().st_size != before["size"] or verified != digest.digest():
                raise OSError("目标视频校验失败，来源已保留")
            os.utime(temporary, ns=(os.stat(source).st_atime_ns, before["mtime_ns"]))
            if _snapshot(source) != before:
                raise ValueError("复制期间来源变化，来源已保留")
            number = 0
            while True:
                name = source.name if not number else f"{source.stem}_{number}{source.suffix}"
                destination = target_dir / name
                if destination.resolve() == source.resolve():
                    raise ValueError("来源和目标相同")
                try:
                    # 同一目标磁盘的硬链接保证原子且不覆盖；Windows 非 NTFS 用无覆盖 rename。
                    try:
                        os.link(temporary, destination)
                    except FileExistsError:
                        raise
                    except OSError:
                        if os.name != "nt":
                            raise
                        os.rename(temporary, destination)
                    break
                except FileExistsError:
                    number += 1
            try:
                source.unlink()
            except OSError as error:
                raise OSError(f"已复制到 {destination}，来源删除失败，请核对后手动处理") from error
            return str(destination)
    finally:
        if temporary.exists():
            temporary.unlink()


def _move_companion(source: Path, target_dir: Path) -> Path:
    """附属文件搬迁：复制校验后无覆盖发布，再删来源（失败抛异常，不动视频结果）。"""
    target_dir.mkdir(parents=True, exist_ok=True)
    number = 0
    while True:
        name = source.name if not number else f"{source.stem}_{number}{source.suffix}"
        destination = target_dir / name
        if not destination.exists():
            break
        number += 1
    temporary = target_dir / (".fmjj-" + uuid.uuid4().hex + ".part")
    try:
        expected = source.stat()
        # 弹幕还在追加写入时不能搬：先跳过，等录制结束再整理
        if time.time_ns() - expected.st_mtime_ns < 30 * 10**9:
            raise ValueError("附属文件近期仍在写入，稍后再试")
        with _locked_reader(source) as reader, open(temporary, "xb") as writer:
            shutil.copyfileobj(reader, writer, 1024 * 1024)
            writer.flush()
            os.fsync(writer.fileno())
        if temporary.stat().st_size != expected.st_size:
            raise OSError("附属文件复制不完整")
        os.utime(temporary, ns=(expected.st_atime_ns, expected.st_mtime_ns))
        after = source.stat()
        if (after.st_size != expected.st_size
                or after.st_mtime_ns != expected.st_mtime_ns):
            raise ValueError("复制期间附属文件有变化，来源已保留")
        os.rename(temporary, destination)
        try:
            source.unlink()
        except OSError as error:
            raise OSError(f"已复制到 {destination}，来源删除失败") from error
        return destination
    finally:
        if temporary.exists():
            temporary.unlink()


def _move_timeline(source: Path, target_dir: Path, name: str, *,
                   source_video=None, target_video=None) -> Path:
    """Publish a stable timeline without clobbering; retain source recovery bytes.

    Only the old *exact* fixed .json.tmp is recoverable. Random application or
    third-party temporary files are never selected. JSON paths are never followed.
    The timeline owner rebinds an explicitly matched video, never orphan metadata.
    """
    from .native_media_directory import locked_directory
    from .recording_file_store import recording_directory, RecordingPartialError
    from .recording_stream_output import ensure_recording_directory
    from .timeline import decode_recovery, relocated_payload

    source, target_dir = source.absolute(), target_dir.absolute()
    legacy = source.name.endswith("_时间轴.json.tmp")
    if os.path.normcase(str(source.parent)) == os.path.normcase(str(target_dir)):
        raise ValueError("时间轴来源和目标相同，已保留来源")
    published = False
    try:
        with locked_directory(source.parent), recording_directory(source.parent, write=True) as origin:
            before = origin.snapshot(source.name)
            if time.time_ns() - before["mtime_ns"] < 30 * 10**9:
                raise ValueError("时间轴近期仍在写入，稍后再试")
            data = origin.read(source.name, max_bytes=16 * 1024 * 1024, expected=before)
            before = origin.snapshot(source.name)
            if legacy:
                base = source.name[:-len("_时间轴.json.tmp")]
                decode_recovery(data, base)
                # Keep a matching active writer from being treated as abandoned.
                for candidate in origin.names():
                    if (os.path.normcase(Path(candidate).stem) == os.path.normcase(base)
                            and Path(candidate).suffix.lower() in VIDEO_EXTS):
                        origin.snapshot(candidate, for_external=True)
                if origin.snapshot(source.name[:-4], missing_ok=True) is not None:
                    raise ValueError("正式时间轴仍在来源目录，临时文件已保留")
            if source_video is not None and target_video is not None:
                data = relocated_payload(data, source_video, target_video)
            ensure_recording_directory(target_dir)
            with locked_directory(target_dir), recording_directory(target_dir, write=True) as target:
                if target.snapshot(name, missing_ok=True) is not None:
                    raise ValueError("目标时间轴已存在，未覆盖，来源已保留")
                try:
                    target.backup_replace(name, data, expected=None)
                except RecordingPartialError:
                    raise OSError("目标时间轴发布状态未确认，来源已保留；请核对，不自动重试") from None
                published = True
                if target.read(name, max_bytes=16 * 1024 * 1024) != data:
                    raise OSError("目标时间轴写后校验失败，来源已保留")
                origin.backup_remove(source.name, expected=before)
    except (OSError, ValueError) as error:
        if published:
            raise OSError("目标时间轴已发布，但校验或收尾未确认；请核对目标及来源恢复备份，不自动重试") from error
        raise
    return target_dir / name


def _move_recording_companion(companion, source_video, video_target):
    name = companion.name
    if name.endswith(("_时间轴.json", "_时间轴.json.tmp")):
        formal = name[:-4] if name.endswith(".tmp") else name
        if os.path.normcase(formal) == os.path.normcase(source_video.stem + "_时间轴.json"):
            formal = Path(video_target).stem + "_时间轴.json"
            return _move_timeline(companion, Path(video_target).parent, formal,
                                  source_video=source_video, target_video=video_target)
        return _move_timeline(companion, Path(video_target).parent, formal)
    return _move_companion(companion, Path(video_target).parent)


def move_companions(video_item, video_target) -> Tuple[List[str], List[str]]:
    """视频迁移成功后，把同场弹幕 / 封面 / 时间轴搬到同一目标日期文件夹。

    日期文件夹里没对上当前视频主干的孤儿附属文件（视频已删/已改名、ffmpeg 日志）
    也一起补搬，避免「一个日期文件夹只搬走一个」。仍对应其它未迁移视频
    （可能还在录制）的附属文件留给对应视频处理。
    附属文件失败只记录，不回滚已完成的视频迁移；返回 (已搬列表, 跳过原因列表)。
    """
    source_video = Path(video_item["path"])
    target_dir = Path(video_target).parent
    moved, skipped = [], []
    handled = set()
    for companion in companion_candidates(source_video, include_timeline_temps=True):
        try:
            moved.append(str(_move_recording_companion(companion, source_video, video_target)))
        except (OSError, ValueError) as error:
            skipped.append(f"{companion.name}：{error}")
        handled.add(os.path.normcase(companion.name))

    source_dir = source_video.parent
    if not date_folder_value(source_dir.name):
        return moved, skipped
    try:
        entries = sorted(source_dir.iterdir())
    except OSError:
        return moved, skipped
    video_bases = {
        os.path.normcase(item.stem) for item in entries
        if item.is_file() and item.suffix.lower() in VIDEO_EXTS
    }
    for item in entries:
        try:
            if not item.is_file() or item.name.startswith("."):
                continue
        except OSError:
            continue
        legacy_timeline = item.name.endswith("_时间轴.json.tmp")
        if (item.suffix.lower() in VIDEO_EXTS
                or not (is_session_sidecar(item.name) or legacy_timeline)):
            continue
        key = os.path.normcase(item.name)
        if key in handled:
            continue
        base = sidecar_base(item.name[:-4] if legacy_timeline else item.name)
        if (os.path.normcase(base) in video_bases
                and os.path.normcase(base) != os.path.normcase(source_video.stem)):
            continue
        try:
            moved.append(str(_move_recording_companion(item, source_video, video_target)))
        except (OSError, ValueError) as error:
            skipped.append(f"{item.name}：{error}")
        handled.add(key)
    return moved, skipped


def _group_date_range(items, start_date):
    """同一开始日期的一组视频 → 日期文件夹名；按结束日期扩展为跨天范围。"""
    start, existing_end = split_date_range(start_date)
    if not start:
        return ""
    end = existing_end or start
    for item in items:
        path = item.get("path", "")
        _name_start, name_end = extract_date_range_from_filename(path)
        if name_end and name_end > start:
            end = max(end, name_end)
            continue
        candidate = video_end_date(path, fallback_date=start)
        if candidate and candidate > end:
            end = candidate
    return format_date_range(start, end)


def execute_migration(work_dir, plan, on_progress=None):
    groups = {}
    for item in plan:
        groups.setdefault(item.get("date") or "", []).append(item)
    ranges = {date: _group_date_range(items, date)
              for date, items in groups.items() if date}
    results = []
    for index, item in enumerate(plan, 1):
        try:
            target = move_video(item, work_dir,
                                date=ranges.get(item.get("date") or "", None))
            moved, skipped = move_companions(item, target)
            result = {"source": item["path"], "target": target, "ok": True,
                      "companions": moved, "companion_skipped": skipped}
        except (OSError, ValueError) as error:
            result = {"source": item["path"], "ok": False, "error": str(error),
                      "companions": [], "companion_skipped": []}
        results.append(result)
        if on_progress:
            on_progress(index, len(plan), result)
    return results


def scan_files(root_path: str) -> Tuple[Dict[str, List[Dict]], List[str]]:
    """扫描目录下的文件，按日期分组"""
    groups = {}
    no_date_files = []
    
    if not os.path.isdir(root_path):
        return groups, no_date_files
    
    try:
        for name in os.listdir(root_path):
            full_path = os.path.join(root_path, name)
            if not os.path.isfile(full_path):
                continue
            if name.startswith('.'):
                continue
            
            ext = os.path.splitext(name)[1].lower()
            if ext not in VIDEO_EXTS or os.path.islink(full_path):
                continue
            
            date_str = extract_date_from_filename(name)
            
            if date_str:
                if date_str not in groups:
                    groups[date_str] = []
                groups[date_str].append({
                    "name": name,
                    "path": full_path,
                    **_snapshot(full_path),
                    "ext": ext
                })
            else:
                no_date_files.append(name)
    except Exception:
        pass
    
    sorted_groups = dict(sorted(groups.items()))
    return sorted_groups, no_date_files


def execute_organize(root_path: str, groups: Dict[str, List[Dict]]) -> Tuple[int, int, List[str]]:
    """执行整理操作"""
    success_count = 0
    fail_count = 0
    failed_files = []
    
    for date_str, files in groups.items():
        target_date = _group_date_range(files, date_str)
        folder_path = os.path.join(root_path, target_date)
        try:
            os.makedirs(folder_path, exist_ok=True)
        except Exception:
            fail_count += len(files)
            failed_files.extend([f["name"] for f in files])
            continue
        
        for f in files:
            try:
                target = move_video(f, root_path, date=target_date)
                move_companions(f, target)
                success_count += 1
            except Exception:
                fail_count += 1
                failed_files.append(f["name"])
    
    return success_count, fail_count, failed_files
