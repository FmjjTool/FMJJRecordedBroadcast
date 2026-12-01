"""本地资料站的受控命令执行；日志不转发命令或外部程序原文。"""
from __future__ import annotations

from pathlib import Path
import subprocess

from toolbox.subprocess_guard import ProcessError, run
from . import config


class RunError(RuntimeError):
    """外部命令执行失败。"""


def _command(cmd):
    if not isinstance(cmd, (list, tuple)) or not cmd:
        raise RunError("外部命令参数无效")
    command = list(cmd)
    try:
        executable = Path(command[0])
        if not executable.is_absolute() or not executable.is_file():
            raise ValueError
        # npm.cmd is a shell wrapper. Use its adjacent runtime and CLI script.
        if executable.name.lower() in ("npm.cmd", "npm"):
            node = executable.parent / ("node.exe" if executable.suffix else "node")
            script = executable.parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
            if not node.is_file() or not script.is_file():
                raise ValueError
            command = [str(node.resolve(strict=True)), str(script.resolve(strict=True)), *command[1:]]
        elif executable.suffix.lower() in (".cmd", ".bat", ".ps1"):
            raise ValueError
    except (OSError, ValueError, TypeError):
        raise RunError("外部命令必须使用已安装程序的明确路径") from None
    return command


def run_stream(cmd: list[str], cwd, log, env: dict | None = None,
               title: str = "", check: bool = True, *, timeout: float = 1800,
               cancel=None) -> tuple[int, list[str]]:
    """Bounded execution; return only fixed status/history classifications."""
    command = _command(cmd)
    log("正在执行外部程序")
    try:
        result = run(command, cwd=cwd, env=config.child_env() if env is None else env,
                     timeout=timeout, cancel=cancel, stderr=subprocess.STDOUT,
                     text=True, max_output_bytes=1024 * 1024)
    except ProcessError as exc:
        raise RunError(str(exc)) from None
    markers = ("unrelated histories", "Not possible to fast-forward",
               "not possible to fast-forward")
    classifications = [mark for mark in markers if mark in result.stdout]
    lines = classifications or ["外部程序执行完成" if result.returncode == 0 else "外部程序执行失败"]
    if check and result.returncode:
        raise RunError(f"外部程序执行失败（退出码 {result.returncode}）")
    log("外部程序执行完成" if result.returncode == 0 else "外部程序执行失败")
    return result.returncode, lines


def capture(cmd: list[str], cwd, env: dict | None = None, timeout: int = 30,
            merge_stderr: bool = True) -> tuple[int, str]:
    """Bounded machine-readable output; failures never return external text."""
    try:
        result = run(_command(cmd), cwd=cwd, env=config.child_env() if env is None else env,
                     timeout=timeout, text=True, max_output_bytes=1024 * 1024,
                     stderr=subprocess.PIPE)
        if result.returncode:
            return result.returncode, "外部程序执行失败"
        return 0, result.stdout.strip()
    except (ProcessError, RunError) as exc:
        return 1, str(exc)
