"""Publisher-pinned FFmpeg selection, with no receipt or PATH trust fallback.

The reviewed archive pin is the authority. A candidate directory must contain
exactly the verified static FFmpeg/ffprobe pair, accompanied by that archive in
the component installer's package location. No download or configuration write
occurs here; missing proof disables execution.
"""
from __future__ import annotations

import os
from pathlib import Path

from .component_assets import FFMPEG_ARCHIVE
from .component_install import verify_ffmpeg
from .component_trust import ComponentTrustError


def verify_media_executable(value, *, probe=False) -> str:
    """Re-read independent publisher proof and the complete pair on every call."""
    try:
        if os.name != 'nt':
            raise ValueError
        if not isinstance(value, (str, os.PathLike)):
            raise ValueError
        raw = os.fspath(value)
        if not isinstance(raw, str) or not raw or any(ord(c) < 32 for c in raw):
            raise ValueError
        path = Path(raw)
        name = 'ffprobe.exe' if probe else 'ffmpeg.exe'
        if not path.is_absolute() or path.name.lower() != name:
            raise ValueError
        archive = path.parent.parent.parent / '.packages' / (
            'ffmpeg-' + FFMPEG_ARCHIVE.version + '-essentials.zip')
        verified = verify_ffmpeg(path.parent, archive)
        return str(verified / name)
    except ComponentTrustError:
        raise
    except Exception:
        raise ComponentTrustError('FFmpeg 缺少受信任的固定版本证明，已停止执行') from None
