"""
媒体文件信息提取模块
提取图片和视频的元数据信息（格式、分辨率、大小、时长等）

与源版本的差异（去 OpenCV）：
- 视频元数据：cv2.VideoCapture → ffprobe JSON（走工具箱统一定位器
  toolbox.utils.find_ffprobe_exe：系统 PATH → 全局设置「FFmpeg 位置」）
- 视频首帧：ffmpeg 抽帧优先（源实现已有），cv2 回退删除——ffmpeg 不在场时返回 None
- LIVP 使用有界 ZIP 读取；HEIC 解码仍由 pillow-heif 提供
"""

import os
import json
import math
import tempfile
import subprocess
from pathlib import Path
from datetime import datetime
from typing import Dict, Optional
from PIL import Image
from archive_safety import ArchiveSafetyError, BoundedZip, decode_image, safe_component
from image_sorter.constants import SIZE_UNITS, SIZE_UNIT_STEP, BITRATE_UNITS, BITRATE_UNIT_STEP
from image_sorter.exceptions import CorruptedFileException
from image_sorter._log import logger

try:
    from toolbox.utils import find_ffmpeg_exe, find_ffprobe_exe
except Exception:  # 安全定位器不可用时禁用外部媒体处理，不回退 PATH
    find_ffmpeg_exe = None
    find_ffprobe_exe = None

# HEIC support
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIC_SUPPORTED = True
except ImportError:
    HEIC_SUPPORTED = False
    logger.info("pillow-heif未安装，HEIC格式不受支持")


LIVE_PHOTO_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".webp", ".bmp"}
LIVE_PHOTO_VIDEO_SUFFIXES = {".mov", ".mp4", ".avi", ".m4v", ".flv"}
MAX_LIVP_ARCHIVE_BYTES = 512 * 1024**2
MAX_LIVP_IMAGE_BYTES = 64 * 1024**2
MAX_LIVP_VIDEO_BYTES = 512 * 1024**2
MAX_LIVP_TOTAL_BYTES = 768 * 1024**2
MAX_LIVP_ENTRIES = 128
MAX_LIVP_RATIO = 300
MAX_LIVP_PIXELS = 32 * 1024**2


_LIVE_PHOTO_UNCERTAIN = []


class LivePhotoVideoError(ValueError):
    """Strict callers can distinguish rejection from unknown resource close."""
    def __init__(self, cleanup_ok):
        super().__init__('LIVP 视频格式、预算、校验或收尾未通过')
        self._cleanup_ok = cleanup_ok is True

    @property
    def cleanup_ok(self):
        return self._cleanup_ok


def live_photo_cache_path(file_path, cache_root):
    """The desktop's existing permanent live-cache naming, without IO."""
    safe = ''.join(c if c.isalnum() else '_' for c in str(file_path))
    if len(safe) > 120:
        safe = safe[-120:]
    return Path(cache_root) / 'live' / (safe + '.mp4')


class _CheckedLiveArchive(BoundedZip):
    """Add cooperative use-case checks to the one existing ZIP reader."""
    def __init__(self, *args, check, charge, **kwargs):
        if (check is not None and not callable(check)
                or charge is not None and not callable(charge)):
            raise ArchiveSafetyError()
        self._prepare_check, self._prepare_charge = check, charge
        self._archive_charged = False
        super().__init__(*args, **kwargs)

    def _external_check(self):
        if self._prepare_check is not None and self._prepare_check() is not None:
            raise ArchiveSafetyError()

    def check(self):
        self._external_check()
        super().check()
        if not self._archive_charged:
            self._archive_charged = True
            if self._prepare_charge is not None:
                # The exact input has been pinned, but no directory bytes
                # have been read yet. This reservation covers tail/central
                # directory rescans and the selected compressed member.
                size = self.stamp[2]
                if type(size) is not int or not 0 < size <= self.max_archive:
                    raise ArchiveSafetyError()
                if self._prepare_charge(4 * size + 262144) is not None:
                    raise ArchiveSafetyError()
                self._external_check()
                super().check()


def _live_archive(path, *, check=None, charge=None):
    options = dict(max_archive=MAX_LIVP_ARCHIVE_BYTES,
                   max_entries=MAX_LIVP_ENTRIES,
                   max_member=max(MAX_LIVP_IMAGE_BYTES, MAX_LIVP_VIDEO_BYTES),
                   max_total=MAX_LIVP_TOTAL_BYTES, max_ratio=MAX_LIVP_RATIO, seconds=60)
    if check is None and charge is None:
        return BoundedZip(path, **options)
    return _CheckedLiveArchive(path, check=check, charge=charge, **options)


class _ProbeUnavailable(Exception):
    """ffprobe 不在场（工具缺失），无法探测视频元数据。"""


class MediaInfoExtractor:
    """媒体文件信息提取器"""

    @staticmethod
    def format_file_size(size_bytes: int) -> str:
        """
        格式化文件大小

        Args:
            size_bytes: 字节大小

        Returns:
            格式化后的大小字符串（如 "2.5MB"）
        """
        size = float(size_bytes)
        for unit in SIZE_UNITS:
            if size < SIZE_UNIT_STEP or unit == SIZE_UNITS[-1]:
                return f"{size:.2f}{unit}"
            size /= SIZE_UNIT_STEP
        return f"{size_bytes}B"

    @staticmethod
    def format_bitrate(bitrate_bps: int) -> str:
        """
        格式化码率

        Args:
            bitrate_bps: 比特率（bps）

        Returns:
            格式化后的码率字符串（如 "1.5Mbps"）
        """
        bitrate = float(bitrate_bps)
        for unit in BITRATE_UNITS:
            if bitrate < BITRATE_UNIT_STEP or unit == BITRATE_UNITS[-1]:
                return f"{bitrate:.0f}{unit}"
            bitrate /= BITRATE_UNIT_STEP
        return f"{bitrate_bps}bps"

    @staticmethod
    def format_duration(seconds: float) -> str:
        """
        格式化时长

        Args:
            seconds: 秒

        Returns:
            格式化后的时长字符串（如 "01:20:30"）
        """
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)

        if hours > 0:
            return f"{hours:02d}:{minutes:02d}:{secs:02d}"
        else:
            return f"{minutes:02d}:{secs:02d}"

    @staticmethod
    def get_creation_time(file_path: Path) -> str:
        """
        获取文件创建时间

        Args:
            file_path: 文件路径

        Returns:
            格式化的创建时间字符串
        """
        try:
            create_timestamp = os.path.getctime(file_path)
            create_time = datetime.fromtimestamp(create_timestamp)
            return create_time.strftime('%Y-%m-%d %H:%M:%S')
        except Exception:
            return "未知"

    @staticmethod
    def get_modification_time(file_path: Path) -> str:
        """
        获取文件修改时间
        """
        try:
            mod_timestamp = os.path.getmtime(file_path)
            mod_time = datetime.fromtimestamp(mod_timestamp)
            return mod_time.strftime('%Y-%m-%d %H:%M:%S')
        except Exception:
            return "未知"

    @staticmethod
    def _extract_exif(metadata: dict) -> Dict[str, str]:
        """提取图片的 Exif 详细信息"""
        exif_info = {}
        try:
            # 获取 Exif 数据
            exif_data = metadata['exif']
            if not exif_data:
                return exif_info

            # 先拿基础项 (0x010f: Make, 0x0110: Model, 0x0131: Software)
            base_tags = {
                'Make': "制造商",
                'Model': "相机型号",
                'Software': "软件",
            }
            for tag_id, label in base_tags.items():
                if tag_id in exif_data:
                    exif_info[label] = str(exif_data[tag_id]).strip()

            # 拿子项 (拍摄参数，通常在 0x8769 子分支)
            try:
                detailed_exif = exif_data
                detail_tags = {
                    'DateTimeOriginal': "拍摄时间",
                    'ExposureTime': "曝光时间",
                    'FNumber': "光圈",
                    'ISOSpeedRatings': "ISO",
                    'FocalLength': "焦距",
                    'LensModel': "镜头型号"
                }
                for tag_id, label in detail_tags.items():
                    if tag_id in detailed_exif:
                        val = detailed_exif[tag_id]
                        # 格式化处理
                        if label == "光圈":
                            exif_info[label] = f"f/{float(val):.1f}"
                        elif label == "拍摄时间":
                            exif_info[label] = MediaInfoExtractor._format_exif_datetime(str(val).strip())
                        elif label == "曝光时间":
                            f_val = float(val)
                            if f_val < 1.0 and f_val > 0:
                                exif_info[label] = f"1/{round(1/f_val)} s"
                            else:
                                exif_info[label] = f"{f_val} s"
                        elif label == "焦距":
                            exif_info[label] = f"{float(val):.1f} mm"
                        else:
                            exif_info[label] = str(val).strip()
            except Exception:
                pass

        except Exception as e:
            logger.debug(f"解析Exif失败: {e}")

        return exif_info

    @staticmethod
    def _format_exif_datetime(raw_value: str) -> str:
        """将 Exif 时间格式 `YYYY:MM:DD HH:MM:SS` 标准化为 `YYYY-MM-DD HH:MM:SS`。"""
        raw = (raw_value or "").strip().replace("\x00", "")
        if not raw:
            return ""
        try:
            dt = datetime.strptime(raw, "%Y:%m:%d %H:%M:%S")
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            # 兼容：仅替换日期部分的两个冒号
            if len(raw) >= 10 and raw[4] == ":" and raw[7] == ":":
                return f"{raw[:4]}-{raw[5:7]}-{raw[8:]}"
            return raw

    @staticmethod
    def get_grouping_datetime(file_path: Path) -> Optional[datetime]:
        """获取用于分组展示的时间。

        优先级：Exif 拍摄时间（可用时） > 文件创建时间。
        """

        try:
            suffix = file_path.suffix.lower()
        except Exception:
            suffix = ""

        # 仅对常见图片尝试 Exif
        if suffix in {".jpg", ".jpeg", ".heic", ".heif", ".png", ".webp", ".bmp"}:
            try:
                from toolbox.image_safety import image_metadata
                exif = image_metadata(file_path)['exif']
                raw = str(exif.get('DateTimeOriginal') or '').strip()
                if raw:
                    formatted = MediaInfoExtractor._format_exif_datetime(raw)
                    try:
                        return datetime.strptime(formatted, "%Y-%m-%d %H:%M:%S")
                    except Exception:
                        pass
            except Exception:
                pass

        try:
            return datetime.fromtimestamp(os.path.getctime(file_path))
        except Exception:
            return None

    @staticmethod
    def resolve_ffmpeg_binary() -> Optional[str]:
        """查找可用 ffmpeg（工具箱统一定位器：PATH → 全局设置自定义位置）。

        定位器找不到真实文件时返回 None（其内部回退的裸命令名 "ffmpeg" 不返回，
        避免 subprocess FileNotFoundError）。
        """
        try:
            exe = find_ffmpeg_exe() if find_ffmpeg_exe else None
        except Exception:
            return None
        if not exe:
            return None
        if exe in ("ffmpeg", "ffmpeg.exe"):
            return None
        return exe

    @staticmethod
    def resolve_ffprobe_binary() -> Optional[str]:
        """查找可用 ffprobe（工具箱统一定位器；找不到返回 None）。"""
        try:
            exe = find_ffprobe_exe() if find_ffprobe_exe else None
        except Exception:
            return None
        if not exe:
            return None
        if exe in ("ffprobe", "ffprobe.exe"):
            return None
        return exe

    @staticmethod
    def _extract_video_first_frame_by_ffmpeg(file_path: Path) -> Optional[Image.Image]:
        """
        使用 ffmpeg 抽关键帧，避免对超大视频走全链路解码。
        """
        ffmpeg_bin = MediaInfoExtractor.resolve_ffmpeg_binary()
        if not ffmpeg_bin:
            return None

        seek_positions = [0.1, 1.0]
        for seek in seek_positions:
            try:
                from toolbox.media_runtime import media_process_environment
                from toolbox.media_stream_input import media_input
                from toolbox.media_stream_process import pinned_media_executable
                from toolbox.subprocess_guard import run
                with pinned_media_executable(ffmpeg_bin) as executable:
                    with media_input(str(Path(file_path).absolute()), timeout=20) as source:
                        result = run(
                            [executable, "-nostdin", "-v", "error", "-ss", f"{seek:.1f}",
                             "-max_pixels", str(MAX_LIVP_PIXELS),
                             *source.input_args, "-frames:v", "1", "-vf",
                             "scale=960:-2:flags=lanczos:force_original_aspect_ratio=decrease",
                             "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                            env=media_process_environment(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=20, check=False, max_output_bytes=8 * 1024 * 1024,
                        )
                if result.returncode != 0 or (not result.stdout):
                    continue
                return decode_image(result.stdout, max_bytes=8 * 1024 * 1024,
                                    max_pixels=MAX_LIVP_PIXELS)
            except Exception:
                continue
        return None

    @staticmethod
    def extract_image_info(file_path: Path) -> Dict[str, str]:
        """
        提取图片文件信息

        Args:
            file_path: 图片文件路径

        Returns:
            图片信息字典
        """
        try:
            suffix = file_path.suffix.lower()

            exif_data: Dict[str, str] = {}
            if suffix == ".livp":
                live_cover = MediaInfoExtractor.extract_live_photo_cover(file_path)
                if live_cover is None:
                    raise CorruptedFileException(str(file_path))
                width, height = live_cover.size
                format_ = "LIVP"
            else:
                from toolbox.image_safety import image_metadata
                metadata = image_metadata(file_path)
                width, height = metadata['width'], metadata['height']
                format_ = metadata['format'] or file_path.suffix[1:].upper()
                exif_data = MediaInfoExtractor._extract_exif(metadata)

            file_size = file_path.stat().st_size
            create_time = MediaInfoExtractor.get_creation_time(file_path)
            mod_time = MediaInfoExtractor.get_modification_time(file_path)

            info = {
                '格式': format_,
                '分辨率': f"{width}×{height}",
                '文件大小': MediaInfoExtractor.format_file_size(file_size),
                '创建时间': create_time,
                '修改时间': mod_time
            }

            # 注入额外信息（Exif等）
            if exif_data:
                info.update(exif_data)

            return info
        except Exception as e:
            logger.log_file_corrupted(str(file_path), str(e))
            raise CorruptedFileException(str(file_path))

    @staticmethod
    def extract_live_photo_cover(file_path: Path) -> Optional[Image.Image]:
        """
        提取 LIVP 实况图片封面（优先图片，其次视频首帧）

        Args:
            file_path: LIVP 文件路径

        Returns:
            PIL Image 对象，失败返回 None
        """
        result = None
        try:
            if file_path.suffix.lower() != ".livp":
                return None

            with _live_archive(file_path) as archive:
                entries = [name for name, item in archive.infos.items() if not item.is_dir()]
                image_entry = MediaInfoExtractor._find_archive_entry(entries, LIVE_PHOTO_IMAGE_SUFFIXES)
                if image_entry:
                    data = archive.read(image_entry, limit=MAX_LIVP_IMAGE_BYTES)
                    result = decode_image(data, max_bytes=MAX_LIVP_IMAGE_BYTES, max_pixels=MAX_LIVP_PIXELS)
                    archive.check()
                else:
                    video_entry = MediaInfoExtractor._find_archive_entry(entries, LIVE_PHOTO_VIDEO_SUFFIXES)
                    if video_entry:
                        from toolbox.archive_output import ArchiveTemporaryDirectory

                        suffix = Path(video_entry).suffix.lower()
                        name = "recording" + suffix
                        temporary = ArchiveTemporaryDirectory(Path(tempfile.gettempdir()))
                        try:
                            if not temporary.open():
                                raise ArchiveSafetyError()
                            with temporary.writer(name, MAX_LIVP_VIDEO_BYTES, check=archive.check) as output:
                                archive.copy(video_entry, output, limit=MAX_LIVP_VIDEO_BYTES)
                            # The owner seals the exact written bytes before
                            # exposing a read-pinned input to the media boundary.
                            archive.check()
                            frame = MediaInfoExtractor.extract_video_first_frame(Path(temporary.path) / name)
                            if frame is not None:
                                try:
                                    if frame.width * frame.height > MAX_LIVP_PIXELS:
                                        raise ArchiveSafetyError()
                                    result = frame.convert("RGB")
                                    result.info.clear()
                                finally:
                                    frame.close()
                            archive.check()
                        finally:
                            if not temporary.close():
                                raise ArchiveSafetyError()
            # Returning only after all contexts exit makes cleanup failures
            # invalidate the image instead of silently returning stale success.
            return result
        except Exception:
            if result is not None:
                result.close()
            logger.error("LIVP 封面格式或资源限制不安全")

        return None

    @staticmethod
    def extract_live_photo_video(file_path: Path, output_path: Path, *,
                                 keep_pinned=False, check=None, charge=None, strict=False):
        """One bounded publication implementation; strict consumers own cleanup."""
        outputs = archive = published = None
        output_close_attempted = output_close_ok = False

        def close_outputs():
            nonlocal output_close_attempted, output_close_ok
            if not output_close_attempted:
                output_close_attempted = True
                try:
                    output_close_ok = outputs.close() is True
                except BaseException:
                    output_close_ok = False
            return output_close_ok

        try:
            if (type(keep_pinned) is not bool or type(strict) is not bool
                    or check is not None and not callable(check)
                    or charge is not None and not callable(charge)
                    or file_path.suffix.lower() != '.livp'):
                raise ArchiveSafetyError()
            if check is not None and check() is not None:
                raise ArchiveSafetyError()
            archive = (_live_archive(file_path) if check is None and charge is None
                       else _live_archive(file_path, check=check, charge=charge))
            # Retain the archive object even if __enter__ fails, so its first
            # cleanup result remains visible to the strict caller.
            with archive:
                entries = [name for name, item in archive.infos.items() if not item.is_dir()]
                video_entry = MediaInfoExtractor._find_archive_entry(entries, LIVE_PHOTO_VIDEO_SUFFIXES)
                if not video_entry:
                    raise ArchiveSafetyError()
                video_size = archive.infos[video_entry].file_size
                if type(video_size) is not int or not 0 < video_size <= MAX_LIVP_VIDEO_BYTES:
                    raise ArchiveSafetyError()
                archive.check()
                if charge is not None:
                    # Reserve before decompression, stage writes and the
                    # final seal/cache digest. Legacy unpinned cache reuse
                    # compares both the staged and existing output digests.
                    copies = 3 if keep_pinned else 4
                    if charge(copies * (video_size + 1)) is not None:
                        raise ArchiveSafetyError()
                    archive.check()
                video_suffix = (Path(video_entry).suffix or output_path.suffix or '.mp4').lower()
                if output_path.suffix.lower() != video_suffix:
                    output_path = output_path.with_suffix(video_suffix)
                output_path = Path(output_path)
                safe_component(output_path.name, max_length=240)
                from toolbox.archive_output import ArchiveOutputDirectory

                outputs = ArchiveOutputDirectory(output_path.parent, create=True)
                if not outputs.open():
                    raise ArchiveSafetyError()
                with outputs.stage(MAX_LIVP_VIDEO_BYTES, check=archive.check) as staged:
                    archive.copy(video_entry, staged, limit=video_size)
                    staged.flush()
                    archive.check()
                    publish = staged.publish_pinned if keep_pinned else staged.publish
                    published = publish(output_path.name, reuse=True)
            if check is not None and check() is not None:
                raise ArchiveSafetyError()
            if keep_pinned:
                published.check()
            elif close_outputs() is not True:
                raise ArchiveSafetyError()
            if check is not None and check() is not None:
                raise ArchiveSafetyError()
            if keep_pinned:
                published.check()
            outputs = None
            return published
        except BaseException as error:
            cleanup_ok = archive is None or archive.cleanup_ok is True
            if outputs is not None:
                try:
                    cleanup_ok = (outputs.cleanup_ok is True and
                                  close_outputs() is True) and cleanup_ok
                except BaseException:
                    cleanup_ok = False
            if not cleanup_ok:
                # Never retry an unknown close or release its caller's slot.
                _LIVE_PHOTO_UNCERTAIN.append((archive, outputs, published))
            if strict is True:
                raise LivePhotoVideoError(cleanup_ok) from None
            logger.error('LIVP 视频格式或资源限制不安全')
            if not isinstance(error, Exception):
                raise
            return None

    @staticmethod
    def _find_archive_entry(entries: list, allowed_suffixes: set) -> Optional[str]:
        """在压缩包条目中查找首个指定后缀文件"""
        for name in entries:
            suffix = Path(name).suffix.lower()
            if suffix in allowed_suffixes:
                return name
        return None

    @staticmethod
    def _probe_video_meta(file_path: Path) -> Optional[dict]:
        """ffprobe 提取视频元数据。

        Returns:
            {codec, width, height, fps, duration, bitrate}；无视频流/解析失败返回 None

        Raises:
            _ProbeUnavailable: ffprobe 不在场
        """
        ffprobe_bin = MediaInfoExtractor.resolve_ffprobe_binary()
        if not ffprobe_bin:
            raise _ProbeUnavailable()

        try:
            from toolbox.media_runtime import media_process_environment
            from toolbox.media_stream_input import media_input
            from toolbox.media_stream_process import pinned_media_executable
            from toolbox.subprocess_guard import run
            with pinned_media_executable(ffprobe_bin, probe=True) as executable:
                with media_input(str(Path(file_path).absolute()), timeout=20) as source:
                    result = run(
                        [executable, "-v", "error", "-print_format", "json",
                         "-show_format", "-show_streams", *source.input_args],
                        env=media_process_environment(),
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        timeout=20, check=False, max_output_bytes=4 * 1024 * 1024,
                    )
        except Exception:
            logger.info("ffprobe 受控探测失败")
            return None

        if result.returncode != 0 or not result.stdout:
            return None

        try:
            data = json.loads(result.stdout.decode("utf-8", "ignore"))
        except Exception:
            return None

        if (not isinstance(data, dict) or not isinstance(data.get("streams"), list)
                or any(not isinstance(s, dict) for s in data["streams"])
                or not isinstance(data.get("format", {}), dict)):
            return None

        streams = data.get("streams") or []
        video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
        if video_stream is None:
            return None

        fmt = data.get("format") or {}

        def _parse_fps(raw) -> float:
            try:
                text = str(raw or "").strip()
                if not text:
                    return 0.0
                if "/" in text:
                    num, den = text.split("/", 1)
                    num_f, den_f = float(num), float(den)
                    return num_f / den_f if den_f else 0.0
                return float(text)
            except Exception:
                return 0.0

        try:
            duration = float(fmt.get("duration") or video_stream.get("duration") or 0.0)
        except (TypeError, ValueError):
            duration = 0.0
        try:
            bitrate = int(fmt.get("bit_rate") or 0)
        except (TypeError, ValueError):
            bitrate = 0

        fps = _parse_fps(video_stream.get("r_frame_rate") or video_stream.get("avg_frame_rate"))
        if not math.isfinite(duration) or not math.isfinite(fps) or duration < 0 or fps < 0:
            return None

        return {
            "codec": str(video_stream.get("codec_name") or "未知"),
            "width": int(video_stream.get("width") or 0),
            "height": int(video_stream.get("height") or 0),
            "fps": fps,
            "duration": duration,
            "bitrate": bitrate,
        }

    @staticmethod
    def extract_video_info(file_path: Path) -> Dict[str, str]:
        """
        提取视频文件信息（ffprobe）

        Args:
            file_path: 视频文件路径

        Returns:
            视频信息字典

        Raises:
            CorruptedFileException: ffprobe 在场但探测失败（视为损坏文件）
        """
        try:
            probe_available = True
            meta = None
            try:
                meta = MediaInfoExtractor._probe_video_meta(file_path)
            except _ProbeUnavailable:
                probe_available = False

            # ffprobe 在场但探测失败 / 无视频流 → 损坏
            if probe_available and meta is None:
                raise CorruptedFileException(str(file_path))

            file_size = file_path.stat().st_size
            info = {
                '文件大小': MediaInfoExtractor.format_file_size(file_size),
                '创建时间': MediaInfoExtractor.get_creation_time(file_path),
                '修改时间': MediaInfoExtractor.get_modification_time(file_path),
            }

            if meta is None:
                # ffprobe 不在场：降级返回基础信息（不判损坏，由 UI 提示补装）
                info['格式'] = file_path.suffix[1:].upper()
                return info

            duration = meta["duration"]
            bitrate_int = int(meta["bitrate"]) if meta["bitrate"] > 0 else 0
            if bitrate_int <= 0 and duration > 0:
                # 取不到码率：用文件大小估算
                bitrate_int = int(max(file_size * 8 / duration, 0))

            info['格式'] = file_path.suffix[1:].upper()
            info['编码'] = meta["codec"]
            info['分辨率'] = f"{meta['width']}×{meta['height']}"
            info['帧率'] = f"{meta['fps']:.2f} fps"
            info['时长'] = MediaInfoExtractor.format_duration(duration)
            if bitrate_int > 0:
                info['码率'] = MediaInfoExtractor.format_bitrate(bitrate_int)

            return info

        except CorruptedFileException:
            raise
        except Exception as e:
            logger.log_file_corrupted(str(file_path), str(e))
            raise CorruptedFileException(str(file_path))

    @staticmethod
    def extract_video_first_frame(file_path: Path) -> Optional[Image.Image]:
        """
        提取视频第一帧作为封面（ffmpeg 抽帧；不依赖 OpenCV）

        Args:
            file_path: 视频文件路径

        Returns:
            PIL Image对象，失败返回None
        """
        try:
            return MediaInfoExtractor._extract_video_first_frame_by_ffmpeg(file_path)
        except Exception as e:
            logger.log_exception(e, f"提取视频首帧失败: {file_path}")
            return None
