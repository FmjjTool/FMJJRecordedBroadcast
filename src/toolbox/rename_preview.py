"""桌面命名投稿的默认参数与只读三帧预览。"""

from __future__ import annotations

import math
import random
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from threading import Event, Lock

from .config_manager import get_rename_config, save_rename_config_settings
from .convert_cache_store import RenamePreviewDefaults
from .date_folders import date_folder_value
from .edit_engine import EditCancelled, EditError, frame_jpeg
from .image_safety import ImageSafetyError, image_raster
from .recording_file_store import recording_directory
from .utils import get_video_info, is_video_file

# 与 image_probe 的图片 worker 并发槽位（2）一致，避免第三路并发拿到 busy 丢帧。
_PREVIEW_WORKERS = 2


def default_choice(choices, name):
    """旧配置没有默认账户，或默认项已被删除时沿用列表首项。"""
    return name if name in choices else (choices[0] if choices else "")


def preview_defaults():
    try:
        return RenamePreviewDefaults(**get_rename_config().preview_defaults)
    except (TypeError, ValueError):
        # 损坏的配置不能自动给文件添加类型，抽帧仍使用安全范围。
        return RenamePreviewDefaults(portrait="", landscape="")


def save_rename_parameters(defaults: RenamePreviewDefaults, *, default_account, default_platform,
                           video_suffix, subtitle_match_threshold, extra_info, append_extra_info):
    """一次校验并保存参数页的全部输入，失败时保留原配置。"""
    save_rename_config_settings({
        "default_account": default_account, "default_platform": default_platform,
        "preview_defaults": asdict(defaults), "video_suffix": video_suffix,
        "subtitle_match_threshold": subtitle_match_threshold,
        "extra_info": extra_info, "append_extra_info": append_extra_info,
    })
    return get_rename_config()


def default_live_type(orientation, defaults):
    return {"竖屏": defaults.portrait, "横屏": defaults.landscape}.get(orientation, "")


def _sample_times_ms(duration, defaults, fps):
    """首尾分别随机。若区间重叠，先为中点留位置，再限制中间帧不越过首尾。"""
    if type(duration) not in (float, int) or not 0 < duration <= 604800:
        return ()
    length = int(duration * 1000)
    middle = length // 2
    frame = math.ceil(1000 / fps) if 0.01 <= fps <= 1000 else 40
    if length < frame * 4:
        last = max(0, length - frame)
        return 0, last // 2, last
    low = defaults.edge_min * 1000
    high = min(defaults.edge_max * 1000, middle - frame)
    if high < low:
        low, high = length // 10, length // 4
    first = random.randint(low, high)
    last = length - max(frame, random.randint(low, high))
    radius = defaults.center_range * 1000
    center = random.randint(max(first + frame, middle - radius),
                            min(last - frame, middle + radius))
    return first, center, last


@contextmanager
def _source(root, video):
    path = Path(video)
    if (path.parent.parent != Path(root) or not date_folder_value(path.parent.name)
            or not is_video_file(path)):
        raise ValueError("请选择工作目录下日期文件夹内的视频")
    with recording_directory(root, path.parent.name) as owner:
        snapshot = owner.snapshot(path.name, for_external=True)
        if not snapshot["size"]:
            raise ValueError("视频为空")
        yield owner.path / path.name, snapshot


def inspect_rename_video(root, video, *, cancel):
    """只探测一次。返回文件身份，跨天目录扩展后仍可核对是否同一视频。"""
    if cancel():
        return None
    try:
        with _source(root, video) as (path, snapshot):
            info = get_video_info(str(path), cancel=cancel, display_orientation=True)
    except (OSError, ValueError):
        return None
    if cancel() or info.get("error"):
        return None
    width, height = info["width"], info["height"]
    if not (0 < width <= 8192 and 0 < height <= 8192 and width * height <= 40_000_000):
        return None
    return info, snapshot


def load_rename_frames(root, video, inspected, defaults, *, cancel, on_frame):
    """并发返回有界缩略图（最多两帧同时）。单张失败保留原位，切换文件或文件变化即停止。"""
    info, expected = inspected
    deadline = time.monotonic() + 30
    halted = Event()
    emit_lock = Lock()

    def stopped():
        return halted.is_set() or cancel() or time.monotonic() >= deadline

    def checkpoint():
        if stopped():
            raise EditCancelled("已停止取帧")

    times = _sample_times_ms(info["duration"], defaults, info["fps"])
    if not times:
        return

    def render(index, timestamp):
        if stopped():
            return
        try:
            with _source(root, video) as (path, snapshot):
                if snapshot != expected:
                    halted.set()
                    return
                # 压缩图不在此进程解码：同一 worker 一次完成全部帧校验与缩略图栅格化。
                data = frame_jpeg(path, timestamp, cancel=stopped)
            raster = image_raster(data, side=640, max_frames=1, max_total_pixels=40_000_000,
                                  allowed_formats=("JPEG",), check=checkpoint)
        except EditCancelled:
            return
        except (EditError, ImageSafetyError):
            raster = None
        except (OSError, ValueError):
            halted.set()
            return
        if not stopped():
            with emit_lock:
                on_frame(index, timestamp, raster)

    workers = min(_PREVIEW_WORKERS, len(times))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(render, index, timestamp)
                   for index, timestamp in enumerate(times)]
        for future in futures:
            future.result()
