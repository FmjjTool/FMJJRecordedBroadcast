"""本地资料站 · 依赖安装、腾讯文档同步与前端构建。"""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, urlunsplit

import httpx

from . import config, imgcache, localimages, miniappapi, runner


class DeployError(RuntimeError):
    """部署步骤失败。"""


_MAX_WARM_COVER_BYTES = 4 * 1024 * 1024
_WARM_COVER_TYPES = {
    "image/jpeg", "image/png", "image/webp", "image/gif",
}
_WARM_COVER_HOSTS = (
    "docs.qq.com", "hdslb.com", "bilibili.com", "douyinpic.com",
    "douyincdn.com", "kwaicdn.com", "kuaishou.com", "sinaimg.cn",
    "weibo.com", "xiaohongshu.com", "xhscdn.com", "qpic.cn",
)


def _checked_cover_url(value: str) -> str:
    raw = str(value or "").strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    try:
        parts = urlparse(raw)
        host = (parts.hostname or "").casefold().rstrip(".")
        if (parts.scheme != "https" or not host
                or parts.username is not None or parts.password is not None
                or parts.port not in (None, 443) or parts.fragment
                or not any(host == allowed or host.endswith("." + allowed)
                           for allowed in _WARM_COVER_HOSTS)):
            raise ValueError
        return urlunsplit(("https", host, parts.path or "/", parts.query, ""))
    except (TypeError, ValueError):
        raise DeployError("封面地址未通过安全校验") from None


def ensure_python_env(root: Path | None = None, log=print) -> Path:
    """创建资料站专用虚拟环境并安装 webwiki-api 依赖，返回 venv python。"""
    root = Path(root or config.root_dir())
    python = config.venv_python(root)
    api = config.api_dir(root)
    if not (api / "requirements.txt").is_file():
        raise DeployError("webwiki-api 代码不存在，请先拉取代码")
    if not python.is_file():
        base = config.find_python()
        log(f"创建虚拟环境：{config.venv_dir(root)}")
        runner.run_stream([base, "-m", "venv", str(config.venv_dir(root))],
                          root, log, title="创建 Python 虚拟环境")
        python = config.venv_python(root)
        if not python.is_file():
            raise DeployError("虚拟环境创建失败（未找到 Scripts/python.exe）")
    log("安装 / 校验 webwiki-api 依赖（fastapi / uvicorn / httpx）")
    runner.run_stream(
        [str(python), "-m", "pip", "install", "--disable-pip-version-check",
         "-r", str(api / "requirements.txt")],
        api, log, title="安装 Python 依赖")
    return python


def ensure_miniapp_api_env(root: Path | None = None, log=print) -> Path:
    """创建小程序后端独立虚拟环境并安装依赖，返回该环境的 python。

    与 Wiki API 分环境：小程序后端额外依赖 PyJWT / Pillow，两边版本互不影响。
    仓库的 requirements.txt 漏了 python-multipart，而 routers/upload.py 的
    表单上传在导入期就会要它（缺了直接 RuntimeError），这里一并补装。
    """
    root = Path(root or config.root_dir())
    api = config.miniapp_api_dir(root)
    python = config.miniapp_api_python(root)
    if not (api / "requirements.txt").is_file():
        raise DeployError("小程序后端代码不存在，请先拉取「微信小程序后端」仓库")
    if not python.is_file():
        base = config.find_python()
        log(f"创建小程序后端虚拟环境：{config.miniapp_api_venv_dir(root)}")
        runner.run_stream([base, "-m", "venv", str(config.miniapp_api_venv_dir(root))],
                          root, log, title="创建小程序后端虚拟环境")
        python = config.miniapp_api_python(root)
        if not python.is_file():
            raise DeployError("小程序后端虚拟环境创建失败（未找到 Scripts/python.exe）")
    log("安装 / 校验小程序后端依赖（fastapi / uvicorn / sqlalchemy / pyjwt）")
    runner.run_stream(
        [str(python), "-m", "pip", "install", "--disable-pip-version-check",
         "-r", str(api / "requirements.txt"), "python-multipart>=0.0.9"],
        api, log, title="安装小程序后端依赖")
    # 空库首次启动时业务表还不存在（建表逻辑只在仓库自带的迁移脚本里），
    # 不跑这一步列表接口会直接 500。脚本幂等，重复执行只补缺失的表和列。
    log("初始化小程序后端数据表（按仓库 schema 建缺失表，不改已有数据）")
    runner.run_stream([str(python), "migrate_media.py"], api, log,
                      env=miniappapi.runtime_env(root), title="初始化小程序后端数据表")
    return python


def ensure_node_deps(root: Path | None = None, log=print, force: bool = False) -> Path:
    """安装前端依赖（node_modules 已存在时默认跳过）。"""
    web = config.web_dir(root)
    if not (web / "package.json").is_file():
        raise DeployError("webwiki 代码不存在，请先拉取代码")
    _node, npm = config.find_node()
    if (web / "node_modules").is_dir() and not force:
        log("前端依赖已存在，跳过 npm 安装")
        return web
    if force and (web / "node_modules").is_dir():
        # 显式「安装依赖」只做增量更新，不用 npm ci 删掉现有 node_modules
        cmd = [npm, "install", "--no-audit", "--no-fund"]
        title = "更新前端依赖（npm install）"
    elif (web / "package-lock.json").is_file():
        cmd = [npm, "ci", "--no-audit", "--no-fund"]
        title = "安装前端依赖（npm ci）"
    else:
        cmd = [npm, "install", "--no-audit", "--no-fund"]
        title = "安装前端依赖（npm install）"
    runner.run_stream(cmd, web, log, title=title)
    return web


def frontend_build_capability() -> dict:
    """WebUI 远程请求的独立构建门禁；桌面本机部署不走这里。

    webui_localwiki 在读取设置、创建服务或执行命令之前用它拒绝；
    桌面页由本机用户显式点击，直接调用 build_frontend()，不受此固定拒绝影响。
    """
    return {"available": False,
            "reason": "前端构建未开放：Node/npm 与项目脚本的可信校验材料尚未齐全，请等待校验支持。"}


def is_retryable(exc: BaseException) -> bool:
    """整链重跑只对外部命令失败有意义。

    git 拉取已在 gitops 内逐档尝试全部网络通道，重复整链只会再等一轮；
    代码缺失、依赖未装、数据未同步、构建产物缺失等前置条件重跑结果相同。
    """
    from . import gitops, runner

    if isinstance(exc, gitops.GitError):
        return False
    return isinstance(exc, runner.RunError)


def build_frontend_only(root: Path, log=print, *, cancel=None) -> Path:
    """Independent Web build fails before filesystem, network or process work."""
    if cancel is not None and cancel():
        raise DeployError("前端构建已取消")
    raise DeployError(frontend_build_capability()["reason"])


def build_frontend(root: Path | None = None, log=print) -> Path:
    """npm run build，产物必须在 webwiki/dist/index.html。"""
    web = config.web_dir(root)
    if not (web / "node_modules").is_dir():
        raise DeployError("前端依赖未安装，请先点「安装依赖」")
    _node, npm = config.find_node()
    runner.run_stream([npm, "run", "build"], web, log, title="构建前端")
    dist = config.dist_dir(root)
    if not (dist / "index.html").is_file():
        raise DeployError("前端构建完成但未找到 dist/index.html")
    return dist


def sync_docs(root: Path | None = None, log=print) -> str:
    """从「腾讯文档监控」已同步的本地 tables.db 重建站点库（不联网）。

    ETL 会全量重建 data/webwiki.db，所以每次都直接读本地最新表格即可，
    不需要版本号判断、强制全量或重新请求腾讯文档。
    """
    root = Path(root or config.root_dir())
    python = config.venv_python(root)
    api = config.api_dir(root)
    if not python.is_file():
        raise DeployError("Python 依赖未安装，请先点「安装依赖」")
    if not (api / "app" / "etl.py").is_file():
        raise DeployError("webwiki-api 代码不存在，请先拉取代码")

    from toolbox.tcdoc import config as tcdoc_config
    source = Path(tcdoc_config.tables_db_path())
    if not source.is_file():
        raise DeployError(
            "腾讯文档还没有同步过表格：请先到「腾讯文档 → 表格同步」同步一次")
    try:
        conn = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=3)
        try:
            row_count = conn.execute("SELECT COUNT(*) FROM rows").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise DeployError(f"读取腾讯文档本地库失败：{exc}") from exc
    if not row_count:
        raise DeployError(
            "腾讯文档的表格库还是空的：请先到「腾讯文档 → 表格同步」同步一次")

    log(f"数据来源：{source}（{row_count} 行，直接读本地，不再请求腾讯文档）")
    code = (
        "from pathlib import Path\n"
        "from app import etl\n"
        f"etl.SRC_DB = Path({str(source)!r})\n"
        "raise SystemExit(etl.main())\n"
    )
    runner.run_stream([str(python), "-c", code], api, log,
                      title="从腾讯文档本地库重建站点数据")
    status = data_status(root)
    if status.get("exists"):
        return (f"已重建：歌曲 {status.get('songs', 0)} / 活动 {status.get('events', 0)} / "
                f"周边 {status.get('goods', 0)} / 动态 {status.get('posts', 0)}")
    return "重建完成（未找到服务库）"


def data_status(root: Path | None = None) -> dict:
    """读取 data/webwiki.db 的更新时间与主要表行数。"""
    db = Path(root or config.root_dir()) / "webwiki-api" / "data" / "webwiki.db"
    if not db.is_file():
        return {"exists": False}
    result = {
        "exists": True,
        "path": db,
        "mtime": datetime.fromtimestamp(db.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
        "size_mb": round(db.stat().st_size / 1024 / 1024, 1),
    }
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        for table, key in (("songs", "songs"), ("events", "events"),
                           ("goods", "goods"), ("posts", "posts"),
                           ("live_records", "live"), ("changelogs", "changelogs")):
            try:
                result[key] = conn.execute(
                    f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.Error:
                result[key] = 0
    except sqlite3.Error:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    return result


def warm_covers(root: Path | None = None, log=print, limit: int = 12) -> str:
    """预热歌曲列表首屏封面缩略图。

    腾讯图床的缩略图由源站 COS 按需生成，第一次请求每张约 3~5 秒；
    启动前并发预热前 12 张，浏览器打开时就不用对着空白封面等。
    失败只记日志，不影响启动。
    """
    root = Path(root or config.root_dir())
    db = root / "webwiki-api" / "data" / "webwiki.db"
    if not db.is_file():
        return ""
    rows = []
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        rows = conn.execute(
            "SELECT cover_url FROM songs ORDER BY release_date DESC, id DESC LIMIT ?",
            (int(limit),)).fetchall()
    except sqlite3.Error as exc:
        log(f"封面预热跳过：读取歌曲库失败（{exc}）")
        return ""
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    items: list[tuple[str, str]] = []
    for (raw,) in rows:
        first = str(raw or "").strip().split(" ")[0]
        if not first:
            continue
        try:
            first = _checked_cover_url(first)
        except DeployError:
            continue
        host = (urlparse(first).hostname or "").lower()
        base = first.partition("?")[0]
        if host.endswith("docs.qq.com"):
            items.append((first, f"{base}?imageMogr2/thumbnail/320x320/format/webp"))
        elif host.endswith("hdslb.com"):
            items.append((first, first if "@" in first else first + "@320w.webp"))
        else:
            items.append((first, first))
    if not items:
        return ""

    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/152.0.0.0 Safari/537.36"),
        "Referer": "https://docs.qq.com/",
        "Accept": "image/webp,image/*,*/*;q=0.8",
    }

    local_ready = sum(1 for original, _url in items if localimages.find(original))

    def fetch(item: tuple[str, str]) -> bool:
        original, url = item
        if localimages.find(original):
            # 腾讯文档监控已经下过原图：直接生成本地缩略图，完全不走网络
            return bool(localimages.serve(root, original, 320))
        for trust_env in (False, True):
            try:
                with httpx.Client(trust_env=trust_env, timeout=httpx.Timeout(20.0, connect=5.0),
                                  follow_redirects=False, headers=headers) as client:
                    with client.stream("GET", url) as resp:
                        if resp.status_code != 200:
                            continue
                        media = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                        if media not in _WARM_COVER_TYPES:
                            continue
                        length = resp.headers.get("content-length")
                        if length is not None:
                            try:
                                if not 0 < int(length) <= _MAX_WARM_COVER_BYTES:
                                    continue
                            except ValueError:
                                continue
                        body = bytearray()
                        for chunk in resp.iter_bytes(64 * 1024):
                            if not chunk:
                                continue
                            body.extend(chunk)
                            if len(body) > _MAX_WARM_COVER_BYTES:
                                body = bytearray()
                                break
                        if body:
                            imgcache.save(root, original, 320, bytes(body))
                            return True
            except (httpx.HTTPError, OSError):
                continue
        return False

    with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
        results = list(pool.map(fetch, items))
    ok = sum(1 for item in results if item)
    extra = f"，其中本地图片 {local_ready} 张" if local_ready else ""
    log(f"预热首屏封面 {ok}/{len(items)} 张{extra}（首次打开更快）")
    return f"{ok}/{len(items)}"


def deploy_all(root: Path | None = None, token: str = "", log=print,
               progress=None, cancel=None) -> Path:
    """一键部署 Wiki：更新全部仓库 → 装依赖 → 重建并构建 Wiki 网页。

    progress(step, total, label) 用于界面进度；cancel() 返回真时在步骤之间停止。
    """
    from . import gitops

    root = Path(root or config.root_dir())
    steps = [
        ("更新全部仓库", lambda: gitops.pull_repositories("all", token, log, root)),
        ("安装依赖", lambda: (ensure_python_env(root, log),
                          ensure_node_deps(root, log))),
        ("重建站点数据", lambda: sync_docs(root, log)),
        ("构建前端", lambda: build_frontend(root, log)),
    ]
    total = len(steps)
    for index, (label, run) in enumerate(steps, start=1):
        if cancel is not None and cancel():
            raise RuntimeError(f"已停止（{label}前）")
        if progress is not None:
            progress(index, total, label)
        log(f"[{index}/{total}] {label}")
        run()
    return ensure_python_env(root, log)
