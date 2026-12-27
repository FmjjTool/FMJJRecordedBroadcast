"""录播工具箱引擎包（从录播工具箱/src 合并而来）。

本包仅依赖 Python 标准库 + 系统 ffmpeg/ffprobe，不依赖任何第三方库，
因此可安全地作为懒加载模块：只有用户实际使用某个功能时才 import 对应引擎。
"""

import os as _os

if _os.environ.get("FMJJ_DOLT_NO_AUTO_INSTALL") != "1":
    from . import dolt_runtime as _dolt_runtime

    # 默认 config/dolt_engine.json 或显式 FMJJ_DOLT_CONFIG 启用时安装兼容层；
    # 独立子进程（如 tcdoc worker）不会执行 main.py，也必须在这里自动接入。
    # 配置缺失（显式路径）、损坏或缺少 pymysql 时由底层直接抛错，禁止静默回落 SQLite。
    if _dolt_runtime.enabled():
        from . import dolt_compat as _dolt_compat
        _dolt_compat.install()
