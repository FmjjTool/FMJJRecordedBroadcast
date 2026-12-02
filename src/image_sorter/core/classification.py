"""Qt-free canonical classification naming rules shared with the desktop page.

The token rendering and sanitation below are extracted from ImageSorterPage;
filesystem effects and native verification belong to the workflow owner.
"""
from __future__ import annotations
from pathlib import Path
import re
import time
from typing import Dict, Optional

def render_auto_rename_stem(
    pattern: str,
    target_path: Path,
    source_path: Optional[Path],
    info: Dict[str, str],
) -> str:
    """渲染自动重命名模板（英文占位符 + 普通文本）。"""
    template = (pattern or "").strip()
    if not template:
        return ""

    now = time.localtime()
    source_name = (
        source_path.stem if isinstance(source_path, Path) and source_path else target_path.stem
    )

    replacements = {
        "source_name": source_name,
        "format": info.get("格式", ""),
        "resolution": info.get("分辨率", ""),
        "file_size": info.get("文件大小", ""),
        "created_time": info.get("创建时间", ""),
        "modified_time": info.get("修改时间", ""),
        "captured_time": info.get("拍摄时间", ""),
        "codec": info.get("编码", ""),
        "fps": info.get("帧率", ""),
        "duration": info.get("时长", ""),
        "bitrate": info.get("码率", ""),
        "maker": info.get("制造商", ""),
        "camera_model": info.get("相机型号", ""),
        "lens_model": info.get("镜头型号", ""),
        "iso": info.get("ISO", ""),
        "aperture": info.get("光圈", ""),
        "exposure_time": info.get("曝光时间", ""),
        "focal_length": info.get("焦距", ""),
        "date": time.strftime("%Y%m%d", now),
        "time": time.strftime("%H%M%S", now),
        "datetime": time.strftime("%Y%m%d_%H%M%S", now),
    }

    def _replace_token(match):
        token = match.group(1).strip()
        value = str(replacements.get(token, "")).strip()
        if not value or value == "未知":
            return ""
        return sanitize_filename_token(value)

    rendered = re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", _replace_token, template)
    rendered = sanitize_filename_token(rendered, preserve_delimiter=True, max_len=None)
    return rendered


def sanitize_filename_token(
    value: str,
    preserve_delimiter: bool = False,
    max_len: Optional[int] = 48,
) -> str:
    """清洗文件名 token：去非法字符，压缩空白。"""
    import unicodedata

    cleaned = str(value or "")
    cleaned = cleaned.replace("\t", " ").replace("\n", " ").replace("\r", " ")
    cleaned = "".join(ch for ch in cleaned if not (0x200B <= ord(ch) <= 0x200F))
    cleaned = unicodedata.normalize("NFKC", cleaned)

    illegal = '<>:"|?*'
    if preserve_delimiter:
        illegal = '<>:"|?*'  # 保留 / 供分隔
        cleaned = "".join(ch if (ch not in illegal or ch == "/") else "_" for ch in cleaned)
    else:
        cleaned = "".join(ch if ch not in illegal else "_" for ch in cleaned)

    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if max_len is not None and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" ._")
    return cleaned
