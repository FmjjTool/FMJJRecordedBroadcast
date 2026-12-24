"""WebUI 无窗口启动入口：python main.py --webui [--webui-port 8765]。

只导入 Qt-free 的看板服务；访问口令由父进程内存或启动环境传入，
入口消费后不再留在环境中，不写入地址文件或启动日志。
"""

from __future__ import annotations

import argparse
import os
import ssl
import string
import sys
import time


def _safe_print(text: str) -> None:
    try:
        if sys.stdout is not None:
            print(text, flush=True)
    except Exception:
        pass


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, _message):
        raise ValueError("invalid WebUI arguments")


def main(argv=None, *, token=None) -> int:
    inherited = os.environ.pop("FMJJ_WEBUI_TOKEN", "")
    token = inherited if token is None else token
    arguments = list(argv[1:] if argv is not None else sys.argv[1:])
    if any(arg == "--webui-token" or arg.startswith("--webui-token=") for arg in arguments):
        _safe_print("WebUI 启动已拒绝：请通过全局设置或进程环境传递访问口令，不能放入命令行参数。")
        return 2
    valid_chars = string.ascii_letters + string.digits + "-_"
    if (not isinstance(token, str) or not 32 <= len(token) <= 512
            or any(char not in valid_chars for char in token)):
        _safe_print("WebUI 启动已拒绝：请通过全局设置启动，或在进程环境中配置 32 至 512 位字母、数字、短横线或下划线组成的随机访问口令。")
        return 2
    parser = _SafeArgumentParser(prog="main.py --webui", allow_abbrev=False)
    parser.add_argument("--webui", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--webui-port", type=int, default=8765)
    parser.add_argument("--webui-host", default="127.0.0.1")
    parser.add_argument("--webui-tls-cert", default="")
    parser.add_argument("--webui-tls-key", default="")
    parser.add_argument("--webui-allow-insecure-lan", action="store_true")
    try:
        args, _unknown = parser.parse_known_args(arguments)
    except ValueError:
        _safe_print("WebUI 启动参数无效，请检查监听地址与端口后重试。")
        return 2
    app = None
    try:
        from toolbox.webui.privacy import install_logging_filter, register_secret
        register_secret(token)
        install_logging_filter()
        tls = None
        if args.webui_allow_insecure_lan and (args.webui_tls_cert or args.webui_tls_key):
            raise ValueError("insecure LAN HTTP cannot be combined with TLS files")
        if args.webui_tls_cert or args.webui_tls_key:
            if not args.webui_tls_cert or not args.webui_tls_key:
                raise ValueError("both TLS files are required")
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.minimum_version = ssl.TLSVersion.TLSv1_2
            def no_prompt():
                raise ValueError("interactive TLS key prompts are not supported")
            tls.load_cert_chain(args.webui_tls_cert, args.webui_tls_key, password=no_prompt)
        from toolbox.webui.app import build_app
        app = build_app(token, host=args.webui_host, port=args.webui_port, ssl_context=tls,
                        allow_insecure_lan=args.webui_allow_insecure_lan)
        app.start()
    except Exception:
        if app is not None:
            try:
                app.stop()
            except Exception:
                pass
        _safe_print("WebUI 启动失败：服务无法安全启动，请检查端口与运行环境后重试。")
        return 1
    _safe_print("WebUI 已启动；请使用全局设置中的访问地址或已配置的访问口令。")
    _safe_print("按 Ctrl+C 停止服务。")
    stop_failed = False
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            app.stop()
        except Exception:
            _safe_print("WebUI 停止失败，请检查服务状态。")
            stop_failed = True
    return 1 if stop_failed else 0


if __name__ == "__main__":
    sys.exit(main())
