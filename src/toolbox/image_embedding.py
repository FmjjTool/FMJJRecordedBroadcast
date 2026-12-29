# -*- coding: utf-8 -*-
"""本地图像特征引擎（图识别 · 以图搜图）。

只读取用户自行下载的 CLIP 图像编码器 ONNX（输入 pixel_values，NCHW 224×224），
用 onnxruntime 在 CPU 推理；不联网下载模型，也不读写任何凭据。
L4：只负责图片预处理、推理与特征归一化，不依赖 Qt、页面或业务存储。
"""

from __future__ import annotations

import io
import os
import threading
import warnings
import weakref
from pathlib import Path, PureWindowsPath

import numpy as np
from PIL import Image, ImageFile, ImageOps, UnidentifiedImageError

try:
    import onnxruntime as ort
except ImportError:  # 可选依赖缺失时由调用方给出安装提示
    ort = None

CLIP_MEAN = np.array((0.48145466, 0.4578275, 0.40821073), dtype=np.float32)
CLIP_STD = np.array((0.26862954, 0.26130258, 0.27577711), dtype=np.float32)
DEFAULT_SIZE = 224
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
_MAX_IMAGE_BYTES = 32 * 1024 * 1024
_MAX_IMAGE_PIXELS = 20_000_000
_MAX_JPEG_SOURCE_PIXELS = 80_000_000
_MAX_IMAGE_SIDE = 32_768
_MIN_TARGET_SIZE = 32
_MAX_TARGET_SIZE = 1024
_REPARSE_POINT = 0x400

# 发布者固定 revision / SHA-256 未完成验收前，不接受推荐源或任意替换 URL。
MODEL_MIN_BYTES = 20 * 1024 * 1024
_DOWNLOAD_CHUNK = 256 * 1024

_SESSIONS = weakref.WeakValueDictionary()
_SESSION_LOCK = threading.Lock()


class EmbeddingError(RuntimeError):
    """可直接展示给用户的特征提取错误。"""


class ModelMissingError(EmbeddingError):
    """模型文件或推理依赖缺失。"""


class EmbeddingCancelled(RuntimeError):
    """用户停止特征提取。"""


class DownloadCancelled(RuntimeError):
    """用户停止模型下载；已下载部分保留用于续传。"""


class DownloadError(EmbeddingError):
    """模型下载或校验失败。"""


def default_model_dir() -> Path:
    """放模型的默认目录（config/models，用户自行下载放入）。"""
    from toolbox.config_manager import get_config_dir
    return get_config_dir() / "models"


def default_model_dir_readonly() -> Path:
    """只读定位默认模型目录：不创建配置目录，不写探针文件。"""
    from toolbox.config_manager import get_config_dir_readonly
    return get_config_dir_readonly() / "models"




def find_model_files(root: Path | None = None) -> list[Path]:
    """列出模型目录下的 .onnx（先普通版，后量化版）。"""
    directory = Path(root) if root else default_model_dir()
    if not directory.is_dir():
        return []
    files = [path for path in directory.rglob("*.onnx") if path.is_file()]
    files.sort(key=lambda path: ("quantized" in path.name.lower(), str(path).lower()))
    return files


def resolve_model_path(configured: str = "") -> Path | None:
    """Only an explicitly selected local model is usable without publisher pins."""
    text = str(configured or "").strip()
    if text:
        path = Path(text).expanduser()
        if path.is_file() and path.suffix.lower() == ".onnx":
            return path
    # A bundled/cache filename is not a trust decision. Do not silently load a
    # different model when an explicit selection has disappeared or was changed.
    return None


def selected_model_path(configured: str = "") -> str:
    """已显式配置时只使用该路径；未配置时取默认模型目录的首个 ONNX。

    显式路径失效时保持原样返回，由 model_status 明确报未就绪，不静默回退。
    """
    text = str(configured or "").strip()
    if text:
        return text
    files = find_model_files(default_model_dir_readonly())
    return str(files[0]) if files else ""


def model_status(configured: str = "") -> dict:
    """模型可用性：ready / path / size / reason。"""
    if ort is None:
        return {"ready": False, "path": "", "size": 0,
                "reason": "缺少 onnxruntime 依赖，请先安装：pip install onnxruntime"}
    path = resolve_model_path(configured)
    if path is None:
        return {"ready": False, "path": "", "size": 0,
                "reason": "推荐模型尚缺可信清单，请选择自行持有的本地 ONNX 模型"}
    try:
        size = int(path.stat().st_size)
    except OSError:
        size = 0
    return {"ready": True, "path": str(path), "size": size, "reason": ""}


def uninstall_default_model() -> tuple[bool, int, str]:
    """只删除默认模型目录里的 ONNX；自定义路径与打包内置模型不处理。"""
    directory = default_model_dir()
    base = directory.resolve()
    targets = []
    for path in find_model_files(directory):
        try:
            resolved = path.resolve()
            if resolved.is_file() and resolved.is_relative_to(base):
                targets.append(resolved)
        except OSError:
            continue
    if not targets:
        return False, 0, "默认模型目录没有可卸载的图识别模型"
    freed = 0
    failed = ""
    for path in targets:
        try:
            size = path.stat().st_size
            path.unlink()
            freed += size
        except PermissionError:
            failed = "模型文件正在使用，请关闭图识别任务后重试"
        except OSError as exc:
            failed = str(exc)
    if failed:
        return False, freed, f"部分模型未能删除：{failed}"
    return True, freed, "已卸载图识别模型，可重新下载"


def model_id(path) -> str:
    """模型标识：文件名 + 大小 + 修改时间，用于特征缓存失效判断。"""
    path = Path(path)
    try:
        stat = path.stat()
    except OSError as exc:
        raise ModelMissingError(f"模型文件不可用：{path}") from exc
    return f"{path.name}|{stat.st_size}|{int(stat.st_mtime)}"


def _load_session(path: Path, *, cache=True):
    if ort is None:
        raise ModelMissingError("缺少 onnxruntime 依赖，请先安装：pip install onnxruntime")
    path = Path(path)
    try:
        stat = path.stat()
    except OSError as exc:
        raise ModelMissingError(f"模型文件不可用：{path}") from exc
    key = (str(path.resolve()), stat.st_size, int(stat.st_mtime))
    # 编码器持有强引用；最后一个任务退出即释放模型，缓存本身不延长寿命。
    # 构造也在锁内，避免两个同时开始的任务重复加载同一个大模型。
    with _SESSION_LOCK:
        cached = _SESSIONS.get(key) if cache else None
        if cached is not None:
            return cached
        options = ort.SessionOptions()
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        options.intra_op_num_threads = max(1, min(8, (os.cpu_count() or 4) - 1))
        options.inter_op_num_threads = 1
        try:
            session = ort.InferenceSession(
                str(path), sess_options=options, providers=["CPUExecutionProvider"])
        except Exception as exc:  # noqa: BLE001
            raise EmbeddingError(f"模型加载失败：{exc}") from exc
        if cache:
            _SESSIONS[key] = session
        return session


def _pixel_input(session):
    """找图像输入：优先名字含 pixel，其次 4 维输入（兼容整模型导出）。"""
    try:
        inputs = session.get_inputs()
    except Exception as exc:  # noqa: BLE001
        raise EmbeddingError(f"模型输入读取失败：{exc}") from exc
    for item in inputs:
        if "pixel" in str(item.name).lower():
            return item
    for item in inputs:
        if isinstance(item.shape, (list, tuple)) and len(item.shape) == 4:
            return item
    raise EmbeddingError("模型缺少图像输入（需要 pixel_values，4 维张量）")


def _input_size(pixel_input) -> int:
    shape = getattr(pixel_input, "shape", None)
    if isinstance(shape, (list, tuple)) and len(shape) >= 4:
        height = shape[-2]
        if isinstance(height, int) and height >= 64:
            return height
    return DEFAULT_SIZE


def _fixed_batch(pixel_input) -> int:
    """固定批大小（部分导出模型 batch=1）；动态批返回 0。"""
    shape = getattr(pixel_input, "shape", None)
    if isinstance(shape, (list, tuple)) and shape:
        batch = shape[0]
        if isinstance(batch, int) and batch > 0:
            return batch
    return 0


def _reject_unsafe_image_path(path) -> Path:
    """Return a stable local image path; reject links, devices and hardlinks."""
    try:
        raw = os.fspath(path)
    except TypeError as exc:
        raise EmbeddingError("图片路径无效") from exc
    if not isinstance(raw, (str, bytes)):
        raise EmbeddingError("图片路径无效")
    text = os.fsdecode(raw)
    windows = PureWindowsPath(text)
    if windows.anchor.startswith("\\\\") or text.startswith(("\\\\.\\", "\\\\?\\", "\\Device\\", "\\??\\")):
        raise EmbeddingError("图片路径不受支持")
    candidate = Path(text)
    if candidate.suffix.lower() not in IMAGE_EXTS:
        raise EmbeddingError("图片格式不受支持")
    try:
        for parent in (candidate, *candidate.parents):
            if parent.is_symlink() or bool(getattr(parent, "is_junction", lambda: False)()):
                raise EmbeddingError("图片路径不能包含链接或重解析点")
        stat = candidate.stat()
    except EmbeddingError:
        raise
    except FileNotFoundError as exc:
        raise EmbeddingError("图片不存在或已移动") from exc
    except PermissionError as exc:
        raise EmbeddingError("图片被占用或没有读取权限") from exc
    except OSError as exc:
        raise EmbeddingError("图片文件不可用") from exc
    if not candidate.is_file():
        raise EmbeddingError("图片文件不可用")
    if stat.st_size <= 0:
        raise EmbeddingError("空文件（0 字节），请重新下载")
    if stat.st_size > _MAX_IMAGE_BYTES:
        raise EmbeddingError("图片文件过大")
    if getattr(stat, "st_nlink", 1) != 1:
        raise EmbeddingError("图片文件不能是硬链接")
    if getattr(stat, "st_file_attributes", 0) & _REPARSE_POINT:
        raise EmbeddingError("图片路径不能是重解析点")
    return candidate


def _same_image_identity(before, after) -> bool:
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns")
    return all(getattr(before, field, None) == getattr(after, field, None) for field in fields)


def preprocess_image(path, size: int = DEFAULT_SIZE) -> np.ndarray:
    """单张图片 → CLIP 预处理后的 NCHW float32 数组（3, size, size）。"""
    try:
        target = DEFAULT_SIZE if size is None else int(size)
    except (TypeError, ValueError, OverflowError) as exc:
        raise EmbeddingError("图片输入尺寸无效") from exc
    if not _MIN_TARGET_SIZE <= target <= _MAX_TARGET_SIZE:
        raise EmbeddingError("图片输入尺寸无效")
    candidate = _reject_unsafe_image_path(path)
    source_image = transformed = rgb = cropped = None
    payload = b""
    try:
        before = candidate.stat()
        with candidate.open("rb") as stream:
            opened_stat = os.fstat(stream.fileno())
            if not _same_image_identity(before, opened_stat):
                raise EmbeddingError("图片文件在读取前发生变化")
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                if ImageFile.LOAD_TRUNCATED_IMAGES:
                    raise EmbeddingError("图片截断兼容模式不受支持")
                payload = stream.read(_MAX_IMAGE_BYTES + 1)
                if len(payload) > _MAX_IMAGE_BYTES:
                    raise EmbeddingError("图片文件过大")
                with Image.open(io.BytesIO(payload)) as source_image:
                    actual_format = str(getattr(source_image, "format", "") or "").lower()
                    if actual_format not in {"jpeg", "png", "webp", "gif", "bmp"}:
                        raise EmbeddingError("图片格式不受支持")
                    # 先检查文件头，再分配解码内存。JPEG 可原生降采样，
                    # 原图上限与实际解码上限分别受控，不开启截断兼容模式。
                    width, height = source_image.size
                    source_limit = (_MAX_JPEG_SOURCE_PIXELS
                                    if actual_format == "jpeg" else _MAX_IMAGE_PIXELS)
                    if (min(width, height) <= 0 or max(width, height) > _MAX_IMAGE_SIDE
                            or width * height > source_limit):
                        raise EmbeddingError("图片尺寸超出安全处理限制")
                    if width * height > _MAX_IMAGE_PIXELS:
                        factor = 2
                        while (factor < 8 and ((width + factor - 1) // factor)
                               * ((height + factor - 1) // factor) > _MAX_IMAGE_PIXELS):
                            factor *= 2
                        source_image.draft("RGB", (max(1, width // factor),
                                                   max(1, height // factor)))
                        width, height = source_image.size
                        if min(width, height) <= 0 or width * height > _MAX_IMAGE_PIXELS:
                            raise EmbeddingError("图片尺寸超出安全处理限制，无法缩略解码")
                    source_image.load()
                    transformed = ImageOps.exif_transpose(source_image)
                    rgb = transformed.convert("RGB")
                    cropped = ImageOps.fit(
                        rgb, (target, target), method=Image.Resampling.BICUBIC,
                        centering=(0.5, 0.5))
                    array = np.asarray(cropped, dtype=np.float32) / 255.0
            after_fd = os.fstat(stream.fileno())
        after = candidate.stat()
        if not _same_image_identity(before, after_fd) or not _same_image_identity(before, after):
            raise EmbeddingError("图片文件在读取期间发生变化")
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise EmbeddingError("图片尺寸超出限制") from exc
    except EmbeddingError:
        raise
    except UnidentifiedImageError as exc:
        # 只识别固定视频品牌，HEIF/AVIF 等图片容器不误报为视频。
        if payload[4:8] == b"ftyp" and payload[8:12] in {
                b"iso5", b"iso6", b"isom", b"mp41", b"mp42", b"dash"}:
            raise EmbeddingError("文件实际为视频，不能作为图片索引；请使用对应封面") from exc
        raise EmbeddingError("无法识别图片内容，可能已损坏或格式不受支持") from exc
    except PermissionError as exc:
        raise EmbeddingError("图片被占用或没有读取权限") from exc
    except OSError as exc:
        if "truncated" in str(exc).lower():
            raise EmbeddingError("图片数据不完整或已截断，请重新下载") from exc
        raise EmbeddingError("图片解码失败，文件可能损坏或不可用") from exc
    except Exception as exc:  # noqa: BLE001 - 损坏/不支持格式按单张失败
        raise EmbeddingError("图片解码失败，文件可能损坏或格式不受支持") from exc
    finally:
        for image in (cropped, rgb, transformed):
            if image is not None and image is not source_image:
                try:
                    image.close()
                except Exception:
                    pass
    array = (array - CLIP_MEAN) / CLIP_STD
    return np.transpose(array, (2, 0, 1))


def _output_vectors(session, outputs) -> np.ndarray:
    """从模型输出里取图像特征并做 L2 归一化。"""
    candidates = list(zip(session.get_outputs(), outputs))
    chosen = None
    for keyword in ("image_embeds", "pooler", "vision"):
        for output, value in candidates:
            if keyword in str(getattr(output, "name", "")).lower():
                chosen = value
                break
        if chosen is not None:
            break
    if chosen is None:
        for _output, value in candidates:
            array = np.asarray(value)
            if array.ndim == 2:
                chosen = array
                break
    if chosen is None:
        for _output, value in candidates:
            array = np.asarray(value)
            if array.ndim == 3:
                chosen = array.mean(axis=1)
                break
    if chosen is None:
        raise EmbeddingError("模型输出无法识别为图像特征（需要 pooler_output 或 [批,标记,维度]）")
    vectors = np.asarray(chosen, dtype=np.float32)
    if vectors.ndim == 1:
        vectors = vectors[None, :]
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.maximum(norms, 1e-12)


class ImageEmbedder:
    """CLIP 图像编码器：批量提特征，返回单位向量。"""

    def __init__(self, model_path, batch_size: int = 16):
        self.path = Path(model_path)
        self.model_id = model_id(self.path)
        self.batch_size = max(1, int(batch_size))
        self._session = _load_session(self.path)
        pixel_input = _pixel_input(self._session)
        self._input_name = pixel_input.name
        self._size = _input_size(pixel_input)
        self._fixed_batch = _fixed_batch(pixel_input)
        if self._fixed_batch:
            self.batch_size = self._fixed_batch
        self._output_names = [output.name for output in self._session.get_outputs()]

    def embed_paths(self, paths, progress=None, cancel=None, on_batch=None,
                    on_skip=None):
        """批量提特征，返回 ([(路径, 向量)], 跳过数)。

        on_batch(batch_results) 在每个批次完成后立即回调，供调用方落盘；
        on_skip(path, reason) 在单张图片读取失败时回调；
        取消/异常时已完成批次仍然有效。
        """
        all_paths = list(paths)
        total = len(all_paths)
        results = []
        skipped = 0
        for start in range(0, total, self.batch_size):
            if cancel is not None and cancel.is_set():
                raise EmbeddingCancelled("已停止特征提取")
            chunk = all_paths[start:start + self.batch_size]
            batch, valid = [], []
            for path in chunk:
                try:
                    batch.append(preprocess_image(path, self._size))
                except EmbeddingError as exc:
                    skipped += 1
                    if on_skip is not None:
                        on_skip(path, str(exc))
                    continue
                valid.append(path)
            if batch:
                feed = np.stack(batch)
                if self._fixed_batch and len(batch) < self._fixed_batch:
                    pad = np.repeat(feed[-1:], self._fixed_batch - len(batch), axis=0)
                    feed = np.concatenate([feed, pad], axis=0)
                try:
                    outputs = self._session.run(
                        self._output_names, {self._input_name: feed})
                except Exception as exc:  # noqa: BLE001 - 推理失败统一提示
                    raise EmbeddingError(f"模型推理失败：{exc}") from exc
                vectors = _output_vectors(self._session, outputs)[:len(valid)]
                if len(vectors) != len(valid):
                    raise EmbeddingError("模型输出批次与输入不一致")
                batch_results = list(zip(valid, vectors))
                results.extend(batch_results)
                if on_batch is not None:
                    on_batch(batch_results)
            if progress is not None:
                progress(min(start + len(chunk), total), total)
        return results, skipped

    def embed_query(self, path) -> np.ndarray:
        array = preprocess_image(path, self._size)[None, ...]
        try:
            outputs = self._session.run(
                self._output_names, {self._input_name: array})
        except Exception as exc:  # noqa: BLE001
            raise EmbeddingError(f"模型推理失败：{exc}") from exc
        return _output_vectors(self._session, outputs)[0]


def download_default_model(target_dir=None, urls=None, progress=None,
                           cancel=None, min_bytes: int = MODEL_MIN_BYTES,
                           validate: bool = True) -> Path:
    """Recommended downloads require publisher pins; local model selection stays available."""
    from .component_assets import require_clip_asset
    from .component_trust import ComponentTrustError
    try:
        require_clip_asset()
    except ComponentTrustError as exc:
        raise DownloadError(str(exc)) from None
    raise DownloadError("图识别推荐下载尚未通过完整性验收，已停止")


def _download_one(url, part: Path, progress, cancel) -> None:
    # No alternate URL, resume flag, or direct helper call can bypass the pins.
    raise DownloadError("图识别推荐下载缺少发布者固定完整性清单，已停止")
