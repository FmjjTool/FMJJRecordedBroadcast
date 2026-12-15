"""工具函数 - 公共工具函数"""
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import ctypes
from pathlib import Path
from typing import Tuple, Optional
from datetime import date, datetime, timedelta

from .config_manager import load_convert_config
from .platform_names import DIRECTORY_PLATFORM_NAMES as PLATFORM_CN

if sys.platform == "win32":
    from ctypes import wintypes


# ==================== 平台目录命名 ====================

# 平台英文标识 -> 中文目录名由 toolbox.platform_names 统一提供。

# 已获取数据目录后缀：{平台}_文件 存数据导出（json/md/xlsx），{平台}_媒体 存媒体（视频/图片/音频）
DATA_DIR_SUFFIX = "_文件"
MEDIA_DIR_SUFFIX = "_媒体"


def platform_cn(platform: str) -> str:
    """平台英文标识 -> 中文目录名（未收录的返回原名）。"""
    return PLATFORM_CN.get((platform or "").lower(), platform or "unknown")


# 平台目录名别名 -> 英文标识。由 PLATFORM_CN 全量派生（中/英目录名都收录），
# 新增平台只需登记 PLATFORM_CN 一处；另含 B站 的俗称写法。
_PLATFORM_ALIASES = {"b站": "bilibili", "哔哩哔哩": "bilibili"}
_PLATFORM_ALIASES.update({en: en for en in PLATFORM_CN})
_PLATFORM_ALIASES.update({cn: en for en, cn in PLATFORM_CN.items()})


def norm_platform_dir(name: str) -> str:
    """平台目录名（新旧结构均可）-> 规范英文 platform 标识，未识别返回 ""。

    兼容：`抖音`/`douyin`（旧结构）与 `抖音_文件`/`抖音_媒体`/`douyin_文件`（新结构）。
    别名表覆盖 PLATFORM_CN 全部 9 个平台（含好看视频/微视/梨视频/皮皮搞笑）。
    """
    if not name:
        return ""
    s = name.lower()
    for suffix in (MEDIA_DIR_SUFFIX, DATA_DIR_SUFFIX):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
            break
    s = s.strip("_")
    return _PLATFORM_ALIASES.get(s, "")


# ==================== 文件大小格式化 ====================

# Windows 保留设备名：同名文件/目录无法创建
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)}


def sanitize_filename(name: str, max_len: int = 60, fallback: str = "untitled",
                      collapse_ws: bool = True) -> str:
    """清理文件名为安全文件名（防路径遍历 + 替换非法字符 + 截断）。

    统一 media_downloader / exporters / bilibili_download 里重复的实现。
    额外处理 Windows 尾部点/空格（无法创建）与 CON/COM1 等保留名。
    collapse_ws=False 时保留内部空格（用于「歌手 - 歌名」这类组合名）。
    """
    name = re.sub(r'[<>:"/\\|?*\n\r\t]', '_', name or "")
    name = re.sub(r'\.\.', '_', name)  # 防路径遍历
    if collapse_ws:
        name = re.sub(r'[_\s]+', '_', name)
    else:
        name = re.sub(r'[ \t]+', ' ', name)
    name = name.strip('_ .')
    if len(name) > max_len:
        name = name[:max_len].rstrip('_ .')
    if not name:
        return fallback
    if name.split(".", 1)[0].upper() in _WIN_RESERVED:
        name = "_" + name
    return name


# ==================== 同名产物独占 ====================

_STEM_OWNER_FILE = ".stem_owners.json"
_stem_owner_cache: dict[str, dict[str, str]] = {}
_stem_owner_lock = threading.RLock()


def _load_stem_owners(directory: str) -> dict[str, str]:
    with _stem_owner_lock:
        if directory in _stem_owner_cache:
            return _stem_owner_cache[directory]
        path = os.path.join(directory, _STEM_OWNER_FILE)
        data: dict[str, str] = {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                data = {str(k): str(v) for k, v in raw.items() if k and v}
        except (OSError, ValueError):
            pass
        _stem_owner_cache[directory] = data
        return data


def claim_output_stem(directory: str, stem: str, owner_id: str) -> str:
    """同一目录下为不同 owner 分配互不覆盖的 stem。

    首个占用者保持原 stem；后来者追加 owner_id 的 6 位哈希后缀。
    归属记录在同目录 .stem_owners.json，重复下载同一 owner 仍命中原文件；
    旧文件没有归属记录时归当前 owner（兼容历史数据，不产生重复文件）。
    """
    owner_id = str(owner_id or "")
    if not owner_id:
        return stem
    with _stem_owner_lock:
        owners = _load_stem_owners(directory)
        cand = stem
        if owners.get(cand) not in (None, owner_id):
            suffix = hashlib.md5(owner_id.encode("utf-8")).hexdigest()[:6]
            cand = f"{stem}~{suffix}"
            n = 2
            while owners.get(cand) not in (None, owner_id):
                cand = f"{stem}~{suffix}{n}"
                n += 1
        if owners.get(cand) != owner_id:
            owners[cand] = owner_id
            target = os.path.join(directory, _STEM_OWNER_FILE)
            tmp = target + ".tmp"
            try:
                os.makedirs(directory, exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(owners, f, ensure_ascii=False, indent=0)
                os.replace(tmp, target)
            except OSError:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        return cand


def format_size(size_bytes: int) -> str:
    """格式化文件大小"""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


# ==================== 时间戳保留 ====================

def preserve_timestamps(src: Path, dst: Path) -> bool:
    """保留文件时间戳"""
    try:
        src_stat = src.stat()
        os.utime(str(dst), (src_stat.st_atime, src_stat.st_mtime))
        if sys.platform == "win32":
            _set_creation_time_windows(str(dst), src_stat.st_ctime)
        return True
    except Exception:
        return False


def _set_creation_time_windows(path: str, creation_time: float):
    """Windows 下设置文件创建时间"""
    try:
        EPOCH_DIFFERENCE = 11644473600
        NSEC_PER_SEC = 10_000_000
        ft = int((creation_time + EPOCH_DIFFERENCE) * NSEC_PER_SEC)
        kernel32 = ctypes.windll.kernel32
        GENERIC_WRITE = 0x40000000
        OPEN_EXISTING = 3
        FILE_ATTRIBUTE_NORMAL = 0x80
        hfile = kernel32.CreateFileW(
            path, GENERIC_WRITE, 0, None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None
        )
        if hfile == -1:
            return
        try:
            class FILETIME(ctypes.Structure):
                _fields_ = [
                    ("dwLowDateTime", wintypes.DWORD),
                    ("dwHighDateTime", wintypes.DWORD),
                ]
            ct = FILETIME(ft & 0xFFFFFFFF, (ft >> 32) & 0xFFFFFFFF)
            kernel32.SetFileTime(hfile, ctypes.byref(ct), None, None)
        finally:
            kernel32.CloseHandle(hfile)
    except Exception:
        pass


# ==================== FFmpeg / FFprobe 定位 ====================
# 来源选择及启动前校验统一由 media_runtime 维护，避免 PATH 与设置口径分叉。

_ffmpeg_cache = {}


def _find_verified_media(name: str, *, strict=False) -> str:
    from .component_trust import ComponentTrustError
    from .media_runtime import media_executable_candidates, verify_media_executable
    try:
        candidates = media_executable_candidates(probe=name == "ffprobe")
        if not candidates:
            raise FileNotFoundError("未找到可用的 FFmpeg / FFprobe")
        # 来源已由统一策略选定；校验失败不能静默切换其它版本。
        return verify_media_executable(candidates[0], probe=name == "ffprobe")
    except (ComponentTrustError, FileNotFoundError):
        if strict:
            raise
        return ""


def find_ffmpeg_exe(*, strict=False) -> str:
    """Return a checked absolute local/managed path; strict mode preserves errors."""
    return _find_verified_media("ffmpeg", strict=strict)


def find_ffprobe_exe(*, strict=False) -> str:
    """Return a checked FFprobe path; never fall back to a bare command name."""
    return _find_verified_media("ffprobe", strict=strict)


def invalidate_ffmpeg_cache():
    """全局设置保存 FFmpeg 位置后调用：清空定位缓存（含直播页的 rawvideo 缓存）。"""
    _ffmpeg_cache.clear()
    try:
        from . import live_video
        live_video._ffmpeg_path[0] = ""
    except Exception:
        pass


# ==================== ffmpeg 错误分类 ====================

def classify_ffmpeg_error(stderr: str) -> Tuple[str, str]:
    """分类 ffmpeg 错误信息"""
    err = stderr.lower()
    if not stderr.strip():
        return "未知错误", "ffmpeg 没有输出错误信息，可能是被强制终止"
    if "invalid argument" in err and "muxer" in err:
        return "输出格式错误", "ffmpeg 无法识别输出格式"
    if "no such file or directory" in err:
        return "文件不存在", "输入或输出路径找不到文件"
    if "permission denied" in err:
        return "权限不足", "无法写入输出文件，可能被占用"
    if "invalid data found when processing input" in err:
        return "输入文件损坏", "视频文件数据损坏，可能录制不完整"
    if "could not find codec parameters" in err:
        return "无法识别编码", "ffmpeg 无法识别视频编码格式"
    if "stream map" in err and "matches no streams" in err:
        return "缺少音视频流", "文件中没有找到视频或音频流"
    if "aac_adtstoasc" in err or "bitstream filter" in err:
        return "音频格式不兼容", "音频比特流过滤器失败"
    if "non-monotonous dts" in err or "invalid dts" in err:
        return "时间戳异常", "视频时间戳错乱，常见于直播录屏"
    lines = [l.strip() for l in stderr.splitlines() if l.strip()]
    last_lines = lines[-3:] if len(lines) >= 3 else lines
    return "转换失败", "\n".join("      " + l for l in last_lines)


# ==================== 字符串清理 ====================

FULL2HALF = {ord(c): ord(t) for c, t in zip(
    '，。！？：；""''（）～＿', ',!?:;""''()~_'
)}
ILLEGAL_CHARS_PATTERN = re.compile(r"[\/:*?<>|()\[\]{}【】（）\s]+")
UNDERSCORE_PATTERN = re.compile(r"_+")


def clean_special_chars(s: str) -> str:
    """清理特殊字符"""
    if not s:
        return ""
    s = str(s).translate(FULL2HALF)
    s = ILLEGAL_CHARS_PATTERN.sub("", s)
    s = UNDERSCORE_PATTERN.sub("_", s)
    return s.strip("_-. ")


# ==================== 日期提取 ====================

ORGANIZE_DATE_PATTERN = re.compile(r"(\d{4})(\d{2})(\d{2})")
# 支持带分隔符的日期：2026-06-08 / 2026_06_08 / 2026.06.08
ORGANIZE_DATE_SEP_PATTERN = re.compile(r"(\d{4})[-_./](\d{1,2})[-_./](\d{1,2})")
# 标准录播名前缀：2026-11-24 或跨天 2026-11-24~2026-11-26
STANDARD_RANGE_PATTERN = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})(?:~(\d{4})-(\d{2})-(\d{2}))?")
# 开始时间：标准名 2026-11-24_20-15-30 / 通用 2026-11-24 20-15-30 / 录制 20261124-201530
START_DATETIME_PATTERNS = (
    re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:~(\d{4})-(\d{2})-(\d{2}))?[_\-](\d{2})-(\d{2})-(\d{2})"),
    re.compile(r"(20\d{2})[-./](\d{1,2})[-./](\d{1,2})[ _\-T]+(\d{1,2})[-:.：](\d{1,2})[-:.：](\d{1,2})"),
    re.compile(r"(20\d{2})(\d{2})(\d{2})[-_]?(\d{2})(\d{2})(\d{2})(?!\d)"),
)


def _validate_date(y: int, mo: int, d: int) -> Optional[str]:
    """校验日期并返回 YYYYMMDD 字符串"""
    if not (2000 <= y <= 2099 and 1 <= mo <= 12 and 1 <= d <= 31):
        return None
    try:
        date(y, mo, d)
        return f"{y}{mo:02d}{d:02d}"
    except ValueError:
        # 处理月末边界（如2月30日 → 2月最后一天）
        if mo == 12:
            next_month = date(y + 1, 1, 1)
        else:
            next_month = date(y, mo + 1, 1)
        last_day = (next_month - date(y, mo, 1)).days
        if d <= last_day:
            return f"{y}{mo:02d}{d:02d}"
        return None


def extract_date_from_filename(filename: str) -> Optional[str]:
    """从文件名中提取日期，支持 YYYYMMDD / YYYY-MM-DD / YYYY_MM_DD / YYYY.MM.DD"""
    name = os.path.splitext(filename)[0]

    # 优先匹配带分隔符的（更精确）
    for m in ORGANIZE_DATE_SEP_PATTERN.finditer(name):
        try:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            # 冗余过滤：年必须在2000-2099，月1-12，日1-31，排除时间戳误匹配
            if not (2000 <= y <= 2099 and 1 <= mo <= 12 and 1 <= d <= 31):
                continue
            result = _validate_date(y, mo, d)
            if result:
                return result
        except ValueError:
            continue

    # 再匹配连续8位数字
    m = ORGANIZE_DATE_PATTERN.search(name)
    if m:
        try:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            return _validate_date(y, mo, d)
        except ValueError:
            pass

    return None


def extract_date_range_from_filename(filename: str) -> Tuple[str, str]:
    """文件名日期前缀 → (开始, 结束) YYYYMMDD；单日或非标准名两端相同。"""
    name = os.path.splitext(os.path.basename(str(filename)))[0]
    match = STANDARD_RANGE_PATTERN.match(name)
    if match:
        try:
            start = date(int(match.group(1)), int(match.group(2)),
                         int(match.group(3)))
            end = (date(int(match.group(4)), int(match.group(5)),
                        int(match.group(6))) if match.group(4) else start)
        except ValueError:
            start = end = None
        if start and end:
            if end < start:
                return "", ""
            return start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    value = extract_date_from_filename(name) or ""
    return value, value


def extract_start_datetime(filename: str, fallback_date: str = "") -> Optional[datetime]:
    """从录播文件名提取开始时间；识别不了返回 None。"""
    name = os.path.basename(str(filename))
    for pattern in START_DATETIME_PATTERNS:
        match = pattern.search(name)
        if not match:
            continue
        parts = [int(value) for value in match.groups() if value]
        try:
            if len(parts) >= 9:
                # 标准名：开始日期 + 可选结束日期 + 开始时间
                parts = parts[:3] + parts[6:9]
            return datetime(*parts[:6])
        except (TypeError, ValueError):
            continue
    value = _validate_date_string(fallback_date)
    if value:
        try:
            return datetime.strptime(value, "%Y%m%d")
        except ValueError:
            return None
    return None


def _validate_date_string(value: str) -> str:
    text = str(value or "").replace("-", "").strip()
    if len(text) != 8 or not text.isdigit():
        return ""
    try:
        return datetime.strptime(text, "%Y%m%d").strftime("%Y%m%d")
    except ValueError:
        return ""


def video_end_date(filename_or_path: str, duration=None, fallback_date: str = "") -> str:
    """开始时间 + 视频时长 → 结束 YYYYMMDD；无法识别返回空串。"""
    start = extract_start_datetime(filename_or_path, fallback_date)
    if start is None:
        return ""
    if duration is None:
        info = get_video_info(str(filename_or_path))
        if info.get("error"):
            return ""
        duration = info.get("duration")
    try:
        seconds = float(duration or 0)
    except (TypeError, ValueError):
        return ""
    # 损坏文件可能报出几十年的时长；只接受 0～366 天。
    if not 0 < seconds <= 366 * 86400:
        return ""
    return (start + timedelta(seconds=seconds)).strftime("%Y%m%d")


# ==================== 视频信息 ====================

VIDEO_EXTS = {".mp4", ".flv", ".mkv", ".ts", ".mov", ".avi", ".wmv", ".rmvb", ".webm", ".ogg"}

# 音频扩展名（.ogg 同时出现在 VIDEO_EXTS，音频判定时按视频优先，见 is_audio_file）
AUDIO_EXTS = {".m4a", ".mp3", ".wav", ".aac", ".flac", ".ogg", ".wma", ".m4b", ".opus", ".amr"}


def is_video_file(filepath: str) -> bool:
    """判断是否为视频文件"""
    return os.path.splitext(filepath)[1].lower() in VIDEO_EXTS


def is_audio_file(filepath: str) -> bool:
    """判断是否为纯音频文件（与 VIDEO_EXTS 重叠的扩展名按视频处理）"""
    ext = os.path.splitext(filepath)[1].lower()
    return ext in AUDIO_EXTS and ext not in VIDEO_EXTS


def is_media_file(filepath: str) -> bool:
    """判断是否为视频或音频文件（音频提取页的扫描/拖放范围）"""
    return is_video_file(filepath) or is_audio_file(filepath)




# ==================== 视频信息 (ffprobe) ====================

def _display_orientation(stream, width, height):
    """按播放时的像素宽高比与旋转矩阵判断，方形画面不归到横屏。"""
    if width <= 0 or height <= 0:
        return "未知"
    ratio = stream.get("sample_aspect_ratio")
    if isinstance(ratio, str) and re.fullmatch(r"[1-9]\d{0,8}:[1-9]\d{0,8}", ratio):
        x, y = map(int, ratio.split(":"))
        width, height = width * x, height * y
    tags = stream.get("tags") or {}
    rotation = tags.get("rotate", 0) if isinstance(tags, dict) else 0
    for side in stream.get("side_data_list") or ():
        if isinstance(side, dict) and "rotation" in side:
            rotation = side["rotation"]
            break
    try:
        angle = float(rotation) % 360
    except (TypeError, ValueError, OverflowError):
        return "未知"
    if angle in (90, 270):
        width, height = height, width
    elif angle not in (0, 180):
        return "未知"
    return "竖屏" if height > width else "横屏" if width > height else "方形"


def get_video_info(file_path: str, *, cancel=None, display_orientation=False) -> dict:
    """获取视频详细信息（分辨率、时长、编码等）"""
    import math
    from .media_process import run_media
    try:
        cmd = [
            find_ffprobe_exe(), "-v", "quiet",
            "-print_format", "json",
            "-show_format", "-show_streams",
            file_path
        ]
        result = run_media(cmd, probe=True, timeout=30, capture_output=True,
                           max_output_bytes=4 * 1024 * 1024, check=True, cancel=cancel)
        data = json.loads(result.stdout.decode("utf-8"))
        if (not isinstance(data, dict) or not isinstance(data.get("streams"), list)
                or any(not isinstance(s, dict) for s in data["streams"])
                or not isinstance(data.get("format", {}), dict)):
            return {"error": "ffprobe 输出结构无效"}

        video_stream = None
        audio_stream = None
        for stream in data.get("streams", []):
            if stream.get("codec_type") == "video" and video_stream is None:
                if display_orientation and (stream.get("disposition") or {}).get("attached_pic"):
                    continue
                video_stream = stream
            elif stream.get("codec_type") == "audio" and audio_stream is None:
                audio_stream = stream

        if not video_stream:
            return {"error": "未找到视频流"}

        width = int(video_stream.get("width", 0))
        height = int(video_stream.get("height", 0))
        duration = float(data.get("format", {}).get("duration", 0))
        bit_rate = int(data.get("format", {}).get("bit_rate", 0))
        codec = video_stream.get("codec_name", "unknown")
        fps_str = video_stream.get("r_frame_rate", "0/1")
        if "/" in fps_str:
            num, den = fps_str.split("/")
            fps = round(float(num) / float(den), 2) if float(den) != 0 else 0
        else:
            fps = float(fps_str)
        if not math.isfinite(duration) or not math.isfinite(fps):
            return {"error": "ffprobe 输出包含无效数值"}

        file_size = int(data.get("format", {}).get("size", 0))
        orientation = "竖屏" if height > width else "横屏"
        if display_orientation:
            orientation = _display_orientation(video_stream, width, height)

        info = {
            "width": width,
            "height": height,
            "resolution": f"{width}x{height}",
            "duration": duration,
            "duration_str": f"{int(duration // 3600):02d}:{int((duration % 3600) // 60):02d}:{int(duration % 60):02d}",
            "bit_rate": bit_rate,
            "bit_rate_str": f"{bit_rate / 1000:.0f} kbps" if bit_rate else "未知",
            "codec": codec,
            "fps": fps,
            "file_size": file_size,
            "file_size_str": format_size(file_size) if file_size else "未知",
            "orientation": orientation,
            "has_audio": audio_stream is not None,
            "audio_codec": audio_stream.get("codec_name", "") if audio_stream else "",
        }
        return info
    except Exception:
        return {"error": "无法读取视频信息，请检查文件与 ffprobe"}


# ==================== 视频截图 ====================

def capture_video_frame(file_path: str, output_path: str = None, time_seconds: float = None,
                        *, cancel=None) -> str:
    """截取视频的一帧画面，返回截图路径"""
    import tempfile
    import math
    from .media_process import run_media
    from .image_safety import image_metadata
    from .media_file_guard import locked_directory, valid_name

    def checkpoint():
        if cancel is not None and cancel():
            raise RuntimeError("已停止取帧")

    try:
        if cancel is not None and not callable(cancel):
            return ""
        checkpoint()
        if time_seconds is not None and (isinstance(time_seconds, bool)
                or not isinstance(time_seconds, (int, float))
                or not math.isfinite(time_seconds) or not 0 <= time_seconds <= 604800):
            return ""
        if output_path is None:
            output_path = os.path.join(tempfile.gettempdir(), f"thumb_{os.path.basename(file_path)}.jpg")
        output_path = os.fspath(output_path)
        if (type(output_path) is not str or not output_path or "\0" in output_path
                or ".." in output_path.replace("\\", "/").split("/")):
            return ""
        target = Path(os.path.abspath(output_path))
        formats = {".jpg": ("mjpeg", "JPEG"), ".jpeg": ("mjpeg", "JPEG"),
                   ".png": ("png", "PNG"), ".bmp": ("bmp", "BMP"),
                   ".tif": ("tiff", "TIFF"), ".tiff": ("tiff", "TIFF"),
                   ".webp": ("libwebp", "WEBP"), ".gif": ("gif", "GIF")}
        if not valid_name(target.name) or target.suffix.lower() not in formats:
            return ""
        codec, kind = formats[target.suffix.lower()]

        # 先获取时长
        info = get_video_info(file_path, cancel=cancel)
        checkpoint()
        duration = info.get("duration", 0)

        # 默认截取 10% 位置或 30 秒
        if time_seconds is None:
            time_seconds = min(duration * 0.1, 30) if duration > 0 else 5

        cmd = [
            find_ffmpeg_exe(),
            "-ss", str(time_seconds),
            "-i", file_path,
            "-vframes", "1",
            "-q:v", "2",
            "-hide_banner",
            "-loglevel", "error",
            "-f", "image2pipe", "-vcodec", codec, "pipe:1"
        ]
        result = run_media(cmd, capture_output=True, timeout=30, cancel=cancel,
                           max_output_bytes=20 * 1024 * 1024, check=True)
        checkpoint()
        if result.returncode != 0:
            return ""
        data = result.stdout or b""
        image = image_metadata(data, max_frames=1, max_total_pixels=40_000_000,
                               allowed_formats=(kind,), timeout=10.0, check=checkpoint)
        if image["format"] != kind or image["frames"] != 1:
            return ""
        # Parent components stay pinned during atomic publication. No bytes are
        # written to the old image; a failed/cancelled extraction preserves it.
        with locked_directory(target.parent) as directory:
            directory.check(target.name, missing_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".fmjj-frame-", suffix=".tmp",
                                              dir=directory.path)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                checkpoint()
                os.replace(temporary, target)
                temporary = None
            finally:
                if temporary is not None:
                    os.unlink(temporary)
        return output_path
    except Exception:
        return ""
