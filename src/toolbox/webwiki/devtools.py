"""微信开发者工具启动适配：打开本地小程序工程，不执行上传或发布。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path

from toolbox.subprocess_guard import ProcessError, run as run_guarded

# No official native CLI release has been reviewed yet. Never infer trust from
# a generic PATH name, installation directory, wrapper or caller-provided path.
_TRUSTED_CLI_SHA256: dict[str, str] = {}


class DevToolsError(RuntimeError):
    """微信开发者工具未安装或本地工程无法打开。"""


def _cli_candidates() -> list[Path]:
    candidates: list[Path] = []
    for key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(key)
        if not base:
            continue
        suffixes = (
            Path("Tencent") / "微信web开发者工具" / "cli.bat",
            Path("Programs") / "微信开发者工具" / "cli.bat",
            Path("微信开发者工具") / "cli.bat",
        )
        candidates.extend(Path(base) / suffix for suffix in suffixes)
    return candidates


def _verified_cli(value: str | Path) -> Path:
    try:
        candidate = Path(value).expanduser()
        if (not candidate.is_absolute() or candidate.is_symlink()
                or candidate.suffix.lower() != ".exe"):
            raise ValueError
        cli = candidate.resolve(strict=True)
        expected = _TRUSTED_CLI_SHA256.get(cli.name.casefold(), "")
        if not expected or not cli.is_file() or cli.stat().st_size > 64 * 1024 * 1024:
            raise ValueError
        digest = hashlib.sha256()
        total = 0
        with cli.open("rb") as source:
            for chunk in iter(lambda: source.read(65536), b""):
                total += len(chunk)
                if total > 64 * 1024 * 1024:
                    raise ValueError
                digest.update(chunk)
        if not hmac.compare_digest(digest.hexdigest(), expected):
            raise ValueError
        return cli
    except (OSError, ValueError, TypeError):
        raise DevToolsError("开发者工具 CLI 尚未通过可信版本校验，已停止启动；请手动打开工程") from None


def find_cli() -> Path:
    """Only a reviewed native CLI can be selected; wrappers are never executed."""
    for candidate in _cli_candidates():
        try:
            return _verified_cli(candidate.with_suffix(".exe"))
        except DevToolsError:
            continue
    raise DevToolsError("开发者工具 CLI 尚无可用可信版本，已停止启动；请手动打开工程")


def open_project(project_dir: str | Path, *, cli_path: str | Path | None = None,
                 startfile=None) -> str:
    """请求微信开发者工具打开已同步的小程序工程。

    只打开本地工程，不构建发布包、不上传代码，也不操作账户登录状态。
    """
    project = Path(project_dir).expanduser().resolve()
    config_path = project / "project.config.json"
    if not project.is_dir() or not config_path.is_file():
        raise DevToolsError(
            "小程序工程尚未同步到资料站目录，请先更新「微信小程序主程序」仓库。")

    try:
        with config_path.open("r", encoding="utf-8-sig") as source:
            payload = source.read(1024 * 1024 + 1)
        if len(payload) > 1024 * 1024:
            raise ValueError
        project_config = json.loads(payload)
    except (OSError, ValueError):
        raise DevToolsError("小程序工程配置无法读取，请检查本地项目文件后重试。") from None
    if not isinstance(project_config, dict) or project_config.get("compileType") != "miniprogram":
        raise DevToolsError("所选目录不是有效的微信小程序工程。")

    cli = _verified_cli(cli_path if cli_path is not None else find_cli())

    project_text = str(project)
    if any(char in project_text for char in '"%&|<>^!\r\n'):
        raise DevToolsError(
            "小程序工程路径含有微信开发者工具命令行不支持的字符，请更换资料站目录后重试。")

    command = [str(cli), "open", "--project", project_text]
    try:
        result = run_guarded(command, cwd=project, timeout=30, max_output_bytes=65536)
    except ProcessError:
        raise DevToolsError("开发者工具请求未完成，已停止启动") from None
    if result.returncode:
        raise DevToolsError("开发者工具未能打开工程")
    return "已请求微信开发者工具打开小程序工程（未上传或发布）"
