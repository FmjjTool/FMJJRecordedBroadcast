"""WebUI 资料站：仓库同步、站点启停、访问统计与源文档链接。

启动与构建须有完整可信材料；材料未齐全时在读取项目、预热或执行前拒绝。
停止只使用本进程捕获的自有服务实例。
GitHub 登录态、后台密码都复用桌面端已保存的凭据，不在页面回显。
"""

from __future__ import annotations

import json
import threading
import ntpath
import re
from functools import wraps
from pathlib import Path
from datetime import datetime

from toolbox.webwiki import projects as wiki_projects
from toolbox.output_privacy import clean_text, json_bytes, public_payload

from toolbox.public_json import checked_public

_SERVICE = None
_LOCK = threading.Lock()
_ACTION_LOCK = threading.Lock()


def _site_operation(function):
    @wraps(function)
    def run(*args, **kwargs):
        if not _ACTION_LOCK.acquire(blocking=False):
            raise ValueError("资料站已有操作进行中，请等待完成后重试")
        try:
            return function(*args, **kwargs)
        finally:
            _ACTION_LOCK.release()
    return run


def _active(service):
    return bool(service is not None and
                (service.running or getattr(service, "_backend_thread", None) is not None))


def _same_root(left, right):
    return ntpath.normcase(ntpath.normpath(str(left))) == ntpath.normcase(ntpath.normpath(str(right)))


def project_start_capabilities() -> dict:
    """Pure capability facts; saved directories never establish code trust."""
    wiki = "网站启动未开放：Python 解释器、项目代码与依赖的可信校验材料尚未齐全。"
    miniapp = "小程序启动未开放：开发者工具与工程的可信校验材料尚未齐全，请手动打开工程。"
    return {wiki_projects.WIKI: {"available": False, "reason": wiki},
            wiki_projects.MINIAPP: {"available": False, "reason": miniapp},
            wiki_projects.ALL: {"available": False, "reason": wiki + miniapp}}


def check_project_start(payload: dict) -> str:
    """Refuse before config, service creation, health, warm-up or execution."""
    if (type(payload) is not dict or set(payload) != {"scope"}
            or type(payload.get("scope")) is not str
            or payload["scope"] not in wiki_projects.ALLOWED_SCOPES):
        raise ValueError("运行范围无效，请重新选择项目。")
    capability = project_start_capabilities()[payload["scope"]]
    if capability["available"] is not True:
        raise ValueError(capability["reason"])
    return payload["scope"]


def _settings_dto(context, *, busy=None):
    from toolbox.webwiki import deploy as deploy_mod
    with _LOCK:
        service = _SERVICE
        if not _active(service):
            service = None
        runtime = {"active": _active(service),
                   "root": str(service.root) if service is not None else context["root"],
                   "api_port": service.api_port if service is not None else context["values"]["webwiki_backend_port"],
                   "site_port": service.site_port if service is not None else context["values"]["webwiki_site_port"]}
    pending = runtime["active"] and (
        not _same_root(runtime["root"], context["root"])
        or runtime["api_port"] != context["values"]["webwiki_backend_port"]
        or runtime["site_port"] != context["values"]["webwiki_site_port"])
    return dict(context, runtime=runtime, restart_required=bool(pending),
                busy=_ACTION_LOCK.locked() if busy is None else busy,
                build=deploy_mod.frontend_build_capability(),
                project_start=project_start_capabilities())


@checked_public
def settings() -> dict:
    """Read saved/effective settings without service creation or health probes."""
    from toolbox.webwiki import config as wiki_cfg
    try:
        return _settings_dto(wiki_cfg.settings_context())
    except Exception:
        raise ValueError("资料站设置读取失败：配置不可用，请检查配置后刷新") from None


def _settings_payload(payload, *, values=False):
    allowed = {"revision", "confirmed"} | ({"values"} if values else set())
    if (type(payload) is not dict or set(payload) != allowed
            or payload.get("confirmed") is not True
            or type(payload.get("revision")) is not str
            or re.fullmatch(r"[0-9a-f]{64}", payload["revision"]) is None):
        raise ValueError("资料站操作未开始：请刷新设置、核对内容并确认")
    if values:
        fields = {"webwiki_dir", "webwiki_backend_port", "webwiki_site_port"}
        supplied = payload["values"]
        if (type(supplied) is not dict or set(supplied) != fields
                or type(supplied.get("webwiki_dir")) is not str):
            raise ValueError("资料站设置保存失败：目录或端口格式不正确，请检查后重试")
    return payload


@checked_public
@_site_operation
def save_settings(payload: dict) -> dict:
    global _SERVICE
    from toolbox.webwiki import config as wiki_cfg
    payload = _settings_payload(payload, values=True)
    try:
        context = wiki_cfg.settings_context()
        if context["revision"] != payload["revision"]:
            raise ValueError("webwiki_settings_changed")
        desired = payload["values"]["webwiki_dir"] or context["default_root"]
        with _LOCK:
            if _active(_SERVICE) and not _same_root(_SERVICE.root, desired):
                raise ValueError("webwiki_service_active")
        saved = wiki_cfg.save_settings(payload["values"], payload["revision"])
        with _LOCK:
            if not _active(_SERVICE):
                _SERVICE = None
        result = _settings_dto(saved, busy=False)
        result["summary"] = ("资料站设置已保存；端口将在手动停止并再次启动网站后生效。"
                             if result["restart_required"] else "资料站设置已保存。")
        return result
    except ValueError as exc:
        messages = {"webwiki_settings_changed": "资料站设置已变化，请刷新后重新核对并保存",
                    "webwiki_service_active": "目录未保存：网站仍在运行，请先停止网站后更换目录",
                    "webwiki_root_unavailable": "目录未保存：请选择已存在、可写的本机目录，且不能包含链接"}
        raise ValueError(messages.get(str(exc),
                         "资料站设置保存失败：目录或端口格式不正确，请检查后重试")) from None
    except Exception:
        raise ValueError("资料站设置保存失败：配置不可用或正被占用，请稍后刷新并核对") from None


@_site_operation
def build_frontend(payload: dict, on_log=None, is_cancelled=None) -> dict:
    from toolbox.webwiki import config as wiki_cfg, deploy as deploy_mod
    payload = _settings_payload(payload)
    if is_cancelled is not None and is_cancelled():
        raise ValueError("前端构建已取消")
    capability = deploy_mod.frontend_build_capability()
    if capability["available"] is not True:
        raise ValueError(capability["reason"])
    context = wiki_cfg.settings_context()
    if context["revision"] != payload["revision"]:
        raise ValueError("资料站设置已变化，请刷新后重新核对再构建")
    # The independent boundary never falls back to rebuild/deploy or legacy npm.
    deploy_mod.build_frontend_only(Path(context["root"]), on_log or (lambda _msg: None),
                                   cancel=is_cancelled)
    raise ValueError("前端构建未核实完成，请检查构建状态；不会自动重试")


def _webwiki():
    from toolbox.webwiki import (analytics, config as wiki_cfg,
                                 credentials as wiki_creds, deploy,
                                 gitops, localimages, server)
    return analytics, wiki_cfg, wiki_creds, deploy, gitops, localimages, server


def _service():
    global _SERVICE
    _, wiki_cfg, _, _, _, _, server = _webwiki()
    context = wiki_cfg.settings_context()
    with _LOCK:
        if _SERVICE is not None and not _active(_SERVICE) and (
                not _same_root(_SERVICE.root, context["root"])
                or _SERVICE.api_port != context["values"]["webwiki_backend_port"]
                or _SERVICE.site_port != context["values"]["webwiki_site_port"]):
            _SERVICE = None
        if _SERVICE is None:
            candidate = server.SiteService(Path(context["root"]))
            if (candidate.api_port != context["values"]["webwiki_backend_port"]
                    or candidate.site_port != context["values"]["webwiki_site_port"]):
                raise ValueError("资料站设置已变化，请刷新后重新核对再启动")
            _SERVICE = candidate
        return _SERVICE


def _ts(value) -> str:
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value)).strftime(
                "%Y-%m-%d %H:%M:%S")
        except (ValueError, OSError):
            return ""
    return str(value or "")


def _public_result(value):
    try:
        return json.loads(json_bytes(public_payload(value)))
    except Exception:
        raise ValueError() from None


def _display_text(value, limit):
    try:
        return _public_result(clean_text(value))[:limit]
    except Exception:
        raise ValueError() from None


def _repo_rows(gitops, wiki_cfg) -> list[dict]:
    rows = []
    for name in ("mandisa-miniprogram", "webwiki-api", "webwiki"):
        label = wiki_cfg.REPO_LABELS.get(name, name)
        try:
            state = gitops.repo_state(name)
        except Exception as exc:
            rows.append({"name": name, "label": label, "exists": False,
                         "text": f"{label}：{_display_text(str(exc), 60)}"})
            continue
        if state.get("exists"):
            extra = "（有本地改动）" if state.get("dirty") else ""
            rows.append({"name": name, "label": label, "exists": True,
                         "commit": state.get("commit") or "?",
                         "dirty": bool(state.get("dirty")),
                         "text": f"{label}（{name}）@{state.get('commit') or '?'}{extra}"})
        else:
            rows.append({"name": name, "label": label, "exists": False,
                         "text": f"{label}（{name}）：未拉取"})
    return rows


def overview() -> dict:
    analytics, wiki_cfg, wiki_creds, deploy, gitops, localimages, _server = \
        _webwiki()
    try:
        creds = wiki_creds.load() or {}
    except Exception:
        creds = {}
    logged_in = bool(creds.get("token"))
    repos = _repo_rows(gitops, wiki_cfg)
    try:
        data = deploy.data_status()
    except Exception:
        data = {"exists": False}
    try:
        local_images = int(localimages.available_count())
    except Exception:
        local_images = 0
    try:
        service = _service().status()
    except Exception:
        api_port, site_port = wiki_cfg.ports()
        service = {"running": False, "api_running": False,
                   "url": f"http://127.0.0.1:{site_port}/",
                   "api_port": api_port, "site_port": site_port}
    scope = ""
    try:
        scope = wiki_cfg.analytics_scope()
    except Exception:
        scope = "human"
    try:
        latest = analytics.load_latest_ro(scope) or {}
    except Exception:
        latest = {}
    try:
        history = analytics.load_history_ro(14, scope) or []
    except Exception:
        history = []
    try:
        fetch_log = analytics.load_fetch_log_ro(10) or []
    except Exception:
        fetch_log = []
    try:
        has_today = bool(analytics.has_today_ro(scope))
    except Exception:
        has_today = False
    try:
        from toolbox.tcdoc import config as tcdoc_cfg

        docs = [{"name": doc.get("name") or doc.get("key"),
                 "url": doc.get("url") or ""}
                for doc in tcdoc_cfg.load_docs()]
    except Exception:
        docs = []
    return _public_result({
        "github": {"logged_in": logged_in},
        "repos": repos,
        "repo_options": list(wiki_cfg.REPO_OPTIONS),
        "project_options": list(wiki_projects.PROJECT_OPTIONS),
        "data": {
            "exists": bool(data.get("exists")),
            "mtime": _ts(data.get("mtime")),
            "size_mb": data.get("size_mb") or 0,
            "songs": data.get("songs") or 0,
            "events": data.get("events") or 0,
            "goods": data.get("goods") or 0,
            "posts": data.get("posts") or 0,
            "live": data.get("live") or 0,
            "local_images": local_images,
        },
        "service": {
            "api_running": bool(service.get("api_running")),
            "site_running": bool(service.get("running")),
            "url": service.get("url") or "",
            "api_port": service.get("api_port"),
            "site_port": service.get("site_port"),
        },
        "paths": {"root": str(wiki_cfg.root_dir())},
        "analytics": {
            "scope": scope,
            "scope_label": analytics.scope_label(scope),
            "has_today": has_today,
            "latest": {
                "date": latest.get("stat_date") or latest.get("date") or "",
                "visitors": latest.get("visitors"),
                "sessions": latest.get("sessions"),
                "pageviews": latest.get("pageviews"),
                "online": latest.get("online"),
                "fetched_at": _ts(latest.get("fetched_at")),
            } if latest else {},
            "history": [{
                "date": row.get("stat_date") or "",
                "scope": analytics.scope_label(row.get("scope") or scope),
                "visitors": row.get("visitors"),
                "opens": row.get("sessions"),
                "views": row.get("pageviews"),
            } for row in history],
            "fetch_log": [{
                "time": _ts(row.get("at") or row.get("created_at")),
                "ok": bool(row.get("ok")),
                "message": _display_text(str(row.get("message") or ""), 120),
            } for row in fetch_log],
        },
        "docs": docs,
        "has_password": bool(analytics.has_password()),
        "note": ("微信小程序与 Wiki 网站可单独运行，也可同时运行；"
                 "更新仓库和一键部署是另一组操作。"),
    })


@_site_operation
def deploy(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """一键部署 Wiki：更新三仓库 → 装依赖 → 重建 / 构建 → 启动网页 + API。"""
    from toolbox.webwiki import deploy as build_owner
    capability = build_owner.frontend_build_capability()
    if capability.get("available") is not True:
        raise ValueError(capability["reason"])
    analytics, wiki_cfg, wiki_creds, deploy_mod, _gitops, _images, server = \
        _webwiki()
    log = on_log or (lambda _msg: None)
    creds = wiki_creds.load() or {}
    token = str(creds.get("token") or "")
    if not token:
        raise ValueError("未登录 GitHub：请先在桌面端「资料站」登录")
    root = wiki_cfg.root_dir()
    cancel = is_cancelled or (lambda: False)

    svc = _service()
    if svc.running:
        log("停止旧服务…")
        svc.stop(log)

    deploy_mod.deploy_all(
        root, token, log,
        progress=lambda step, total, label: log(f"[{step}/{total}] {label}"),
        cancel=lambda: bool(cancel()))
    if cancel():
        raise ValueError("已取消部署")
    log("启动服务…")
    url = svc.start(log)
    return {"url": url, "status": svc.status(),
            "summary": "部署完成，站点已启动：" + url}


@checked_public
@_site_operation
def pull_repositories(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """更新单个或全部仓库，只同步代码，不构建或启动服务。"""
    _analytics, wiki_cfg, wiki_creds, _deploy, gitops, _images, _server = _webwiki()
    if not payload.get("confirmed"):
        raise ValueError("请先确认要更新所选仓库")
    creds = wiki_creds.load() or {}
    token = str(creds.get("token") or "")
    if not token:
        raise ValueError("尚未登录 GitHub，请先在桌面端资料站登录")
    root = wiki_cfg.root_dir()
    log = on_log or (lambda _msg: None)

    def safe_log(message):
        text = str(message).replace(str(root), "资料站目录")
        log(text)

    summary = gitops.pull_repositories(
        payload.get("repositories"), token, safe_log, root,
        is_cancelled=is_cancelled)
    return {"repositories": summary,
            "summary": "仓库已更新：" + summary + "。网站服务未启动。"}


@_site_operation
def rebuild(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """只重建站点数据并构建前端（不拉代码、不装依赖）。"""
    from toolbox.webwiki import deploy as build_owner
    capability = build_owner.frontend_build_capability()
    if capability.get("available") is not True:
        raise ValueError(capability["reason"])
    _a, wiki_cfg, _c, deploy_mod, _g, _i, _s = _webwiki()
    log = on_log or (lambda _msg: None)
    root = wiki_cfg.root_dir()
    cancel = is_cancelled or (lambda: False)
    log("重建站点数据…")
    deploy_mod.sync_docs(root, log)
    if cancel():
        raise ValueError("已取消")
    log("构建前端…")
    deploy_mod.build_frontend(root, log)
    return {"summary": "站点数据与前端已重建（如服务在运行，刷新页面即可）"}


@_site_operation
def start_service() -> dict:
    check_project_start({"scope": wiki_projects.WIKI})
    svc = _service()
    url = svc.start(lambda msg: None)
    return {"url": url, "status": svc.status(), "summary": "服务已启动：" + url}


@_site_operation
def start_projects(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """在本机开发者工具打开小程序，启动 Wiki 网站，或执行两项。"""
    if is_cancelled is not None and is_cancelled():
        raise ValueError("运行项目已取消")
    scope = check_project_start(payload)
    _analytics, wiki_cfg, _creds, _deploy, _gitops, _images, _server = _webwiki()
    service = (_service() if scope in (wiki_projects.WIKI, wiki_projects.ALL)
               else None)
    summary = wiki_projects.start_selected(
        scope, wiki_cfg.root_dir(),
        on_log or (lambda _msg: None), service=service)
    return {"summary": summary}


@checked_public
@_site_operation
def stop_service() -> dict:
    # Stop our captured instance even if its saved settings became unreadable.
    # This never constructs or adopts a service merely to stop it.
    with _LOCK:
        svc = _SERVICE
    if svc is None:
        return {"status": {"running": False, "api_running": False},
                "summary": "当前没有由 WebUI 启动的网站服务"}
    svc.stop(lambda msg: None)
    return {"status": svc.status(), "summary": "服务已停止"}


def collect_today(payload: dict, on_log=None, is_cancelled=None) -> dict:
    from toolbox import webui_analytics
    return webui_analytics.collect(payload,on_log,is_cancelled)


def save_password(payload: dict) -> dict:
    analytics, _c, _creds, _d, _g, _i, _s = _webwiki()
    password = str(payload.get("password") or "").strip()
    if not password:
        raise ValueError("请填写后台密码")
    if not analytics.save_password(password):
        raise ValueError("密码保存失败（本机加密存储不可用）")
    return {"has_password": True, "summary": "后台密码已保存（加密）"}
