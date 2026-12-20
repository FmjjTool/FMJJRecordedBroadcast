# -*- coding: utf-8 -*-
"""main.py 隐藏入口：以独立进程运行央视频投屏 worker。"""
from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path


def worker_main() -> int:
    args = sys.argv[sys.argv.index("--cctv-cast-worker") + 1:]
    data_dir = args[0] if args else ""
    # 上游 ysp-live.py 在 Windows 启动时调用 os.system('') 探测控制台颜色，
    # 会额外拉起 cmd.exe 弹窗；worker 已丢弃诊断输出，这里让空命令直接返回。
    real_system = os.system

    def quiet_system(command):
        if not command:
            return 0
        return real_system(command)

    os.system = quiet_system
    root = Path(__file__).resolve().parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    sys.argv = [str(root / "worker.py"), str(data_dir)]
    runpy.run_path(str(root / "worker.py"), run_name="__main__")
    return 0
