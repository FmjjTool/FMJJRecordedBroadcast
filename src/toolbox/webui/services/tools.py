"""音视频工具 WebUI 适配（L2）：参数校验、任务提交与 L3 调用。"""

from __future__ import annotations

from toolbox import webui_tools
from toolbox.webui.jobs import JobCancelled


class ToolService:
    def __init__(self, jobs=None):
        self._jobs = jobs

    @staticmethod
    def _public_plan(data):
        # Capability handles are public only under this explicit DTO key;
        # credential-like keys remain filtered by the shared privacy layer.
        result = dict(data)
        result["plan_id"] = result.pop("plan_token")
        return result

    def audio_overview(self) -> dict:
        from toolbox import webui_audio
        return webui_audio.overview()

    def audio_sources(self, limit: int = 200) -> dict:
        from toolbox import webui_audio
        return webui_audio.sources(limit)

    def audio_settings(self) -> dict:
        from toolbox import webui_audio
        return webui_audio.settings()

    def save_audio_settings(self, payload) -> dict:
        from toolbox import webui_audio
        return webui_audio.save_settings(payload)

    def preview_audio(self, payload) -> dict:
        from toolbox import webui_audio
        if (type(payload) is not dict or "paths" not in payload
                or set(payload) - {"paths", "all_tracks", "transcribe", "summarize"}):
            raise ValueError("音频预览请求格式不正确")
        return self._public_plan(webui_audio.preview(**payload))

    def audio_cleanup_candidates(self) -> dict:
        from toolbox import webui_audio
        return webui_audio.cleanup_candidates()

    def preview_audio_cleanup(self, payload) -> dict:
        from toolbox import webui_audio
        if type(payload) is not dict or set(payload) != {"paths"}:
            raise ValueError("音频清理预览请求格式不正确")
        return self._public_plan(webui_audio.preview_cleanup(payload["paths"]))

    def start_audio_cleanup(self, payload) -> dict:
        return self._start_audio_plan(payload, cleanup=True)

    def start_audio_extract(self, payload: dict) -> dict:
        return self._start_audio_plan(payload, cleanup=False)

    def _start_audio_plan(self, payload, *, cleanup):
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        if (type(payload) is not dict or set(payload) != {"plan_id", "confirmed"}
                or type(payload["plan_id"]) is not str or not payload["plan_id"]
                or payload["confirmed"] is not True):
            raise ValueError("请先预览并确认音频任务")
        token = payload["plan_id"]
        job = self._jobs.submit(
            "audio_cleanup" if cleanup else "audio_extract",
            lambda task: self._audio_job(task, token, cleanup))
        return {"job": job.id}

    def _audio_job(self, job, token, cleanup: bool) -> dict:
        from toolbox import webui_audio
        def progress(done: int, total: int, name: str) -> None:
            job.update(f"正在处理 {done}/{total}: {name}",
                       done / total if total else None)

        def cancelled() -> bool:
            return bool(job.cancel_requested)

        execute = webui_audio.execute_cleanup if cleanup else webui_audio.execute
        result = execute(token, confirmed=True, on_progress=progress, is_cancelled=cancelled)
        job.result = result
        if result.get("error") or result.get("failed"):
            raise ValueError("音频任务未全部完成，请核对操作与恢复备份回执")
        if result.get("cancelled"):
            raise JobCancelled("音频任务已取消，已生成文件和恢复备份保留")
        return result

    def subtitle_overview(self) -> dict:
        return webui_tools.subtitle_overview()

    def subtitle_settings(self) -> dict:
        from toolbox import webui_subtitle
        return webui_subtitle.settings()

    def save_subtitle_settings(self, payload: dict) -> dict:
        from toolbox import webui_subtitle
        return webui_subtitle.save_settings(payload)

    def preview_subtitle_delete(self, payload: dict) -> dict:
        from toolbox import webui_subtitle_delete
        if type(payload) is not dict or set(payload) != {"paths"}:
            raise ValueError("删除预览请求格式不正确")
        return self._public_plan(webui_subtitle_delete.preview(payload["paths"]))

    def delete_subtitles(self, payload: dict) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        if (type(payload) is not dict or set(payload) != {"plan_id", "confirmed"}
                or type(payload["plan_id"]) is not str or not payload["plan_id"]
                or payload["confirmed"] is not True):
            raise ValueError("请先预览并确认选中字幕的恢复备份")
        token = payload["plan_id"]
        job = self._jobs.submit("subtitle_delete", lambda task: self._subtitle_delete_job(task, token))
        return {"job": job.id}

    def _subtitle_delete_job(self, job, token):
        from toolbox import webui_subtitle_delete
        def progress(done, total, name):
            job.update(f"正在移入恢复备份 {done}/{total}: {name}", done / total if total else None)
        result = webui_subtitle_delete.execute(
            token, confirmed=True, on_progress=progress,
            is_cancelled=lambda: bool(job.cancel_requested))
        job.result = result
        if result.get("error") or result.get("failed") or result.get("uncertain"):
            raise ValueError("字幕移除未全部完成，请核对恢复备份回执")
        if result.get("cancelled"):
            raise JobCancelled("字幕移除已取消，已完成部分保留恢复备份")
        return result

    def subtitle_sources(self, limit: int = 200) -> dict:
        return webui_tools.list_subtitle_sources(limit)

    def start_subtitle_convert(self, payload: dict) -> dict:
        from toolbox.webui_subtitle import SUBTITLE_FORMATS
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        if type(payload) is not dict or set(payload) != {"paths", "formats"}:
            raise ValueError("字幕转换请求格式不正确")
        paths = payload["paths"]
        formats = payload["formats"]
        if (type(paths) is not list or not paths or len(paths) > 200
                or any(type(path) is not str or not path for path in paths)):
            raise ValueError("请选择要转换的字幕文件")
        if (type(formats) is not list or not formats or len(formats) > 5
                or any(type(value) is not str or value not in SUBTITLE_FORMATS
                       for value in formats) or len(set(formats)) != len(formats)):
            raise ValueError("请至少选择一种输出格式")
        job = self._jobs.submit(
            "subtitle_convert",
            lambda task: self._subtitle_job(task, paths, formats))
        return {"job": job.id}

    def _subtitle_job(self, job, paths, formats) -> dict:
        def progress(done: int, total: int, name: str) -> None:
            job.update(f"正在转换 {done}/{total}: {name}",
                       done / total if total else None)

        def cancelled() -> bool:
            return bool(job.cancel_requested)

        try:
            return webui_tools.convert_subtitles(
                paths, formats, on_progress=progress,
                is_cancelled=cancelled, checkpoint=job.checkpoint)
        except webui_tools.ToolCancelled as exc:
            raise JobCancelled(str(exc)) from exc

    def organize_overview(self) -> dict:
        return webui_tools.organize_overview()

    def organize_preview(self, limit: int = 100) -> dict:
        return webui_tools.list_organize_preview(limit)

    def sidecar_overview(self) -> dict:
        from toolbox import webui_sidecars
        return webui_sidecars.sidecar_overview()

    def sidecar_candidates(self, folder) -> dict:
        from toolbox import webui_sidecars
        return webui_sidecars.sidecar_candidates(folder)

    def preview_sidecar_merge(self, payload) -> dict:
        from toolbox import webui_sidecars
        return webui_sidecars.preview_sidecar_merge(payload)

    def start_sidecar_merge(self, payload) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        if (type(payload) is not dict or set(payload) != {"plan_id", "confirmed"}
                or type(payload["plan_id"]) is not str
                or payload["confirmed"] is not True):
            raise ValueError("缺少有效的附属文件合并确认")
        job = self._jobs.submit(
            "sidecar_merge", lambda task: self._sidecar_job(task, dict(payload)))
        return {"job": job.id}

    def _sidecar_job(self, job, payload) -> dict:
        from toolbox import webui_sidecars
        def progress(done, total, name):
            job.update(str(name), done / total if total else None)
        try:
            return webui_sidecars.run_sidecar_merge(
                payload, on_progress=progress,
                is_cancelled=lambda: bool(job.cancel_requested))
        except webui_sidecars.SidecarCancelled as exc:
            raise JobCancelled(str(exc)) from exc
        except webui_sidecars.SidecarPartialError as exc:
            # JobManager validates and preserves this receipt on its error path.
            job.result = exc.result
            raise

    def start_organize(self, payload: dict) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        dates = payload.get("dates") or []
        if not isinstance(dates, list) or not dates:
            raise ValueError("请选择要整理的日期分组")
        if not payload.get("confirmed"):
            raise ValueError("缺少整理确认")
        job = self._jobs.submit(
            "organize_run",
            lambda task: self._organize_job(task, dates))
        return {"job": job.id}

    def _organize_job(self, job, dates) -> dict:
        def progress(done: int, total: int, name: str) -> None:
            job.update(f"{name}（{done}/{total}）",
                       done / total if total else None)

        def cancelled() -> bool:
            return bool(job.cancel_requested)

        try:
            return webui_tools.organize_run(
                dates, on_progress=progress, is_cancelled=cancelled)
        except webui_tools.ToolCancelled as exc:
            raise JobCancelled(str(exc)) from exc

    def organize_save_sources(self, payload: dict) -> dict:
        return webui_tools.organize_save_sources(payload)

    def organize_scan_sources(self) -> dict:
        return webui_tools.organize_scan_sources()

    def start_organize_migrate(self, payload: dict) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        if not payload.get("confirmed"):
            raise ValueError("缺少迁移确认")
        webui_tools.organize_scan_sources()
        job = self._jobs.submit(
            "organize_migrate",
            lambda task: self._organize_migrate_job(task, dict(payload)))
        return {"job": job.id}

    def _organize_migrate_job(self, job, payload: dict) -> dict:
        def progress(done, total, name) -> None:
            job.update(str(name), done / total if total else None)

        def cancelled() -> bool:
            return bool(job.cancel_requested)

        try:
            return webui_tools.organize_migrate(
                payload, on_progress=progress, is_cancelled=cancelled)
        except webui_tools.ToolCancelled as exc:
            raise JobCancelled(str(exc)) from exc

    def rename_overview(self) -> dict:
        return webui_tools.rename_overview()

    def rename_settings(self) -> dict:
        from toolbox import webui_rename_settings
        return webui_rename_settings.settings()

    def save_rename_settings(self, payload) -> dict:
        from toolbox import webui_rename_settings
        return webui_rename_settings.save_settings(payload)

    def rename_post_settings(self) -> dict:
        from toolbox import webui_rename_settings
        return webui_rename_settings.post_settings()

    def save_rename_post_settings(self, payload) -> dict:
        from toolbox import webui_rename_settings
        return webui_rename_settings.save_post_settings(payload)

    def rename_preview(self, limit: int = 200) -> dict:
        return webui_tools.list_rename_preview(limit)

    def preview_rename_plan(self, payload) -> dict:
        from toolbox import webui_recording_rename
        return webui_recording_rename.preview(payload)

    def start_rename_execute(self, payload: dict) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        if (type(payload) is not dict or set(payload) != {"plan_id", "confirmed"}
                or type(payload["plan_id"]) is not str or not payload["plan_id"]
                or payload["confirmed"] is not True):
            raise ValueError("请先预览并确认服务器命名计划")
        job = self._jobs.submit(
            "rename_execute",
            lambda task: self._rename_job(task, dict(payload)))
        return {"job": job.id}

    def _rename_job(self, job, payload) -> dict:
        from toolbox import webui_recording_rename
        def progress(done, total, name) -> None:
            fraction = (float(done) / total) if total else None
            job.update(f"命名投稿：{name}", fraction)

        try:
            return webui_recording_rename.execute(
                payload, on_progress=progress,
                is_cancelled=lambda: bool(job.cancel_requested))
        except webui_recording_rename.RenameCancelled as exc:
            raise JobCancelled(str(exc)) from exc
        except webui_recording_rename.RenamePartialError as exc:
            job.result = exc.result
            raise

    def video_overview(self) -> dict:
        return webui_tools.video_overview()

    def video_sources(self, limit: int = 200) -> dict:
        return webui_tools.list_video_sources(limit)

    def start_video_convert(self, payload: dict) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        if type(payload) is not dict:
            raise ValueError("转换请求格式不正确")
        paths = payload.get("paths") or []
        if not isinstance(paths, list) or not paths:
            raise ValueError("请选择要转换的视频")
        option_keys = (
            "output_extension", "preserve_metadata",
            "preserve_timestamps", "enable_cache",
            "enable_encode_fallback",
        )
        unknown = set(payload) - {"paths", *option_keys}
        if unknown:
            raise ValueError("包含不支持的转换参数")
        options = {key: payload[key] for key in option_keys if key in payload}
        options = webui_tools.validate_video_convert_options(options)
        job = self._jobs.submit(
            "video_convert",
            lambda task: self._video_job(task, paths, options))
        return {"job": job.id}

    def _video_job(self, job, paths, options) -> dict:
        def progress(done: int, total: int, name: str) -> None:
            job.update(f"正在转换 {done}/{total}: {name}",
                       done / total if total else None)

        def cancelled() -> bool:
            return bool(job.cancel_requested)

        try:
            return webui_tools.convert_videos(
                paths, options=options, on_progress=progress,
                is_cancelled=cancelled)
        except webui_tools.ToolCancelled as exc:
            raise JobCancelled(str(exc)) from exc

    def clear_video_convert_cache(self, payload: dict) -> dict:
        if type(payload) is not dict or set(payload) != {"confirmed"} or payload["confirmed"] is not True:
            raise ValueError("请确认后再清除转换缓存")
        return webui_tools.clear_convert_cache()

    def start_video_compress(self, payload: dict) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        paths = payload.get("paths") or []
        if not isinstance(paths, list) or not paths:
            raise ValueError("请选择要压缩的视频")
        preset = str(payload.get("preset") or "normal")
        resolution = str(payload.get("resolution") or "keep")
        preset, resolution = webui_tools.validate_compress_options(
            preset, resolution)
        clear_metadata = bool(payload.get("clear_metadata", True))
        job = self._jobs.submit(
            "video_compress",
            lambda task: self._video_compress_job(
                task, paths, preset, resolution, clear_metadata))
        return {"job": job.id}

    def _video_compress_job(self, job, paths, preset: str, resolution: str,
                            clear_metadata: bool) -> dict:
        def progress(done, total, name) -> None:
            fraction = (float(done) / total) if total else None
            job.update(f"正在压缩: {name}", fraction)

        def cancelled() -> bool:
            return bool(job.cancel_requested)

        try:
            return webui_tools.compress_videos(
                paths, preset=preset, resolution=resolution,
                clear_metadata=clear_metadata, on_progress=progress,
                is_cancelled=cancelled)
        except webui_tools.ToolCancelled as exc:
            raise JobCancelled(str(exc)) from exc

    def start_video_merge(self, payload: dict) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        paths = payload.get("paths") or []
        if not isinstance(paths, list) or len(paths) < 2:
            raise ValueError("至少选择 2 个视频才能合并")
        mode = str(payload.get("mode") or "copy")
        if mode not in ("copy", "encode"):
            raise ValueError("未知合并方式")
        output_name = str(payload.get("output_name") or "").strip()
        output_ext = str(payload.get("output_ext") or ".mp4").lower()
        if output_ext not in (".mp4", ".mkv"):
            raise ValueError("合并输出只支持 mp4 / mkv")
        job = self._jobs.submit(
            "video_merge",
            lambda task: self._video_merge_job(
                task, paths, mode, output_name, output_ext))
        return {"job": job.id}

    def _video_merge_job(self, job, paths, mode: str, output_name: str,
                         output_ext: str) -> dict:
        def progress(done, total, name) -> None:
            fraction = (float(done) / total) if total else None
            job.update(f"正在合并: {name}", fraction)

        def cancelled() -> bool:
            return bool(job.cancel_requested)

        try:
            return webui_tools.merge_videos(
                paths, mode=mode, output_name=output_name,
                output_ext=output_ext, on_progress=progress,
                is_cancelled=cancelled)
        except webui_tools.ToolCancelled as exc:
            raise JobCancelled(str(exc)) from exc

    def start_video_cut(self, payload: dict) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        rel = str(payload.get("path") or "").strip()
        if not rel:
            raise ValueError("请选择要切割的视频")
        segments = payload.get("segments") or []
        if not isinstance(segments, list) or not segments:
            raise ValueError("请至少填写一个切割片段")
        mode = str(payload.get("mode") or "copy")
        if mode not in ("copy", "precise"):
            raise ValueError("未知切割方式")
        export = str(payload.get("export") or "each")
        if export not in ("each", "merge", "complement"):
            raise ValueError("未知导出方式")
        merged_name = str(payload.get("merged_name") or "").strip()
        job = self._jobs.submit(
            "video_cut",
            lambda task: self._video_cut_job(
                task, rel, segments, mode, export, merged_name))
        return {"job": job.id}

    def _video_cut_job(self, job, rel: str, segments, mode: str, export: str,
                       merged_name: str) -> dict:
        def progress(done, total, name) -> None:
            fraction = (float(done) / total) if total else None
            job.update(f"正在切割: {name}", fraction)

        def cancelled() -> bool:
            return bool(job.cancel_requested)

        try:
            return webui_tools.cut_video(
                rel, segments, mode=mode, export=export,
                merged_name=merged_name, on_progress=progress,
                is_cancelled=cancelled)
        except webui_tools.ToolCancelled as exc:
            raise JobCancelled(str(exc)) from exc

    def start_video_snapshot(self, payload: dict) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        rel = str(payload.get("path") or "").strip()
        if not rel:
            raise ValueError("请选择要截图的视频")
        mode = str(payload.get("mode") or "single")
        if mode not in ("single", "interval"):
            raise ValueError("未知截图方式")
        position = str(payload.get("position") or "").strip()
        interval_sec = payload.get("interval_sec") or 0
        image_format = str(payload.get("format") or "jpg").lower()
        if mode == "single" and not position:
            raise ValueError("请填写截图时间点")
        job = self._jobs.submit(
            "video_snapshot",
            lambda task: self._video_snapshot_job(
                task, rel, mode, position, interval_sec, image_format))
        return {"job": job.id}

    def _video_snapshot_job(self, job, rel: str, mode: str, position: str,
                            interval_sec, image_format: str) -> dict:
        def progress(done, total, name) -> None:
            fraction = (float(done) / total) if total else None
            job.update(f"正在截图: {name}", fraction)

        def cancelled() -> bool:
            return bool(job.cancel_requested)

        try:
            return webui_tools.snapshot_video(
                rel, mode=mode, position=position, interval_sec=interval_sec,
                image_format=image_format, on_progress=progress,
                is_cancelled=cancelled)
        except webui_tools.ToolCancelled as exc:
            raise JobCancelled(str(exc)) from exc

    def video_tracks(self, rel_path: str) -> dict:
        return webui_tools.video_tracks(rel_path)

    def video_metadata(self, rel_path: str) -> dict:
        return webui_tools.video_metadata(rel_path)

    def video_extras(self, kind: str, limit: int = 200) -> dict:
        return webui_tools.video_extra_sources(kind, limit)

    def _video_progress(self, job):
        def progress(done, total, name) -> None:
            fraction = (float(done) / total) if total else None
            job.update(f"视频操作：{name}", fraction)
        return progress

    @staticmethod
    def _video_cancelled(job):
        return lambda: bool(job.cancel_requested)

    @staticmethod
    def _run_video(job, fn):
        try:
            return fn()
        except webui_tools.ToolCancelled as exc:
            raise JobCancelled(str(exc)) from exc

    def _submit_video(self, kind: str, action) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        job = self._jobs.submit(
            kind, lambda task: self._run_video(task, lambda: action(task)))
        return {"job": job.id}

    def start_video_tracks_extract(self, payload: dict) -> dict:
        rel = str(payload.get("path") or "").strip()
        if not rel:
            raise ValueError("请选择视频")
        indices = payload.get("indices")
        if indices is not None and (not isinstance(indices, list) or not indices):
            raise ValueError("请先勾选要提取的轨道")
        return self._submit_video(
            "video_tracks_extract",
            lambda task: webui_tools.extract_video_tracks(
                rel, indices=indices, on_progress=self._video_progress(task),
                is_cancelled=self._video_cancelled(task)))

    def start_video_tracks_remove(self, payload: dict) -> dict:
        rel = str(payload.get("path") or "").strip()
        if not rel:
            raise ValueError("请选择视频")
        indices = payload.get("indices") or []
        if not isinstance(indices, list) or not indices:
            raise ValueError("请选择要删除的轨道")
        return self._submit_video(
            "video_tracks_remove",
            lambda task: webui_tools.remove_video_tracks(
                rel, indices, on_progress=self._video_progress(task),
                is_cancelled=self._video_cancelled(task)))

    def start_video_audio_add(self, payload: dict) -> dict:
        rel = str(payload.get("path") or "").strip()
        audio = str(payload.get("audio") or "").strip()
        if not rel or not audio:
            raise ValueError("请选择视频与外部音轨")
        replace = bool(payload.get("replace"))
        return self._submit_video(
            "video_audio_add",
            lambda task: webui_tools.add_video_audio(
                rel, audio, replace=replace,
                on_progress=self._video_progress(task),
                is_cancelled=self._video_cancelled(task)))

    def start_video_subtitle_add(self, payload: dict) -> dict:
        rel = str(payload.get("path") or "").strip()
        subtitle = str(payload.get("subtitle") or "").strip()
        if not rel or not subtitle:
            raise ValueError("请选择视频与字幕文件")
        return self._submit_video(
            "video_subtitle_add",
            lambda task: webui_tools.add_video_subtitle(
                rel, subtitle, on_progress=self._video_progress(task),
                is_cancelled=self._video_cancelled(task)))

    def start_video_metadata_write(self, payload: dict) -> dict:
        rel = str(payload.get("path") or "").strip()
        if not rel:
            raise ValueError("请选择视频")
        tags = payload.get("tags") or {}
        if not isinstance(tags, dict):
            raise ValueError("元数据格式不正确")
        try:
            rotation = int(payload.get("rotation") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("旋转角度不正确") from exc
        if rotation not in (0, 90, 180, 270):
            raise ValueError("旋转角度只支持 0 / 90 / 180 / 270")
        return self._submit_video(
            "video_metadata_write",
            lambda task: webui_tools.write_video_metadata(
                rel, tags, rotation, on_progress=self._video_progress(task),
                is_cancelled=self._video_cancelled(task)))

    def start_video_detect(self, payload: dict) -> dict:
        rel = str(payload.get("path") or "").strip()
        if not rel:
            raise ValueError("请选择视频")
        kind = str(payload.get("kind") or "").strip()
        if kind not in ("silence", "black", "scene"):
            raise ValueError("未知检测类型")
        try:
            threshold = float(payload.get("threshold"))
        except (TypeError, ValueError) as exc:
            raise ValueError("检测阈值不正确") from exc
        try:
            min_sec = float(payload.get("min_sec") or 0.5)
        except (TypeError, ValueError) as exc:
            raise ValueError("最短时长不正确") from exc
        if kind == "silence" and not -60 <= threshold <= 0:
            raise ValueError("静音阈值需在 -60 到 0 dB 之间")
        if kind in ("black", "scene") and not 0.01 <= threshold <= 1:
            raise ValueError("阈值需在 0.01 到 1 之间")
        if not 0.1 <= min_sec <= 10:
            raise ValueError("最短时长需在 0.1 到 10 秒之间")
        return self._submit_video(
            "video_detect",
            lambda task: webui_tools.detect_video(
                rel, kind, threshold, min_sec,
                on_progress=self._video_progress(task),
                is_cancelled=self._video_cancelled(task)))

    def start_video_chapters_write(self, payload: dict) -> dict:
        rel = str(payload.get("path") or "").strip()
        if not rel:
            raise ValueError("请选择视频")
        segments = payload.get("segments") or []
        if not isinstance(segments, list) or not segments:
            raise ValueError("请至少填写一个片段")
        return self._submit_video(
            "video_chapters_write",
            lambda task: webui_tools.write_video_chapters(
                rel, segments, on_progress=self._video_progress(task),
                is_cancelled=self._video_cancelled(task)))

    def video_preview(self, rel: str) -> dict:
        return webui_tools.video_preview_target(str(rel or ""))

    def video_segments_export(self, payload: dict) -> dict:
        fmt = str(payload.get("format") or "csv").strip().lower()
        name = str(payload.get("name") or "").strip()
        return webui_tools.export_segments_document(
            payload.get("segments") or [], fmt, name)

    def video_segments_import(self, payload: dict) -> dict:
        return webui_tools.import_segments_document(str(payload.get("csv") or ""))

    def calendar_days(self) -> dict:
        return webui_tools.calendar_days()

    def calendar_day_files(self, folder: str, limit: int = 500) -> dict:
        return webui_tools.calendar_day_files(folder, limit)

    def launcher_overview(self) -> dict:
        return webui_tools.launcher_overview()

    def launcher_settings(self) -> dict:
        from toolbox import webui_launcher_settings
        return webui_launcher_settings.settings()

    def save_launcher_settings(self, payload) -> dict:
        from toolbox import webui_launcher_settings
        return webui_launcher_settings.save_settings(payload)

    def launcher_launch(self, payload: dict) -> dict:
        if type(payload) is not dict:
            raise ValueError("启动请求格式不正确")
        return webui_tools.launcher_launch(
            payload.get("index"), payload.get("launch_handle"))

    def migrate_overview(self) -> dict:
        return webui_tools.migrate_overview()

    def migrate_scan(self) -> dict:
        return webui_tools.migrate_scan()

    def preview_migrate_conflicts(self, payload) -> dict:
        from toolbox import webui_migrate_conflicts
        if (type(payload) is not dict or not {"action", "items"}.issubset(payload)
                or set(payload) - {"action", "items", "mode"}):
            raise ValueError("迁移冲突预览请求格式不正确")
        return webui_migrate_conflicts.preview(**payload)

    def start_migrate_conflicts(self, payload) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        if (type(payload) is not dict or set(payload) != {"plan_id", "confirmed"}
                or type(payload["plan_id"]) is not str or not payload["plan_id"]
                or payload["confirmed"] is not True):
            raise ValueError("请先预览并确认迁移冲突处理")
        job = self._jobs.submit("migrate_conflicts",
            lambda task: self._migrate_conflicts_job(task, payload["plan_id"]))
        return {"job": job.id}

    def _migrate_conflicts_job(self, job, plan_id) -> dict:
        from toolbox import webui_migrate_conflicts
        result = webui_migrate_conflicts.execute(plan_id, confirmed=True,
            on_progress=lambda done, total, name: job.update(
                f"正在处理迁移冲突 {done}/{total}: {name}", done / total if total else None),
            is_cancelled=lambda: bool(job.cancel_requested))
        job.result = result
        if result.get("error") or result.get("failed"):
            raise ValueError("迁移冲突未全部完成，请核对逐项状态与恢复备份回执")
        if result.get("cancelled"):
            raise JobCancelled("迁移冲突处理已取消，已发布内容与恢复备份保留")
        return result

    def start_migrate(self, payload: dict) -> dict:
        if self._jobs is None:
            raise ValueError("任务服务不可用")
        mode = payload.get("mode")
        if type(mode) is not str:
            mode = ""
        if mode not in ("copy", "move"):
            raise ValueError("迁移模式只支持复制或剪切")
        folders = payload.get("folders") or []
        if not isinstance(folders, list) or not folders:
            raise ValueError("请选择要迁移的日期文件夹")
        if type(payload.get("confirmed")) is not bool or payload.get("confirmed") is not True:
            raise ValueError("缺少迁移确认")
        preflight_handle = payload.get("preflight_handle")
        binding = webui_tools.claim_migrate_binding(preflight_handle, mode, folders)
        job = self._jobs.submit(
            "file_migrate",
            lambda task: self._migrate_job(task, mode, folders, binding))
        return {"job": job.id}

    def _migrate_job(self, job, mode, folders, binding) -> dict:
        def progress(done: int, total: int, name: str) -> None:
            job.update(f"正在迁移 {done}/{total}: {name}",
                       done / total if total else None)

        def cancelled() -> bool:
            return bool(job.cancel_requested)

        try:
            return webui_tools.migrate_run(
                mode, folders, on_progress=progress, is_cancelled=cancelled,
                binding=binding)
        except webui_tools.ToolCancelled as exc:
            raise JobCancelled(str(exc)) from exc
