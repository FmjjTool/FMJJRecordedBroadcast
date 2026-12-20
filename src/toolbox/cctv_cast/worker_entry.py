# -*- coding: utf-8 -*-
"""main.py 隐藏入口：以独立进程运行央视频投屏 worker。"""
from __future__ import annotations

import runpy
import sys
from pathlib import Path


def worker_main() -> int:
    args = sys.argv[sys.argv.index("--cctv-cast-worker") + 1:]
    data_dir = args[0] if args else ""
    root = Path(__file__).resolve().parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    sys.argv = [str(root / "worker.py"), str(data_dir)]
    runpy.run_path(str(root / "worker.py"), run_name="__main__")
    return 0
