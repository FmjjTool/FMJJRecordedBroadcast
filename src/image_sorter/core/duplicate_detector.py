"""
重复文件检测模块（四层轻量去重，替代源项目的全量 MD5 / 首帧哈希方案）。

漏斗逐层过滤（绝大多数文件在前两层被排除，万级文件整体 IO 从全量读
降至约 1~5%，与源实现对「完全相同副本」的检出能力等价）：
① 尺寸分组（零 IO）：大小不同必非重复
② 头尾抽样哈希（读头 64KB + 尾 64KB）：哈希不同排除
③ 最终指纹——图片线：全量 MD5（仅真实疑似组）；视频线：ffprobe
   时长+分辨率 与头尾哈希组合（cv2 首帧哈希已随 OpenCV 移除）
④ SQLite 持久缓存：全量 MD5 走 MediaHashManager（media_md5_cache 表，
   按 (path, size, mtime) 校验失效，同一批文件二次扫描即时返回）
"""

from pathlib import Path
from typing import Callable, Dict, List, Optional, Set

from PySide6.QtCore import QThread, Signal

from image_sorter.core.media_fingerprints import (
    detect_duplicate_groups,
    final_fingerprint,
    hash_head_tail,
)
from image_sorter._log import logger

# 头尾抽样哈希的读取量（各 64KB）
HEAD_TAIL_CHUNK = 64 * 1024


class DuplicateDetector:
    """重复文件检测器（四层漏斗）"""

    def __init__(self, sqlite_store=None):
        self._sqlite_store = sqlite_store
        self._file_hashes: Dict[str, List[Path]] = {}  # 最终指纹 -> 文件列表
        self._duplicate_groups: List[List[Path]] = []  # 重复文件组
        self._duplicate_files: Set[Path] = set()  # 所有重复文件

    def detect_duplicates(
        self,
        file_paths: List[Path],
        keep_rule: str = 'latest',
        progress_callback: Optional[Callable[[int, int], None]] = None
    ) -> List[List[Path]]:
        """
        检测重复文件并分组

        Args:
            file_paths: 文件路径列表
            keep_rule: 保留规则，'latest'保留最新创建的，'manual'手动选择
            progress_callback: 进度回调(progress, total)

        Returns:
            重复文件组列表
        """
        self._duplicate_groups = detect_duplicate_groups(
            file_paths,
            keep_rule=keep_rule,
            sqlite_store=self._sqlite_store,
            progress_callback=(
                (lambda done, total, _message: progress_callback(done, total))
                if progress_callback else None
            ),
        )
        self._duplicate_files = {path for group in self._duplicate_groups for path in group}
        logger.log_operation(
            "重复检测",
            f"检测到 {len(self._duplicate_groups)} 组重复文件，共 {len(self._duplicate_files)} 个文件",
        )
        return self._duplicate_groups

    # ==================== 各层哈希 ====================

    @staticmethod
    def _hash_head_tail(file_path: Path) -> str:
        """第②层：读头 64KB + 尾 64KB 计算抽样哈希（文件不足 64KB 时只读一次）。"""
        return hash_head_tail(file_path)

    def _final_fingerprint(self, file_path: Path) -> str:
        """第③层最终指纹：图片全量 MD5；视频 ffprobe 时长+分辨率组合。"""
        return final_fingerprint(file_path, sqlite_store=self._sqlite_store)

    def _image_md5(self, file_path: Path) -> str:
        """图片全量 MD5；持有 sqlite_store 时走 MediaHashManager（④层持久缓存）。"""
        return final_fingerprint(file_path, sqlite_store=self._sqlite_store)

    @staticmethod
    def _video_fingerprint(file_path: Path) -> str:
        """视频指纹：ffprobe 时长+分辨率（ffprobe 不在场时退化为头尾哈希已有信息）。"""
        return final_fingerprint(file_path)

    @staticmethod
    def _safe_ctime(file_path: Path) -> float:
        """安全获取ctime，避免排序时因文件已不存在抛异常。"""
        try:
            return file_path.stat().st_ctime
        except Exception:
            return 0.0

    # ==================== 查询接口 ====================

    @property
    def duplicate_groups(self) -> List[List[Path]]:
        """获取重复文件组"""
        return self._duplicate_groups

    @property
    def duplicate_files(self) -> Set[Path]:
        """获取所有重复文件"""
        return self._duplicate_files


class DuplicateDetectionThread(QThread):
    """异步重复检测线程"""

    detection_complete = Signal(list)  # 检测完成信号，传递重复文件组
    detection_progress = Signal(int, int)  # 当前进度, 总数
    detection_failed = Signal(str)  # 错误信息

    def __init__(self, file_paths: List[Path], keep_rule: str = 'latest', sqlite_store=None):
        super().__init__()
        self.file_paths = file_paths
        self.keep_rule = keep_rule
        self.sqlite_store = sqlite_store
        self.detector = DuplicateDetector(sqlite_store=sqlite_store)

    def run(self):
        """执行重复检测"""
        try:
            duplicate_groups = self.detector.detect_duplicates(
                self.file_paths,
                self.keep_rule,
                progress_callback=self._on_progress
            )
            if self.file_paths:
                self.detection_progress.emit(len(self.file_paths), len(self.file_paths))
            self.detection_complete.emit(duplicate_groups)
        except Exception as e:
            logger.log_exception(e, "重复检测线程失败")
            self.detection_failed.emit(str(e))

    def _on_progress(self, current: int, total: int):
        """转发进度"""
        self.detection_progress.emit(current, total)
