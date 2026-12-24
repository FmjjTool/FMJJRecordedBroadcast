"""周边扫描件精裁模型：统一目录、受控下载/卸载与本地推理（L4）。

模型统一放在程序的 ``models/scan_crop/`` 下，与本地转写程序/模型共用同一模型根
目录（只读安装位置自动回退用户 AppData）。模型文件逐项校验固定长度与 SHA-256，
下载先进入独立暂存目录，全部校验通过后才整组发布；卸载只删除受控子目录。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import threading
import zlib
from pathlib import Path

from .component_assets import (SCAN_BIREFNET_HR, SCAN_BIREFNET_HR_MIRROR,
                               SCAN_SAM21_FILES, SCAN_SAM21_MIRROR_FILES)
from .component_install import _directory, install_files, verify_files
from .component_trust import (ComponentCancelled, ComponentTrustError,
                              lock_component_paths)

_SUBDIR = "scan_crop"
_BIREF_DIR = "birefnet_hr"
_SAM_DIR = "sam2.1_base_plus"

_SESSIONS = None
_SESSION_LOCK = threading.Lock()
_INFER_LOCK = threading.Lock()
_MEAN = (0.485, 0.456, 0.406)
_STD = (0.229, 0.224, 0.225)
_MODEL_SHAPES = frozenset(("rounded", "rounded4", "contour", "paper_obj"))


class ScanModelError(ComponentTrustError):
    """固定、安全的扫描精裁模型错误消息。"""


def _shared_models_root() -> Path:
    from .asr_engine import get_models_dir
    return get_models_dir()


def models_dir() -> Path:
    return _directory(_shared_models_root() / _SUBDIR)


def birefnet_dir() -> Path:
    return models_dir() / _BIREF_DIR


def sam_dir() -> Path:
    return models_dir() / _SAM_DIR


def birefnet_file() -> Path:
    return birefnet_dir() / "BiRefNet_HR-general-epoch_130.onnx"


def _expected_files():
    return (
        (birefnet_dir(), {"BiRefNet_HR-general-epoch_130.onnx": SCAN_BIREFNET_HR}),
        (sam_dir(), dict(SCAN_SAM21_FILES)),
    )


def _size_if_regular(path: Path, expected: int) -> int:
    try:
        info = path.lstat()
    except OSError:
        return 0
    if (path.is_symlink() or not path.is_file()
            or info.st_size != expected):
        return 0
    return int(info.st_size)


def runtime_available() -> bool:
    try:
        import onnxruntime  # noqa: F401
        import numpy  # noqa: F401
        from PIL import Image  # noqa: F401
        return True
    except Exception:
        return False


def _presence(*, strict=False):
    """Cheap presence/size check; actual execution always re-verifies hashes."""
    result = {"birefnet": False, "sam": False, "size": 0,
              "present": False, "partial": False}
    try:
        pairs = _expected_files()
    except Exception:
        return result
    sizes = {"birefnet": 0, "sam": 0}
    for key, (folder, specs) in zip(("birefnet", "sam"), pairs):
        if not folder.is_dir() or folder.is_symlink():
            continue
        ok = True
        total = 0
        for name, spec in specs.items():
            size = _size_if_regular(folder / name, spec.size)
            if not size:
                ok = False
                break
            total += size
        if ok:
            result[key] = True
            sizes[key] = total
    # 目录非空但文件不全时仍视为存在，允许在设置页卸载后重新下载。
    entries = False
    try:
        root = models_dir()
        entries = root.is_dir() and any(root.iterdir())
    except Exception:
        entries = False
    result["size"] = sizes["birefnet"] + sizes["sam"]
    result["present"] = result["birefnet"] and result["sam"]
    result["partial"] = bool(entries and not result["present"])
    return result


def status() -> dict:
    """Return a cheap, JSON-safe status snapshot for UI/diagnostics."""
    info = _presence()
    runtime = runtime_available()
    try:
        root = str(models_dir())
    except Exception:
        root = ""
    info.update({
        "ready": bool(info["present"] and runtime),
        "runtime": runtime,
        "root": root,
    })
    return info


def available() -> bool:
    """Fast check used before an auto-crop run; execution still verifies hashes."""
    info = _presence()
    return bool(info["present"] and runtime_available())


def _report(progress, offset, span, total, done, part_total, cancel=None):
    if progress is None:
        return
    from .component_trust import _check_cancel
    _check_cancel(cancel)
    frac = 0.0 if not part_total else max(0.0, min(1.0, done / float(part_total)))
    progress(offset + int(round(span * frac)), total)


def download(progress=None, cancel=None) -> Path:
    """Download BiRefNet_HR and SAM 2.1 base_plus into the unified model folder."""
    total = SCAN_BIREFNET_HR.size + sum(s.size for s in SCAN_SAM21_FILES.values())
    try:
        root = models_dir()
        bdir, _ = _expected_files()[0]
        sdir, _ = _expected_files()[1]
        try:
            install_files(
                bdir, {"BiRefNet_HR-general-epoch_130.onnx": SCAN_BIREFNET_HR},
                cancel=cancel,
                progress=lambda done, part: _report(
                    progress, 0, SCAN_BIREFNET_HR.size, total, done, part, cancel),
            )
        except ComponentCancelled:
            raise
        except ComponentTrustError:
            install_files(
                bdir, {"BiRefNet_HR-general-epoch_130.onnx": SCAN_BIREFNET_HR_MIRROR},
                cancel=cancel,
                progress=lambda done, part: _report(
                    progress, 0, SCAN_BIREFNET_HR.size, total, done, part, cancel),
            )
        offset = SCAN_BIREFNET_HR.size
        try:
            install_files(
                sdir, dict(SCAN_SAM21_FILES), cancel=cancel,
                progress=lambda done, part: _report(
                    progress, offset, total - offset, total, done, part, cancel),
            )
        except ComponentCancelled:
            raise
        except ComponentTrustError:
            # 官方 HuggingFace 不可达时改用可达镜像传输；文件仍须匹配官方固定
            # 提交的 LFS 长度与 SHA-256，镜像本身不作为信任来源。
            install_files(
                sdir, dict(SCAN_SAM21_MIRROR_FILES), cancel=cancel,
                progress=lambda done, part: _report(
                    progress, offset, total - offset, total, done, part, cancel),
            )
        # Final full verification before reporting success.
        for folder, specs in _expected_files():
            verify_files(folder, specs, cancel=cancel)
        return root
    except ComponentCancelled:
        raise ScanModelError("已取消下载扫描精裁模型，原有文件保持不变")
    except ComponentTrustError as exc:
        message = str(exc)
        if "缺少受信任" in message or "完整性" in message or "校验" in message:
            raise ScanModelError(
                "扫描精裁模型下载或完整性校验失败，原有文件保持不变") from None
        raise ScanModelError(
            "扫描精裁模型下载失败，请检查网络后重试；原有文件保持不变") from None


def _tree_size_no_links(root: Path) -> int:
    total = 0
    for folder, dirs, files in os.walk(root, followlinks=False):
        base = Path(folder)
        for name in dirs:
            path = base / name
            if path.is_symlink():
                raise ScanModelError("模型目录包含链接，已停止卸载")
        for name in files:
            path = base / name
            info = path.lstat()
            if path.is_symlink() or not path.is_file():
                raise ScanModelError("模型目录包含不安全文件，已停止卸载")
            total += int(info.st_size)
    return total


def uninstall() -> tuple[bool, int, str]:
    """Delete only the controlled models/scan_crop directory."""
    try:
        shared = _shared_models_root()
        root = models_dir()
    except Exception:
        return False, 0, "模型目录不安全或不可访问，未删除"
    if not root.exists():
        return False, 0, "扫描精裁模型未下载"
    try:
        if (root.name != _SUBDIR or root.is_symlink()
                or root.resolve().parent != shared.resolve()):
            return False, 0, "模型目录不属于受控位置，未删除"
        size = _tree_size_no_links(root)
        shutil.rmtree(root)
    except PermissionError:
        return False, 0, "模型文件正在使用，请先停止自动裁切任务"
    except ScanModelError as exc:
        return False, 0, str(exc)
    except OSError as exc:
        return False, 0, f"删除失败：{exc}"
    return True, size, "已卸载扫描精裁模型，可重新下载"


# ==================== 推理 ====================

def _sessions():
    global _SESSIONS
    with _SESSION_LOCK:
        if _SESSIONS is not None:
            return _SESSIONS
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = max(2, min(8, os.cpu_count() or 4))
        so.inter_op_num_threads = 1
        # BiRefNet_HR 2048 输入峰值激活可达数 GB；关闭 BFC 内存池与预分配
        # 避免 CPU 版 onnxruntime 在 32GB 机器上申请 3GB+ 连续块失败。
        so.enable_cpu_mem_arena = False
        so.enable_mem_pattern = False
        bi = ort.InferenceSession(
            str(birefnet_file()), so, providers=["CPUExecutionProvider"])
        providers = (["DmlExecutionProvider", "CPUExecutionProvider"]
                     if "DmlExecutionProvider" in ort.get_available_providers()
                     else ["CPUExecutionProvider"])
        so_sam = ort.SessionOptions()
        so_sam.intra_op_num_threads = max(2, min(8, os.cpu_count() or 4))
        enc = ort.InferenceSession(
            str(sam_dir() / "vision_encoder.onnx"), so_sam, providers=providers)
        dec = ort.InferenceSession(
            str(sam_dir() / "prompt_encoder_mask_decoder.onnx"), so_sam,
            providers=providers)
        _SESSIONS = {"bi": bi, "enc": enc, "dec": dec}
        return _SESSIONS


def _all_model_files():
    files = [birefnet_file()]
    files.extend(sam_dir() / name for name in SCAN_SAM21_FILES)
    return files


def _verify_models(cancel=None):
    for folder, specs in _expected_files():
        verify_files(folder, specs, cancel=cancel)


def _select_component(binary, center_xy=None):
    """Keep the object at center (or largest) to reject stray specks."""
    import numpy as np
    try:
        from scipy import ndimage
        labels, count = ndimage.label(binary, structure=np.ones((3, 3), dtype=np.uint8))
        if count <= 1:
            return binary if count == 1 else np.zeros_like(binary, dtype=bool)
        pick = 0
        if center_xy is not None:
            h, w = labels.shape
            cx, cy = int(center_xy[0]), int(center_xy[1])
            if 0 <= cy < h and 0 <= cx < w:
                pick = int(labels[cy, cx])
        if pick == 0:
            counts = np.bincount(labels.ravel())
            pick = 1 + int(np.argmax(counts[1:]))
        return labels == pick
    except Exception:
        return binary


def _dilate(mask, radius):
    import numpy as np
    try:
        from scipy import ndimage
        return ndimage.binary_dilation(mask, iterations=max(1, int(radius)))
    except Exception:
        from PIL import Image, ImageFilter
        image = Image.fromarray((mask.astype(np.uint8) * 255))
        image = image.filter(ImageFilter.MaxFilter(int(radius) * 2 + 1))
        return np.asarray(image) > 127


def _alpha_from_prob(prob, center_xy, soft_dilate):
    import numpy as np
    binary = prob > 0.5
    if not bool(binary.any()):
        return None
    comp = _select_component(binary, center_xy)
    if not bool(comp.any()):
        return None
    keep = _dilate(comp, soft_dilate)
    alpha = np.where(keep, prob, 0.0).astype(np.float32)
    alpha = np.clip(alpha * 255.0 + 0.5, 0, 255).astype(np.uint8)
    coverage = float((alpha > 32).mean())
    if coverage < 0.05 or coverage > 0.97:
        return None
    return alpha


def _norm_tensor(rgb, size):
    import numpy as np
    from PIL import Image
    mean = np.asarray(_MEAN, dtype=np.float32)
    std = np.asarray(_STD, dtype=np.float32)
    image = Image.fromarray(rgb).resize((size, size), Image.Resampling.BILINEAR)
    arr = np.asarray(image, dtype=np.float32) / 255.0
    return ((arr - mean) / std).transpose(2, 0, 1)[None].astype(np.float32)


def _sig(logits):
    import numpy as np
    return 1.0 / (1.0 + np.exp(-np.clip(logits, -40.0, 40.0)))


def _run_birefnet(sessions, rgb):
    import numpy as np
    from PIL import Image
    h, w = rgb.shape[:2]
    inp = _norm_tensor(rgb, 2048)
    session = sessions["bi"]
    input_name = session.get_inputs()[0].name
    logits = session.run(None, {input_name: inp})[0][0, 0]
    prob = _sig(logits)
    prob = np.asarray(
        Image.fromarray(np.clip(prob * 255.0 + 0.5, 0, 255).astype(np.uint8))
        .resize((w, h), Image.Resampling.BICUBIC), dtype=np.float32) / 255.0
    return _alpha_from_prob(prob, (w // 2, h // 2), soft_dilate=5)


def _run_sam(sessions, rgb):
    import numpy as np
    from PIL import Image
    h, w = rgb.shape[:2]
    pixel = _norm_tensor(rgb, 1024)
    enc = sessions["enc"]
    dec = sessions["dec"]
    pixel_name = enc.get_inputs()[0].name
    embs = enc.run(None, {pixel_name: pixel})
    sx, sy = 1024.0 / w, 1024.0 / h
    x0, y0, x1, y1 = w * 0.01, h * 0.01, w * 0.99, h * 0.99
    feeds = {
        "input_points": np.array(
            [[[[(x0 + x1) * 0.5 * sx, (y0 + y1) * 0.5 * sy]]]], dtype=np.float32),
        "input_labels": np.array([[[1]]], dtype=np.int64),
        "input_boxes": np.array([[[x0 * sx, y0 * sy, x1 * sx, y1 * sy]]], dtype=np.float32),
        "image_embeddings.0": embs[0],
        "image_embeddings.1": embs[1],
        "image_embeddings.2": embs[2],
    }
    outs = dec.run(None, feeds)
    iou, masks = outs[0], outs[1]
    best = int(np.argmax(iou[0, 0]))
    if float(iou[0, 0, best]) < 0.80:
        return None
    prob = _sig(masks[0, 0, best])
    prob = np.asarray(
        Image.fromarray(np.clip(prob * 255.0 + 0.5, 0, 255).astype(np.uint8))
        .resize((w, h), Image.Resampling.BICUBIC), dtype=np.float32) / 255.0
    return _alpha_from_prob(prob, (w // 2, h // 2), soft_dilate=4)


def pack_alpha(alpha) -> tuple:
    """Pack a uint8 mask for lossless storage inside ImageSlot/session state."""
    if alpha is None or getattr(alpha, "ndim", 0) != 2:
        raise ValueError("invalid alpha")
    h, w = int(alpha.shape[0]), int(alpha.shape[1])
    data = zlib.compress(alpha.tobytes(), 6)
    return (w, h, data, hashlib.sha1(data).hexdigest())


def unpack_alpha(packed) -> tuple:
    w, h, data, _digest = packed
    raw = zlib.decompress(data)
    if len(raw) != int(w) * int(h):
        raise ValueError("invalid alpha packing")
    return int(w), int(h), raw


def refine_alpha(rgb, shape_kind: str):
    """Return ``(alpha_uint8, model_name)`` for non-circular pieces, else None.

    Circular pieces stay on the script ellipse path. Low-contrast/paper objects
    try SAM with a box prompt first (white-on-white); rounded/contour pieces try
    BiRefNet first. Any failure returns None so the script result is preserved.
    """
    if shape_kind not in _MODEL_SHAPES:
        return None
    try:
        import numpy as np
        if not isinstance(rgb, np.ndarray) or rgb.ndim != 3 or rgb.shape[2] != 3:
            return None
        if not available():
            return None
        with _INFER_LOCK:
            with lock_component_paths(
                    _all_model_files(),
                    directories=[birefnet_dir(), sam_dir()]):
                _verify_models()
                sessions = _sessions()
                order = (("sam", _run_sam), ("birefnet", _run_birefnet))
                if shape_kind != "paper_obj":
                    order = (("birefnet", _run_birefnet), ("sam", _run_sam))
                for name, runner in order:
                    try:
                        alpha = runner(sessions, rgb)
                    except Exception:
                        alpha = None
                    if alpha is not None:
                        return alpha, name
        return None
    except Exception:
        return None


def error_text(exc) -> str:
    message = str(exc or "扫描精裁模型操作失败")
    return message if isinstance(exc, (ComponentTrustError, ScanModelError)) else (
        "扫描精裁模型操作失败，请稍后重试")