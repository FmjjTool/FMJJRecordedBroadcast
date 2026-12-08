"""资料站项目的本地运行编排（微信小程序 + 小程序后端 + Wiki 网站）。

小程序必须连同它自己的本地后端一起运行：前端启动时会探测 127.0.0.1:8010，
探不到就静默改用线上接口。那种「页面看起来正常、数据其实来自生产」的状态
在小程序开发里最难排查，所以后端没起来时这里不会去打开工程。

启动与停止成对：开始是「后端 → 工程窗口」，停止是「工程窗口 → 后端进程树」。
前端窗口属于开发者工具自己的进程，只请求关闭窗口、绝不结束它的进程；后端是
本进程用受控子进程拉起的，停止时按作业对象收回整棵进程树。
"""

from __future__ import annotations

from pathlib import Path

from toolbox.webwiki import config, deploy, devtools, miniappapi

MINIAPP = "miniapp"
WIKI = "wiki"
ALL = "all"
ALLOWED_SCOPES = (MINIAPP, WIKI, ALL)
PROJECT_OPTIONS = (
    {"value": MINIAPP, "label": "仅微信小程序",
     "description": "先启动本地小程序后端，再在微信开发者工具打开工程；不会上传或发布"},
    {"value": WIKI, "label": "仅 Wiki 网站",
     "description": "只启动 Wiki 网页和 API 服务"},
    {"value": ALL, "label": "全部（小程序 + 后端 + Wiki）",
     "description": "启动小程序后端并打开工程，同时启动 Wiki 网页和 API 服务"},
)


class ProjectStartError(RuntimeError):
    """所选项目部分或全部启动失败，消息保留已成功的项目。"""

    def __init__(self, completed: list[str], errors: list[str]):
        self.completed = tuple(completed)
        self.errors = tuple(errors)
        prefix = "已完成：" + "、".join(completed) + "；" if completed else ""
        super().__init__(prefix + "未能启动：" + "；".join(errors))


class ProjectStopError(RuntimeError):
    """所选项目部分或全部停止失败，消息保留已停止的项目。"""

    def __init__(self, stopped: list[str], errors: list[str]):
        self.stopped = tuple(stopped)
        self.errors = tuple(errors)
        prefix = "已停止：" + "、".join(stopped) + "；" if stopped else ""
        super().__init__(prefix + "未能停止：" + "；".join(errors))


def _miniapp_api(base: Path, api_service):
    """复用界面持有的服务实例；目录变了才换根，避免丢掉正在运行的归属。"""
    if api_service is None:
        return miniappapi.MiniappApiService(base)
    if Path(api_service.root) != base:
        api_service.set_root(base)
    return api_service


def start_selected(scope: str, root: str | Path | None = None, log=print,
                   service=None, open_miniapp=None, api_service=None) -> str:
    """启动小程序后端并打开工程、启动 Wiki 网站，或依次执行。"""
    selected = str(scope or "").strip()
    if selected not in ALLOWED_SCOPES:
        raise ValueError("运行范围无效，请重新选择项目。")

    base = Path(root or config.root_dir())
    start_miniapp = selected in (MINIAPP, ALL)
    start_wiki = selected in (WIKI, ALL)
    completed: list[str] = []
    errors: list[str] = []

    if start_miniapp:
        api = _miniapp_api(base, api_service)
        try:
            api.start(log)
            completed.append("小程序后端（本地 8010）")
        except Exception as exc:  # noqa: BLE001 - 后端失败时仍然尝试 Wiki
            errors.append(f"小程序后端：{exc}")
            log(errors[-1])
        else:
            try:
                opener = open_miniapp or devtools.open_project
                message = opener(config.miniapp_dir(base))
                log(message)
                completed.append("微信小程序")
            except Exception as exc:  # noqa: BLE001 - 继续尝试另一个所选项目
                errors.append(f"微信小程序：{exc}")
                log(errors[-1])

    if start_wiki:
        try:
            try:
                deploy.warm_covers(base, log)
            except Exception as exc:  # noqa: BLE001 - 预热失败不影响服务启动
                log(f"封面预热跳过：{exc}")
            if service is None:
                from toolbox.webwiki.server import SiteService

                service = SiteService(base)
            service.start(log)
            completed.append("Wiki 网站（网页 + API）")
        except Exception as exc:  # noqa: BLE001 - 保留小程序启动结果
            errors.append(f"Wiki 网站（网页 + API）：{exc}")
            log(errors[-1])

    if errors:
        raise ProjectStartError(completed, errors)

    if start_miniapp and start_wiki:
        return "已启动小程序后端并在开发者工具打开工程；已启动 Wiki 网站（网页 + API）"
    if start_miniapp:
        return "已启动小程序后端（127.0.0.1:8010），并在开发者工具打开工程（未上传或发布）"
    return "已启动 Wiki 网站（网页 + API）"


def stop_selected(scope: str, root: str | Path | None = None, log=print, *,
                  service=None, api_service=None,
                  close_miniapp=None) -> str:
    """按启动顺序的倒序收尾：先关工程窗口，再结束自己拉起的进程树。"""
    selected = str(scope or "").strip()
    if selected not in ALLOWED_SCOPES:
        raise ValueError("运行范围无效，请重新选择项目。")

    base = Path(root or config.root_dir())
    stop_miniapp = selected in (MINIAPP, ALL)
    stop_wiki = selected in (WIKI, ALL)
    stopped: list[str] = []
    errors: list[str] = []

    if stop_miniapp:
        # 工程窗口由开发者工具持有：只请求关闭窗口，不结束它的进程；
        # 工具已经关闭或没开服务端口都不算停止失败。
        try:
            closer = close_miniapp or devtools.close_project
            log(closer(config.miniapp_dir(base)))
        except Exception as exc:  # noqa: BLE001 - 窗口本来就不在也算已收尾
            log(f"开发者工具窗口未关闭：{exc}")
        try:
            if api_service is not None and api_service.running:
                api_service.stop(log)
                stopped.append("小程序后端")
        except Exception as exc:  # noqa: BLE001 - 继续停止其它所选项目
            errors.append(f"小程序后端：{exc}")
            log(errors[-1])

    if stop_wiki:
        try:
            if service is not None and service.running:
                service.stop(log)
                stopped.append("Wiki 网站（网页 + API）")
        except Exception as exc:  # noqa: BLE001 - 保留小程序收尾结果
            errors.append(f"Wiki 网站（网页 + API）：{exc}")
            log(errors[-1])

    if errors:
        raise ProjectStopError(stopped, errors)
    if not stopped:
        return "没有由本页启动、仍在运行的项目"
    return "已停止：" + "、".join(stopped)
