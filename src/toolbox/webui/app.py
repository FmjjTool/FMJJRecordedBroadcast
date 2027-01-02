"""WebUI 应用装配：路由与服务实例。"""

from __future__ import annotations

from toolbox.webui.errors import NotFound
from toolbox.webui.jobs import DownloadTicket, JobManager
from toolbox.webui.isolated_calls import IsolatedCalls
from toolbox.webui.server import (AttachmentResponse, BytesResponse, ControlledDownloadResponse,
                                  FileHandleResponse, FileResponse, RangeResponse, WebUIServer)
from toolbox.webui.services.account_config import AccountConfigService
from toolbox.webui.services.assets import AssetService
from toolbox.webui.services.backup import BackupService
from toolbox.webui.services.artifacts import ArtifactService
from toolbox.webui.services.collected import CollectedService
from toolbox.webui.services.cover import CoverService
from toolbox.webui.services.dashboard import DashboardService
from toolbox.webui.services.certificate import CertificateService
from toolbox.webui.services.day_counter import DayCounterService
from toolbox.webui.services.douyin_index import DouyinIndexService
from toolbox.webui.services.dependencies import DependencyService
from toolbox.webui.services.fangroups import FanGroupService
from toolbox.webui.services.info_accounts import InfoAccountsService
from toolbox.webui.services.image_sorter import ImageSorterService
from toolbox.webui.services.livestream_summary import LivestreamSummaryService
from toolbox.webui.services.local_llm import LocalLLMService
from toolbox.webui.services.localwiki import LocalWikiService

from toolbox.webui.services.music_playlist import MusicPlaylistService
from toolbox.webui.services.music_download import MusicDownloadService
from toolbox.webui.services.music_ranking import MusicRankingService
from toolbox.webui.services.music_playback import MusicPlaybackService
from toolbox.webui.services.music_complete import MusicCompleteService
from toolbox.webui.services.music_tag import MusicTagService
from toolbox.webui.services.performance import PerformanceService
from toolbox.webui.services.rename_batch import RenameBatchService
from toolbox.webui.services.file_time import FileTimeService
from toolbox.webui.services.tickets import TicketsService
from toolbox.webui.services.netdisk import NetdiskService
from toolbox.webui.services.netease_fans import NeteaseFansService
from toolbox.webui.services.publish import PublishService
from toolbox.webui.services.shopping import ShoppingService
from toolbox.webui.services.modules import ModuleService
from toolbox.webui.services.offline import OfflineService
from toolbox.webui.services.record import RecordService
from toolbox.webui.services.tcdoc import TCDocService
from toolbox.webui.services.tools import ToolService
from toolbox.webui.services.trackers import TrackerService
from toolbox.webui.services.weibo_chaohua import WeiboChaohuaService
from toolbox.webui.services.wechat import WechatService
from version import APP_VERSION


def build_app(token: str, host: str = "127.0.0.1", port: int = 0, *, ssl_context=None,
              allow_insecure_lan: bool = False) -> WebUIServer:
    jobs = JobManager()
    isolated = IsolatedCalls()
    account_config = AccountConfigService()
    collected = CollectedService()
    dashboard = DashboardService()
    cover = CoverService(jobs)
    certificates = CertificateService()
    day_counter_web = DayCounterService()
    assets = AssetService(jobs)
    backup = BackupService(jobs)
    record = RecordService(jobs, isolated=isolated)
    modules = ModuleService(jobs)
    dependencies = DependencyService(jobs)
    offline = OfflineService(jobs)
    tool_service = ToolService(jobs)
    tcdoc = TCDocService(jobs)
    trackers = TrackerService(jobs)
    fangroups = FanGroupService(jobs)
    douyin_index = DouyinIndexService(jobs)
    netease_fans = NeteaseFansService(jobs)
    chaohua = WeiboChaohuaService(jobs)
    info_accounts = InfoAccountsService(jobs)
    artifacts = ArtifactService(jobs)
    wechat = WechatService(jobs)
    netdisk = NetdiskService(jobs)
    publish = PublishService(jobs)
    shopping = ShoppingService(jobs)
    localwiki = LocalWikiService(jobs)

    livestream_summary = LivestreamSummaryService(jobs)
    local_llm = LocalLLMService(jobs)
    image_sorter = ImageSorterService(jobs)
    rename_batch = RenameBatchService(isolated=isolated)
    file_time = FileTimeService(jobs, isolated=isolated)
    tickets = TicketsService(jobs)
    music_playlist = MusicPlaylistService(jobs)
    music_download = MusicDownloadService(jobs)
    music_ranking = MusicRankingService(jobs)
    music_playback = MusicPlaybackService(jobs)
    music_complete = MusicCompleteService(jobs)
    music_tag = MusicTagService(jobs, isolated=isolated)
    performance = PerformanceService()
    def close_workers():
        try:
            try:
                try:
                    artifacts.close()
                finally:
                    try:
                        music_tag.close()
                    finally:
                        image_sorter.close()
            finally:
                music_complete.close()
        finally:
            try:
                isolated.close()
            finally:
                jobs.close()

    server = WebUIServer(token, host=host, port=port, on_stop=close_workers,
                         ssl_context=ssl_context,
                         allow_insecure_lan=allow_insecure_lan)

    server.get("/api/health", lambda req: {
        "ok": True, "name": "录播工具箱 WebUI", "version": APP_VERSION})

    server.get("/api/dashboard/overview", lambda req: dashboard.overview())

    def dashboard_query(req, allowed):
        if any(key not in allowed for key in req.query):
            raise ValueError("工作台查询字段无效")
        values = {}
        for key, entries in req.query.items():
            if (type(entries) is not list or len(entries) != 1
                    or type(entries[0]) is not str):
                raise ValueError("工作台查询字段必须唯一")
            values[key] = entries[0]
        return values

    def dashboard_watch_settings(req):
        dashboard_query(req, set())
        return dashboard.watch_settings()

    def dashboard_changes(req):
        values = dashboard_query(req, {"source", "page", "page_size", "order", "direction"})
        for key, default in (("page", 1), ("page_size", 20)):
            value = values.get(key)
            if value is None:
                values[key] = default
            elif (not value or len(value) > 6 or not value.isascii()
                  or not value.isdigit() or value.startswith("0")):
                raise ValueError("工作台分页参数无效")
            else:
                values[key] = int(value)
        return dashboard.recent_changes(
            values.get("source", "all"), values["page"], values["page_size"],
            values.get("order", "time"), values.get("direction", "desc"))

    def dashboard_record(req):
        values = dashboard_query(req, {"record_id"})
        return dashboard.record_detail(values.get("record_id", ""))

    server.get("/api/dashboard/watch-settings", dashboard_watch_settings)
    server.post("/api/dashboard/watch-settings", lambda req: dashboard.save_watch_settings(req.json))
    server.get("/api/dashboard/changes", dashboard_changes)
    server.get("/api/dashboard/record", dashboard_record)

    server.get("/api/account-config/overview", lambda req: account_config.overview())
    server.post("/api/account-config/plan", lambda req: account_config.plan(req.json))
    server.post("/api/account-config/apply", lambda req: account_config.apply(req.json))
    server.post("/api/account-config/search", lambda req: account_config.search(req.json))
    server.post("/api/account-config/auto-name", lambda req: account_config.auto_name(req.json))
    server.post("/api/account-config/parse-room", lambda req: account_config.parse_live_room(req.json))
    server.post("/api/account-config/add", lambda req: account_config.add(req.json))
    server.post("/api/account-config/update", lambda req: account_config.update(req.json))
    server.post("/api/account-config/module", lambda req: account_config.module(req.json))
    server.post("/api/account-config/account-groups",
                lambda req: account_config.account_groups(req.json))
    server.post("/api/account-config/move", lambda req: account_config.move(req.json))
    server.post("/api/account-config/group-save", lambda req: account_config.group_save(req.json))
    server.post("/api/account-config/group-delete", lambda req: account_config.group_delete(req.json))
    server.post("/api/account-config/group-move", lambda req: account_config.group_move(req.json))

    server.get("/api/cover/overview", lambda req: cover.overview())
    server.post("/api/cover/preview", lambda req: cover.preview(req.json))
    server.post("/api/cover/generate", lambda req: cover.start_generate(req.json))
    server.get("/api/cover/backfill/status", lambda req: cover.backfill_status())
    server.post("/api/cover/backfill/preview",
                lambda req: cover.backfill_preview(req.json))
    server.post("/api/cover/backfill/apply",
                lambda req: cover.start_backfill(req.json))

    server.get("/api/certificates/history", lambda req: certificates.overview())
    server.post("/api/certificates/evidence/prepare", lambda req: certificates.prepare())
    server.get("/api/certificates/evidence/progress", lambda req: certificates.progress(req.q("export_id")))
    server.post("/api/certificates/evidence/cancel", lambda req: certificates.cancel(req.body("export_id")))

    def export_certificate_evidence(req):
        result = certificates.export(req.json)
        return AttachmentResponse(result["data"], result["filename"], "application/zip")

    server.post("/api/certificates/evidence/export", export_certificate_evidence)

    server.get("/api/collected/overview", lambda req: collected.overview())
    server.get("/api/collected/items", lambda req: collected.items(
        req.q("platform"), req.q_int("page", 1, 1),
        req.q_int("page_size", 30, 1, 200), req.q("q")))
    server.get("/api/collected/keys", lambda req: collected.keys(
        req.q("platform"), req.q("q")))
    server.post("/api/collected/delete",
                lambda req: collected.delete_selected(req.json))
    server.post("/api/collected/clear",
                lambda req: collected.clear(req.json))

    def start_export(req):
        payload = dict(req.json)
        job = jobs.submit("collected_export",
                          lambda task: collected.export_job(task, payload))
        return {"job": job.id}
    server.post("/api/collected/export", start_export)

    def start_download(req):
        payload = dict(req.json)
        job = jobs.submit("collected_download",
                          lambda task: collected.download_job(task, payload))
        return {"job": job.id}
    server.post("/api/collected/download", start_download)

    server.get("/api/assets/summary", lambda req: assets.summary())
    server.get("/api/assets/db/tables", lambda req: assets.db_tables())
    server.get("/api/assets/db/rows", lambda req: assets.db_rows(
        req.q("platform"), req.q_int("page", 1, 1),
        req.q_int("page_size", 50, 1, 200), req.q("q"), req.q("author"),
        req.q("order_by"), _truthy(req.q("ascending"))))
    server.post("/api/assets/db/delete", lambda req: assets.db_delete(req.json))
    server.get("/api/assets/local/groups",
               lambda req: assets.local_groups(
                   req.q("cat"), req.q_int("page", 1, 1),
                   req.q_int("page_size", 40, 1, 100)))

    def preview_local(req):
        data, mime = assets.preview_local(
            req.q("cat"), req.q("dir"), req.q("name"))
        return BytesResponse(data, mime)
    server.get("/api/assets/local/preview", preview_local)

    def thumbnail_local(req):
        data, mime = assets.thumbnail_local(
            req.q("cat"), req.q("dir"), req.q("name"))
        return BytesResponse(data, mime)
    server.get("/api/assets/local/thumb", thumbnail_local)

    server.get("/api/assets/entry",
               lambda req: assets.entry_detail(req.q("path")))
    server.get("/api/assets/local/stat",
               lambda req: assets.local_stat(req.q("cat"), req.q("dir"),
                                             req.q("name")))

    def start_local_scan(req):
        payload = dict(req.json or {})
        return assets.start_local_scan(str(payload.get("cat") or ""))
    server.post("/api/assets/local/scan", start_local_scan)

    server.get("/api/assets/entries", lambda req: assets.entries(
        req.q_int("page", 1, 1), req.q_int("page_size", 20, 1, 100),
        req.q("q"), req.q("platform")))

    server.get("/api/assets/entries-status", lambda req: assets.entries_status(
        req.q_int("page", 1, 1), req.q_int("page_size", 20, 1, 100),
        req.q("q"), req.q("platform"), req.q("status")))
    server.post("/api/assets/entries/refresh", lambda req: assets.refresh_entries(req.json))

    def start_assets_download(req):
        return assets.start_download(dict(req.json or {}))
    server.post("/api/assets/download", start_assets_download)

    def set_asset_no_dl(req):
        return assets.set_no_dl(dict(req.json or {}))
    server.post("/api/assets/no-dl", set_asset_no_dl)

    server.get("/api/assets/offline/events", lambda req: offline.overview())

    def start_offline_search(req):
        return offline.start_search(dict(req.json or {}))
    server.post("/api/assets/offline/search", start_offline_search)

    server.get("/api/record/overview", lambda req: record.overview())

    server.get("/api/record/bridge", lambda req: record.bridge_status())

    def record_control(req):
        return record.control(dict(req.json or {}))
    server.post("/api/record/control", record_control)

    def record_inspect(req):
        return record.inspect(dict(req.json or {}))
    server.post("/api/record/inspect", record_inspect)

    def record_add(req):
        return record.add_anchor(dict(req.json or {}))
    server.post("/api/record/add", record_add)

    def record_import(req):
        return record.import_anchors(dict(req.json or {}))
    server.post("/api/record/import", record_import)

    server.get("/api/record/repair/sources",
               lambda req: record.repair_sources(req.q("platform")))
    server.post("/api/record/repair",
                lambda req: record.start_repair(dict(req.json or {})))

    server.get("/api/modules", lambda req: modules.list())
    server.get_re(r"/api/modules/(?P<key>[a-z_]+)",
                  lambda req, key: modules.detail(key))
    server.get("/api/tasks", lambda req: modules.tasks())
    server.get("/api/tasks/schedule",
               lambda req: modules.task_schedule(req.q("id")))

    def install_task(req):
        return modules.install_task(dict(req.json or {}))
    server.post("/api/tasks/install", install_task)

    def uninstall_task(req):
        return modules.uninstall_task(dict(req.json or {}))
    server.post("/api/tasks/uninstall", uninstall_task)

    def start_task_run(req):
        return modules.start_task_run(dict(req.json or {}))
    server.post("/api/tasks/run", start_task_run)
    server.post("/api/tasks/delete-plan", lambda req: modules.plan_task_deletion(req.json))
    server.post("/api/tasks/delete-execute", lambda req: modules.start_task_deletion(req.json))

    server.get("/api/system", lambda req: modules.system())
    server.get("/api/system/settings", lambda req: modules.system_settings())
    server.post("/api/system/backup/config/export",
                lambda req: backup.start_configuration_export(req.json))

    def save_system_dirs(req):
        return modules.save_system_dirs(dict(req.json or {}))
    server.post("/api/system/dirs", save_system_dirs)

    def save_system_theme(req):
        return modules.save_system_theme(dict(req.json or {}))
    server.post("/api/system/theme", save_system_theme)

    server.get("/api/system/deps", lambda req: modules.dependencies())
    server.post("/api/system/deps/install", lambda req: dependencies.start_install(
        dict(req.json or {})))
    server.get("/api/system/llm", lambda req: local_llm.overview())
    server.get("/api/system/llm/sources", lambda req: local_llm.sources())
    for action in ("install-runtime", "download-model", "import-model",
                   "remove-runtime", "remove-model"):
        server.post("/api/system/llm/" + action,
                    lambda req, operation=action: local_llm.start(
                        operation, dict(req.json or {})))

    def start_tracker_collect(req):
        return trackers.start_collect(dict(req.json or {}))
    server.post("/api/trackers/collect", start_tracker_collect)
    server.post("/api/trackers/collect-one", lambda req: trackers.start_collect_one(req.json, admission_receipt=True))

    def export_tracker_png(req):
        data = trackers.export_png(dict(req.json or {}))
        return AttachmentResponse(data["data"], data["filename"], "image/png")
    server.post("/api/trackers/export", export_tracker_png)

    server.get("/api/trackers/groups",
               lambda req: trackers.groups(req.q("kind")))

    def export_tracker_group(req):
        data = trackers.export_group_png(dict(req.json or {}))
        return AttachmentResponse(data["data"], data["filename"], "image/png")
    server.post("/api/trackers/group-export", export_tracker_group)

    server.get("/api/trackers/music", lambda req: trackers.music())
    server.get("/api/trackers/media", lambda req: trackers.media())
    def tracker_history(req, kind):
        if any(len(values) != 1 for values in req.query.values()):
            raise ValueError("历史参数不能重复")
        payload = {key: values[0] for key, values in req.query.items()}
        if "kind" in payload:
            raise ValueError("账号类型由路由确定")
        return trackers.history(dict(payload, kind=kind))
    server.get("/api/trackers/music/history", lambda req: tracker_history(req, "music"))
    server.get("/api/trackers/media/history", lambda req: tracker_history(req, "media"))
    server.get("/api/trackers/media/live-history", lambda req: trackers.media_live_history(
        req.q("name"), req.q_int("limit", 50, 1, 200),
        req.q_int("offset", 0, 0), req.q("sort"), req.q("direction")))
    server.post("/api/trackers/media/live-history/collect",
                lambda req: trackers.start_live_collect(dict(req.json or {})))

    server.get("/api/fangroups", lambda req: fangroups.overview())

    def fangroup_qq_profile(req):
        if set(req.query) != {"no"} or len(req.query["no"]) != 1:
            raise ValueError("请选择一个 QQ 群")
        return fangroups.qq_profile(req.q("no", strip=False))

    server.get("/api/fangroups/qq/profile", fangroup_qq_profile)
    server.post("/api/fangroups/qq/profile", lambda req: fangroups.start_qq_profile(req.json), max_body=1024)
    server.post("/api/fangroups/qq/edit", lambda req: fangroups.start_qq_profile(req.json, editing=True), max_body=32768)
    server.get("/api/fangroups/history", lambda req: fangroups.history(
        req.q("no"), req.q_int("limit", 200, 1, 500)))

    def fangroup_public_history(req):
        if (set(req.query) != {"platform", "text", "limit"}
                or any(len(values) != 1 for values in req.query.values())):
            raise ValueError("粉丝群历史参数无效")
        return fangroups.public_history(req.q("platform"), req.q("text"), int(req.q("limit")))
    server.get("/api/fangroups/public-history", fangroup_public_history)

    def fangroup_avatar(req):
        path = fangroups.avatar(req.q("no"))
        if path is None:
            raise NotFound("群头像不存在")
        suffix = path.suffix.lower()
        mime = {".png": "image/png", ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg", ".webp": "image/webp",
                ".gif": "image/gif"}.get(suffix, "application/octet-stream")
        return BytesResponse(path.read_bytes(), mime)
    server.get("/api/fangroups/avatar", fangroup_avatar)

    def start_fangroups_query(req):
        return fangroups.start_query(req.json)
    server.post("/api/fangroups/query", start_fangroups_query)
    server.post("/api/fangroups/qq/batch-preview", lambda req: fangroups.qq_batch_preview(req.json))
    server.post("/api/fangroups/qq/batch", lambda req: fangroups.start_qq_batch(req.json))

    def export_fangroups_result(req):
        data = fangroups.export_result(req.json)
        return AttachmentResponse(data["data"], data["filename"],
                                  "application/vnd.openxmlformats-officedocument"
                                  ".spreadsheetml.sheet")
    server.post("/api/fangroups/export", export_fangroups_result)

    def export_qq_groups(req):
        data = fangroups.qq_export()
        return AttachmentResponse(data["data"], data["filename"],
                                  "application/vnd.openxmlformats-officedocument"
                                  ".spreadsheetml.sheet")
    server.post("/api/tools/fangroups/qq/export", export_qq_groups)

    def start_qq_query(req):
        return fangroups.start_qq_query(req.json)
    server.post("/api/tools/fangroups/qq/query", start_qq_query)

    def start_qq_avatars(req):
        return fangroups.start_qq_avatars(req.json)
    server.post("/api/tools/fangroups/qq/avatars", start_qq_avatars)

    def start_qq_refresh(req):
        return fangroups.start_qq_refresh(req.json)
    server.post("/api/tools/fangroups/qq/refresh", start_qq_refresh)

    def remove_qq_subscription(req):
        return fangroups.qq_remove(req.json)
    server.post("/api/tools/fangroups/qq/remove", remove_qq_subscription)


    server.get("/api/douyin-index", lambda req: douyin_index.overview())
    server.get("/api/douyin-index/report", lambda req: douyin_index.report(
        req.q("name")))

    def douyin_index_history(req):
        values = req.query.get("name")
        if (set(req.query) != {"name"} or not values or len(values) != 1
                or not values[0].strip()):
            raise ValueError("抖音指数历史查询参数无效")
        return douyin_index.history(values[0])

    server.get("/api/douyin-index/history", douyin_index_history)

    def search_douyin_index(req):
        return douyin_index.search(dict(req.json or {}))
    server.post("/api/douyin-index/search", search_douyin_index)

    def start_douyin_index_fetch(req):
        """复用已确认的抓取/资产回写任务；确认参数由服务统一校验。"""
        return douyin_index.start_fetch(dict(req.json or {}))
    server.post("/api/douyin-index/fetch", start_douyin_index_fetch)

    server.get("/api/netease-fans", lambda req: netease_fans.overview())

    def start_netease_fans_fetch(req):
        return netease_fans.start_fetch(dict(req.json or {}))
    server.post("/api/netease-fans/fetch", start_netease_fans_fetch)

    server.get("/api/weibo-chaohua", lambda req: chaohua.overview())
    server.get("/api/weibo-chaohua/analysis", lambda req: chaohua.analysis(
        req.q("topic_id")))
    server.post("/api/weibo-chaohua/result", lambda req: chaohua.result(req.json))
    server.post("/api/weibo-chaohua/result/post", lambda req: chaohua.result_post(req.json))

    def start_chaohua_parse(req):
        return chaohua.start_parse(dict(req.json or {}))
    server.post("/api/tools/weibo-chaohua/parse", start_chaohua_parse)

    def start_chaohua_collect(req):
        return chaohua.start_collect(dict(req.json or {}))
    server.post("/api/tools/weibo-chaohua/collect", start_chaohua_collect)

    def export_chaohua(req):
        data = chaohua.export(dict(req.json or {}))
        return AttachmentResponse(data["data"], data["filename"],
                                  "application/vnd.openxmlformats-officedocument"
                                  ".spreadsheetml.sheet")
    server.post("/api/tools/weibo-chaohua/export", export_chaohua)

    server.get("/api/info-accounts", lambda req: info_accounts.overview())

    def save_info_accounts_settings(req):
        return info_accounts.save_settings(req.json)
    server.post("/api/info-accounts/settings", save_info_accounts_settings)

    def start_info_parse(req):
        return info_accounts.start_parse(req.json)
    server.post("/api/info-accounts/parse", start_info_parse)

    def start_info_collect(req):
        return info_accounts.start_collect(req.json)
    server.post("/api/info-accounts/collect", start_info_collect)

    def info_collection_state(req):
        if set(req.query) - {"job", "token"}:
            raise ValueError("采集状态参数不正确")
        values = req.query.get("job", [])
        if type(values) is not list or len(values) != 1 or type(values[0]) is not str:
            raise ValueError("采集任务标识不正确")
        return info_accounts.collection_state(values[0])

    server.get("/api/info-accounts/collect/state", info_collection_state)
    server.post("/api/info-accounts/collect/control",
                lambda req: info_accounts.control_collect(req.json))

    def start_comments_fetch(req):
        return artifacts.start_comments(dict(req.json or {}))
    server.post("/api/tools/artifacts/comments", start_comments_fetch)
    server.post("/api/tools/artifacts/comments/saved/open",
                lambda req: artifacts.open_saved_comments(req.json))
    server.post("/api/tools/artifacts/comments/saved/query",
                lambda req: artifacts.query_saved_comments(req.json))
    server.post("/api/tools/artifacts/comments/saved/prepare",
                lambda req: artifacts.prepare_saved_comments(req.json))
    server.post("/api/tools/artifacts/comments/saved/export",
                lambda req: artifacts.export_saved_comments(req.json))
    server.post("/api/tools/artifacts/comments/saved/release",
                lambda req: artifacts.release_saved_comments(req.json))

    def start_wechat_parse(req):
        return artifacts.start_wechat(dict(req.json or {}))
    server.post("/api/tools/artifacts/wechat", start_wechat_parse)

    server.get("/api/wechat/schema", lambda req: wechat.schema())

    def wechat_query(req):
        return {key: values[0] for key, values in req.query.items() if values}

    server.get("/api/wechat/accounts", lambda req: wechat.accounts(wechat_query(req)))
    server.get("/api/wechat/articles", lambda req: wechat.articles(wechat_query(req)))

    def wechat_rss(req):
        data, fmt = wechat.rss(wechat_query(req))
        return BytesResponse(data, "application/feed+json; charset=utf-8"
                             if fmt == "json" else "application/rss+xml; charset=utf-8")

    server.get("/api/wechat/rss", wechat_rss)
    server.post("/api/wechat/accounts/save", lambda req: wechat.save_account(req.json))
    server.post("/api/wechat/collect", lambda req: wechat.start("collect", req.json))
    server.post("/api/wechat/sync", lambda req: wechat.start("sync", req.json))
    server.post("/api/wechat/export", lambda req: wechat.start("export", req.json))
    server.post("/api/wechat/retry", lambda req: wechat.start("retry", req.json))

    def export_wechat_index(req):
        return AttachmentResponse(wechat.index_csv(req.json),
                                  "wechat-articles.csv", "text/csv; charset=utf-8")

    server.post("/api/wechat/index", export_wechat_index)

    def bili_emote_search(req):
        return artifacts.bili_emote_search(dict(req.json or {}))
    server.post("/api/tools/bili/emote/search", bili_emote_search)

    def start_bili_emote_download(req):
        return artifacts.start_bili_emote_download(dict(req.json or {}))
    server.post("/api/tools/bili/emote/download", start_bili_emote_download)

    def start_bili_garb_download(req):
        return artifacts.start_bili_garb_download(dict(req.json or {}))
    server.post("/api/tools/bili/garb/download", start_bili_garb_download)

    def start_bili_up_download(req):
        return artifacts.start_bili_up_download(dict(req.json or {}))
    server.post("/api/tools/bili/up/download", start_bili_up_download)

    def bili_room_params(req, allowed, integers=()):
        if type(req.query) is not dict or set(req.query) - set(allowed):
            raise ValueError("直播间资源查询字段无效")
        values = {}
        for key, entries in req.query.items():
            if type(entries) is not list or len(entries) != 1 or type(entries[0]) is not str:
                raise ValueError("直播间资源查询字段必须唯一")
            value = entries[0]
            if key in integers:
                if not value.isascii() or not value.isdecimal() or len(value) > 10:
                    raise ValueError("直播间资源查询序号无效")
                value = int(value)
            values[key] = value
        return values

    server.post("/api/tools/bili/room/fetch", lambda req: artifacts.bili_room_fetch(req.json))
    server.get("/api/tools/bili/room/query", lambda req: artifacts.bili_room_query(
        bili_room_params(req, {"collection_id", "revision", "page", "page_size"},
                         {"revision", "page", "page_size"})))
    server.post("/api/tools/bili/room/select", lambda req: artifacts.bili_room_select(req.json))
    server.post("/api/tools/bili/room/clear", lambda req: artifacts.bili_room_clear(req.json))
    server.get("/api/tools/bili/room/request-state", lambda req: artifacts.bili_room_request_state(
        bili_room_params(req, {"request_id"})))
    server.post("/api/tools/bili/room/download", lambda req: artifacts.start_bili_room_download(req.json))

    def douyin_emoji_params(req, allowed, integers=()):
        if type(req.query) is not dict or set(req.query) - set(allowed):
            raise ValueError("表情查询字段无效")
        values = {}
        for key, entries in req.query.items():
            if type(entries) is not list or len(entries) != 1 or type(entries[0]) is not str:
                raise ValueError("表情查询字段必须唯一")
            value = entries[0]
            if key in integers:
                if not value.isascii() or not value.isdecimal() or len(value) > 10:
                    raise ValueError("表情查询序号无效")
                value = int(value)
            values[key] = value
        return values

    server.post("/api/tools/douyin-emoji/fetch",
                lambda req: artifacts.douyin_emoji_fetch(req.json))
    server.get("/api/tools/douyin-emoji/query", lambda req: artifacts.douyin_emoji_query(
        douyin_emoji_params(req, {"collection_id", "revision", "page", "page_size"},
                            {"revision", "page", "page_size"})))
    server.post("/api/tools/douyin-emoji/select",
                lambda req: artifacts.douyin_emoji_select(req.json))
    server.post("/api/tools/douyin-emoji/clear",
                lambda req: artifacts.douyin_emoji_clear(req.json))
    server.get("/api/tools/douyin-emoji/request-state",
               lambda req: artifacts.douyin_emoji_request_state(
                   douyin_emoji_params(req, {"request_id"})))
    server.post("/api/tools/douyin-emoji/download",
                lambda req: artifacts.start_douyin_emoji_download(req.json))

    server.get("/api/tools/artifacts", lambda req: artifacts.list(
        req.q("kind"), req.q_int("group_limit", 200, 1, 500),
        req.q_int("file_limit", 200, 1, 1000)))

    def artifact_preview(req):
        path = artifacts.file(req.q("kind"), req.q("rel"), preview=True)
        suffix = path.suffix.lower()
        mime = {".png": "image/png", ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg", ".webp": "image/webp",
                ".gif": "image/gif", ".bmp": "image/bmp"}.get(
            suffix, "application/octet-stream")
        return BytesResponse(artifacts.read_preview(req.q("kind"), req.q("rel")), mime)
    server.get("/api/tools/artifacts/preview", artifact_preview)

    def artifact_download(req):
        kind, rel = req.q("kind"), req.q("rel")
        path = artifacts.file(kind, rel)
        mime = ("application/json; charset=utf-8" if path.suffix.lower() == ".json"
                else "application/octet-stream")
        handle, identity = artifacts.open_download(kind, rel)
        return FileHandleResponse(handle, identity, 2 * 1024**3, path.name, mime)
    server.get("/api/tools/artifacts/file", artifact_download)

    server.get("/api/netdisk", lambda req: netdisk.overview())

    def save_netdisk_mapping(req):
        return netdisk.save_mapping(dict(req.json or {}))
    server.post("/api/netdisk/mappings", save_netdisk_mapping)

    def toggle_netdisk_mapping(req):
        return netdisk.set_mapping_enabled(dict(req.json or {}))
    server.post("/api/netdisk/mappings/enabled", toggle_netdisk_mapping)

    def delete_netdisk_mapping(req):
        return netdisk.delete_mapping(dict(req.json or {}))
    server.post("/api/netdisk/mappings/delete", delete_netdisk_mapping)

    def start_netdisk_backup(req):
        return netdisk.start_backup()
    server.post("/api/netdisk/backup", start_netdisk_backup)

    def start_netdisk_cloud_list(req):
        return netdisk.start_cloud_list(dict(req.json or {}))
    server.post("/api/netdisk/cloud/list", start_netdisk_cloud_list)

    def start_netdisk_cloud_download(req):
        return netdisk.start_cloud_download(dict(req.json or {}))
    server.post("/api/netdisk/cloud/download", start_netdisk_cloud_download)

    server.get("/api/localwiki", lambda req: localwiki.overview())
    def wiki_analytics(req):
        if set(req.query)-{"scope"} or any(len(values)!=1 for values in req.query.values()):
            raise ValueError("统计查询格式无效")
        return localwiki.analytics({key:values[0] for key,values in req.query.items()})
    server.get("/api/localwiki/analytics", wiki_analytics)

    server.get("/api/localwiki/settings", lambda req: localwiki.settings())

    def save_wiki_settings(req):
        return localwiki.save_settings(req.json)
    server.post("/api/tools/localwiki/settings", save_wiki_settings)

    def start_wiki_build(req):
        return localwiki.start_build(req.json)
    server.post("/api/tools/localwiki/build", start_wiki_build)

    def start_wiki_deploy(req):
        return localwiki.start_deploy(dict(req.json or {}))
    server.post("/api/tools/localwiki/deploy", start_wiki_deploy)

    def start_wiki_repo_pull(req):
        return localwiki.start_repo_pull(dict(req.json or {}))
    server.post("/api/tools/localwiki/repositories/pull", start_wiki_repo_pull)

    def start_wiki_projects(req):
        return localwiki.start_projects(dict(req.json or {}))
    server.post("/api/tools/localwiki/projects/start", start_wiki_projects)

    def start_wiki_rebuild(req):
        return localwiki.start_rebuild(dict(req.json or {}))
    server.post("/api/tools/localwiki/rebuild", start_wiki_rebuild)

    def start_wiki_collect(req):
        return localwiki.start_collect(req.json)
    server.post("/api/tools/localwiki/collect", start_wiki_collect)

    server.post("/api/tools/localwiki/service/start",
                lambda req: localwiki.start_service())
    server.post("/api/tools/localwiki/service/stop",
                lambda req: localwiki.stop_service())

    def save_wiki_password(req):
        return localwiki.save_password(dict(req.json or {}))
    server.post("/api/tools/localwiki/password", save_wiki_password)

    server.get("/api/livestream-summary",
               lambda req: livestream_summary.overview(req.q("rel")))
    server.post("/api/tools/livestream-summary/sources",
                lambda req: livestream_summary.overview(rels=req.body("rels", []) or []))
    server.get("/api/livestream-summary/saved",
               lambda req: livestream_summary.saved_text(req.q("name")))
    server.get("/api/livestream-summary/conversations",
               lambda req: livestream_summary.conversations(
                   req.q("q"), req.q_int("offset", 0, 0, 1000000),
                   req.q_int("limit", 30, 1, 100)))
    server.get("/api/livestream-summary/conversation",
               lambda req: livestream_summary.conversation(req.q("id")))

    def save_livestream_settings(req):
        return livestream_summary.save_settings(dict(req.json or {}))
    server.post("/api/tools/livestream-summary/settings", save_livestream_settings)

    def fetch_livestream_models(req):
        return livestream_summary.fetch_models(dict(req.json or {}))
    server.post("/api/tools/livestream-summary/models", fetch_livestream_models)

    def test_livestream_connection(req):
        return livestream_summary.test_connection()
    server.post("/api/tools/livestream-summary/test", test_livestream_connection)

    def start_livestream_summary(req):
        return livestream_summary.start_summary(dict(req.json or {}))
    server.post("/api/tools/livestream-summary/run", start_livestream_summary)

    def start_livestream_transcription(req):
        return livestream_summary.start_transcription(dict(req.json or {}))
    server.post("/api/tools/livestream-summary/transcribe", start_livestream_transcription)

    def prepare_livestream_tcdoc(req):
        return livestream_summary.prepare_tcdoc(dict(req.json or {}))
    server.post("/api/tools/livestream-summary/tcdoc/preview", prepare_livestream_tcdoc)

    def apply_livestream_tcdoc(req):
        return livestream_summary.apply_tcdoc(dict(req.json or {}))
    server.post("/api/tools/livestream-summary/tcdoc/apply", apply_livestream_tcdoc)

    def start_livestream_chat(req):
        return livestream_summary.start_chat(dict(req.json or {}))
    server.post("/api/tools/livestream-summary/chat", start_livestream_chat)

    server.get("/api/image-sorter", lambda req: image_sorter.overview())

    def image_sorter_query(req, allowed):
        values = {}
        for key, entries in req.query.items():
            if (key not in allowed | {"token"} or type(entries) is not list
                    or len(entries) != 1 or type(entries[0]) is not str):
                raise ValueError("媒体筛选查询参数无效")
            if key != "token":
                values[key] = entries[0]
        return values

    def image_sorter_scan(req):
        values = image_sorter_query(req, {"kind", "q", "limit"})
        raw = values.get("limit", "500")
        if (not raw or len(raw) > 4 or not raw.isascii()
                or not raw.isdigit() or raw.startswith("0")):
            raise ValueError("扫描数量参数无效")
        return image_sorter.scan(values.get("kind", "all"), values.get("q", ""), int(raw))

    server.get("/api/image-sorter/scan", image_sorter_scan)
    server.post("/api/image-sorter/scan", lambda req: image_sorter.scan_payload(req.json))
    server.get("/api/image-sorter/targets", lambda req: image_sorter.targets(
        image_sorter_query(req, {"folder"}).get("folder", "")))
    server.get("/api/image-sorter/metadata", lambda req: image_sorter.metadata(
        image_sorter_query(req, {"ref"}).get("ref", "")))
    server.post("/api/image-sorter/plan", lambda req: image_sorter.plan(req.json))
    server.post("/api/image-sorter/execute", lambda req: image_sorter.execute(req.json))
    server.get("/api/image-sorter/receipt", lambda req: image_sorter.receipt(
        image_sorter_query(req, {"plan_id"}).get("plan_id", "")))
    server.post("/api/image-sorter/settings", lambda req: image_sorter.settings(req.json))

    server.post("/api/image-sorter/playback/prepare",
                lambda req: image_sorter.prepare_playback(req.json))
    server.post("/api/image-sorter/playback/release",
                lambda req: image_sorter.release_playback(req.json))

    def image_sorter_playback_file(req):
        return image_sorter.playback_file(
            image_sorter_query(req, {"playback_id"}).get("playback_id", ""))

    server.get("/api/image-sorter/playback/file", image_sorter_playback_file)
    server.head("/api/image-sorter/playback/file", image_sorter_playback_file)

    def image_sorter_preview(req):
        result = image_sorter.preview(image_sorter_query(req, {"ref"}).get("ref", ""))
        return BytesResponse(result["body"], result["mime"])
    server.get("/api/image-sorter/preview", image_sorter_preview)

    def image_sorter_transfer(req):
        return image_sorter.transfer(req.json)
    server.post("/api/image-sorter/transfer", image_sorter_transfer)

    def image_sorter_delete(req):
        return image_sorter.delete(req.json)
    server.post("/api/image-sorter/delete", image_sorter_delete)

    def image_sorter_rename(req):
        return image_sorter.rename(req.json)
    server.post("/api/image-sorter/rename", image_sorter_rename)

    def image_sorter_md5(req):
        return image_sorter.md5_filter(req.json)
    server.post("/api/image-sorter/md5-filter", image_sorter_md5)

    def image_sorter_duplicates(req):
        return image_sorter.duplicates(req.json)
    server.post("/api/image-sorter/duplicates", image_sorter_duplicates)

    server.get("/api/day-counter/events", lambda req: day_counter_web.list_events())
    server.post("/api/day-counter/events/batch/preview",
                lambda req: day_counter_web.preview_batch(req.json), max_body=2 * 1024 * 1024)
    server.post("/api/day-counter/events/batch/append",
                lambda req: day_counter_web.append_batch(req.json), max_body=2 * 1024 * 1024)
    server.post("/api/day-counter/events/save",
                lambda req: day_counter_web.save_event(req.json), max_body=64 * 1024)
    server.post("/api/day-counter/events/pin",
                lambda req: day_counter_web.set_pinned(req.json), max_body=16 * 1024)
    server.post("/api/day-counter/events/delete",
                lambda req: day_counter_web.delete_event(req.json), max_body=16 * 1024)

    server.get("/api/rename-batch", lambda req: rename_batch.overview())

    def rename_batch_preview(req):
        return rename_batch.preview(req.json)
    server.post("/api/rename-batch/preview", rename_batch_preview)

    def rename_batch_execute(req):
        return rename_batch.execute(req.json)
    server.post("/api/rename-batch/execute", rename_batch_execute)
    server.post("/api/rename-batch/undo-preview", lambda req: rename_batch.undo_preview(req.json))
    server.post("/api/rename-batch/undo-execute", lambda req: rename_batch.undo_execute(req.json))
    server.post("/api/rename-batch/receipt", lambda req: rename_batch.receipt(req.json))

    server.get("/api/file-time", lambda req: file_time.overview())

    def file_time_preview(req):
        return file_time.preview(req.json)
    server.post("/api/file-time/preview", file_time_preview)

    def file_time_apply(req):
        return file_time.start_apply(req.json)
    server.post("/api/file-time/apply", file_time_apply)
    server.post("/api/file-time/status", lambda req: file_time.request_status(req.json))

    server.get("/api/tickets", lambda req: tickets.overview())

    def start_tickets_parse(req):
        return tickets.start_parse(req.json)
    server.post("/api/tickets/parse", start_tickets_parse)
    server.post("/api/tickets/details", lambda req: tickets.start_details(req.json))

    def start_tickets_export(req):
        return tickets.start_export(req.json)
    server.post("/api/tickets/export", start_tickets_export)

    server.get("/api/tools/shopping/options", lambda req: shopping.options())

    def start_shopping_parse(req):
        return shopping.start_parse(dict(req.json or {}))
    server.post("/api/tools/shopping/parse", start_shopping_parse)
    server.post("/api/tools/shopping/export", lambda req: shopping.start_export(req.json))
    server.post("/api/tools/shopping/taobao/export",
                lambda req: shopping.start_taobao_export(req.json))
    server.post("/api/tools/shopping/taobao/export-json",
                lambda req: shopping.start_taobao_json_export(req.json))

    def search_xianyu_shopping(req):
        """JSON page 默认为 1，由购物用例校验平台允许的页码范围。"""
        return shopping.start_xianyu_search(dict(req.json or {}))
    server.post("/api/tools/shopping/xianyu/search", search_xianyu_shopping)

    def save_xianyu_shopping(req):
        return shopping.start_xianyu_save(dict(req.json or {}))
    server.post("/api/tools/shopping/xianyu/save", save_xianyu_shopping)

    def preview_xianyu_shopping(req):
        return BytesResponse(shopping.preview_xianyu(
            req.q("item_id"), req.q("image_url")), "image/png")
    server.get("/api/tools/shopping/xianyu/preview", preview_xianyu_shopping)



    server.get("/api/music-playlist", lambda req: music_playlist.overview())
    server.get("/api/music-playlist/report",
               lambda req: music_playlist.report_text(req.q("name")))
    server.get("/api/music-playlist/platforms",
               lambda req: music_playlist.capabilities())
    server.get("/api/music-playlist/resume/options",
               lambda req: music_playlist.resume_options())
    server.post("/api/music-playlist/resume/preview",
                lambda req: music_playlist.start_resume_preview(req.json))
    server.post("/api/music-playlist/resume/apply",
                lambda req: music_playlist.start_resume_apply(req.json))

    def start_playlist_preview(req):
        return music_playlist.start_preview(dict(req.json or {}))
    server.post("/api/tools/music-playlist/preview", start_playlist_preview)

    def start_playlist_apply(req):
        return music_playlist.start_apply(dict(req.json or {}))
    server.post("/api/tools/music-playlist/apply", start_playlist_apply)

    server.get("/api/music-download", lambda req: music_download.overview())
    server.get("/api/music-download/qualities", lambda req: music_download.qualities())
    server.get("/api/music-ranking/default", lambda req: music_ranking.default_keyword())
    server.post("/api/music-ranking/search", lambda req: music_ranking.start_search(req.json))
    server.post("/api/music-ranking/query", lambda req: music_ranking.start_query(req.json))
    server.post("/api/music-playback/prepare", lambda req: music_playback.start_prepare(req.json))
    server.post("/api/music-playback/release", lambda req: music_playback.release(req.json))

    def music_playback_content(req):
        data, mime = music_playback.content(req.q("playback_id"))
        return BytesResponse(data, mime)

    server.get("/api/music-playback/content", music_playback_content)
    server.post("/api/music-complete/local/query/start", lambda req: music_complete.start_local_query(req.json))
    server.post("/api/music-complete/local/query", lambda req: music_complete.local_query(req.json))
    server.post("/api/music-complete/local/batch", lambda req: music_complete.local_batch(req.json))
    server.post("/api/music-complete/local/batch/page", lambda req: music_complete.batch_page(req.json))
    server.post("/api/music-complete/match/start", lambda req: music_complete.start_match(req.json))
    server.post("/api/music-complete/match/result", lambda req: music_complete.match_result(req.json))
    server.post("/api/music-complete/entity/start", lambda req: music_complete.start_entity(req.json))
    server.post("/api/music-complete/entity/continue", lambda req: music_complete.continue_entity(req.json))
    server.post("/api/music-complete/entity/query", lambda req: music_complete.entity_query(req.json))
    server.post("/api/music-complete/entity/batch", lambda req: music_complete.entity_batch(req.json))
    server.post("/api/music-complete/entity/batch/page", lambda req: music_complete.entity_batch_page(req.json))
    server.post("/api/music-complete/entity/export/prepare", lambda req: music_complete.entity_export_prepare(req.json))
    server.post("/api/music-complete/entity/export/status", lambda req: music_complete.entity_export_status(req.json))
    server.post("/api/music-complete/entity/export/start", lambda req: music_complete.start_entity_export(req.json))

    def start_music_search(req):
        return music_download.start_search(dict(req.json or {}))
    server.post("/api/tools/music/search", start_music_search)

    def start_music_resolve(req):
        return music_download.start_resolve(req.json)
    server.post("/api/tools/music/resolve", start_music_resolve)
    server.post("/api/tools/music/export", lambda req: music_download.start_export(req.json))

    def start_music_download(req):
        payload = dict(req.json or {})
        payload.setdefault("include_cover", True)
        return music_download.start_download(payload)
    server.post("/api/tools/music/download", start_music_download)
    server.get("/api/music-tag", lambda req: music_tag.overview(
        req.q_int("limit", 120, 1, 300)))
    server.post("/api/music-tag/unlock/candidates",
                lambda req: music_tag.start_unlock_candidates(req.json))
    server.post("/api/music-tag/unlock/decrypt",
                lambda req: music_tag.start_unlock_decrypt(req.json))

    def tag_scan(req):
        return music_tag.scan(dict(req.json or {}))
    server.post("/api/tools/music-tag/scan", tag_scan)

    server.get("/api/music-tag/detail",
               lambda req: music_tag.detail(req.q("rel", "")))
    server.get("/api/music-tag/settings", lambda req: music_tag.settings())
    server.post("/api/music-tag/settings", lambda req: music_tag.save_settings(req.json), max_body=64 * 1024)
    server.post("/api/tools/music-tag/text/preview", lambda req: music_tag.start_text_preview(req.json), max_body=2 * 1024 * 1024)
    server.post("/api/tools/music-tag/xlsx/upload", lambda req: music_tag.start_xlsx_upload(req.json), max_body=2 * 1024 * 1024)
    server.post("/api/tools/music-tag/xlsx/preview", lambda req: music_tag.start_xlsx_preview(req.json), max_body=2 * 1024 * 1024)
    server.post("/api/tools/music-tag/manual/search", lambda req: music_tag.start_manual_search(req.json), max_body=64 * 1024)
    server.post("/api/tools/music-tag/manual/preview", lambda req: music_tag.start_manual_preview(req.json), max_body=64 * 1024)
    server.get("/api/music-tag/history",
               lambda req: music_tag.history(req.q("rel", "")))
    server.get("/api/music-tag/match/options", lambda req: music_tag.match_options())
    server.get("/api/music-tag/rename/options", lambda req: music_tag.rename_options())
    server.post("/api/tools/music-tag/rename/preview",
                lambda req: music_tag.start_rename_preview(dict(req.json or {})))
    server.post("/api/tools/music-tag/rename/apply",
                lambda req: music_tag.start_rename_apply(dict(req.json or {})))
    server.post("/api/tools/music-tag/match/preview",
                lambda req: music_tag.start_match_preview(dict(req.json or {})))
    server.post("/api/tools/music-tag/match/apply",
                lambda req: music_tag.start_match_apply(dict(req.json or {})))
    server.get("/api/music-tag/pictures",
               lambda req: music_tag.pictures(req.q("rel", "")))

    def music_picture(req):
        result = music_tag.picture(req.q("rel"), req.q_int("index", -1),
                                   req.q("revision"), thumbnail=req.q("thumbnail") == "1")
        if req.q("download") == "1":
            return AttachmentResponse(result["data"], result["filename"], result["mime"])
        return BytesResponse(result["data"], result["mime"])
    server.get("/api/music-tag/picture", music_picture)
    server.get("/api/music-tag/encoding-profiles",
               lambda req: music_tag.encoding_profiles())
    server.post("/api/music-tag/encoding-preview",
                lambda req: music_tag.encoding_preview(dict(req.json or {})))

    def start_tag_write(req):
        return music_tag.start_write(dict(req.json or {}))
    server.post("/api/tools/music-tag/write", start_tag_write, max_body=32 * 1024 * 1024)

    server.post("/api/tools/music-tag/cover/extract",
                lambda req: music_tag.start_extract_cover(dict(req.json or {})))

    def start_tag_lyric(req):
        return music_tag.start_lyric_search(dict(req.json or {}))
    server.post("/api/tools/music-tag/lyric/search", start_tag_lyric)

    def start_tag_lyric_apply(req):
        return music_tag.start_lyric_apply(dict(req.json or {}))
    server.post("/api/tools/music-tag/lyric/apply", start_tag_lyric_apply)

    server.get("/api/performance", lambda req: performance.overview())
    server.post("/api/performance/settings",
                lambda req: performance.save_settings(dict(req.json or {})))
    server.get("/api/performance/reports",
               lambda req: performance.reports(req.q_int("limit", 30, 1, 30)))
    server.get("/api/performance/reports/detail",
               lambda req: performance.report_detail(req.q("id")))

    def download_performance_report(req):
        report = performance.report_download(req.q("id"))
        return AttachmentResponse(report["data"], report["filename"], "application/json; charset=utf-8")
    server.get("/api/performance/reports/download", download_performance_report)

    server.get("/api/tools/organize/overview",
               lambda req: tool_service.organize_overview())
    server.get("/api/tools/organize/preview",
               lambda req: tool_service.organize_preview(
                   req.q_int("limit", 100, 1, 500)))
    server.get("/api/tools/organize/sidecars",
               lambda req: tool_service.sidecar_overview())
    server.get("/api/tools/organize/sidecars/candidates",
               lambda req: tool_service.sidecar_candidates(req.q("folder")))
    server.post("/api/tools/organize/sidecars/preview",
                lambda req: tool_service.preview_sidecar_merge(req.json))
    server.post("/api/tools/organize/sidecars/merge",
                lambda req: tool_service.start_sidecar_merge(req.json))

    def start_organize(req):
        return tool_service.start_organize(dict(req.json or {}))
    server.post("/api/tools/organize/run", start_organize)

    def save_organize_sources(req):
        return tool_service.organize_save_sources(dict(req.json or {}))
    server.post("/api/tools/organize/sources", save_organize_sources)

    server.get("/api/tools/organize/sources/scan",
               lambda req: tool_service.organize_scan_sources())

    def start_organize_migrate(req):
        return tool_service.start_organize_migrate(dict(req.json or {}))
    server.post("/api/tools/organize/sources/migrate", start_organize_migrate)

    server.get("/api/tools/rename/overview",
               lambda req: tool_service.rename_overview())
    server.get("/api/tools/rename/settings",
               lambda req: tool_service.rename_settings())
    server.post("/api/tools/rename/settings",
                lambda req: tool_service.save_rename_settings(req.json))
    server.get("/api/tools/rename/post-settings",
               lambda req: tool_service.rename_post_settings())
    server.post("/api/tools/rename/post-settings",
                lambda req: tool_service.save_rename_post_settings(req.json))
    server.get("/api/tools/rename/preview", lambda req: tool_service.rename_preview(
        req.q_int("limit", 200, 1, 500)))
    server.post("/api/tools/rename/preview",
                lambda req: tool_service.preview_rename_plan(req.json))

    def start_rename_execute(req):
        return tool_service.start_rename_execute(req.json)
    server.post("/api/tools/rename/execute", start_rename_execute)

    server.get("/api/publish/overview", lambda req: publish.overview())

    def publish_precheck(req):
        return publish.precheck(req.json)
    server.post("/api/publish/precheck", publish_precheck)

    def start_publish_upload(req):
        return publish.start_upload(req.json)
    server.post("/api/publish/upload", start_publish_upload)

    server.get("/api/publish/categories", lambda req: publish.categories())

    server.get("/api/publish/templates", lambda req: publish.templates())

    def save_publish_template(req):
        return publish.save_template(req.json)
    server.post("/api/publish/templates", save_publish_template)

    server.get("/api/publish/history", lambda req: publish.history())

    def publish_allow_retry(req):
        return publish.allow_retry(req.json)
    server.post("/api/publish/history/retry", publish_allow_retry)



    server.get("/api/tools/video/overview",
               lambda req: tool_service.video_overview())
    server.get("/api/tools/video/sources", lambda req: tool_service.video_sources(
        req.q_int("limit", 200, 1, 500)))

    def start_video_convert(req):
        return tool_service.start_video_convert(req.json)
    server.post("/api/tools/video/convert", start_video_convert)

    server.post("/api/tools/video/convert-cache/clear",
                lambda req: tool_service.clear_video_convert_cache(req.json))

    def start_video_compress(req):
        return tool_service.start_video_compress(dict(req.json or {}))
    server.post("/api/tools/video/compress", start_video_compress)

    def start_video_merge(req):
        return tool_service.start_video_merge(dict(req.json or {}))
    server.post("/api/tools/video/merge", start_video_merge)

    def start_video_cut(req):
        return tool_service.start_video_cut(dict(req.json or {}))
    server.post("/api/tools/video/cut", start_video_cut)

    def start_video_snapshot(req):
        return tool_service.start_video_snapshot(dict(req.json or {}))
    server.post("/api/tools/video/snapshot", start_video_snapshot)

    server.get("/api/tools/video/tracks",
               lambda req: tool_service.video_tracks(req.q("path")))
    server.get("/api/tools/video/metadata",
               lambda req: tool_service.video_metadata(req.q("path")))
    server.get("/api/tools/video/extras", lambda req: tool_service.video_extras(
        req.q("kind"), req.q_int("limit", 200, 1, 500)))

    def start_video_tracks_extract(req):
        return tool_service.start_video_tracks_extract(dict(req.json or {}))
    server.post("/api/tools/video/tracks/extract", start_video_tracks_extract)

    def start_video_tracks_remove(req):
        return tool_service.start_video_tracks_remove(dict(req.json or {}))
    server.post("/api/tools/video/tracks/remove", start_video_tracks_remove)

    def start_video_audio_add(req):
        return tool_service.start_video_audio_add(dict(req.json or {}))
    server.post("/api/tools/video/audio/add", start_video_audio_add)

    def start_video_subtitle_add(req):
        return tool_service.start_video_subtitle_add(dict(req.json or {}))
    server.post("/api/tools/video/subtitle/add", start_video_subtitle_add)

    def start_video_metadata_write(req):
        return tool_service.start_video_metadata_write(dict(req.json or {}))
    server.post("/api/tools/video/metadata/write", start_video_metadata_write)

    def start_video_chapters_write(req):
        return tool_service.start_video_chapters_write(dict(req.json or {}))
    server.post("/api/tools/video/chapters/write", start_video_chapters_write)

    def start_video_detect(req):
        return tool_service.start_video_detect(dict(req.json or {}))
    server.post("/api/tools/video/detect", start_video_detect)

    def video_stream(req):
        data = tool_service.video_preview(req.q("path"))
        return RangeResponse(data["path"], data["content_type"])

    server.get("/api/tools/video/stream", video_stream)

    def export_video_segments(req):
        data = tool_service.video_segments_export(dict(req.json or {}))
        return AttachmentResponse(
            data["text"].encode("utf-8"), data["filename"],
            data["content_type"])

    server.post("/api/tools/video/segments/export", export_video_segments)

    def import_video_segments(req):
        return tool_service.video_segments_import(dict(req.json or {}))

    server.post("/api/tools/video/segments/import", import_video_segments)

    server.get("/api/tools/audio/overview",
               lambda req: tool_service.audio_overview())
    server.get("/api/tools/audio/sources", lambda req: tool_service.audio_sources(
        req.q_int("limit", 200, 1, 500)))
    server.get("/api/tools/audio/settings", lambda req: tool_service.audio_settings())
    server.post("/api/tools/audio/settings", lambda req: tool_service.save_audio_settings(req.json))
    server.post("/api/tools/audio/preview", lambda req: tool_service.preview_audio(req.json))
    server.get("/api/tools/audio/cleanup", lambda req: tool_service.audio_cleanup_candidates())
    server.post("/api/tools/audio/cleanup/preview", lambda req: tool_service.preview_audio_cleanup(req.json))
    server.post("/api/tools/audio/cleanup", lambda req: tool_service.start_audio_cleanup(req.json))

    def start_audio_extract(req):
        return tool_service.start_audio_extract(req.json)
    server.post("/api/tools/audio/extract", start_audio_extract)

    server.get("/api/tools/subtitle/overview",
               lambda req: tool_service.subtitle_overview())
    server.get("/api/tools/subtitle/settings",
               lambda req: tool_service.subtitle_settings())

    def save_subtitle_settings(req):
        return tool_service.save_subtitle_settings(req.json)
    server.post("/api/tools/subtitle/settings", save_subtitle_settings)

    def delete_subtitles(req):
        return tool_service.delete_subtitles(req.json)
    server.post("/api/tools/subtitle/delete", delete_subtitles)
    server.post("/api/tools/subtitle/delete/preview",
                lambda req: tool_service.preview_subtitle_delete(req.json))

    server.get("/api/tools/subtitle/sources",
               lambda req: tool_service.subtitle_sources(
                   req.q_int("limit", 200, 1, 500)))

    def start_subtitle_convert(req):
        return tool_service.start_subtitle_convert(req.json)
    server.post("/api/tools/subtitle/convert", start_subtitle_convert)

    server.get("/api/tools/calendar/days",
               lambda req: tool_service.calendar_days())
    server.get("/api/tools/calendar/day",
               lambda req: tool_service.calendar_day_files(
                   req.q("folder"), req.q_int("limit", 500, 1, 1000)))
    server.get("/api/tools/launcher/overview",
               lambda req: tool_service.launcher_overview())
    server.get("/api/tools/launcher/settings",
               lambda req: tool_service.launcher_settings())
    server.post("/api/tools/launcher/settings",
                lambda req: tool_service.save_launcher_settings(req.json))

    def launch_launcher(req):
        return tool_service.launcher_launch(dict(req.json or {}))
    server.post("/api/tools/launcher/launch", launch_launcher)

    server.get("/api/tools/migrate/overview",
               lambda req: tool_service.migrate_overview())
    server.get("/api/tools/migrate/scan",
               lambda req: tool_service.migrate_scan())

    def start_migrate(req):
        return tool_service.start_migrate(dict(req.json or {}))
    server.post("/api/tools/migrate/run", start_migrate)
    server.post("/api/tools/migrate/conflicts/preview",
                lambda req: tool_service.preview_migrate_conflicts(req.json))
    server.post("/api/tools/migrate/conflicts/execute",
                lambda req: tool_service.start_migrate_conflicts(req.json))

    server.get("/api/tcdoc/overview",
               lambda req: tcdoc.overview(req.q("doc_key")))
    server.get("/api/tcdoc/data-protection", lambda req: tcdoc.data_protection())
    server.post("/api/tcdoc/data-protection",
                lambda req: tcdoc.save_data_protection(req.json))
    server.get("/api/tcdoc/documents", lambda req: tcdoc.documents())
    server.post("/api/tcdoc/documents/add",
                lambda req: tcdoc.add_document(req.json))
    server.post("/api/tcdoc/documents/update",
                lambda req: tcdoc.update_document(req.json))
    server.post("/api/tcdoc/documents/remove",
                lambda req: tcdoc.remove_document(req.json))
    server.post("/api/tcdoc/revisions/fetch",
                lambda req: tcdoc.start_revisions_fetch(req.json))
    server.post("/api/tcdoc/operation_log/fetch",
                lambda req: tcdoc.start_operation_log_fetch(req.json))
    server.post("/api/tcdoc/members/fetch",
                lambda req: tcdoc.start_members_fetch(req.json))
    server.post("/api/tcdoc/reports/rebuild",
                lambda req: tcdoc.start_reports_rebuild(req.json))

    def start_collect(req):
        job = tcdoc.start_collect()
        return {"job": job.id}

    def start_sync(req):
        job = tcdoc.start_sync()
        return {"job": job.id}

    server.post("/api/tcdoc/collect", start_collect)
    server.post("/api/tcdoc/sync", start_sync)
    def tcdoc_table_rows(req):
        newest = req.q("newest", "1").lower()
        if newest not in ("0", "1", "false", "true"):
            raise ValueError("显示顺序无效，请重新选择")
        return tcdoc.table_rows(
            req.q("doc_key"), req.q("tab_id"), req.q_int("page", 1, 1),
            req.q_int("page_size", 200, 1, 200), newest in ("1", "true"),
            req.q("sort_column"), req.q("direction"), req.q("expected_stamp"))

    server.get("/api/tcdoc/table-rows", tcdoc_table_rows)
    server.get("/api/tcdoc/recent-changes", lambda req: tcdoc.recent_changes(
        req.q("doc_key"), req.q_int("limit", 60, 1, 60)))
    server.get("/api/tcdoc/snapshots", lambda req: tcdoc.snapshots(
        req.q("doc_key"), req.q_int("limit", 500, 1, 5000)))
    server.get("/api/tcdoc/revisions", lambda req: tcdoc.revisions(
        req.q("doc_key"), req.q_int("limit", 200, 1, 2000)))
    server.get("/api/tcdoc/operation_logs", lambda req: tcdoc.operation_logs(
        req.q("doc_key"), req.q_int("limit", 5000, 1, 20000)))
    server.get("/api/tcdoc/members", lambda req: tcdoc.members(
        req.q("doc_key"), req.q_int("limit", 500, 1, 5000)))

    server.get("/api/tcdoc/body", lambda req: tcdoc.body(req.q("doc_key")))

    server.get("/api/tcdoc/versions", lambda req: tcdoc.versions(
        req.q("doc_key"), offset=req.q_int("offset", 0, 0),
        limit=req.q_int("limit", 200, 1, 200), expected_index=req.q("expected_index")))
    server.get("/api/tcdoc/versions/open", lambda req: tcdoc.open_version(
        req.q("doc_key"), req.q("version_id"), expected_stamp=req.q("expected_stamp")))
    server.get("/api/tcdoc/versions/rows", lambda req: tcdoc.version_table_page(
        req.q("doc_key"), req.q("version_id"), req.q("tab_id"),
        req.q_int("page", 1, 1), req.q("sort_column"), req.q("direction"),
        expected_stamp=req.q("expected_stamp")))
    server.get("/api/tcdoc/versions/body", lambda req: tcdoc.version_body_chunk(
        req.q("doc_key"), req.q("version_id"), req.q("page_id"),
        expected_stamp=req.q("expected_stamp"), offset=req.q_int("offset", 0, 0),
        limit=req.q_int("limit", 65536, 1, 65536)))

    def tcdoc_version_image(req):
        data, mime = tcdoc.version_image(
            req.q("doc_key"), req.q("version_id"), req.q("asset_id"),
            expected_stamp=req.q("expected_stamp"))
        return BytesResponse(data, mime)
    server.get("/api/tcdoc/versions/image", tcdoc_version_image)

    def tcdoc_body_fetch(req):
        if not isinstance(req.json, dict):
            raise ValueError("抓取参数格式错误，请刷新页面后重试")
        return tcdoc.start_body_fetch(dict(req.json or {}))
    server.post("/api/tcdoc/body/fetch", tcdoc_body_fetch)

    def tcdoc_body_image(req):
        data, mime = tcdoc.body_image(
            req.q("doc_key"), req.q("page_id"), req.q("image_key"),
            expected_stamp=req.q("expected_stamp"))
        return BytesResponse(data, mime)
    server.get("/api/tcdoc/body/image", tcdoc_body_image)

    server.get("/api/tcdoc/writeback/status",
               lambda req: tcdoc.writeback_status())
    server.get("/api/tcdoc/writeback/preview",
               lambda req: tcdoc.writeback_preview(
                   req.q("tab"), req.q_int("days", 30, 1, 3650),
                   req.q_int("limit", 100, 1, 500)))

    server.post('/api/tcdoc/writeback/review', lambda req: tcdoc.writeback_review(dict(req.json or {})))
    server.post('/api/tcdoc/bridge/review', lambda req: tcdoc.bridge_review(dict(req.json or {})))
    server.post('/api/tcdoc/edit/review', lambda req: tcdoc.edit_review(dict(req.json or {})))

    def start_tcdoc_writeback(req):
        return tcdoc.start_writeback_upload(dict(req.json or {}))
    server.post("/api/tcdoc/writeback/upload", start_tcdoc_writeback)

    server.get("/api/tcdoc/mapping/cloud/rows", lambda req: tcdoc.mapping_cloud_rows(
        req.q("session"), req.q_int("page", 1, 1, 10000), req.q("query"),
        req.q("sort_column"), req.q("direction"),
        [item for item in req.q("visible").split(",") if item]))
    for operation in ("schema", "refresh", "preview", "apply"):
        server.post("/api/tcdoc/mapping/cloud/" + operation,
                    lambda req, action=operation: tcdoc.start_mapping_cloud(
                        action, dict(req.json or {})))

    server.get("/api/tcdoc/edit/status", lambda req: tcdoc.edit_status())

    def tcdoc_edit_preview(req):
        return tcdoc.edit_preview(dict(req.json or {}))
    server.post("/api/tcdoc/edit/preview", tcdoc_edit_preview)

    def tcdoc_edit_update(req):
        return tcdoc.edit_update(dict(req.json or {}))
    server.post("/api/tcdoc/edit/update", tcdoc_edit_update)

    def tcdoc_edit_delete(req):
        return tcdoc.edit_delete(dict(req.json or {}))
    server.post("/api/tcdoc/edit/delete", tcdoc_edit_delete)

    server.get("/api/tcdoc/promo/status", lambda req: tcdoc.promo_status())

    def tcdoc_promo_preview(req):
        return tcdoc.promo_preview(dict(req.json or {}))
    server.post("/api/tcdoc/promo/preview", tcdoc_promo_preview)

    def tcdoc_promo_apply(req):
        return tcdoc.promo_apply(dict(req.json or {}))
    server.post("/api/tcdoc/promo/apply", tcdoc_promo_apply)

    server.get("/api/tcdoc/bridge", lambda req: tcdoc.bridge_overview())

    def tcdoc_bridge_preview(req):
        return tcdoc.bridge_preview(dict(req.json or {}))
    server.post("/api/tcdoc/bridge/preview", tcdoc_bridge_preview)

    def tcdoc_bridge_options(req):
        return tcdoc.bridge_option_preview(dict(req.json or {}))
    server.post("/api/tcdoc/bridge/options", tcdoc_bridge_options)

    def tcdoc_bridge_manual_schema(req):
        return tcdoc.bridge_manual_schema(dict(req.json or {}))
    server.post("/api/tcdoc/bridge/manual/schema", tcdoc_bridge_manual_schema)

    def tcdoc_bridge_manual_tsv(req):
        return tcdoc.bridge_manual_tsv(dict(req.json or {}))
    server.post("/api/tcdoc/bridge/manual/tsv", tcdoc_bridge_manual_tsv)

    def start_tcdoc_bridge_refresh(req):
        job = tcdoc.start_bridge_refresh(dict(req.json or {}))
        return {"job": job.id}
    server.post("/api/tcdoc/bridge/refresh", start_tcdoc_bridge_refresh)

    def start_tcdoc_bridge_upload(req):
        return tcdoc.start_bridge_upload(dict(req.json or {}))
    server.post("/api/tcdoc/bridge/upload", start_tcdoc_bridge_upload)

    server.get("/api/tcdoc/bridge/events", lambda req: tcdoc.bridge_events({
        "doc_key": req.q("doc_key"), "tab_id": req.q("tab_id")}))

    def start_tcdoc_bridge_playlist(req):
        return tcdoc.start_bridge_playlist(dict(req.json or {}))
    server.post("/api/tcdoc/bridge/playlist", start_tcdoc_bridge_playlist)

    def get_job(req, job_id):
        job = jobs.get(job_id)
        if job is None:
            raise NotFound("任务不存在")
        return job.public()

    def download_job(req, job_id):
        path = jobs.download(job_id)
        if path is None:
            raise NotFound("任务文件不存在")
        if isinstance(path, DownloadTicket):
            mime = ("video/mp2t" if path.filename.lower().endswith(".ts")
                    else "video/x-flv" if path.filename.lower().endswith(".flv")
                    else "application/zip" if path.filename.lower().endswith(".zip")
                    else "application/octet-stream")
            return ControlledDownloadResponse(path, mime)
        job = jobs.get(job_id)
        content_type = "application/zip"
        if job is not None and job.kind == "shopping_export" and path.suffix.lower() == ".xlsx":
            content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        elif (job is not None and job.kind == "shopping_taobao_json_export"
              and path.suffix.lower() == ".json"):
            content_type = "application/json; charset=utf-8"
        return FileResponse(path, path.name, content_type)

    def cancel_job(req, job_id):
        if not jobs.cancel(job_id):
            raise NotFound("任务不存在或已结束")
        return {"ok": True}

    server.get_re(r"/api/jobs/(?P<job_id>[0-9a-f]{12})", get_job)
    server.get_re(r"/api/jobs/(?P<job_id>[0-9a-f]{12})/download", download_job)
    server.post_re(r"/api/jobs/(?P<job_id>[0-9a-f]{12})/cancel", cancel_job)
    return server


def _truthy(value: str) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")
