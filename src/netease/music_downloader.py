"""音乐下载器模块

提供网易云音乐下载功能，包括：
- 音乐信息获取
- 文件下载到本地
- 内存下载
- 音乐标签写入
- 异步下载支持
"""

import os
import time
from contextlib import contextmanager
from typing import Optional
from pathlib import Path
from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlsplit

import requests
from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, TIT2, TPE1, TALB, TRCK, APIC
from mutagen.mp4 import MP4

from .music_api import NeteaseAPI, APIException, _request_error_code, _same_song_id
from .cookie_manager import CookieManager, parse_cookie_string


class AudioFormat(Enum):
    """音频格式枚举"""
    MP3 = "mp3"
    FLAC = "flac"
    M4A = "m4a"




@dataclass
class MusicInfo:
    """音乐信息数据类"""
    id: int
    name: str
    artists: str
    album: str
    pic_url: str
    duration: int
    track_number: int
    download_url: str
    file_type: str
    file_size: int
    quality: str
    lyric: str = ""
    tlyric: str = ""
    warning_message: str = ""


@dataclass
class DownloadResult:
    """下载结果数据类"""
    success: bool
    file_path: Optional[str] = None
    file_size: int = 0
    error_message: str = ""
    music_info: Optional[MusicInfo] = None
    cancelled: bool = False
    error_code: str = ""


class DownloadException(Exception):
    """下载异常类"""
    def __init__(self, message: str, *, error_code: str = ""):
        super().__init__(message)
        self.error_code = error_code


MAX_AUDIO_BYTES = 512 * 1024 * 1024
MAX_COVER_BYTES = 20 * 1024 * 1024
_MEDIA_HOST = "music.126.net"
_MEDIA_CHUNK_BYTES = 64 * 1024


class _MediaTransferInterrupted(DownloadException):
    def __init__(self, message: str):
        super().__init__(message, error_code="media_transfer")


class _IncompleteMediaTransfer(DownloadException):
    def __init__(self, message: str):
        super().__init__(message, error_code="media_transfer")


class _DownloadCancelled(DownloadException):
    def __init__(self, message: str):
        super().__init__(message, error_code="cancelled")


def _check_cancel(cancel_event) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise _DownloadCancelled("下载已取消")


def _validate_media_url(url: str) -> None:
    """Reject non-HTTPS and non-NetEase CDN targets before opening a socket."""
    if (not isinstance(url, str) or not url or len(url) > 8192
            or any(ord(char) <= 0x20 or ord(char) == 0x7f for char in url)):
        raise DownloadException("媒体下载地址无效", error_code="unsafe_target")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except (TypeError, ValueError):
        raise DownloadException("媒体下载地址无效", error_code="unsafe_target") from None
    host = (parsed.hostname or "").lower()
    if (parsed.scheme.lower() != "https" or not host
            or (host != _MEDIA_HOST and not host.endswith(f".{_MEDIA_HOST}"))
            or port not in (None, 443) or parsed.username is not None
            or parsed.password is not None or parsed.fragment):
        raise DownloadException("媒体下载目标不受支持", error_code="unsafe_target")


@contextmanager
def _open_bounded_media_response(url: str, *, timeout: tuple[int, int],
                                 max_bytes: int, cancel_event=None):
    _check_cancel(cancel_event)
    _validate_media_url(url)
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes <= 0:
        raise DownloadException("媒体响应大小限制无效")
    with requests.Session() as session:
        response = None
        try:
            try:
                # A fresh session has no API Cookie jar; redirects never carry
                # credentials or move the request to an unreviewed host.
                response = session.get(
                    url, stream=True, timeout=timeout, allow_redirects=False)
            except requests.exceptions.SSLError:
                _check_cancel(cancel_event)
                raise DownloadException(
                    "媒体服务 TLS 校验失败", error_code="tls") from None
            except (requests.ConnectionError, requests.Timeout) as exc:
                _check_cancel(cancel_event)
                code = _request_error_code(exc)
                if code != "network":
                    message = ("媒体服务 TLS 校验失败" if code == "tls"
                               else "媒体服务请求失败")
                    raise DownloadException(message, error_code=code) from None
                raise _MediaTransferInterrupted("媒体传输连接失败") from None
            except requests.RequestException:
                _check_cancel(cancel_event)
                raise DownloadException("媒体服务请求失败") from None

            _check_cancel(cancel_event)
            if 300 <= response.status_code < 400:
                raise DownloadException("媒体服务返回重定向，已拒绝请求",
                                        error_code="unsafe_target")
            try:
                response.raise_for_status()
            except requests.RequestException:
                raise DownloadException("媒体服务拒绝请求",
                                        error_code="api_response") from None

            content_length = response.headers.get("Content-Length")
            if content_length is not None:
                content_length = content_length.strip()
                if (len(content_length) > len(str(max_bytes))
                        or not content_length.isascii() or not content_length.isdecimal()
                        or int(content_length) > max_bytes):
                    raise DownloadException("媒体响应超过安全大小限制",
                                            error_code="api_response")
            yield response
        finally:
            if response is not None:
                response.close()


def _iter_bounded_media_chunks(response, max_bytes: int, cancel_event=None):
    total = 0
    try:
        chunks = iter(response.iter_content(chunk_size=_MEDIA_CHUNK_BYTES))
        while True:
            _check_cancel(cancel_event)
            try:
                chunk = next(chunks)
            except StopIteration:
                break
            _check_cancel(cancel_event)
            if not chunk:
                continue
            if not isinstance(chunk, (bytes, bytearray)):
                raise DownloadException("媒体响应格式无效")
            if total + len(chunk) > max_bytes:
                raise DownloadException("媒体响应超过安全大小限制")
            total += len(chunk)
            yield bytes(chunk)
    except requests.exceptions.SSLError:
        _check_cancel(cancel_event)
        raise DownloadException(
            "媒体服务 TLS 校验失败", error_code="tls") from None
    except (requests.ConnectionError, requests.Timeout,
            requests.exceptions.ChunkedEncodingError) as exc:
        _check_cancel(cancel_event)
        code = _request_error_code(exc)
        if code != "network":
            message = ("媒体服务 TLS 校验失败" if code == "tls"
                       else "媒体服务响应读取失败")
            raise DownloadException(message, error_code=code) from None
        raise _MediaTransferInterrupted("媒体传输中断") from None
    except requests.RequestException:
        _check_cancel(cancel_event)
        raise DownloadException("媒体服务响应读取失败") from None


def _expected_media_size(value) -> int:
    if value is None or value == "" or value == "0" or (type(value) is int and value == 0):
        return 0
    if isinstance(value, int) and not isinstance(value, bool):
        size = value
    elif (isinstance(value, str) and len(value) <= 20
            and value.isascii() and value.isdecimal()):
        size = int(value)
    else:
        raise DownloadException("媒体文件大小无效", error_code="api_response")
    if size < 0 or size > MAX_AUDIO_BYTES:
        raise DownloadException("媒体文件超过安全大小限制", error_code="api_response")
    return size


class MusicDownloader:
    """音乐下载器主类"""
    
    def __init__(self, download_dir: str = "download", max_concurrent: int = 3,
                 cookie_file: str = None, cookie_string: str = None):
        """
        初始化音乐下载器

        Args:
            download_dir: 下载目录
            max_concurrent: 最大并发下载数
            cookie_file: 旧 Cookie 文件路径（仅显式传入时读取）
            cookie_string: 内存中的 Cookie 字符串（优先于 cookie_file）
        """
        self.download_dir = Path(download_dir)
        self.download_dir.mkdir(exist_ok=True)
        self.max_concurrent = max_concurrent

        self._cookie_string = cookie_string if cookie_string is not None else ""
        self.cookie_manager = CookieManager(cookie_file) if cookie_file and cookie_string is None else None
        self.api = NeteaseAPI()
        
        # 支持的文件格式
        self.supported_formats = {
            'mp3': AudioFormat.MP3,
            'flac': AudioFormat.FLAC,
            'm4a': AudioFormat.M4A
        }
    
    def _sanitize_filename(self, filename: str) -> str:
        """清理文件名（统一走 toolbox.utils.sanitize_filename）。

        Args:
            filename: 原始文件名

        Returns:
            清理后的安全文件名
        """
        from toolbox.utils import sanitize_filename
        return sanitize_filename(filename, 200, "unknown", collapse_ws=False)
    
    def _determine_file_extension(self, url: str, content_type: str = "") -> str:
        """根据URL和Content-Type确定文件扩展名
        
        Args:
            url: 下载URL
            content_type: HTTP Content-Type头
            
        Returns:
            文件扩展名
        """
        # 首先尝试从URL获取
        if '.flac' in url.lower():
            return '.flac'
        elif '.mp3' in url.lower():
            return '.mp3'
        elif '.m4a' in url.lower():
            return '.m4a'
        
        # 从Content-Type获取
        content_type = content_type.lower()
        if 'flac' in content_type:
            return '.flac'
        elif 'mpeg' in content_type or 'mp3' in content_type:
            return '.mp3'
        elif 'mp4' in content_type or 'm4a' in content_type:
            return '.m4a'
        
        return '.mp3'  # 默认
    
    _QUALITY_FALLBACK = {
        "standard": [],
        "exhigh": ["standard"],
        "lossless": ["exhigh", "standard"],
        "hires": ["lossless", "exhigh", "standard"],
        "jyeffect": ["hires", "lossless", "exhigh", "standard"],
        "jymaster": ["jyeffect", "hires", "lossless", "exhigh", "standard"],
        "sky": ["jymaster", "jyeffect", "hires", "lossless", "exhigh", "standard"],
    }

    def get_music_info(self, music_id: int, quality: str = "jymaster",
                       cancel_event=None) -> MusicInfo:
        """获取音乐详细信息（音质无下载链接时自动降级重试）。"""
        chain = [quality] + self._QUALITY_FALLBACK.get(quality, [])
        last_error = None
        for q in chain:
            _check_cancel(cancel_event)
            try:
                if cancel_event is None:
                    return self._get_music_info_once(music_id, q)
                return self._get_music_info_once(music_id, q, cancel_event=cancel_event)
            except DownloadException as e:
                last_error = e
                # Only a typed missing-URL result permits quality downgrade.
                if e.error_code != "no_download_url":
                    raise
        raise DownloadException("网易云暂未提供该歌曲的下载地址",
                                error_code="no_download_url") from last_error

    def _get_music_info_once(self, music_id: int, quality: str, cancel_event=None) -> MusicInfo:
        """获取音乐详细信息（单次尝试，不降级）。"""
        try:
            _check_cancel(cancel_event)
            # 获取cookies：优先使用内存凭据，旧文件只在显式传入 cookie_file 时读取
            if self._cookie_string:
                cookies = parse_cookie_string(self._cookie_string)
            elif self.cookie_manager is not None:
                cookies = self.cookie_manager.parse_cookies()
            else:
                cookies = {}
            
            # 获取音乐URL信息
            url_result = self.api.get_song_url(music_id, quality, cookies)
            _check_cancel(cancel_event)
            data = url_result.get('data') if isinstance(url_result, dict) else None
            if data is None or not isinstance(data, list) or len(data) > 1:
                raise DownloadException("网易云歌曲地址响应无法识别",
                                        error_code="api_response")
            if not data:
                raise DownloadException("网易云暂未提供该歌曲的下载地址",
                                        error_code="no_download_url")
            
            song_data = data[0]
            if (not isinstance(song_data, dict)
                    or not _same_song_id(music_id, song_data.get('id'))):
                raise DownloadException("网易云歌曲地址响应无法识别",
                                        error_code="api_response")
            download_url = song_data.get('url', '')
            if not download_url:
                fee = song_data.get('fee')
                if type(fee) is not int or fee < 0:
                    raise DownloadException("网易云歌曲地址响应无法识别",
                                            error_code="api_response")
                if fee in (1, 4, 8):
                    raise DownloadException("网易云未授权该歌曲下载",
                                            error_code="entitlement_denied")
                if fee != 0:
                    # Unknown fee codes are not evidence that a lower quality is
                    # permitted. Stop instead of probing alternate quality tiers.
                    raise DownloadException("网易云歌曲地址响应无法识别",
                                            error_code="api_response")
                raise DownloadException("网易云暂未提供该歌曲的下载地址",
                                        error_code="no_download_url")
            
            # 获取音乐详情
            song_detail = self.api.get_song_detail(music_id)
            _check_cancel(cancel_event)
            if not song_detail or not song_detail.get('name'):
                raise DownloadException("网易云歌曲详情响应无法识别",
                                        error_code="api_response")
            if not _same_song_id(music_id, song_detail.get('id')):
                raise DownloadException("网易云歌曲详情响应无法识别",
                                        error_code="api_response")

            # Lyrics are optional. A rejected lyric request is never retried via
            # another endpoint or used as a reason to replace the audio source.
            warning_message = ''
            try:
                lyric_result = self.api.get_lyric(music_id, cookies)
            except APIException:
                _check_cancel(cancel_event)
                lyric_result = {}
                warning_message = '歌词暂未取得，音频已保存'
            _check_cancel(cancel_event)
            lyric = lyric_result.get('lrc', '') if lyric_result else ''
            tlyric = lyric_result.get('tlyric', '') if lyric_result else ''
            
            # 构建艺术家字符串
            artists = '/'.join(artist['name'] for artist in song_detail.get('ar', []))
            
            # 创建MusicInfo对象
            music_info = MusicInfo(
                id=music_id,
                name=song_detail.get('name', '未知歌曲'),
                artists=artists or '未知艺术家',
                album=song_detail.get('al', {}).get('name', '未知专辑'),
                pic_url=song_detail.get('al', {}).get('picUrl', ''),
                duration=song_detail.get('dt', 0) // 1000,  # 转换为秒
                track_number=song_detail.get('no', 0),
                download_url=download_url,
                file_type=song_data.get('type', 'mp3').lower(),
                file_size=song_data.get('size', 0),
                quality=song_data.get('level') or quality,
                lyric=lyric,
                tlyric=tlyric,
                warning_message=warning_message
            )
            
            return music_info
            
        except APIException as e:
            _check_cancel(cancel_event)
            code = getattr(e, "error_code", "")
            if code not in {"network", "tls"}:
                code = "api_response"
            raise DownloadException(
                "网易云接口请求未能完成", error_code=code) from None
        except DownloadException:
            raise
        except Exception:
            raise DownloadException("网易云接口响应无法识别",
                                    error_code="api_response") from None
    
    def download_music_file(self, music_id: int, quality: str = "jymaster",
                            include_cover: bool = True, cancel_event=None,
                            progress_cb=None,
                            music_info: Optional[MusicInfo] = None) -> DownloadResult:
        """下载音乐文件到本地
        
        Args:
            music_id: 音乐ID
            quality: 音质等级
            cancel_event: 可选 threading.Event，取消时保留已完成文件
            progress_cb: 可选 progress_cb(done_bytes, total_bytes)；约每 0.2 秒、
                首个分块、每次重试起点与完成时各回报一次
            music_info: 可选已取得的音乐信息；长任务可只把获取元数据的请求
                放进身份租约，再把结果传入，避免租约覆盖整段文件传输
            
        Returns:
            下载结果对象
        """
        part_path = None
        part_started = False
        if not isinstance(music_info, MusicInfo):
            music_info = None
        if not callable(progress_cb):
            progress_cb = None
        try:
            _check_cancel(cancel_event)
            # 获取音乐信息
            if music_info is None:
                if cancel_event is None:
                    music_info = self.get_music_info(music_id, quality)
                else:
                    music_info = self.get_music_info(music_id, quality, cancel_event=cancel_event)
            _check_cancel(cancel_event)
            
            # 生成文件名：带歌曲 ID，避免同名不同曲（原版/Live/Remix）互相覆盖
            filename = f"{music_info.artists} - {music_info.name}"
            safe_filename = self._sanitize_filename(filename)

            # 确定文件扩展名
            file_ext = self._determine_file_extension(music_info.download_url)
            file_path = self.download_dir / f"{safe_filename} [{music_id}]{file_ext}"
            legacy_path = self.download_dir / f"{safe_filename}{file_ext}"

            # 旧的无 ID 命名：大小校验通过才复用，避免重复下载；
            # 校验不通过视为别的歌，继续下载到带 ID 的新路径，不覆盖旧文件
            if not file_path.exists() and legacy_path.exists():
                legacy_size = legacy_path.stat().st_size
                if not music_info.file_size or legacy_size >= music_info.file_size:
                    if include_cover:
                        self._ensure_cover_file(legacy_path, music_info, cancel_event=cancel_event)
                    return DownloadResult(
                        success=True,
                        file_path=str(legacy_path),
                        file_size=legacy_size,
                        music_info=music_info
                    )

            # 检查文件是否已存在：不小于 API 返回的大小才算完整
            # （写入标签/封面后文件只会变大；半截文件必然更小 → 自动重下）
            if file_path.exists():
                actual_size = file_path.stat().st_size
                if not music_info.file_size or actual_size >= music_info.file_size:
                    if include_cover:
                        self._ensure_cover_file(file_path, music_info, cancel_event=cancel_event)
                    return DownloadResult(
                        success=True,
                        file_path=str(file_path),
                        file_size=actual_size,
                        music_info=music_info
                    )

            # 下载到 .part 临时文件，校验完整后再落成正式文件。
            # 网易 CDN 会随机中途掐断传输（留下半截文件），失败自动重试
            part_path = file_path.with_name(file_path.name + ".part")
            expected_size = _expected_media_size(music_info.file_size)
            response_limit = expected_size or MAX_AUDIO_BYTES
            progress_total = expected_size or 0
            last_progress = [0.0]
            first_chunk = [True]

            def report_progress(done: int, *, force: bool = False) -> None:
                if progress_cb is None:
                    return
                now = time.monotonic()
                is_first_chunk = first_chunk[0] and done > 0
                if not force and not is_first_chunk and now - last_progress[0] < 0.2:
                    return
                if done > 0:
                    first_chunk[0] = False
                last_progress[0] = now
                try:
                    progress_cb(int(done), int(progress_total))
                except Exception:
                    pass  # 进度回调只影响展示，不能中断下载
            for attempt in range(4):
                try:
                    _check_cancel(cancel_event)
                    total = 0
                    first_chunk[0] = True
                    report_progress(0, force=True)
                    with _open_bounded_media_response(
                            music_info.download_url, timeout=(10, 30),
                            max_bytes=response_limit, cancel_event=cancel_event) as response:
                        _check_cancel(cancel_event)
                        with open(part_path, 'wb') as f:
                            part_started = True
                            for chunk in _iter_bounded_media_chunks(
                                    response, response_limit, cancel_event=cancel_event):
                                _check_cancel(cancel_event)
                                total += len(chunk)
                                f.write(chunk)
                                report_progress(total)
                    _check_cancel(cancel_event)
                    if total == 0:
                        raise _IncompleteMediaTransfer("媒体服务未返回完整音频")
                    if expected_size and total != expected_size:
                        raise _IncompleteMediaTransfer("下载数据不完整")
                    part_path.replace(file_path)
                    part_started = False
                    report_progress(total, force=True)
                    break
                except (_MediaTransferInterrupted, _IncompleteMediaTransfer):
                    if part_started:
                        part_path.unlink(missing_ok=True)
                        part_started = False
                    _check_cancel(cancel_event)
                    if attempt < 3:
                        if cancel_event is None:
                            time.sleep(2 ** attempt)
                        else:
                            cancel_event.wait(2 ** attempt)
                            _check_cancel(cancel_event)
                    else:
                        raise DownloadException(
                            "下载失败（媒体传输多次中断或不完整）",
                            error_code="media_transfer") from None
            else:
                raise DownloadException(
                    "下载失败（媒体传输多次中断或不完整）",
                    error_code="media_transfer") from None

            # 封面字节只下载一次：内嵌标签与独立封面文件共用
            _check_cancel(cancel_event)
            cover_bytes = (self._fetch_cover_bytes(music_info.pic_url, cancel_event=cancel_event)
                           if include_cover else None)

            # 写入音乐标签
            _check_cancel(cancel_event)
            self._write_music_tags(file_path, music_info, cover_bytes)
            if include_cover:
                self._ensure_cover_file(file_path, music_info, cover_bytes, cancel_event=cancel_event)
            
            return DownloadResult(
                success=True,
                file_path=str(file_path),
                file_size=file_path.stat().st_size,
                music_info=music_info
            )
            
        except _DownloadCancelled:
            return DownloadResult(success=False, error_message="下载已取消",
                                  music_info=music_info, cancelled=True,
                                  error_code="cancelled")
        except DownloadException:
            raise
        except requests.RequestException as e:
            code = _request_error_code(e)
            if code != "tls":
                code = "unknown"
            return DownloadResult(
                success=False,
                error_message=("网易云安全连接验证失败" if code == "tls"
                               else "网易云下载请求失败"),
                music_info=music_info, error_code=code
            )
        except OSError:
            return DownloadResult(
                success=False,
                error_message="网易云下载文件保存失败",
                music_info=music_info, error_code="output"
            )
        except Exception:
            return DownloadResult(
                success=False, error_message="网易云下载失败，请稍后重试",
                music_info=music_info, error_code="unknown"
            )
        finally:
            # 只清理本次已经打开写入的暂存文件，不动原有文件。
            if part_started and part_path is not None:
                part_path.unlink(missing_ok=True)
    
    
    
    
    @staticmethod
    def _fetch_cover_bytes(pic_url: str, cancel_event=None) -> Optional[bytes]:
        """下载封面图片字节；失败返回 None（不影响主流程）。"""
        _check_cancel(cancel_event)
        if not pic_url:
            return None
        try:
            body = bytearray()
            with _open_bounded_media_response(
                    pic_url, timeout=(5, 10), max_bytes=MAX_COVER_BYTES,
                    cancel_event=cancel_event) as response:
                for chunk in _iter_bounded_media_chunks(
                        response, MAX_COVER_BYTES, cancel_event=cancel_event):
                    body.extend(chunk)
            return bytes(body) or None
        except _DownloadCancelled:
            raise
        except Exception:
            _check_cancel(cancel_event)
            return None

    @staticmethod
    def _ensure_cover_file(file_path: Path, music_info: MusicInfo,
                           cover_bytes: Optional[bytes] = None, cancel_event=None) -> None:
        """把封面另存为与音频同名的图片文件（已存在则跳过，失败静默）。"""
        _check_cancel(cancel_event)
        if not music_info.pic_url:
            return
        from urllib.parse import urlparse
        ext = os.path.splitext(urlparse(music_info.pic_url).path)[1].lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp"):
            ext = ".jpg"
        cover_path = file_path.with_name(file_path.stem + ext)
        if cover_path.exists():
            return
        if cover_bytes is None:
            cover_bytes = MusicDownloader._fetch_cover_bytes(music_info.pic_url,
                                                             cancel_event=cancel_event)
        _check_cancel(cancel_event)
        if not cover_bytes:
            return
        try:
            cover_path.write_bytes(cover_bytes)
        except Exception:
            pass

    def _write_music_tags(self, file_path: Path, music_info: MusicInfo,
                          cover_bytes: Optional[bytes] = None) -> None:
        """写入音乐标签信息

        Args:
            file_path: 音乐文件路径
            music_info: 音乐信息
            cover_bytes: 封面图片字节（None 则不内嵌封面）
        """
        try:
            file_ext = file_path.suffix.lower()

            if file_ext == '.mp3':
                self._write_mp3_tags(file_path, music_info, cover_bytes)
            elif file_ext == '.flac':
                self._write_flac_tags(file_path, music_info, cover_bytes)
            elif file_ext == '.m4a':
                self._write_m4a_tags(file_path, music_info, cover_bytes)

        except Exception as e:
            print(f"写入音乐标签失败: {e}")

    def _write_mp3_tags(self, file_path: Path, music_info: MusicInfo,
                        cover_bytes: Optional[bytes] = None) -> None:
        """写入MP3标签"""
        try:
            audio = MP3(str(file_path), ID3=ID3)

            # 添加ID3标签
            audio.tags.add(TIT2(encoding=3, text=music_info.name))
            audio.tags.add(TPE1(encoding=3, text=music_info.artists))
            audio.tags.add(TALB(encoding=3, text=music_info.album))

            if music_info.track_number > 0:
                audio.tags.add(TRCK(encoding=3, text=str(music_info.track_number)))

            # 添加封面
            if cover_bytes:
                audio.tags.add(APIC(
                    encoding=3,
                    mime='image/jpeg',
                    type=3,
                    desc='Cover',
                    data=cover_bytes
                ))

            audio.save()
        except Exception as e:
            print(f"写入MP3标签失败: {e}")

    def _write_flac_tags(self, file_path: Path, music_info: MusicInfo,
                         cover_bytes: Optional[bytes] = None) -> None:
        """写入FLAC标签"""
        try:
            audio = FLAC(str(file_path))

            audio['TITLE'] = music_info.name
            audio['ARTIST'] = music_info.artists
            audio['ALBUM'] = music_info.album

            if music_info.track_number > 0:
                audio['TRACKNUMBER'] = str(music_info.track_number)

            # 添加封面
            if cover_bytes:
                from mutagen.flac import Picture
                picture = Picture()
                picture.type = 3  # Cover (front)
                picture.mime = 'image/jpeg'
                picture.desc = 'Cover'
                picture.data = cover_bytes
                audio.add_picture(picture)

            audio.save()
        except Exception as e:
            print(f"写入FLAC标签失败: {e}")

    def _write_m4a_tags(self, file_path: Path, music_info: MusicInfo,
                        cover_bytes: Optional[bytes] = None) -> None:
        """写入M4A标签"""
        try:
            audio = MP4(str(file_path))

            audio['\xa9nam'] = music_info.name
            audio['\xa9ART'] = music_info.artists
            audio['\xa9alb'] = music_info.album

            if music_info.track_number > 0:
                audio['trkn'] = [(music_info.track_number, 0)]

            # 添加封面
            if cover_bytes:
                audio['covr'] = [cover_bytes]

            audio.save()
        except Exception as e:
            print(f"写入M4A标签失败: {e}")
    


if __name__ == "__main__":
    # 测试代码
    downloader = MusicDownloader()
    print("音乐下载器模块")
    print("支持的功能:")
    print("- 同步下载")
    print("- 异步下载")
    print("- 批量下载")
    print("- 内存下载")
    print("- 音乐标签写入")
    print("- 下载进度跟踪")
