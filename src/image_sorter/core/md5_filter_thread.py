"""
MD5过滤线程
用于后台排除已分类媒体文件，避免阻塞UI

与源版本的差异：仅 PyQt6 → PySide6（pyqtSignal → Signal）。
"""

import os
from pathlib import Path
from typing import List, Optional
from PySide6.QtCore import QThread, Signal
from image_sorter.core.media_fingerprints import filter_classified_files
from image_sorter._log import logger


class Md5FilterThread(QThread):
    """异步MD5过滤线程"""

    filtering_complete = Signal(int, list, int)  # scan_id, filtered_files(str), excluded_count
    filtering_failed = Signal(int, str)  # scan_id, error_message
    filtering_progress = Signal(int, float, str)  # scan_id, percent, stage_text

    def __init__(
        self,
        scan_id: int,
        scanned_files: List[Path],
        work_dir: Path,
        source_folders: List[Path],
        classified_folders: Optional[List[Path]] = None,
        cache_manager=None,
        sqlite_store=None,
    ):
        super().__init__()
        self.scan_id = scan_id
        self.scanned_files = list(scanned_files)
        self.work_dir = work_dir
        self.source_folders = list(source_folders)
        self.classified_folders = list(classified_folders or [])
        self.cache_manager = cache_manager
        self.sqlite_store = sqlite_store
        self._last_progress_bucket = -1

    def run(self):
        """执行后台MD5过滤"""
        try:
            self._emit_progress(0.0, "MD5解析准备中", force=True)
            persistent_hashes = set()
            if self.cache_manager and hasattr(self.cache_manager, 'load_classified_md5_set'):
                persistent_hashes = self.cache_manager.load_classified_md5_set()

            def progress(done, total, message):
                percent = (done / total * 100.0) if total else 100.0
                self._emit_progress(percent, f"MD5解析中({message})")

            filtered_files, excluded_count = filter_classified_files(
                self.scanned_files,
                self.classified_folders,
                persistent_hashes=persistent_hashes,
                sqlite_store=self.sqlite_store,
                progress_callback=progress,
            )
            self._emit_progress(100.0, "MD5解析完成", force=True)
            self.filtering_complete.emit(self.scan_id, [str(p) for p in filtered_files], excluded_count)
        except Exception as e:
            logger.log_exception(e, "后台MD5过滤失败")
            self.filtering_failed.emit(self.scan_id, str(e))

    @staticmethod
    def _path_key(path: Path) -> str:
        """路径归一化键"""
        try:
            resolved = path.resolve()
        except Exception:
            resolved = path.absolute()
        return os.path.normcase(os.path.normpath(str(resolved)))

    def _emit_progress(self, percent: float, text: str, force: bool = False):
        """发出进度（按0.1%做简单节流）"""
        normalized = max(0.0, min(100.0, float(percent)))
        bucket = int(normalized * 10)
        if not force and bucket == self._last_progress_bucket:
            return
        self._last_progress_bucket = bucket
        self.filtering_progress.emit(self.scan_id, normalized, text)
