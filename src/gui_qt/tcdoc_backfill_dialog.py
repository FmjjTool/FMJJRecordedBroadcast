"""腾讯文档官方动态比对窗口：默认上云比对（单条核验写入），可切换逐条校验回录。"""

from __future__ import annotations

import inspect
import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from threading import Event, Lock

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QTextBlockFormat, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QSizePolicy, QSplitter, QTableView,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from gui_qt import table_sort, theme
from gui_qt.common import run_bg
from toolbox.tcdoc import backfill, bridge, text_backfill, upload_action, upload_plan

_KIND_LABELS = {"video": "视频", "dynamic": "动态", "image": "图文"}
_MAX_PARALLEL_COVERS = 5
_GREEN_STATUSES = frozenset({
    "已上传", "已补图", "已补封面", "已覆盖", "已回填", "已补图并回填",
    "已覆盖并回填", "云端已有", "已回录", "本地已有",
})
_YELLOW_STATUSES = frozenset({
    "待上云", "云端缺图", "封面异常", "字段待回填", "处理中", "排队中",
    "当前", "待确认", "已跳过",
})
_RED_STATUSES = frozenset({
    "需人工核对", "上传失败", "封面覆盖失败", "补缺少图片失败", "回填失败",
})


def _status_tone(status: str) -> str:
    text = str(status or "")
    if text in _GREEN_STATUSES:
        return "success"
    if text in _RED_STATUSES or "失败" in text or "人工核对" in text:
        return "danger"
    if text in _YELLOW_STATUSES or "中" in text:
        return "warning"
    return ""


@dataclass
class _CoverQueueTask:
    key: tuple
    candidate: object
    mode: str = "append"
    progress: dict | None = None
    cancel: Event = field(default_factory=Event)
    action: str = "cover"
    rule: object | None = None
    manual_remark: str = ""


def _compare_text(value, kind: str = "text") -> str:
    if value is None:
        return ""
    text = _cell_text(value).strip()
    if not text or text in {"（空）", "-", "—", "--"}:
        return ""
    text = unicodedata.normalize("NFKC", text).strip().casefold()
    if kind == "title":
        return bridge._norm_title(text)
    if kind in ("url", "id", "platform"):
        return re.sub(r"\s+", "", text).rstrip("/")
    return re.sub(r"\s+", " ", text).strip()


def _compare_datetime_parts(value) -> tuple[str, str]:
    text = unicodedata.normalize("NFKC", _cell_text(value).strip())
    if not text:
        return "", ""
    day_match = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", text)
    day = (f"{day_match.group(1)}-{int(day_match.group(2)):02d}-"
           f"{int(day_match.group(3)):02d}" if day_match else "")
    time_match = re.search(r"(?<!\d)(\d{1,2})[:：时](\d{1,2})(?:[:：分](\d{1,2}))?", text)
    clock = (f"{int(time_match.group(1)):02d}:{int(time_match.group(2)):02d}"
             + (f":{int(time_match.group(3)):02d}" if time_match.group(3) else "")
             if time_match else "")
    return day, clock


def _compare_tone(left, right, kind: str = "text") -> str:
    """对比两个展示值：相同 success、部分相同 warning、不同 danger。"""
    if kind == "datetime":
        left_day, left_clock = _compare_datetime_parts(left)
        right_day, right_clock = _compare_datetime_parts(right)
        if not left_day and not left_clock and not right_day and not right_clock:
            return ""
        if not left_day or not right_day:
            return "danger"
        if left_day != right_day:
            return "danger"
        if left_clock and right_clock and left_clock == right_clock:
            return "success"
        if not left_clock and not right_clock:
            return "success"
        return "warning"
    a = _compare_text(left, kind)
    b = _compare_text(right, kind)
    if not a and not b:
        return ""
    if not a or not b:
        return "danger"
    if a == b:
        return "success"
    if kind in ("url", "id", "platform"):
        if kind == "url" and (a in b or b in a):
            return "warning"
        return "danger"
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 2 and shorter in longer:
        return "warning"
    ratio = SequenceMatcher(None, a, b).ratio()
    if ratio >= 0.62:
        return "warning"
    return "danger"


def _format_count(value: int) -> str:
    return f"{int(value):,}"


def _cell_text(value) -> str:
    return backfill._cell_text(value)


def _candidate_match_label(candidate) -> str:
    if candidate.content_fingerprint:
        return "内容指纹"
    raw = candidate.raw_row
    has_link = bool(_cell_text(raw.get("作品链接")).strip())
    has_dynamic = bool(_cell_text(raw.get("动态链接(b站)")).strip())
    has_id = bool(_cell_text(raw.get("作品ID")).strip())
    if has_link and has_dynamic:
        return "双链接+ID" if has_id else "双链接"
    if has_link and has_id:
        return "链接+ID"
    if has_dynamic and has_id:
        return "动态+ID"
    if has_link:
        return "作品链接"
    if has_dynamic:
        return "动态链接"
    if has_id:
        return "作品ID"
    return "稳定身份"


def _one_line(value, limit: int = 220) -> str:
    if isinstance(value, (list, tuple)):
        text = "、".join(_one_line(item, limit=limit) for item in value)
    elif isinstance(value, dict):
        import json
        text = json.dumps(value, ensure_ascii=False)
    else:
        text = _cell_text(value)
    text = " ".join(str(text).split())
    if not text:
        return "（空）"
    if len(text) > limit:
        return text[:limit - 1] + "…"
    return text


class _EntryTableModel(QAbstractTableModel):
    """候选条目的状态/平台/日期/标题/依据模型（回录/上云两种方向）。"""

    HEADERS = ("状态", "平台", "日期", "标题", "匹配方式")
    HEADERS_UPLOAD = ("状态", "平台", "日期", "标题", "图片")

    def __init__(self, dialog, parent=None):
        super().__init__(parent)
        self._dialog = dialog
        self._candidates: list = []
        self._headers = self.HEADERS
        self._upload_mode = False

    def reload(self, candidates, *, upload_mode=None):
        self.beginResetModel()
        if upload_mode is None:
            upload_mode = bool(candidates) and isinstance(
                candidates[0], upload_plan.LocalUploadCandidate)
        self._upload_mode = bool(upload_mode)
        self._headers = self.HEADERS_UPLOAD if self._upload_mode else self.HEADERS
        self._candidates = list(candidates)
        self.endResetModel()

    def refresh(self):
        if not self._candidates:
            return
        self.dataChanged.emit(self.index(0, 0),
                              self.index(len(self._candidates) - 1, len(self._headers) - 1))

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._candidates)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            if 0 <= section < len(self._headers):
                return self._headers[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._candidates)):
            return None
        candidate = self._candidates[index.row()]
        column = index.column()
        upload_mode = isinstance(candidate, upload_plan.LocalUploadCandidate)
        if role == Qt.ItemDataRole.DisplayRole:
            if column == 0:
                return self._dialog._display_status(candidate)
            if column == 1:
                return backfill.PLATFORM_LABELS.get(candidate.platform, candidate.platform)
            if column == 2:
                return candidate.publish_date
            if column == 3:
                return candidate.title
            if column == 4:
                if upload_mode:
                    return self._dialog._upload_image_cell(candidate)
                return self._dialog._candidate_basis_label(candidate)
        elif role == Qt.ItemDataRole.ToolTipRole:
            if upload_mode:
                images = "\n".join(candidate.local_image_files[:4]) or "（无本地图片文件）"
                cloud_part = (f"云端第 {candidate.cloud_row_no} 行 · 记录 {candidate.cloud_record_id}\n"
                              if candidate.cloud_row is not None else "云端：未找到对应记录\n")
                rule = self._dialog._effective_rule(candidate)
                rule_source = ("单条单独调整（优先于固定上传规则）"
                               if self._dialog._upload_key(candidate)
                               in self._dialog._row_rules else "固定上传规则")
                return (f"{self._dialog._display_status(candidate)} · "
                        f"{self._dialog._upload_image_cell(candidate)}\n"
                        f"{candidate.title}\n{cloud_part}本地文件：{candidate.local_relative_path}\n"
                        f"生效规则：{rule_source}（{text_backfill.rule_label(rule)}）\n"
                        f"本地图片文件：{images}")
            return (f"{self._dialog._display_status(candidate)} · "
                    f"{self._dialog._candidate_basis_label(candidate)}\n"
                    f"{candidate.title}\n"
                    f"身份键：{'、'.join(candidate.identity_keys)}")
        elif role == Qt.ItemDataRole.CheckStateRole:
            if upload_mode and column == 0:
                return (Qt.CheckState.Checked
                        if self._dialog._upload_key(candidate) in self._dialog._checked_keys
                        else Qt.CheckState.Unchecked)
            return None
        elif role == Qt.ItemDataRole.FontRole:
            if candidate is self._dialog._current_candidate:
                font = QFont()
                font.setBold(True)
                return font
        elif role == Qt.ItemDataRole.ForegroundRole and column == 0:
            tone = _status_tone(self._dialog._display_status(candidate))
            if tone:
                return QBrush(QColor(theme.color(tone)))
        elif role == Qt.ItemDataRole.TextAlignmentRole and column == 0:
            return Qt.AlignmentFlag.AlignCenter
        return None

    def flags(self, index):
        base = super().flags(index)
        if (index.isValid() and self._upload_mode and index.column() == 0):
            base |= Qt.ItemFlag.ItemIsUserCheckable
        return base

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if (role == Qt.ItemDataRole.CheckStateRole and index.isValid()
                and self._upload_mode and index.column() == 0
                and 0 <= index.row() < len(self._candidates)):
            candidate = self._candidates[index.row()]
            checked = (Qt.CheckState(value) == Qt.CheckState.Checked
                       if not isinstance(value, bool) else value)
            self._dialog._set_candidate_checked(candidate, checked)
            self.dataChanged.emit(index, index, [Qt.ItemDataRole.CheckStateRole])
            return True
        return False


class TcdocBackfillDialog(QDialog):
    """非模态窗口：双向比对；上云单条核验写入，回录逐条确认。"""

    backfilled = Signal(object)
    action_progress = Signal(object)

    def __init__(self, parent=None, *, plan_loader=None, applier=None, notice=None,
                 reverse_plan_loader=None, default_direction="local_to_cloud",
                 upload_handler=None, cover_applier=None, confirm_cover=None):
        super().__init__(parent, Qt.WindowType.Window | Qt.WindowType.WindowMinMaxButtonsHint
                         | Qt.WindowType.WindowCloseButtonHint)
        self.setWindowTitle("腾讯文档比对")
        self.setModal(False)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setProperty("windowSurface", True)
        self._presented = False
        self.setMinimumSize(1080, 700)
        screen = self.screen() or QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        self.resize(min(1380, available.width() - 32) if available else 1380,
                    min(860, available.height() - 64) if available else 860)
        self.action_progress.connect(self._on_action_progress)
        self._plan_loader = plan_loader or backfill.load_plan
        self._reverse_plan_loader = reverse_plan_loader
        self._direction = ("local_to_cloud"
                           if reverse_plan_loader is not None
                           and default_direction == "local_to_cloud"
                           else "cloud_to_local")
        self._applier = applier or backfill.apply_candidate
        self._notice = notice or ""
        self._upload_handler = upload_handler
        self._custom_cover_applier = cover_applier
        self._cover_applier = cover_applier or upload_action.apply_existing_row_update
        self._combined_actions = cover_applier is None
        self._confirm_cover = confirm_cover
        self._default_rule = text_backfill.DEFAULT_RULE
        self._row_rules: dict[tuple, text_backfill.FieldRule] = {}
        self._checked_keys: set[tuple] = set()
        self._manual_remarks: dict[tuple, str] = {}
        self._rule_editor_candidate = None
        self._rule_editor_time_mode = text_backfill.DEFAULT_RULE.time_mode
        self._rule_editor_loading = False
        self._confirm_action_kind = ""
        self._confirm_rule_sig = ()
        self._action_row_kind = "cover"
        self._upload_stage = ""
        self._plan = None
        self._mode = "idle"
        self._cancel = Event()
        self._closed = False
        self._platform_filter = None
        self._image_filter = "all"
        self._cover_mode_value = "append"
        self._queue: list[backfill.BackfillCandidate] = []
        self._index = 0
        self._current_candidate = None
        self._view_candidate = None
        self._entry_candidates: list = []
        self._visible_index: dict[int, int] = {}
        self._processed: set[tuple] = set()
        self._result_status: dict[tuple, str] = {}
        self._upload_results: dict[tuple, tuple[str, str]] = {}
        self._upload_cloud_counts: dict[tuple, int] = {}
        self._completed_cover_keys: set[tuple] = set()
        self._cleared_cover_keys: set[tuple] = set()
        self._upload_outcome = None
        self._action_kind = ""
        self._action_candidate = None
        self._action_progress = None
        self._action_cover_mode = "append"
        self._action_row_kind = "cover"
        self._action_rule = None
        self._action_manual_remark = ""
        self._confirm_cover_key = None
        self._confirm_cover_mode = ""
        self._queue_mode = False
        self._cover_active: dict[tuple, _CoverQueueTask] = {}
        self._cover_pending: list[_CoverQueueTask] = []
        self._cover_commit_lock = Lock()
        self._completed = 0
        self._skipped_existing = 0
        self._manual_skipped = 0
        self._files_written = 0
        self._emitted = False
        self._base_note = ""
        self._build_ui()
        self._start_scan()

    def present(self):
        if not self._presented:
            self._presented = True
            self.showMaximized()
        elif self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    # -------------------- UI --------------------

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(8)

        context = QFrame(self)
        context.setProperty("variant", "toolbar")
        context_layout = QHBoxLayout(context)
        context_layout.setContentsMargins(12, 8, 12, 8)
        context_layout.setSpacing(8)
        context_label = QLabel("《封茗囧菌数据汇总库》· 官方动态", context)
        context_layout.addWidget(context_label)
        context_layout.addStretch(1)
        self.read_only_label = QLabel("云端实时读取", context)
        self.read_only_label.setProperty("role", "caption")
        context_layout.addWidget(self.read_only_label)
        root.addWidget(context)

        self.summary_label = QLabel("正在比对本地与腾讯文档…", self)
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)
        self.direction_label = QLabel("方向", self)
        self.direction_label.setProperty("role", "caption")
        self.direction_combo = QComboBox(self)
        self.direction_combo.addItem("本地匹云端（上云比对）", "local_to_cloud")
        self.direction_combo.addItem("云端匹本地（回录）", "cloud_to_local")
        self.direction_combo.setCurrentIndex(
            0 if self._direction == "local_to_cloud" else 1)
        self.direction_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.direction_combo.currentIndexChanged.connect(self._on_direction_changed)
        show_direction = self._reverse_plan_loader is not None
        self.direction_label.setVisible(show_direction)
        self.direction_combo.setVisible(show_direction)
        filter_row.addWidget(self.direction_label)
        filter_row.addWidget(self.direction_combo)
        self.platform_label = QLabel("回录平台", self)
        self.platform_label.setProperty("role", "caption")
        filter_row.addWidget(self.platform_label)
        self.platform_combo = QComboBox(self)
        self.platform_combo.setMinimumWidth(300)
        self.platform_combo.setMaximumWidth(520)
        self.platform_combo.setMinimumContentsLength(18)
        self.platform_combo.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.platform_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.platform_combo.currentIndexChanged.connect(self._on_filter_changed)
        filter_row.addWidget(self.platform_combo)
        self.filter_label = QLabel("筛选", self)
        self.filter_label.setProperty("role", "caption")
        filter_row.addWidget(self.filter_label)
        self.filter_combo = QComboBox(self)
        self.filter_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.filter_combo.currentIndexChanged.connect(self._on_filter_changed)
        self.filter_combo.setToolTip("按修正类型或图片状态筛选当前候选列表")
        self._populate_filter_combo("cloud_to_local")
        filter_row.addWidget(self.filter_combo)
        self.cover_mode_label = QLabel("补图方式", self)
        self.cover_mode_label.setProperty("role", "caption")
        filter_row.addWidget(self.cover_mode_label)
        self.cover_mode_button = QPushButton(self)
        self.cover_mode_button.setProperty("variant", "secondary")
        self.cover_mode_button.setAutoDefault(False)
        self.cover_mode_button.setAccessibleName("补图方式")
        self.cover_mode_button.clicked.connect(self._toggle_cover_mode)
        self._update_cover_mode_button()
        self.cover_mode_label.setVisible(False)
        self.cover_mode_button.setVisible(False)
        filter_row.addWidget(self.cover_mode_button)
        self.queue_mode_button = QPushButton(self)
        self.queue_mode_button.setProperty("variant", "secondary")
        self.queue_mode_button.setAutoDefault(False)
        self.queue_mode_button.setAccessibleName("排队模式")
        self.queue_mode_button.clicked.connect(self._toggle_queue_mode)
        self._update_queue_mode_button()
        self.queue_mode_button.setVisible(False)
        filter_row.addWidget(self.queue_mode_button)
        self.filter_info_label = QLabel("", self)
        self.filter_info_label.setProperty("role", "caption")
        filter_row.addWidget(self.filter_info_label)
        filter_row.addStretch(1)
        root.addLayout(filter_row)

        progress_row = QHBoxLayout()
        progress_row.setSpacing(10)
        self.progress_bar = QProgressBar(self)
        self.progress_bar.setFixedHeight(20)
        self.progress_bar.setMinimumWidth(230)
        self.progress_bar.setMaximumWidth(340)
        self.progress_bar.setTextVisible(True)
        progress_row.addWidget(self.progress_bar)
        self.progress_label = QLabel("正在读取腾讯文档云端最新记录与本地已获取数据，期间不写入任何文件。", self)
        self.progress_label.setWordWrap(True)
        progress_row.addWidget(self.progress_label, 1)
        root.addLayout(progress_row)

        # 字段回填规则条：原生 QCheckBox/QLineEdit，紧凑排列，不额外弹窗。
        self.rules_frame = QFrame(self)
        self.rules_frame.setProperty("variant", "toolbar")
        rules_layout = QVBoxLayout(self.rules_frame)
        rules_layout.setContentsMargins(10, 5, 10, 5)
        rules_layout.setSpacing(4)
        rule_row = QHBoxLayout()
        rule_row.setSpacing(8)
        rule_label = QLabel("回填字段", self.rules_frame)
        rule_label.setProperty("role", "caption")
        rule_row.addWidget(rule_label)
        self.rule_checks: dict[str, QCheckBox] = {}
        for canonical in text_backfill.CANONICAL_FIELDS:
            check = QCheckBox(text_backfill.FIELD_LABELS[canonical], self.rules_frame)
            check.setChecked(True)
            check.toggled.connect(self._on_rule_control_changed)
            self.rule_checks[canonical] = check
            rule_row.addWidget(check)
        self.time_mode_button = QPushButton(self.rules_frame)
        self.time_mode_button.setProperty("variant", "secondary")
        self.time_mode_button.setAutoDefault(False)
        self.time_mode_button.clicked.connect(self._toggle_time_mode)
        rule_row.addWidget(self.time_mode_button)
        self.rule_source_label = QLabel("固定上传规则", self.rules_frame)
        self.rule_source_label.setProperty("role", "caption")
        rule_row.addWidget(self.rule_source_label)
        self.restore_rule_button = QPushButton("恢复固定规则", self.rules_frame)
        self.restore_rule_button.setToolTip("清除当前条或已勾选条目的单独调整，按顶部固定上传规则执行")
        self.restore_rule_button.setProperty("variant", "secondary")
        self.restore_rule_button.setAutoDefault(False)
        self.restore_rule_button.clicked.connect(self._restore_default_rule)
        rule_row.addWidget(self.restore_rule_button)
        self.check_all_button = QPushButton("全选当前筛选", self.rules_frame)
        self.check_all_button.setProperty("variant", "secondary")
        self.check_all_button.setAutoDefault(False)
        self.check_all_button.clicked.connect(lambda: self._set_all_visible_checked(True))
        rule_row.addWidget(self.check_all_button)
        self.clear_checked_button = QPushButton("清空勾选", self.rules_frame)
        self.clear_checked_button.setProperty("variant", "secondary")
        self.clear_checked_button.setAutoDefault(False)
        self.clear_checked_button.clicked.connect(lambda: self._set_all_visible_checked(False))
        rule_row.addWidget(self.clear_checked_button)
        self.checked_label = QLabel("", self.rules_frame)
        self.checked_label.setProperty("role", "caption")
        rule_row.addWidget(self.checked_label)
        rule_row.addStretch(1)
        rules_layout.addLayout(rule_row)

        remark_row = QHBoxLayout()
        remark_row.setSpacing(8)
        self.manual_remark_label = QLabel("备注（仅手工输入）", self.rules_frame)
        self.manual_remark_label.setProperty("role", "caption")
        remark_row.addWidget(self.manual_remark_label)
        self.manual_remark_edit = QLineEdit(self.rules_frame)
        self.manual_remark_edit.setPlaceholderText("手工输入备注（选填，不读取本地 JSON 备注）")
        self.manual_remark_edit.setMaxLength(text_backfill.MAX_MANUAL_REMARK)
        self.manual_remark_edit.textChanged.connect(self._on_manual_remark_changed)
        remark_row.addWidget(self.manual_remark_edit, 1)
        self.auto_remark_label = QLabel(
            "写入时自动追加：自动推送程序更改YYYY-MM-DD HH:mm:ss", self.rules_frame)
        self.auto_remark_label.setProperty("role", "caption")
        remark_row.addWidget(self.auto_remark_label)
        rules_layout.addLayout(remark_row)
        root.addWidget(self.rules_frame)

        main_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        left = QWidget(main_splitter)
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(6)

        compare_header = QHBoxLayout()
        compare_header.setSpacing(8)
        self.compare_title = QLabel("当前比对条目", left)
        self.compare_title.setProperty("role", "caption")
        compare_header.addWidget(self.compare_title, 1)
        self.return_button = QPushButton("回到当前条目", left)
        self.return_button.setProperty("variant", "secondary")
        self.return_button.setAutoDefault(False)
        self.return_button.setVisible(False)
        self.return_button.clicked.connect(self._return_to_current)
        compare_header.addWidget(self.return_button)
        left_layout.addLayout(compare_header)

        tables_splitter = QSplitter(Qt.Orientation.Horizontal, left)
        cloud_box = QWidget(tables_splitter)
        cloud_layout = QVBoxLayout(cloud_box)
        cloud_layout.setContentsMargins(0, 0, 0, 0)
        cloud_layout.setSpacing(4)
        self.cloud_title = QLabel("腾讯文档云端行（含回录映射）", cloud_box)
        self.cloud_title.setProperty("role", "caption")
        cloud_layout.addWidget(self.cloud_title)
        self.cloud_table = self._make_value_table(cloud_box)
        cloud_layout.addWidget(self.cloud_table, 1)

        local_box = QWidget(tables_splitter)
        local_layout = QVBoxLayout(local_box)
        local_layout.setContentsMargins(0, 0, 0, 0)
        local_layout.setSpacing(4)
        self.local_title = QLabel("本地已获取数据", local_box)
        self.local_title.setProperty("role", "caption")
        local_layout.addWidget(self.local_title)
        self.local_table = self._make_value_table(local_box, with_checkbox=True)
        self.local_table.itemChanged.connect(self._on_local_field_item_changed)
        local_layout.addWidget(self.local_table, 1)
        tables_splitter.addWidget(cloud_box)
        tables_splitter.addWidget(local_box)
        tables_splitter.setStretchFactor(0, 3)
        tables_splitter.setStretchFactor(1, 2)
        tables_splitter.setSizes([420, 300])
        left_layout.addWidget(tables_splitter, 3)

        self.diff_title = QLabel("差异与匹配写出", left)
        self.diff_title.setProperty("role", "caption")
        left_layout.addWidget(self.diff_title)
        self.diff_box = QPlainTextEdit(left)
        self.diff_box.setReadOnly(True)
        self.diff_box.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.diff_box.setMinimumHeight(150)
        diff_font = QFont("Microsoft YaHei")
        diff_font.setPixelSize(14)
        self.diff_box.setFont(diff_font)
        self.diff_box.setStyleSheet(
            "QPlainTextEdit { font-family: \"Microsoft YaHei\"; font-size: 14px; "
            "color: palette(text); background: palette(base); "
            "border: 1px solid palette(mid); padding: 7px; selection-background-color: palette(highlight); "
            "selection-color: palette(highlighted-text); }")
        left_layout.addWidget(self.diff_box, 2)

        right = QWidget(main_splitter)
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(4)
        self.entries_title = QLabel("待匹配条目（点击可查看比对）", right)
        self.entries_title.setProperty("role", "caption")
        right_layout.addWidget(self.entries_title)
        self.entry_model = _EntryTableModel(self, right)
        self.entries_table = QTableView(right)
        self.entries_table.setModel(self.entry_model)
        self.entries_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.entries_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self.entries_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.entries_table.setAlternatingRowColors(True)
        self.entries_table.verticalHeader().setVisible(False)
        self.entries_table.verticalHeader().setDefaultSectionSize(24)
        header = self.entries_table.horizontalHeader()
        for column in (0, 1, 2, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        header.setStretchLastSection(False)
        self.entries_table.clicked.connect(self._on_entry_clicked)
        self._entry_sorter = table_sort.install_callback(
            self.entries_table, self._on_entry_sort, skip_columns=(), tri_state=True)
        right_layout.addWidget(self.entries_table, 1)

        main_splitter.addWidget(left)
        main_splitter.addWidget(right)
        main_splitter.setStretchFactor(0, 3)
        main_splitter.setStretchFactor(1, 2)
        main_splitter.setSizes([820, 440])
        root.addWidget(main_splitter, 1)

        self.note_label = QLabel("正在读取腾讯文档云端最新记录与本地已获取数据，期间不写入任何文件。", self)
        self.note_label.setProperty("role", "caption")
        self.note_label.setWordWrap(True)
        root.addWidget(self.note_label)

        self.buttons = QDialogButtonBox(self)
        self.close_button = self.buttons.addButton("关闭", QDialogButtonBox.ButtonRole.ActionRole)
        self.close_button.setDefault(True)
        self.close_button.clicked.connect(self.reject)
        self.skip_button = self.buttons.addButton("跳过本条", QDialogButtonBox.ButtonRole.ActionRole)
        self.skip_button.setProperty("variant", "secondary")
        self.skip_button.setAutoDefault(False)
        self.skip_button.clicked.connect(self._skip_current)
        self.clear_cover_button = self.buttons.addButton(
            "清除已补图", QDialogButtonBox.ButtonRole.ActionRole)
        self.clear_cover_button.setProperty("variant", "secondary")
        self.clear_cover_button.setAutoDefault(False)
        self.clear_cover_button.setVisible(False)
        self.clear_cover_button.clicked.connect(self._clear_completed_covers)
        self.stop_button = QPushButton("停止", self)
        self.stop_button.setProperty("variant", "secondary")
        self.stop_button.setAutoDefault(False)
        self.stop_button.clicked.connect(self._request_stop)
        self.stop_button.hide()
        self.buttons.addButton(self.stop_button, QDialogButtonBox.ButtonRole.ActionRole)
        self.primary_button = self.buttons.addButton("确认回录本条", QDialogButtonBox.ButtonRole.ActionRole)
        self.primary_button.setProperty("variant", "primary")
        self.primary_button.setAutoDefault(False)
        self.primary_button.clicked.connect(self._start_apply)
        root.addWidget(self.buttons)

    def _make_value_table(self, parent, *, with_checkbox: bool = False) -> QTableWidget:
        columns = 3 if with_checkbox else 2
        table = QTableWidget(0, columns, parent)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        table.setTextElideMode(Qt.TextElideMode.ElideRight)
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        table.verticalHeader().setDefaultSectionSize(23)
        header = table.horizontalHeader()
        if with_checkbox:
            table.setHorizontalHeaderLabels(["", "字段", "值"])
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
            table.setColumnWidth(0, 30)
        else:
            table.setHorizontalHeaderLabels(["字段", "值"])
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        return table

    _LOCAL_FIELD_RULE_KEYS = {
        "标题": "title",
        "正文": "content",
        "作者": "author",
        "平台": "platform",
        "类型": "kind",
        "发布位置": "position",
        "发布时间": "published_at",
        "作品时长": "duration",
        "链接": "link",
        "动态链接(b站)": "dyn_link",
    }

    def _set_diff_text(self, text):
        self.diff_box.setPlainText(str(text or ""))
        try:
            cursor = QTextCursor(self.diff_box.document())
            cursor.select(QTextCursor.SelectionType.Document)
            block_format = QTextBlockFormat()
            block_format.setLineHeight(
                148, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
            cursor.mergeBlockFormat(block_format)
            cursor.clearSelection()
            self.diff_box.setTextCursor(cursor)
        except Exception:
            pass

    @staticmethod
    def _fill_value_table(table: QTableWidget, rows, tones=None,
                          rule: text_backfill.FieldRule | None = None):
        table.blockSignals(True)
        try:
            table.clearContents()
            table.setRowCount(len(rows))
            with_checkbox = table.columnCount() == 3
            for row, (field, value) in enumerate(rows):
                full = str(value)
                display = _one_line(full, limit=260)
                field_text = str(field)
                field_item = QTableWidgetItem(field_text)
                value_item = QTableWidgetItem(display)
                value_item.setToolTip(full)
                tone = tones.get(field_text) if tones else None
                if tone:
                    value_item.setForeground(QBrush(QColor(theme.color(tone))))
                if not with_checkbox:
                    table.setItem(row, 0, field_item)
                    table.setItem(row, 1, value_item)
                    continue
                check_item = QTableWidgetItem()
                canonical = TcdocBackfillDialog._LOCAL_FIELD_RULE_KEYS.get(field_text)
                if canonical is not None and rule is not None:
                    check_item.setFlags(
                        Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                        | Qt.ItemFlag.ItemIsUserCheckable)
                    check_item.setCheckState(
                        Qt.CheckState.Checked if rule.has(canonical)
                        else Qt.CheckState.Unchecked)
                    check_item.setToolTip(
                        f"单独调整当前条是否回填「{field_text}」，优先于顶部固定上传规则；"
                        "未勾选不写入该字段")
                else:
                    check_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                table.setItem(row, 0, check_item)
                table.setItem(row, 1, field_item)
                table.setItem(row, 2, value_item)
            if with_checkbox:
                table.setColumnWidth(0, 30)
                table.resizeColumnToContents(1)
            else:
                table.resizeColumnToContents(0)
        finally:
            table.blockSignals(False)

    # -------------------- Scanning --------------------

    @staticmethod
    def _direction_items(direction: str):
        if direction == "local_to_cloud":
            return [
                ("all", "全部"),
                ("time_fix", "时间修正"),
                ("title_fix", "标题修正"),
                ("content_fix", "正文修正"),
                ("author_fix", "作者修正"),
                ("platform_fix", "平台修正"),
                ("kind_fix", "类型修正"),
                ("position_fix", "位置修正"),
                ("duration_fix", "时长修正"),
                ("link_fix", "链接修正"),
                ("dyn_link_fix", "动态链接修正"),
                ("text_pending", "字段待回填"),
                ("has_local_files", "有本地图片文件"),
                ("cloud_missing_cover", "云端缺图"),
                ("cover_mismatch", "封面异常"),
                ("upload_pending", "待上云"),
                ("image_kind", "图文 / 动态"),
                ("no_local_files", "无本地图片文件"),
            ]
        return [
            ("all", "全部"),
            ("has_cloud_cover", "云端有封面图"),
            ("missing_cloud_cover", "云端缺封面图"),
            ("image_kind", "图文 / 动态"),
        ]

    def _populate_filter_combo(self, direction: str):
        self.filter_combo.blockSignals(True)
        self.filter_combo.clear()
        for key, label in self._direction_items(direction):
            self.filter_combo.addItem(label, key)
        self._image_filter = "all"
        self.filter_combo.setCurrentIndex(0)
        self.filter_combo.blockSignals(False)

    def _on_direction_changed(self):
        if self._mode in ("scanning", "running"):
            return
        direction = self.direction_combo.currentData() or "cloud_to_local"
        if direction == self._direction:
            return
        self._direction = direction
        self._start_scan()

    def _start_scan(self):
        if self._cover_active or self._cover_pending:
            self.note_label.setText("仍有并行任务执行中，请等待读回完成或先停止后再重新比对。")
            return
        self._mode = "scanning"
        sorter = getattr(self, "_entry_sorter", None)
        if sorter is not None:
            sorter.col = -1
            sorter.ascending = True
            self.entries_table.horizontalHeader().setSortIndicatorShown(False)
        self._plan = None
        self._platform_filter = None
        self._queue = []
        self._index = 0
        self._current_candidate = None
        self._view_candidate = None
        self._entry_candidates = []
        self._visible_index.clear()
        self._processed.clear()
        self._result_status.clear()
        self._upload_results.clear()
        self._upload_cloud_counts.clear()
        self._completed_cover_keys.clear()
        self._cleared_cover_keys.clear()
        self._upload_outcome = None
        self._action_kind = ""
        self._action_candidate = None
        self._action_progress = None
        self._action_cover_mode = "append"
        self._action_row_kind = "cover"
        self._action_rule = None
        self._action_manual_remark = ""
        self._confirm_cover_key = None
        self._confirm_cover_mode = ""
        self._confirm_action_kind = ""
        self._confirm_rule_sig = ()
        self._default_rule = text_backfill.DEFAULT_RULE
        self._row_rules.clear()
        self._checked_keys.clear()
        self._manual_remarks.clear()
        self._rule_editor_candidate = None
        self._rule_editor_time_mode = text_backfill.DEFAULT_RULE.time_mode
        self._rule_editor_loading = True
        try:
            for canonical, check in self.rule_checks.items():
                check.setChecked(True)
            self.manual_remark_edit.clear()
        finally:
            self._rule_editor_loading = False
        self._update_rule_controls()
        self._queue_mode = False
        self._cover_active.clear()
        self._cover_pending.clear()
        self._cover_mode_value = "append"
        self._update_cover_mode_button()
        self._update_queue_mode_button()
        self._completed = 0
        self._skipped_existing = 0
        self._manual_skipped = 0
        self._files_written = 0
        self._emitted = False
        self._cancel = Event()
        self.platform_combo.blockSignals(True)
        self.platform_combo.clear()
        self.platform_combo.blockSignals(False)
        self.filter_info_label.clear()
        self.entry_model.reload([])
        self._populate_filter_combo(self._direction)
        upload_mode = self._direction == "local_to_cloud"
        self.cover_mode_label.setVisible(upload_mode)
        self.cover_mode_button.setVisible(upload_mode)
        self.queue_mode_button.setVisible(upload_mode)
        self.local_table.setColumnHidden(0, not upload_mode)
        self.rules_frame.setVisible(upload_mode)
        self.setWindowTitle("腾讯文档比对（本地匹云端 · 单条核验写入）" if upload_mode
                            else "腾讯文档回录（云端匹本地 · 逐条确认）")
        self.read_only_label.setText(
            "云端实时读取 · 实时核验后单条写入并读回" if upload_mode
            else "云端实时读取 · 写入仅限本地导出目录 · 逐条读回校验")
        self.platform_label.setText("比对平台" if upload_mode else "回录平台")
        self.cloud_title.setText("腾讯文档云端行（已有记录）" if upload_mode
                                 else "腾讯文档云端行（含回录映射）")
        self.local_title.setText("本地已获取数据（上云来源）" if upload_mode
                                 else "本地已获取数据")
        self.diff_title.setText("差异与处理建议（逐条确认写入）" if upload_mode
                                else "差异与匹配写出")
        self.compare_title.setText("当前比对条目")
        self.cloud_table.setRowCount(0)
        self.local_table.setRowCount(0)
        self.diff_box.clear()
        self.return_button.setVisible(False)
        self.summary_label.setText("正在比对本地与腾讯文档…")
        self.note_label.setText("正在读取腾讯文档云端最新记录与本地已获取数据，期间不写入任何文件。")
        self._sync_controls()
        if upload_mode:
            loader = self._reverse_plan_loader
        else:
            loader = self._plan_loader
        if loader is None:
            self._scan_done(None, "上云比对加载器不可用，请重试")
            return
        try:
            task = run_bg(lambda: loader(cancel=self._cancel.is_set),
                          self._scan_done, owner=self)
        except Exception:
            task = None
        if task is None:
            self._scan_done(None, "回录比对任务未启动，请重试")

    def _scan_done(self, plan, err):
        if self._closed:
            return
        if self._cancel.is_set():
            self._plan = None
            self._mode = "idle"
            if self._direction == "local_to_cloud":
                self.summary_label.setText("已取消比对，未进入上云候选。")
                self.note_label.setText("需要比对时请重新选择方向或关闭窗口后重新打开。")
            else:
                self.summary_label.setText("已取消比对，未回录任何条目。")
                self.note_label.setText("需要回录时请关闭窗口后重新打开。")
            self._sync_controls()
            return
        if err or plan is None:
            self._mode = "failed"
            reason = self._error_text(err)
            self.summary_label.setText("读取失败：" + reason + "。")
            if "目录" in reason or "写入" in reason:
                self.note_label.setText("请检查软件导出目录是否可写后重试。")
            elif "已获取数据" in reason:
                self.note_label.setText("请检查软件导出目录中的已获取数据后重试。")
            else:
                self.note_label.setText("请检查腾讯文档官方授权与网络连接后重试；仍失败可重新打开或切换方向。")
            self._set_diff_text("未能读取可回录条目。")
            self._sync_controls()
            return
        if self._direction == "local_to_cloud":
            if not isinstance(plan, upload_plan.LocalUploadPlan):
                self._mode = "failed"
                self.summary_label.setText("读取失败：上云比对结果格式异常。")
                self.note_label.setText("请重新打开窗口或切换方向后重试。")
                self._sync_controls()
                return
            self._scan_done_upload(plan)
            return
        if not isinstance(plan, backfill.BackfillPlan):
            self._mode = "failed"
            self.summary_label.setText("读取失败：回录计划格式异常。")
            self.note_label.setText("请重新打开窗口后重试。")
            self._sync_controls()
            return

        self._plan = plan
        self._mode = "ready"
        snapshot = plan.snapshot_time or "时间未知"
        self.summary_label.setText(
            f"云端实时读取：{snapshot}；{backfill.format_summary(plan)}")
        self.platform_combo.blockSignals(True)
        self.platform_combo.clear()
        self.platform_combo.addItem(self._all_platform_text(plan), None)
        for summary in plan.summaries:
            self.platform_combo.addItem(self._platform_text(summary), summary.platform)
            if summary.fingerprint_importable > 0:
                tooltip = (
                    f"其中 {_format_count(summary.fingerprint_importable)} 条没有作品链接和作品 ID，"
                    "按内容指纹逐条确认回录，标记无原始链接，不伪造平台 ID 或链接")
                self.platform_combo.setItemData(
                    self.platform_combo.count() - 1, tooltip, Qt.ItemDataRole.ToolTipRole)
        self.platform_combo.setCurrentIndex(0)
        self.platform_combo.setToolTip(self.platform_combo.currentText())
        self.platform_combo.blockSignals(False)

        base_note = ("逐条点击「确认回录本条」：每条先复核本地、单条写入并读回校验，"
                     "通过后才能确认下一条；只写入软件导出目录下「已获取数据」对应平台文件夹，"
                     "不覆盖已有文件，不修改腾讯文档。")
        self._base_note = base_note
        fingerprint_parts = [
            f"{summary.label} {_format_count(summary.fingerprint_importable)} 条"
            for summary in plan.summaries if summary.fingerprint_importable > 0
        ]
        if fingerprint_parts:
            self.note_label.setText(
                "无作品链接和作品 ID 的条目按内容指纹回录，标记无原始链接，"
                "不伪造平台 ID 或链接（" + "、".join(fingerprint_parts) + "）。"
                + base_note)
        else:
            self.note_label.setText(base_note)
        if plan.total_importable == 0:
            if plan.total_no_identity > 0:
                self.note_label.setText(
                    f"没有可回录条目：{_format_count(plan.total_no_identity)} 条缺少作品链接或作品 ID，"
                    "且无法生成内容指纹。")
            else:
                self.note_label.setText("没有可回录条目：云端条目都已在本地或属于重复行。")
        if self._notice:
            self.note_label.setText(self._notice + " " + self.note_label.text())
        self._platform_filter = None
        self._image_filter = "all"
        self._reset_queue()
        self._sync_controls()

    def _scan_done_upload(self, plan):
        self._plan = plan
        self._mode = "ready"
        snapshot = plan.snapshot_time or "时间未知"
        self.summary_label.setText(
            f"云端实时读取：{snapshot}；{upload_plan.format_summary(plan)}")
        self.platform_combo.blockSignals(True)
        self.platform_combo.clear()
        self.platform_combo.addItem(self._all_platform_text_upload(plan), None)
        self.platform_combo.setItemData(
            0, upload_plan.format_summary(plan), Qt.ItemDataRole.ToolTipRole)
        for summary in plan.summaries:
            self.platform_combo.addItem(self._platform_text_upload(summary), summary.platform)
            tooltip = (
                f"本地 {_format_count(summary.local_total)} 条；匹配云端 {_format_count(summary.matched_cloud)} 条"
                f"（图片已齐 {_format_count(summary.completed)}，云端缺图可补 {_format_count(summary.missing_cover)}"
                f"，缺图且本地无图 {_format_count(summary.missing_cover_no_local_image)}"
                f"封面异常 {_format_count(getattr(summary, 'cover_mismatch', 0))}"
                f"，字段待回填 {_format_count(getattr(summary, 'text_backfill', 0))}）；"
                f"待上云 {_format_count(summary.uploadable)} 条。"
                f"有本地图片文件：待上云 {_format_count(summary.uploadable_with_files)} 条、"
                f"云端缺图 {_format_count(summary.missing_cover_with_files)} 条")
            self.platform_combo.setItemData(
                self.platform_combo.count() - 1, tooltip, Qt.ItemDataRole.ToolTipRole)
        self.platform_combo.setCurrentIndex(0)
        self.platform_combo.setToolTip(self.platform_combo.currentText())
        self.platform_combo.blockSignals(False)

        mismatch_total = int(getattr(plan, "total_cover_mismatch", 0) or 0)
        text_total = int(getattr(plan, "total_text_backfill", 0) or 0)
        if plan.total_candidates == 0 and not text_total:
            note = "没有待处理的上云候选：本地条目均已在云端且图片数量与标题日期正常，或没有可匹配的本地图片。"
        else:
            mismatch_note = (
                f"「封面异常」为云端图片张数已齐、但图片标题显示混入其它日期/作品旧图的记录"
                f"（共 {_format_count(mismatch_total)} 条），默认按追加方式会被拦下，"
                "需将「补图方式」切换为覆盖修复；单条覆盖会替换该行「封面图」为本地全部图片并读回。"
                if mismatch_total else "")
            text_note = (
                f"「字段待回填」为云端已有唯一行、按上传动态/校对层统一归一的字段与本地存在选中规则差异的记录"
                f"（共 {_format_count(text_total)} 条，可按上方勾选字段与「发布时间」模式动态筛选）。"
                if text_total else "")
            note = (
                "本地匹云端：右侧只列「待上云（本地有、云端无）」「云端缺图（已有云端行，"
                "但云端图片张数少于本地）」"
                + ("与「封面异常（云端混入旧图）」" if mismatch_total else "")
                + ("与「字段待回填」" if text_total else "") + "。"
                "点击条目查看左右一一对应差异后，可用底部按钮单条操作：待上云新增整条（先实时核验并在确认窗可补改可写字段），"
                "已有行按勾选字段回填标题、正文、作者、平台、类型、发布位置、发布时间、作品时长、作品链接、动态链接(b站)"
                "（统一按上传动态/校对层归一值；顶部复选框为固定上传规则，"
                "本地表字段前复选框为当前条单独调整，单独调整优先），"
                "图片可按「补图方式」追加缺少图片（保留云端已有）或覆盖为本地全部图片；"
                "改写已有行会保留云端原备注并自动追加「自动推送程序更改YYYY-MM-DD HH:mm:ss」（北京时间）；"
                "不批量写入，不修改本地已获取数据。" + text_note + mismatch_note)
        if self._notice:
            note = self._notice + " " + note
        self._base_note = note
        self.note_label.setText(note)
        self._platform_filter = None
        self._image_filter = "all"
        self._refresh_visible_entries()
        if self._entry_candidates:
            self._current_candidate = None
            self._view_candidate = self._entry_candidates[0]
            self.entries_table.selectRow(0)
            self._render_candidate(self._view_candidate)
        else:
            self._view_candidate = None
            self._render_candidate(None)
            self._set_diff_text("当前筛选没有待处理条目。")
        self._sync_controls()

    def _candidate_basis_label(self, candidate) -> str:
        return _candidate_match_label(candidate)

    def _effective_cloud_count(self, candidate) -> int:
        key = self._upload_key(candidate)
        if key in self._upload_cloud_counts:
            return max(0, int(self._upload_cloud_counts[key]))
        return max(0, int(candidate.cloud_image_count or 0))

    def _upload_image_cell(self, candidate) -> str:
        local = len(candidate.local_image_files)
        if candidate.cloud_row is not None:
            cloud = self._effective_cloud_count(candidate)
            if candidate.local_image_files:
                return f"本地 {local} 张 / 云端 {cloud} 张"
            if candidate.local_cover_url:
                return f"仅封面链接 / 云端 {cloud} 张"
            if candidate.local_image_url_count:
                return f"仅图片链接 {candidate.local_image_url_count} 个 / 云端 {cloud} 张"
            return f"无本地图片 / 云端 {cloud} 张"
        if candidate.local_image_files:
            return f"本地 {local} 张 / 云端无对应行"
        if candidate.local_cover_url:
            return "仅封面链接"
        if candidate.local_image_url_count:
            return f"仅图片链接 {candidate.local_image_url_count} 个"
        return "无本地图片"

    def _all_platform_text(self, plan) -> str:
        extra = (f"，内容指纹 {_format_count(plan.total_fingerprint_importable)}"
                 if plan.total_fingerprint_importable else "")
        return f"全部平台 — 可回录 {_format_count(plan.total_importable)} 条{extra}"

    def _platform_text(self, summary) -> str:
        extra = (f"，内容指纹 {_format_count(summary.fingerprint_importable)}"
                 if summary.fingerprint_importable > 0 else "")
        detail = (f"可回录 {_format_count(summary.importable)} 条 "
                  f"（已有 {_format_count(summary.local_existing)}"
                  f"{extra}，缺身份 {_format_count(summary.no_identity)}，"
                  f"重复 {_format_count(summary.duplicate_rows)}）")
        return f"{summary.label} — {detail}"

    def _all_platform_text_upload(self, plan) -> str:
        mismatch = int(getattr(plan, "total_cover_mismatch", 0) or 0)
        text_total = int(getattr(plan, "total_text_backfill", 0) or 0)
        pending_total = int(plan.total_candidates) + text_total
        return (
            f"全部平台 — 待处理 {_format_count(pending_total)} 条"
            f"（待上云 {_format_count(plan.total_uploadable)}，"
            f"云端缺图 {_format_count(plan.total_missing_cover)}"
            + (f"，封面异常 {_format_count(mismatch)}" if mismatch else "")
            + (f"，字段待回填 {_format_count(text_total)}" if text_total else "")
            + f"；本地 {_format_count(plan.total_local)} 条）")

    def _platform_text_upload(self, summary) -> str:
        mismatch = int(getattr(summary, "cover_mismatch", 0) or 0)
        text_total = int(getattr(summary, "text_backfill", 0) or 0)
        pending_total = summary.uploadable + summary.missing_cover + mismatch + text_total
        return (
            f"{summary.label} — 待处理 {_format_count(pending_total)} 条"
            f"（待上云 {_format_count(summary.uploadable)}，"
            f"云端缺图 {_format_count(summary.missing_cover)}"
            + (f"，封面异常 {_format_count(mismatch)}" if mismatch else "")
            + (f"，字段待回填 {_format_count(text_total)}" if text_total else "")
            + f"；本地 {_format_count(summary.local_total)} 条）")

    # -------------------- Comparison rendering --------------------

    def _cloud_rows(self, candidate, plan) -> list:
        rows = []
        for key, value in candidate.raw_row.items():
            text = _one_line(value, limit=200)
            if text != "（空）":
                rows.append((str(key), text))
        rows.extend([
            ("本地ID（回录映射）", candidate.video_id),
            ("类型（回录映射）", _KIND_LABELS.get(candidate.kind, candidate.kind)),
            ("匹配方式", _candidate_match_label(candidate)),
            ("身份键", "、".join(candidate.identity_keys)),
            ("写入链接", candidate.page_url if not candidate.content_fingerprint
             else "（留空，不伪造）"),
            ("原始URL", candidate.page_url if not candidate.content_fingerprint
             else "（留空）"),
            ("云端实时读取", plan.snapshot_time or "未知"),
        ])
        return rows

    def _local_rows(self, candidate) -> list:
        folder = backfill.PLATFORM_FOLDERS.get(candidate.platform, candidate.platform)
        rows = [
            ("本地状态", "未找到对应记录（待回录整条新增）"),
            ("匹配方式", _candidate_match_label(candidate)),
        ]
        if candidate.content_fingerprint:
            rows.extend([
                ("检索范围", "本地标题 / 正文 + 日期 ±1 天（已核对，未命中）"),
                ("内容指纹", candidate.video_id),
                ("身份键", "、".join(candidate.identity_keys)),
            ])
        else:
            rows.extend([
                ("未命中身份键", "、".join(candidate.identity_keys)),
                ("检索范围", "本地平台身份键：作品链接 / 作品ID / 动态链接（已核对，未命中）"),
            ])
        rows.append(("预计写入", f"已获取数据/{folder}/ 新增 JSON + XLSX + Markdown"))
        for field in ("平台", "类型", "视频ID", "标题", "正文", "作者",
                      "发布时间", "链接", "原始URL"):
            rows.append((field, "（本地无）"))
        return rows

    def _difference_text(self, candidate) -> str:
        plan = self._plan
        label = backfill.PLATFORM_LABELS.get(candidate.platform, candidate.platform)
        raw = candidate.raw_row
        lines = [
            f"【条目】第 {candidate.row_no} 行 · 记录 {candidate.record_id} · "
            f"{label} · {candidate.publish_date} · {_one_line(candidate.title, 60)}",
            f"【结论】本地未找到对应记录 → 可逐条确认回录新增整条"
            f"（匹配方式：{_candidate_match_label(candidate)}）",
            "【差异】云端有值 / 本地无值（需新增）：",
        ]
        content = _one_line(raw.get("作品内容"), limit=160)
        fields = [
            ("平台", candidate.platform),
            ("类型", _KIND_LABELS.get(candidate.kind, candidate.kind)),
            ("视频ID", candidate.video_id),
            ("标题", _one_line(candidate.title, 120)),
            ("正文", content if content != "（空）" else _one_line(candidate.title, 120)),
        ]
        author = _cell_text(raw.get("发布账号")).strip()
        if author:
            fields.append(("作者", author))
        duration = _cell_text(raw.get("作品时长")).strip()
        if duration:
            fields.append(("时长", duration))
        cover = _cell_text(raw.get("封面图")).strip()
        if cover:
            fields.append(("封面图", cover))
        if candidate.content_fingerprint:
            fields.extend([("链接", "（留空，不伪造）"), ("原始URL", "（留空）")])
        else:
            fields.extend([("链接", candidate.page_url), ("原始URL", candidate.page_url)])
        fields.append(("发布时间", candidate.publish_date))
        for name, value in fields:
            lines.append(f"  + {name}：云端「{value}」 / 本地「无」")
        known = {"作品标题", "发布时间", "发布平台", "作品内容", "作品链接",
                 "动态链接(b站)", "作品ID", "发布账号", "作品时长", "封面图"}
        for key, value in raw.items():
            if key in known:
                continue
            text = _one_line(value, limit=160)
            if text != "（空）":
                lines.append(f"  + 云端字段「{key}」：云端「{text}」 / 本地「无」")
        identity_keys = "、".join(candidate.identity_keys)
        if candidate.content_fingerprint:
            lines.append(
                "【身份】云端没有作品链接和作品 ID；按 平台+发布日期+账号+规范化文本 "
                "生成内容指纹，不伪造平台 ID 或链接。")
            lines.append(f"【身份键】{identity_keys}")
            lines.append("【限制】回录后链接 / 原始URL留空；不能打开原帖，不能继续抓取媒体或评论。")
        else:
            lines.append(f"【身份】按稳定身份回录；本地未命中身份键：{identity_keys}")
        lines.append(
            f"【云端实时读取】{plan.snapshot_time or '时间未知'}；写入后按实际文件读回逐字段校验，"
            "通过后才进入下一条。")
        return "\n".join(lines)

    def _filter_label(self) -> str:
        return str(self.filter_combo.currentText() or "全部")

    def _cloud_candidate_visible(self, candidate) -> bool:
        key = self._image_filter
        raw = candidate.raw_row
        has_cover = bool(_cell_text(raw.get("封面图")).strip())
        if key == "has_cloud_cover":
            return has_cover
        if key == "missing_cloud_cover":
            return not has_cover
        if key == "image_kind":
            return candidate.kind in ("image", "dynamic")
        return True

    def _effective_rule(self, candidate) -> text_backfill.FieldRule:
        key = self._upload_key(candidate)
        return self._row_rules.get(key, self._default_rule)

    def _effective_text_changes(self, candidate, rule=None) -> list[dict]:
        rule = rule or self._effective_rule(candidate)
        try:
            return text_backfill.actionable_changes(candidate, rule)
        except Exception:
            return []

    def _field_fix_visible(self, candidate, canonical: str) -> bool:
        """按校对层统一归一值与当前时间模式判断是否属于该类修正（只读筛选）。"""
        if candidate.cloud_row is None or not isinstance(candidate.cloud_row, dict):
            return False
        rule = self._effective_rule(candidate)
        time_mode = rule.time_mode if canonical == "published_at" else "exact"
        local_text = text_backfill.local_field_value(candidate, canonical)
        cloud_text = text_backfill.cloud_field_value(candidate, canonical)
        try:
            result = text_backfill.compare_field(
                canonical, local_text, cloud_text, time_mode)
        except Exception:
            return False
        return result.get("tone") in ("warning", "danger")

    def _candidate_filter_visible(self, candidate, filter_key: str,
                                  platform: str | None) -> bool:
        if platform is not None and candidate.platform != platform:
            return False
        key = self._upload_key(candidate)
        if key in self._cleared_cover_keys:
            return False
        fix_fields = {
            "time_fix": "published_at",
            "title_fix": "title",
            "content_fix": "content",
            "author_fix": "author",
            "platform_fix": "platform",
            "kind_fix": "kind",
            "position_fix": "position",
            "duration_fix": "duration",
            "link_fix": "link",
            "dyn_link_fix": "dyn_link",
        }
        if filter_key in fix_fields:
            return self._field_fix_visible(candidate, fix_fields[filter_key])
        is_text_only = candidate.status == upload_plan.STATUS_TEXT_BACKFILL
        has_result = key in self._upload_results
        manual = str(self._manual_remarks.get(key) or "").strip()
        if filter_key == "text_pending":
            return (bool(self._effective_text_changes(candidate)) or bool(manual)) and not has_result
        if is_text_only:
            if filter_key == "all":
                return True
            if filter_key == "has_local_files":
                return candidate.has_local_image_files
            if filter_key == "no_local_files":
                return not candidate.has_local_image_files
            if filter_key == "image_kind":
                return candidate.kind in ("image", "dynamic")
            return False
        if filter_key == "all":
            return True
        if filter_key == "has_local_files":
            return candidate.has_local_image_files
        if filter_key == "no_local_files":
            return not candidate.has_local_image_files
        if filter_key == "cloud_missing_cover":
            return candidate.status == upload_plan.STATUS_MISSING_COVER
        if filter_key == "cover_mismatch":
            return candidate.status == upload_plan.STATUS_COVER_MISMATCH
        if filter_key == "upload_pending":
            return candidate.status == upload_plan.STATUS_UPLOAD
        if filter_key == "image_kind":
            return candidate.kind in ("image", "dynamic")
        return True

    def _all_upload_candidates(self) -> list:
        if not isinstance(self._plan, upload_plan.LocalUploadPlan):
            return []
        return list(self._plan.candidates) + list(self._plan.text_candidates)

    def _refresh_visible_entries(self):
        """右侧只展示当前所选平台/筛选内的候选；全部平台时展示全部。"""
        if isinstance(self._plan, upload_plan.LocalUploadPlan):
            visible = [
                candidate
                for candidate in self._all_upload_candidates()
                if self._candidate_filter_visible(
                    candidate, self._image_filter, self._platform_filter)
            ]
            if self._cleared_cover_keys:
                visible = [candidate for candidate in visible
                           if self._upload_key(candidate) not in self._cleared_cover_keys]
        elif isinstance(self._plan, backfill.BackfillPlan):
            visible = [candidate for candidate in self._plan.candidates
                       if (self._platform_filter is None
                           or candidate.platform == self._platform_filter)
                       and self._cloud_candidate_visible(candidate)]
        else:
            visible = []
        sorter = getattr(self, "_entry_sorter", None)
        if sorter is not None and sorter.col >= 0:
            visible = table_sort.sort_records(
                visible, lambda item: self._entry_sort_key(item, sorter.col),
                sorter.ascending)
        upload_mode = isinstance(self._plan, upload_plan.LocalUploadPlan)
        self._entry_candidates = visible
        self._visible_index = {id(candidate): index
                               for index, candidate in enumerate(visible)}
        self.entry_model.reload(visible, upload_mode=upload_mode)
        if not isinstance(self._plan, (backfill.BackfillPlan, upload_plan.LocalUploadPlan)):
            self.entries_title.setText("待匹配条目（点击可查看比对）")
            return
        if self._platform_filter is None:
            scope = "全部平台"
        else:
            scope = backfill.PLATFORM_LABELS.get(self._platform_filter, self._platform_filter)
        filter_note = (f" · 筛选：{self._filter_label()}"
                       if self._image_filter != "all" else "")
        title_prefix = "待处理条目" if upload_mode else "待匹配条目"
        tail = f"{filter_note} — 点击可查看比对" if filter_note else "— 点击可查看比对"
        self.entries_title.setText(
            f"{title_prefix} · {scope}（{len(visible)} 条）{tail}")

    def _render_candidate(self, candidate):
        if isinstance(candidate, upload_plan.LocalUploadCandidate):
            self._render_upload_candidate(candidate)
            return
        if candidate is None:
            self.compare_title.setText("当前比对条目")
            self.cloud_table.setRowCount(0)
            self.local_table.setRowCount(0)
            self._set_diff_text("没有可回录条目。")
            self.return_button.setVisible(False)
            return
        plan = self._plan
        order = self._visible_index.get(id(candidate), 0) + 1
        total = len(self._entry_candidates)
        label = backfill.PLATFORM_LABELS.get(candidate.platform, candidate.platform)
        short_title = _one_line(candidate.title, 28)
        status = self._display_status(candidate)
        if self._platform_filter is None:
            where = f"第 {order} / {total} 条 · {label} · {short_title}"
        else:
            where = f"{label} 第 {order} / {total} 条 · {short_title}"
        if candidate is self._current_candidate:
            heading = f"比对：{where}（当前待确认）"
        else:
            heading = f"查看：{where}（{status}；不对其操作）"
        self.compare_title.setText(heading)
        self._fill_value_table(self.cloud_table, self._cloud_rows(candidate, plan))
        self._fill_value_table(self.local_table, self._local_rows(candidate))
        self._set_diff_text(self._difference_text(candidate))
        self.return_button.setVisible(
            candidate is not self._current_candidate and self._current_candidate is not None)

    def _render_upload_candidate(self, candidate):
        if candidate is None:
            self.compare_title.setText("当前比对条目")
            self.cloud_table.setRowCount(0)
            self.local_table.setRowCount(0)
            self._set_diff_text("没有待处理的上云条目。")
            self.return_button.setVisible(False)
            self._rule_editor_candidate = None
            self._update_rule_controls()
            return
        self._load_rule_editor_for(candidate)
        plan = self._plan
        order = self._visible_index.get(id(candidate), 0) + 1
        total = len(self._entry_candidates)
        label = backfill.PLATFORM_LABELS.get(candidate.platform, candidate.platform)
        short_title = _one_line(candidate.title, 28)
        status = self._display_status(candidate)
        result = self._upload_results.get(self._upload_key(candidate))
        if result is not None:
            heading_tail = "已完成并读回"
        elif self._mode == "running" and candidate is self._action_candidate:
            heading_tail = "处理中"
        else:
            queue_task = self._cover_task_for_key(self._upload_key(candidate))
            if queue_task is not None:
                heading_tail = ("处理中（并行）" if queue_task.key in self._cover_active
                                else "排队中（等待并行空位）")
            else:
                heading_tail = "逐条确认后写入腾讯文档"
        if self._platform_filter is None:
            where = f"第 {order} / {total} 条 · {label} · {short_title}"
        else:
            where = f"{label} 第 {order} / {total} 条 · {short_title}"
        self.compare_title.setText(f"查看：{where}（{status}；{heading_tail}）")
        tones = self._comparison_tones_upload(candidate)
        cloud_rows, local_rows = self._aligned_upload_rows(candidate, plan)
        self._fill_value_table(self.cloud_table, cloud_rows, tones)
        self._fill_value_table(
            self.local_table, local_rows, tones,
            rule=self._effective_rule(candidate))
        self._set_diff_text(self._difference_text_upload(candidate))
        self.return_button.setVisible(False)

    _UPLOAD_ROW_SLOTS = (
        (("云端状态", "本地状态"), "state", ("云端状态", "本地状态")),
        (("检索平台", "发布平台", "平台"), "platform", ("发布平台", "平台")),
        (("检索方式",), "search", ("检索平台", "检索方式")),
        (("云端命中方式", "匹配方式"), "match", ("匹配方式", "匹配方式")),
        (("匹配到的云端行数",), "match_count", ("匹配到的云端行数", "匹配到的云端行数")),
        (("云端行号",), "cloud_row", ("云端行号", "云端行号")),
        (("云端记录ID",), "record_id", ("云端记录ID", "云端记录ID")),
        (("作品标题", "标题"), "title", ("作品标题", "标题")),
        (("作品内容", "正文"), "content", ("作品内容", "正文")),
        (("发布账号", "作者"), "author", ("发布账号", "作者")),
        (("发布时间",), "pubtime", ("发布时间", "发布时间")),
        (("动态类型", "类型"), "kind", ("动态类型", "类型")),
        (("发布位置", "位置"), "position", ("发布位置", "发布位置")),
        (("作品时长", "时长"), "duration", ("作品时长", "作品时长")),
        (("作品ID", "视频ID"), "id", ("作品ID", "视频ID")),
        (("作品链接", "链接"), "link", ("作品链接", "链接")),
        (("动态链接(b站)", "动态链接"), "dyn_link", ("动态链接(b站)", "动态链接(b站)")),
        (("原始URL",), "orig_url", ("原始URL", "原始URL")),
        (("封面图", "本地图片文件"), "cover", ("封面图", "本地图片文件")),
        (("本地图片数量", "图片链接数"), "local_count", ("本地图片数量", "本地图片数量")),
        (("云端图片数量", "封面URL"), "cloud_count", ("云端图片数量", "云端图片数量")),
        (("图片数量比对",), "image_compare", ("图片数量比对", "图片数量比对")),
        (("图片链接数",), "image_url_count", ("图片链接数", "图片链接数")),
        (("本地封面URL", "封面URL"), "cover_url", ("本地封面URL", "本地封面URL")),
        (("封面异常图片",), "image_mismatch", ("封面异常图片", "封面异常图片")),
        (("本地文件",), "local_file", ("本地文件", "本地文件")),
        (("身份键",), "identity", ("身份键", "身份键")),
        (("本次结果",), "result", ("本次结果", "本次结果")),
        (("云端实时读取",), "snapshot", ("云端实时读取", "云端实时读取")),
    )

    def _align_upload_rows(self, cloud_rows: list, local_rows: list) -> tuple[list, list]:
        """把左右两表按统一字段槽位重排，缺侧补占位，保证行号一一对应。"""
        cloud_rest = list(cloud_rows)
        local_rest = list(local_rows)

        def take(rows, names):
            for index, (name, value) in enumerate(rows):
                if str(name) in names:
                    return rows.pop(index)
            return None

        aligned_cloud, aligned_local = [], []
        for cloud_names, _slot, _fallback in self._UPLOAD_ROW_SLOTS:
            # 同一槽位在两侧分别取各自原始行，保留左右各自字段名。
            c_names = {
                "state": ("云端状态",), "platform": ("检索平台", "发布平台", "平台"),
                "search": ("检索方式",), "match": ("云端命中方式",),
                "match_count": ("匹配到的云端行数",), "cloud_row": ("云端行号",),
                "record_id": ("云端记录ID",), "title": ("作品标题",),
                "content": ("作品内容",), "author": ("发布账号",),
                "pubtime": ("发布时间",), "kind": ("动态类型", "类型"),
                "position": ("发布位置",), "duration": ("作品时长",),
                "id": ("作品ID",), "link": ("作品链接",),
                "dyn_link": ("动态链接(b站)",),
                "orig_url": ("原始URL",), "cover": ("封面图",),
                "local_count": ("本地图片数量",), "cloud_count": ("云端图片数量",),
                "image_compare": ("图片数量比对",), "image_url_count": (),
                "cover_url": (),
                "image_mismatch": ("封面异常图片",), "local_file": ("本地文件",),
                "identity": ("身份键",), "result": ("本次结果",),
                "snapshot": ("云端实时读取",),
            }[_slot]
            l_names = {
                "state": ("本地状态",), "platform": ("平台",),
                "search": (), "match": ("匹配方式",), "match_count": (),
                "cloud_row": (), "record_id": (), "title": ("标题",),
                "content": ("正文",), "author": ("作者",), "pubtime": ("发布时间",),
                "kind": ("类型",), "position": ("发布位置",),
                "duration": ("作品时长",), "id": ("视频ID",), "link": ("链接",),
                "dyn_link": ("动态链接(b站)",),
                "orig_url": ("原始URL",), "cover": ("本地图片文件",),
                "local_count": ("本地图片数量",), "cloud_count": (),
                "image_compare": (), "image_url_count": ("图片链接数",),
                "cover_url": ("封面URL",), "image_mismatch": (),
                "local_file": ("本地文件",),
                "identity": ("身份键",), "result": (), "snapshot": (),
            }[_slot]
            cloud_item = take(cloud_rest, c_names)
            local_item = take(local_rest, l_names)
            fallback_cloud, fallback_local = {
                "state": ("云端状态", "本地状态"),
                "platform": ("发布平台", "平台"),
                "search": ("检索方式", "检索方式"),
                "match": ("匹配方式", "匹配方式"),
                "match_count": ("匹配到的云端行数", "匹配到的云端行数"),
                "cloud_row": ("云端行号", "云端行号"),
                "record_id": ("云端记录ID", "云端记录ID"),
                "title": ("作品标题", "标题"),
                "content": ("作品内容", "正文"),
                "author": ("发布账号", "作者"),
                "pubtime": ("发布时间", "发布时间"),
                "kind": ("动态类型", "类型"),
                "position": ("发布位置", "发布位置"),
                "duration": ("作品时长", "作品时长"),
                "id": ("作品ID", "视频ID"),
                "link": ("作品链接", "链接"),
                "dyn_link": ("动态链接(b站)", "动态链接(b站)"),
                "orig_url": ("原始URL", "原始URL"),
                "cover": ("封面图", "本地图片文件"),
                "local_count": ("本地图片数量", "本地图片数量"),
                "cloud_count": ("云端图片数量", "云端图片数量"),
                "image_compare": ("图片数量比对", "图片数量比对"),
                "image_url_count": ("图片链接数", "图片链接数"),
                "cover_url": ("本地封面URL", "本地封面URL"),
                "image_mismatch": ("封面异常图片", "封面异常图片"),
                "local_file": ("本地文件", "本地文件"),
                "identity": ("身份键", "身份键"),
                "result": ("本次结果", "本次结果"),
                "snapshot": ("云端实时读取", "云端实时读取"),
            }[_slot]
            if cloud_item is not None:
                aligned_cloud.append(cloud_item)
            elif local_item is not None:
                aligned_cloud.append((fallback_cloud, "—（云端无此字段）"))
            if local_item is not None:
                aligned_local.append(local_item)
            elif cloud_item is not None:
                aligned_local.append((fallback_local, "—（本地无此字段）"))
        # 未归入主槽位的额外字段继续按位置左右配对，保证总行数相同。
        while cloud_rest or local_rest:
            cloud_item = cloud_rest.pop(0) if cloud_rest else ("—", "—（云端无此字段）")
            local_item = local_rest.pop(0) if local_rest else ("—", "—（本地无此字段）")
            aligned_cloud.append(cloud_item)
            aligned_local.append(local_item)
        return aligned_cloud, aligned_local

    def _aligned_upload_rows(self, candidate, plan) -> tuple[list, list]:
        return self._align_upload_rows(
            self._cloud_rows_upload_raw(candidate, plan),
            self._local_rows_upload_raw(candidate))

    def _cloud_rows_upload(self, candidate, plan) -> list:
        return self._aligned_upload_rows(candidate, plan)[0]

    def _local_rows_upload(self, candidate) -> list:
        return self._aligned_upload_rows(candidate, self._plan)[1]

    def _cloud_rows_upload_raw(self, candidate, plan) -> list:
        label = backfill.PLATFORM_LABELS.get(candidate.platform, candidate.platform)
        result = self._upload_results.get(self._upload_key(candidate))
        if candidate.cloud_row is None:
            rows = [
                ("云端状态", "未找到对应记录（待上云新增整条）"),
                ("检索平台", label),
                ("检索方式", "同平台稳定身份键精确匹配；无身份旧行按标题/正文 + 日期 ±1 天保守匹配"),
                ("身份键", "、".join(candidate.identity_keys) or "（本地无稳定身份键）"),
                ("云端实时读取", plan.snapshot_time or "未知"),
            ]
            if result is not None:
                rows.append(("本次结果", f"{result[0]}：{result[1]}"))
            return rows
        rows = []
        cloud_n = self._effective_cloud_count(candidate)
        has_cover_row = False
        for key, value in candidate.cloud_row.items():
            text = _one_line(value, limit=200)
            if key == "封面图":
                has_cover_row = True
                if text == "（空）":
                    rows.append(("封面图", f"（空，云端 {cloud_n} 张）"))
                else:
                    rows.append((str(key), text))
            elif text != "（空）":
                rows.append((str(key), text))
        if not has_cover_row:
            rows.append((
                "封面图",
                f"（空，云端 {cloud_n} 张）"
                if cloud_n == 0 else "（见云端图片数量）"))
        local_n = len(candidate.local_image_files)
        missing_n = max(0, local_n - cloud_n)
        mismatch_n = int(getattr(candidate, "cloud_mismatch_count", 0) or 0)
        if result is not None and result[0] == "已覆盖":
            comparison = f"本地 {local_n} 张 / 云端 {cloud_n} 张（本次已覆盖修复）"
        elif mismatch_n > 0:
            comparison = (f"本地 {local_n} 张 / 云端 {cloud_n} 张"
                          f"（封面异常：{mismatch_n} 张图片日期/标题不符）")
        else:
            comparison = (f"本地 {local_n} 张 / 云端 {cloud_n} 张"
                          + (f"（云端缺图 {missing_n} 张）" if missing_n > 0 else "（数量已齐）"))
        rows.extend([
            ("本地图片数量", f"{local_n} 张"),
            ("云端图片数量", f"{cloud_n} 张"),
            ("图片数量比对", comparison),
        ])
        if mismatch_n > 0:
            examples = "、".join(getattr(candidate, "cloud_mismatch_titles", ())[:2])
            rows.append((
                "封面异常图片",
                f"{mismatch_n} 张日期/标题与本条不符"
                + (f"：{examples}" if examples else "")))
        rows.extend([
            ("云端行号", str(candidate.cloud_row_no)),
            ("云端记录ID", candidate.cloud_record_id),
            ("云端命中方式", candidate.cloud_match_method or "身份键匹配"),
            ("匹配到的云端行数", str(candidate.cloud_match_count)),
        ])
        if result is not None:
            rows.append(("本次结果", f"{result[0]}：{result[1]}"))
        return rows

    def _local_rows_upload_raw(self, candidate) -> list:
        item = candidate.local_item or {}
        existing_row = candidate.status in (
            upload_plan.STATUS_MISSING_COVER, upload_plan.STATUS_COVER_MISMATCH,
            upload_plan.STATUS_TEXT_BACKFILL)
        if existing_row:
            cloud_n = self._effective_cloud_count(candidate)
            missing_n = max(0, len(candidate.local_image_files) - cloud_n)
            mismatch_n = int(getattr(candidate, "cloud_mismatch_count", 0) or 0)
            if mismatch_n:
                local_status = (f"云端已有行，本地 {len(candidate.local_image_files)} 张 / "
                                f"云端 {cloud_n} 张（封面异常：{mismatch_n} 张旧图）")
            elif missing_n:
                local_status = (f"云端已有行，本地 {len(candidate.local_image_files)} 张 / "
                                f"云端 {cloud_n} 张（缺 {missing_n} 张）")
            else:
                local_status = (f"云端已有行，本地 {len(candidate.local_image_files)} 张 / "
                                f"云端 {cloud_n} 张（数量已齐）")
        else:
            local_status = "云端未找到对应记录"
        try:
            normalized = text_backfill.local_values(candidate)
        except Exception:
            normalized = {}
        rows = [
            ("本地状态", "本地已有；" + local_status),
            ("本地文件", candidate.local_relative_path),
            ("平台", normalized.get("platform")
             or backfill.PLATFORM_LABELS.get(candidate.platform, candidate.platform)),
            ("类型", normalized.get("kind")
             or _KIND_LABELS.get(candidate.kind, candidate.kind)),
            ("视频ID", candidate.video_id or "（空）"),
            ("标题", normalized.get("title") or candidate.title or "（空）"),
            ("正文", normalized.get("content") or "（空）"),
            ("作者", normalized.get("author") or "（空）"),
            ("发布时间", normalized.get("published_at") or candidate.publish_date or "（空）"),
            ("发布位置", normalized.get("position") or "（空）"),
            ("作品时长", normalized.get("duration") or "（空）"),
            ("链接", normalized.get("link") or "（空）"),
            ("动态链接(b站)", normalized.get("dyn_link") or "（空）"),
            ("原始URL", _cell_text(item.get("原始URL")) or "（空）"),
            ("封面URL", candidate.local_cover_url or "（空）"),
            ("本地图片文件", (f"{len(candidate.local_image_files)} 张：" +
                              "、".join(candidate.local_image_files[:4]) +
                              ("…" if len(candidate.local_image_files) > 4 else ""))
             if candidate.local_image_files else "（无本地图片文件）"),
            ("本地图片数量", f"{len(candidate.local_image_files)} 张"),
            ("图片链接数", str(candidate.local_image_url_count)),
            ("身份键", "、".join(candidate.identity_keys) or "（无）"),
        ]
        return rows

    def _count_compare_tone(self, candidate) -> str:
        local_n = len(candidate.local_image_files)
        cloud_n = self._effective_cloud_count(candidate) if candidate.cloud_row is not None else 0
        if candidate.cloud_row is None:
            return "danger" if local_n else ""
        result = self._upload_results.get(self._upload_key(candidate))
        mismatch_n = int(getattr(candidate, "cloud_mismatch_count", 0) or 0)
        if result is not None and result[0].startswith("已覆盖"):
            mismatch_n = 0
        if local_n == cloud_n:
            return "warning" if mismatch_n > 0 else "success"
        return "danger"

    def _comparison_tones_upload(self, candidate) -> dict[str, str]:
        """左侧两表的值列按校对层归一比较结果着色：相同绿/部分黄/不同红。"""
        cloud = candidate.cloud_row if isinstance(candidate.cloud_row, dict) else None
        raw = cloud or {}
        tones: dict[str, str] = {}
        rank = {"": 0, "danger": 1, "warning": 2, "success": 3}

        def put(fields, tone):
            if not tone:
                return
            for field in fields:
                if rank.get(tone, 0) > rank.get(tones.get(field, ""), 0):
                    tones[field] = tone

        cloud_value = lambda *names: next(
            (raw.get(name) for name in names if name in raw), None)
        labels = {
            "title": ("作品标题", "标题"),
            "content": ("作品内容", "正文"),
            "author": ("发布账号", "作者"),
            "platform": ("发布平台", "平台"),
            "kind": ("动态类型", "类型"),
            "position": ("发布位置", "发布位置"),
            "published_at": ("发布时间", "发布时间"),
            "duration": ("作品时长", "作品时长"),
            "link": ("作品链接", "链接"),
            "dyn_link": ("动态链接(b站)", "动态链接(b站)"),
        }
        try:
            changes = text_backfill.field_changes(
                candidate, self._effective_rule(candidate))
        except Exception:
            changes = {}
        for canonical, change in changes.items():
            put(labels.get(canonical, ()), change.get("tone") or "")

        # 作品 ID / 视频 ID 必须精确一致（作品ID不自动回填，仅提示差异）。
        put(["作品ID", "视频ID"],
            _compare_tone(cloud_value("作品ID"), candidate.video_id, "id"))

        # 图片数量 / 封面异常
        count_tone = self._count_compare_tone(candidate)
        put(["本地图片数量", "云端图片数量", "图片数量比对",
             "封面图", "封面异常图片", "本地图片文件"], count_tone)
        return tones

    @staticmethod
    def _datetime_tone_with_mode(cloud_value, local_value, time_mode: str) -> str:
        cloud_day, cloud_clock = _compare_datetime_parts(cloud_value)
        local_day, local_clock = _compare_datetime_parts(local_value)
        if not cloud_day and not cloud_clock and not local_day and not local_clock:
            return ""
        if not cloud_day or not local_day:
            return "danger"
        if cloud_day != local_day:
            return "danger"
        if time_mode == "date":
            return "success"
        if not local_clock or not cloud_clock:
            return "success" if (not local_clock and not cloud_clock) else "warning"
        if time_mode == "tolerance":
            def seconds(clock):
                parts = [int(part) for part in clock.split(":")]
                while len(parts) < 3:
                    parts.append(0)
                return parts[0] * 3600 + parts[1] * 60 + parts[2]
            if abs(seconds(local_clock) - seconds(cloud_clock)) <= 60:
                return "success"
        return "success" if local_clock == cloud_clock else "warning"

    def _difference_text_upload(self, candidate) -> str:
        plan = self._plan
        mode = self._cover_mode()
        replace = mode == "replace"
        label = backfill.PLATFORM_LABELS.get(candidate.platform, candidate.platform)
        lines = [
            f"【条目】本地第 {candidate.local_index} 条 · {label} · "
            f"{candidate.publish_date or '日期未知'} · {_one_line(candidate.title, 60)}",
            f"【本地文件】{candidate.local_relative_path}",
        ]
        result = self._upload_results.get(self._upload_key(candidate))
        existing_row = candidate.status in (
            upload_plan.STATUS_MISSING_COVER, upload_plan.STATUS_COVER_MISMATCH,
            upload_plan.STATUS_TEXT_BACKFILL)
        rule = self._effective_rule(candidate) if existing_row else None
        manual_remark = self._manual_remarks.get(self._upload_key(candidate), "")
        normalized = {}
        if existing_row:
            try:
                normalized = text_backfill.local_values(candidate)
            except Exception:
                normalized = {}
        if result is not None:
            block_reason = ""
        elif existing_row and self._combined_actions:
            block_reason = upload_action.row_update_block_reason(
                plan, candidate, mode=mode, field_rule=rule,
                manual_remark=manual_remark)
        elif existing_row:
            block_reason = upload_action.upload_block_reason(plan, candidate, mode=mode)
        else:
            block_reason = upload_action.upload_block_reason(plan, candidate, mode=mode)
        if existing_row:
            local_n = len(candidate.local_image_files)
            cloud_n = self._effective_cloud_count(candidate)
            missing_n = max(0, local_n - cloud_n)
            mismatch_n = int(getattr(candidate, "cloud_mismatch_count", 0) or 0)
            mismatch_titles = getattr(candidate, "cloud_mismatch_titles", ()) or ()
            examples = "、".join(mismatch_titles[:2])
            if candidate.status == upload_plan.STATUS_COVER_MISMATCH:
                if result is not None and result[0].startswith("已覆盖"):
                    conclusion_tail = (f"本地 {local_n} 张 / 云端原 {candidate.cloud_image_count} 张，"
                                       f"封面异常 → 本次已覆盖为本地全部图片并读回校验")
                elif result is not None:
                    conclusion_tail = (f"本地 {local_n} 张 / 云端 {cloud_n} 张，"
                                       f"封面异常 → 本次结果：{result[0]}")
                elif replace:
                    changes_now = self._effective_text_changes(candidate, rule)
                    field_suffix = (
                        "；并按生效规则先回填选中字段、追加更改备注"
                        if changes_now or manual_remark.strip() else "（不改其它字段）")
                    conclusion_tail = (
                        f"云端 {cloud_n} 张中 {mismatch_n} 张日期/标题不符 → "
                        f"确认后用本地全部 {local_n} 张覆盖替换并读回校验{field_suffix}")
                else:
                    conclusion_tail = (
                        f"云端 {cloud_n} 张中 {mismatch_n} 张日期/标题不符；"
                        "追加方式不会清除已有旧图 → 请将「补图方式」切换为覆盖后修复")
            elif candidate.status == upload_plan.STATUS_TEXT_BACKFILL:
                changes_now = self._effective_text_changes(candidate, rule)
                field_names = "、".join(change["label"] for change in changes_now) or "无"
                if result is not None:
                    conclusion_tail = (
                        f"本地 {local_n} 张 / 云端 {cloud_n} 张，图片数量已齐 → "
                        f"本次结果：{result[0]}")
                elif changes_now or manual_remark.strip():
                    conclusion_tail = (
                        f"本地 {local_n} 张 / 云端 {cloud_n} 张，图片数量已齐；"
                        f"选中字段待回填 {len(changes_now)} 项（{field_names}）"
                        + ("，另有手动备注" if manual_remark.strip() else "")
                        + " → 确认后回填选中字段、自动追加更改备注并读回校验")
                else:
                    conclusion_tail = (
                        f"本地 {local_n} 张 / 云端 {cloud_n} 张，图片数量已齐；"
                        "当前生效规则下无需回填")
            elif missing_n:
                changes_now = self._effective_text_changes(candidate, rule)
                if replace:
                    field_suffix = (
                        "；并按生效规则先回填选中字段、追加更改备注"
                        if changes_now or manual_remark.strip() else "（不改其它字段）")
                    conclusion_tail = (
                        f"本地 {local_n} 张 / 云端 {cloud_n} 张，云端缺图 {missing_n} 张 → "
                        f"确认后用本地全部 {local_n} 张覆盖替换并读回校验{field_suffix}")
                else:
                    field_suffix = (
                        "；并按生效规则先回填选中字段、追加更改备注"
                        if changes_now or manual_remark.strip() else "（不修改其它字段）")
                    conclusion_tail = (
                        f"本地 {local_n} 张 / 云端 {cloud_n} 张，云端缺图 {missing_n} 张 → "
                        f"确认后仅追加缺少的 {missing_n} 张图片并读回校验（不覆盖已有图片）"
                        f"{field_suffix}")
            else:
                conclusion_tail = (
                    f"本地 {local_n} 张 / 云端 {cloud_n} 张，图片数量已齐"
                    + ("（本次已补图并读回校验）" if result is not None else ""))
            lines.append(
                f"【结论】云端已有对应行（第 {candidate.cloud_row_no} 行 · "
                f"记录 {candidate.cloud_record_id}；{candidate.cloud_match_method}），"
                + conclusion_tail)
            lines.append("【差异】")
            lines.append(f"  - 封面图数量：本地 {local_n} 张 / 云端 {cloud_n} 张")
            if mismatch_n:
                lines.append(
                    f"  - 封面图异常：云端 {cloud_n} 张中有 {mismatch_n} 张日期/标题与本条不符"
                    + (f"（{examples}）" if examples else ""))
            if cloud_n == 0:
                lines.append("  - 封面图：云端「空」（0 张）")
            elif replace:
                lines.append(
                    f"  - 封面图：云端已有 {cloud_n} 张，确认后整列替换为本地全部 {local_n} 张"
                    "（不保留云端旧图；选中字段按回填规则单独写入）")
            elif missing_n:
                lines.append(f"  - 封面图：云端已有 {cloud_n} 张，不覆盖、不删除")
            else:
                lines.append(
                    f"  - 封面图：云端已有 {cloud_n} 张，数量已齐，无需再追加"
                    + ("（封面异常需切换覆盖修复）" if mismatch_n and result is None else ""))
            if result is not None and result[0].startswith("已覆盖") and replace:
                lines.append("  - 待覆盖图片：0 张（本次已覆盖并读回）")
            elif replace:
                lines.append(
                    f"  - 待覆盖图片：本地全部 {local_n} 张"
                    + ("（" + "、".join(candidate.local_image_files[:4]) + "）"
                       if candidate.local_image_files else ""))
            elif missing_n:
                lines.append(f"  - 待追加图片：{missing_n} 张"
                             + ("（" + "、".join(candidate.local_image_files[-missing_n:]) + "）"
                                if candidate.local_image_files
                                and len(candidate.local_image_files[-missing_n:]) <= 4
                                else ""))
            else:
                lines.append("  - 待追加图片：0 张" + ("（已补齐）" if result is not None else ""))
            lines.append(f"  - 本地图片文件：{local_n} 张"
                         + ("（" + "、".join(candidate.local_image_files[:3]) + "）"
                            if candidate.local_image_files else ""))
        else:
            lines.append(
                "【结论】本地有、云端无对应记录 → 待上云新增整条"
                f"（匹配依据：{candidate.cloud_match_method or '未匹配到云端同身份/同内容行'}；"
                "确认窗内可补改可写字段）")
            lines.append("【差异】本地有值 / 云端无值（待新增）：")
        fields = [
            ("平台", normalized.get("platform") or label),
            ("类型", normalized.get("kind")
             or candidate.local_type or _KIND_LABELS.get(candidate.kind, candidate.kind)),
            ("视频ID", candidate.video_id or "（空）"),
            ("标题", _one_line(normalized.get("title") or candidate.title, 120)),
            ("正文", _one_line(normalized.get("content")
                              or _cell_text((candidate.local_item or {}).get("正文")), 120)),
            ("作者", _one_line(normalized.get("author")
                              or _cell_text((candidate.local_item or {}).get("作者")), 60)),
            ("发布时间", normalized.get("published_at")
             or candidate.publish_date or "（空）"),
            ("发布位置", normalized.get("position") or "（空）"),
            ("作品时长", normalized.get("duration") or "（空）"),
            ("链接", normalized.get("link") or candidate.page_url or "（空）"),
            ("动态链接(b站)", normalized.get("dyn_link") or "（空）"),
            ("原始URL", _one_line(_cell_text((candidate.local_item or {}).get("原始URL")), 120)),
            ("封面URL", candidate.local_cover_url or "（空）"),
        ]
        for name, value in fields:
            if existing_row:
                lines.append(f"  · {name}：本地「{value}」 / 云端已有行")
            else:
                lines.append(f"  + {name}：本地「{value}」 / 云端「无」")
        if candidate.local_image_files:
            lines.append(
                f"【本地图片】{len(candidate.local_image_files)} 张可上传文件：")
            for path in candidate.local_image_files[:8]:
                lines.append(f"  · {path}")
            if len(candidate.local_image_files) > 8:
                lines.append(f"  · … 其余 {len(candidate.local_image_files) - 8} 张")
        elif candidate.local_cover_url or candidate.local_image_url_count:
            lines.append("【本地图片】本地没有已下载图片文件，仅有图片链接；上云时需要在线补图或先下载。")
        else:
            lines.append("【本地图片】本地没有图片文件，也没有封面链接。")
        if candidate.identity_keys:
            lines.append(f"【身份】同平台身份键：{'、'.join(candidate.identity_keys)}")
        else:
            lines.append("【身份】本地没有稳定身份键；只按标题/正文 + 日期 ±1 天读比对，不能新增整条。")
        if existing_row and rule is not None:
            lines.append("")
            rule_source = ("单条单独调整（优先于固定上传规则）"
                           if self._upload_key(candidate) in self._row_rules
                           else "固定上传规则")
            lines.append(
                f"【字段回填规则】{rule_source} · {text_backfill.rule_label(rule)}")
            lines.append("【字段差异】")
            change_map = text_backfill.field_changes(candidate, rule)
            for change in change_map.values():
                tone = change["tone"]
                tone_text = {"success": "相同", "warning": "部分相同/同日期",
                             "danger": "不同"}.get(tone, "本地无值")
                if change["actionable"]:
                    state = "已勾选，可回填"
                elif not change["selected"]:
                    state = "未勾选，不写入"
                else:
                    state = "无需回填：" + change["note"]
                local_short = _one_line(change["local"] or "（空）", 70)
                cloud_short = _one_line(change["cloud"] or "（空）", 70)
                lines.append(
                    f"  · {change['label']} → 云端「{change['target']}」："
                    f"本地「{local_short}」 / 云端「{cloud_short}」 · {tone_text}（{state}）")
            lines.append(
                "【备注】仅手工输入："
                + (_one_line(manual_remark, 80) if manual_remark.strip() else "（未填写）")
                + "；写入时保留云端原备注并另起一行追加"
                "「自动推送程序更改YYYY-MM-DD HH:mm:ss」（北京时间，秒级）")
        if result is not None:
            lines.append(f"【本次结果】{result[0]}：{result[1]}")
        elif block_reason:
            lines.append(f"【不可执行】{block_reason}")
        elif existing_row:
            if self._combined_actions:
                lines.append(
                    "【操作】点击下方主按钮后，在同一位置再次点击确认：实时核验云端该行，"
                    "按当前生效规则执行所选图片/字段/备注更新并读回；单条写入，不批量。")
            elif replace:
                lines.append(
                    "【操作】点击下方「覆盖封面为本地图片」：先实时核验云端并完成写前刷新，"
                    "确认后单条用本地全部图片替换云端该行「封面图」并读回；不修改其它字段，不批量。")
            else:
                lines.append(
                    "【操作】点击下方「补缺少图片到腾讯文档」：先实时核验云端并完成写前刷新，"
                    "确认后单条只追加缺少的图片并读回；不覆盖已有图片，不批量。")
        else:
            lines.append("【操作】点击下方「上传本条到腾讯文档」：先实时核验官方动态，确认窗可补改可写字段，提交后上传图片并读回；不批量。")
        lines.append(
            f"【云端实时读取】{plan.snapshot_time or '时间未知'}；点击操作按钮后会再次实时核验云端再写入。"
            "写入后按实际结果读回校验；未知结果不会自动重试；不修改本地已获取数据。")
        return "\n".join(lines)

    def _show_current(self, empty_message: str | None = None):
        candidate = self._current_candidate
        if candidate is None:
            self._view_candidate = None
            self.entries_table.clearSelection()
            self.compare_title.setText("当前比对条目")
            self.cloud_table.setRowCount(0)
            self.local_table.setRowCount(0)
            self._set_diff_text(empty_message or "没有可回录条目。")
            self.return_button.setVisible(False)
            return
        self._view_candidate = candidate
        row = self._visible_index.get(id(candidate))
        if row is not None:
            self.entries_table.selectRow(row)
            self.entries_table.scrollTo(self.entry_model.index(row, 0))
        self._render_candidate(candidate)

    def _select_current_row(self):
        if self._current_candidate is None:
            self.entries_table.clearSelection()
            return
        row = self._visible_index.get(id(self._current_candidate))
        if row is not None:
            self.entries_table.selectRow(row)
            self.entries_table.scrollTo(self.entry_model.index(row, 0))

    def _on_entry_clicked(self, index):
        if self._mode not in ("ready", "done") or not isinstance(
                self._plan, (backfill.BackfillPlan, upload_plan.LocalUploadPlan)):
            return
        if not index.isValid() or not (0 <= index.row() < len(self._entry_candidates)):
            return
        candidate = self._entry_candidates[index.row()]
        self._clear_cover_confirm()
        self._view_candidate = candidate
        self._render_candidate(candidate)
        self._sync_controls()

    # -------------------- Field rules / checked scope / manual remark --------------------

    def _load_rule_editor_for(self, candidate):
        if not isinstance(candidate, upload_plan.LocalUploadCandidate):
            return
        key = self._upload_key(candidate)
        if self._rule_editor_candidate is not candidate:
            self._rule_editor_loading = True
            try:
                self.manual_remark_edit.setText(self._manual_remarks.get(key, ""))
            finally:
                self._rule_editor_loading = False
        self._rule_editor_candidate = candidate
        # 顶部回填字段固定为全局上传规则，不随所选条目的单独调整而改变。
        self._rule_editor_time_mode = self._default_rule.time_mode
        self._rule_editor_loading = True
        try:
            for canonical, check in self.rule_checks.items():
                check.setChecked(self._default_rule.has(canonical))
        finally:
            self._rule_editor_loading = False
        self._update_rule_controls()

    def _editor_rule(self) -> text_backfill.FieldRule:
        fields = tuple(
            canonical for canonical in text_backfill.CANONICAL_FIELDS
            if self.rule_checks[canonical].isChecked())
        return text_backfill.FieldRule(fields, self._rule_editor_time_mode)

    def _on_local_field_item_changed(self, item):
        """本地对比表「字段」前的复选框：只单独调整当前条，不改顶部固定规则。"""
        if self._rule_editor_loading or item is None or item.column() != 0:
            return
        field_item = self.local_table.item(item.row(), 1)
        if field_item is None:
            return
        field_text = field_item.text()
        canonical = self._LOCAL_FIELD_RULE_KEYS.get(field_text)
        candidate = self._view_candidate
        if canonical is None or not isinstance(candidate, upload_plan.LocalUploadCandidate):
            return
        checked = item.checkState() == Qt.CheckState.Checked
        effective = self._effective_rule(candidate)
        if effective.has(canonical) == checked:
            return
        self._apply_single_candidate_rule(candidate, effective.toggle(canonical))

    def _on_rule_control_changed(self, *_args):
        if self._rule_editor_loading:
            return
        self._apply_rule_editor_change(self._editor_rule())

    def _toggle_time_mode(self):
        if self._rule_editor_loading:
            return
        current = self._editor_rule().next_time_mode()
        self._apply_rule_editor_change(current)

    def _refresh_after_rule_change(self, selected):
        self._clear_cover_confirm()
        self._refresh_visible_entries()
        row = self._visible_index.get(id(selected)) if selected is not None else None
        if row is None and self._entry_candidates:
            selected = self._entry_candidates[0]
            row = 0
        if row is None:
            selected = None
            self.entries_table.clearSelection()
        else:
            self.entries_table.selectRow(row)
            self.entries_table.scrollTo(self.entry_model.index(row, 0))
        self._view_candidate = selected
        self._render_candidate(selected)
        self._sync_controls()

    def _apply_rule_editor_change(self, new_rule: text_backfill.FieldRule):
        """顶部回填字段：修改固定上传规则，单条单独调整保留并优先。"""
        current = self._view_candidate if isinstance(
            self._view_candidate, upload_plan.LocalUploadCandidate) else None
        self._default_rule = new_rule
        self._rule_editor_time_mode = new_rule.time_mode
        for key, row_rule in list(self._row_rules.items()):
            if row_rule == new_rule:
                self._row_rules.pop(key, None)
        self._refresh_after_rule_change(current)

    def _apply_single_candidate_rule(self, candidate, new_rule: text_backfill.FieldRule):
        """本地表行前复选框：只改当前条，等于固定规则时清除单条调整。"""
        key = self._upload_key(candidate)
        if new_rule == self._default_rule:
            self._row_rules.pop(key, None)
        else:
            self._row_rules[key] = new_rule
        self._refresh_after_rule_change(candidate)

    def _restore_default_rule(self):
        keys = set(self._checked_keys)
        if not keys and isinstance(self._view_candidate, upload_plan.LocalUploadCandidate):
            keys.add(self._upload_key(self._view_candidate))
        for key in keys:
            self._row_rules.pop(key, None)
        self._clear_cover_confirm()
        if isinstance(self._view_candidate, upload_plan.LocalUploadCandidate):
            self._load_rule_editor_for(self._view_candidate)
        self._refresh_visible_entries()
        self._render_candidate(self._view_candidate)
        self._sync_controls()

    def _set_candidate_checked(self, candidate, checked: bool):
        key = self._upload_key(candidate)
        if checked:
            self._checked_keys.add(key)
        else:
            self._checked_keys.discard(key)
        self._clear_cover_confirm()
        self._update_rule_controls()
        self.entry_model.refresh()

    def _set_all_visible_checked(self, checked: bool):
        if not isinstance(self._plan, upload_plan.LocalUploadPlan):
            return
        if checked:
            for candidate in self._entry_candidates:
                self._checked_keys.add(self._upload_key(candidate))
        else:
            self._checked_keys.clear()
        self._clear_cover_confirm()
        self._update_rule_controls()
        self.entry_model.refresh()

    def _on_manual_remark_changed(self, text: str):
        if self._rule_editor_loading:
            return
        candidate = self._view_candidate
        if not isinstance(candidate, upload_plan.LocalUploadCandidate):
            return
        key = self._upload_key(candidate)
        if text:
            self._manual_remarks[key] = text
        else:
            self._manual_remarks.pop(key, None)
        self._clear_cover_confirm()
        if self._plan is not None:
            self._set_diff_text(self._difference_text_upload(candidate))
        self._sync_controls()

    def _update_rule_controls(self):
        time_label = text_backfill.TIME_MODE_LABELS.get(
            self._rule_editor_time_mode, self._rule_editor_time_mode)
        next_label = text_backfill.TIME_MODE_LABELS.get(
            self._editor_rule().next_time_mode().time_mode, "")
        self.time_mode_button.setText(f"发布时间：{time_label}")
        self.time_mode_button.setToolTip(f"点击切换发布时间比对模式（下一档：{next_label}）")
        current = self._view_candidate if isinstance(
            self._view_candidate, upload_plan.LocalUploadCandidate) else None
        self.rule_source_label.setText(
            f"固定上传规则：{text_backfill.rule_label(self._default_rule)}")
        if self._checked_keys:
            self.checked_label.setText(f"已勾选 {len(self._checked_keys)} 条")
        else:
            self.checked_label.setText("")
        self.restore_rule_button.setEnabled(
            bool(self._checked_keys)
            or (current is not None and self._upload_key(current) in self._row_rules))

    def _entry_sort_key(self, candidate, column: int):
        if column == 0:
            status = self._display_status(candidate)
            priority = {"danger": 0, "warning": 1, "success": 2}.get(_status_tone(status), 3)
            return table_sort.sort_key(f"{priority}{status}")
        if column == 1:
            return table_sort.sort_key(
                backfill.PLATFORM_LABELS.get(candidate.platform, candidate.platform))
        if column == 2:
            return table_sort.sort_key(candidate.publish_date or "")
        if column == 3:
            return table_sort.sort_key(candidate.title or "")
        if column == 4:
            if isinstance(candidate, upload_plan.LocalUploadCandidate):
                local_n = len(candidate.local_image_files)
                if local_n:
                    cloud_n = self._effective_cloud_count(candidate)
                    return (0, float(local_n * 100000 + min(99999, cloud_n)))
                return table_sort.sort_key(self._upload_image_cell(candidate))
            return table_sort.sort_key(self._candidate_basis_label(candidate))
        return table_sort.sort_key("")

    def _on_entry_sort(self, column: int, ascending: bool):
        selected = self._view_candidate
        self._refresh_visible_entries()
        row = self._visible_index.get(id(selected)) if selected is not None else None
        if row is None and self._entry_candidates:
            selected = self._entry_candidates[0]
            row = 0
        if row is None:
            selected = None
            self.entries_table.clearSelection()
        else:
            self.entries_table.selectRow(row)
            self.entries_table.scrollTo(self.entry_model.index(row, 0))
        self._view_candidate = selected
        self._render_candidate(selected)
        self._sync_controls()

    def _return_to_current(self):
        if self._current_candidate is None:
            return
        self._view_candidate = self._current_candidate
        self._select_current_row()
        self._render_candidate(self._current_candidate)
        self._sync_controls()

    # -------------------- Sequential queue --------------------

    def _candidate_key(self, candidate) -> tuple:
        return (candidate.platform, candidate.row_no, candidate.record_id,
                candidate.video_id)

    def _remaining_candidates(self, platform=None) -> list:
        if not isinstance(self._plan, backfill.BackfillPlan):
            return []
        return [candidate for candidate in self._plan.candidates
                if (platform is None or candidate.platform == platform)
                and self._cloud_candidate_visible(candidate)
                and self._candidate_key(candidate) not in self._processed]

    def _upload_key(self, candidate) -> tuple:
        return (candidate.platform, candidate.local_index, candidate.video_id,
                candidate.local_relative_path, candidate.status, candidate.cloud_record_id)

    def _display_status(self, candidate) -> str:
        if isinstance(candidate, upload_plan.LocalUploadCandidate):
            key = self._upload_key(candidate)
            result = self._upload_results.get(key)
            if result is not None:
                return result[0]
            if key in self._cover_active:
                return "处理中"
            if any(task.key == key for task in self._cover_pending):
                return "排队中"
            if (self._mode == "running" and self._action_kind
                    and candidate is self._action_candidate):
                return "处理中"
            manual = str(self._manual_remarks.get(key) or "").strip()
            if (candidate.status == upload_plan.STATUS_TEXT_BACKFILL
                    and self._combined_actions
                    and not self._effective_text_changes(candidate)
                    and not manual):
                return "云端已有"
            return upload_plan.STATUS_LABELS.get(candidate.status, "待处理")
        if candidate is self._current_candidate:
            if self._mode == "running":
                return "处理中"
            if self._mode == "ready":
                return "当前"
        return self._result_status.get(self._candidate_key(candidate), "待确认")

    def _process_counts(self) -> tuple[int, int, int, int, int, int]:
        if not isinstance(self._plan, backfill.BackfillPlan):
            return 0, 0, 0, 0, 0, 0
        total = len(self._plan.candidates)
        processed = len(self._result_status)
        return (processed, total, self._completed, self._skipped_existing,
                self._manual_skipped, max(0, total - processed))

    def _update_progress(self):
        mode = self._mode
        if mode == "scanning":
            self.progress_bar.setRange(0, 0)
            self.progress_label.setText("正在比对本地与腾讯文档：读取云端最新记录、本地数据并做匹配…")
            self.filter_info_label.setText("")
            return
        if isinstance(self._plan, upload_plan.LocalUploadPlan):
            active_n = len(self._cover_active)
            pending_n = len(self._cover_pending)
            if active_n or pending_n:
                view_key = None
                if isinstance(self._view_candidate, upload_plan.LocalUploadCandidate):
                    view_key = self._upload_key(self._view_candidate)
                task = self._cover_active.get(view_key) if view_key else None
                if task is None and self._cover_active:
                    task = next(iter(self._cover_active.values()))
                progress = task.progress if task is not None and isinstance(task.progress, dict) else {}
                done, total = progress.get("done"), progress.get("total")
                if isinstance(total, int) and total > 0 and isinstance(done, int):
                    self.progress_bar.setRange(0, total)
                    self.progress_bar.setValue(max(0, min(done, total)))
                    self.progress_bar.setFormat("%v / %m 张")
                else:
                    self.progress_bar.setRange(0, 0)
                    self.progress_bar.setFormat("并行处理中")
                message = str(progress.get("message") or "正在实时核验/写入并读回")
                tail = f"，等待 {pending_n} 条" if pending_n else ""
                self.progress_label.setText(
                    f"排队模式：处理中 {active_n}/{_MAX_PARALLEL_COVERS} 条{tail}；{message}")
                self.filter_info_label.setText(
                    f"当前筛选 {_format_count(len(self._entry_candidates))} 条 · "
                    f"并行 {active_n} 条" + (f"，等待 {pending_n} 条" if pending_n else ""))
                return
            if (mode == "running" and self._action_kind in ("upload", "cover")
                    and isinstance(self._action_progress, dict)):
                progress = self._action_progress
                done, total = progress.get("done"), progress.get("total")
                if isinstance(total, int) and total > 0 and isinstance(done, int):
                    self.progress_bar.setRange(0, total)
                    self.progress_bar.setValue(max(0, min(done, total)))
                    self.progress_bar.setFormat("%v / %m 张")
                else:
                    self.progress_bar.setRange(0, 0)
                    self.progress_bar.setFormat("处理中")
                message = str(progress.get("message") or "正在处理当前条目（单条核验/写入并读回）")
                if (self._action_kind == "cover" and self._combined_actions
                        and self._action_row_kind == "text"):
                    prefix = "字段回填整体进度"
                elif self._action_kind == "cover":
                    prefix = ("封面覆盖整体进度" if self._action_cover_mode == "replace"
                              else "补图整体进度")
                else:
                    prefix = "上云整体进度"
                self.progress_label.setText(f"{prefix}：{message}")
                self.filter_info_label.setText("")
                return
            total = (int(self._plan.total_candidates)
                     + int(getattr(self._plan, "total_text_backfill", 0) or 0))
            visible = len(self._entry_candidates)
            self.progress_bar.setRange(0, max(1, total))
            self.progress_bar.setValue(min(visible, max(1, total)))
            self.progress_bar.setFormat("%v / %m")
            parts = [
                f"本地 {_format_count(self._plan.total_local)} 条",
                f"已匹配云端 {_format_count(self._plan.total_matched)} 条",
                f"待上云 {_format_count(self._plan.total_uploadable)} 条",
                f"云端缺图 {_format_count(self._plan.total_missing_cover)} 条",
            ]
            mismatch_total = int(getattr(self._plan, "total_cover_mismatch", 0) or 0)
            if mismatch_total:
                parts.append(f"封面异常 {_format_count(mismatch_total)} 条")
            text_total = int(getattr(self._plan, "total_text_backfill", 0) or 0)
            if text_total:
                parts.append(f"字段待回填 {_format_count(text_total)} 条（按当前规则动态筛选）")
            if self._platform_filter is not None:
                label = backfill.PLATFORM_LABELS.get(self._platform_filter, self._platform_filter)
                parts.append(f"当前平台：{label}")
            if self._image_filter != "all":
                parts.append(f"当前筛选：{self._filter_label()}")
            if self._upload_results:
                parts.append(f"本次已处理 {_format_count(len(self._upload_results))} 条")
            if self._completed_cover_keys:
                parts.append(f"本次已补图 {_format_count(len(self._completed_cover_keys))} 条")
            if self._cleared_cover_keys:
                parts.append(f"已清除 {_format_count(len(self._cleared_cover_keys))} 条")
            if self._queue_mode:
                parts.append(f"排队模式已开启（最多 {_MAX_PARALLEL_COVERS} 条并行）")
            if mode == "running" and self._action_kind in ("upload", "cover"):
                parts.append("正在处理当前条目（单条核验/写入并读回）")
            parts.append(f"显示 {_format_count(visible)} 条（单条确认写入，不批量）")
            self.progress_label.setText("；".join(parts))
            self.filter_info_label.setText(
                f"当前筛选 {_format_count(visible)} 条" if mode == "ready" else "")
            return
        if not isinstance(self._plan, backfill.BackfillPlan):
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(0)
            return
        processed, total, completed, existing, manual, remaining = self._process_counts()
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(processed)
            self.progress_bar.setFormat("%v / %m")
        else:
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(0)
            self.progress_bar.setFormat("无可回录")
        text = (f"总进度：已处理 {_format_count(processed)} / {_format_count(total)}"
                f"（已回录 {_format_count(completed)}，本地已有 {_format_count(existing)}，"
                f"手动跳过 {_format_count(manual)}），剩余 {_format_count(remaining)}")
        if self._platform_filter is not None:
            pending_filter = len(self._remaining_candidates(self._platform_filter))
            text += f"；当前平台剩余 {_format_count(pending_filter)} 条"
        self.progress_label.setText(text)
        if mode == "running":
            self.progress_label.setText("正在校验并回录当前条目…" + text)
        pending_here = len(self._remaining_candidates(self._platform_filter)) if mode == "ready" else 0
        self.filter_info_label.setText(
            f"当前筛选待确认 {_format_count(pending_here)} 条" if mode == "ready" else "")

    def _cover_mode(self) -> str:
        return self._cover_mode_value if self._cover_mode_value in ("append", "replace") else "append"

    def _update_cover_mode_button(self):
        replace_mode = self._cover_mode_value == "replace"
        current = "覆盖为本地全部图片" if replace_mode else "追加缺少图片（保留云端已有）"
        target = "追加缺少图片（保留云端已有）" if replace_mode else "覆盖为本地全部图片"
        self.cover_mode_button.setText(current)
        self.cover_mode_button.setToolTip(
            f"当前补图方式：{current}（点击切换为：{target}）\n"
            "追加：保留云端已有图片，只补缺少的图片；\n"
            "覆盖：用本地全部图片替换该行云端封面图，不修改其它字段")

    def _clear_cover_confirm(self):
        self._confirm_cover_key = None
        self._confirm_cover_mode = ""
        self._confirm_action_kind = ""
        self._confirm_rule_sig = ()

    def _primary_action_kind(self, candidate) -> str:
        if candidate.status == upload_plan.STATUS_UPLOAD:
            return "upload"
        if candidate.status in (upload_plan.STATUS_MISSING_COVER,
                                upload_plan.STATUS_COVER_MISMATCH):
            return "cover"
        if candidate.status == upload_plan.STATUS_TEXT_BACKFILL:
            return "text"
        if self._combined_actions and self._effective_text_changes(candidate):
            return "text"
        return "cover"

    def _cover_confirm_pending(self, candidate, mode: str) -> bool:
        if (self._confirm_cover_key != self._upload_key(candidate)
                or self._confirm_cover_mode != mode):
            return False
        if not self._combined_actions:
            return True
        key = self._upload_key(candidate)
        rule = self._effective_rule(candidate)
        manual = self._manual_remarks.get(key, "")
        signature = (self._primary_action_kind(candidate), rule.signature(manual))
        return (self._confirm_action_kind == signature[0]
                and self._confirm_rule_sig == signature[1])

    def _update_queue_mode_button(self):
        if not hasattr(self, "queue_mode_button"):
            return
        if self._queue_mode:
            self.queue_mode_button.setText(
                f"排队模式：开（最多 {_MAX_PARALLEL_COVERS} 条并行）")
            self.queue_mode_button.setToolTip(
                f"当前已开启：补图/覆盖最多 {_MAX_PARALLEL_COVERS} 条任务并行排队，"
                "上传时仍可筛选下一条并继续排队；实时预览可并行，实际写云端按既有上传互斥逐条提交。"
                "点击关闭排队模式。\n待上云新增整条仍在独立确认窗口单条执行。")
        else:
            self.queue_mode_button.setText("排队模式：关")
            self.queue_mode_button.setToolTip(
                f"点击开启排队模式：补图/覆盖写回在后台最多 {_MAX_PARALLEL_COVERS} 条并行，"
                "期间可继续筛选下一条并点击确认；当前仍为单条串行，完成后才可操作下一条。")

    def _toggle_queue_mode(self):
        if self._mode != "ready" or not isinstance(self._plan, upload_plan.LocalUploadPlan):
            return
        if self._cover_active or self._cover_pending:
            return
        self._queue_mode = not self._queue_mode
        self._clear_cover_confirm()
        self._update_queue_mode_button()
        if self._queue_mode:
            self.note_label.setText(
                f"已开启排队模式：补图/覆盖最多 {_MAX_PARALLEL_COVERS} 条并行，"
                "上传时仍可筛选下一条；每条写入前实时核验、写后读回，未知结果不自动重试。")
        else:
            self.note_label.setText("已关闭排队模式：补图/覆盖恢复单条串行。")
        self._sync_controls()

    def _toggle_cover_mode(self):
        if self._mode != "ready" or not isinstance(self._plan, upload_plan.LocalUploadPlan):
            return
        self._clear_cover_confirm()
        self._cover_mode_value = "replace" if self._cover_mode_value == "append" else "append"
        self._update_cover_mode_button()
        self._on_cover_mode_changed()

    def _on_cover_mode_changed(self, *_args):
        if self._mode != "ready" or not isinstance(self._plan, upload_plan.LocalUploadPlan):
            return
        if isinstance(self._view_candidate, upload_plan.LocalUploadCandidate):
            self._render_candidate(self._view_candidate)
        self._sync_controls()

    def _on_filter_changed(self):
        if self._mode != "ready" or not isinstance(
                self._plan, (backfill.BackfillPlan, upload_plan.LocalUploadPlan)):
            return
        self._platform_filter = self.platform_combo.currentData()
        self._image_filter = self.filter_combo.currentData() or "all"
        self._clear_cover_confirm()
        self.platform_combo.setToolTip(self.platform_combo.currentText())
        if isinstance(self._plan, upload_plan.LocalUploadPlan):
            self._refresh_visible_entries()
            if self._entry_candidates:
                self._view_candidate = self._entry_candidates[0]
                self.entries_table.selectRow(0)
                self._render_candidate(self._view_candidate)
                self.note_label.setText(self._base_note)
            else:
                self._view_candidate = None
                self.entries_table.clearSelection()
                self._render_candidate(None)
                self._set_diff_text("当前筛选没有待处理条目。")
            self._sync_controls()
            return
        self._reset_queue()
        if self._current_candidate is not None:
            label = ("全部平台" if self._platform_filter is None
                     else backfill.PLATFORM_LABELS.get(self._platform_filter, self._platform_filter))
            filter_text = ("" if self._image_filter == "all"
                           else f"，筛选：{self._filter_label()}")
            self.note_label.setText(
                f"已筛选：{label}{filter_text}，剩余 {_format_count(len(self._queue))} 条待逐条确认。"
                "点击「确认回录本条」逐条校验写入。")
        self._sync_controls()

    def _reset_queue(self):
        self._refresh_visible_entries()
        self._queue = self._remaining_candidates(self._platform_filter)
        self._index = 0
        self._current_candidate = self._queue[0] if self._queue else None
        if self._plan is not None and self._mode == "ready" and not self._queue:
            if self._remaining_candidates(None):
                message = "当前平台没有剩余候选，可切换其他平台继续逐条确认。"
                self._show_current(message)
                self.note_label.setText(message)
            elif self._plan.total_importable == 0:
                self._show_current("没有可回录条目。")
            else:
                self._show_current("全部候选已处理完成。")
                self.note_label.setText("全部候选已处理完成。")
        else:
            self._show_current()
        self.entry_model.refresh()
        self._sync_controls()

    # -------------------- Single-item cloud actions --------------------

    def _action_error_text(self, err) -> str:
        text = str(err or "").strip()
        markers = (
            "腾讯文档", "本地", "云端", "封面", "图片", "字段", "备注", "正文", "作者",
            "快照", "校验", "上云", "记录", "刷新", "标题", "日期", "链接", "身份",
            "导出目录", "核对", "人工", "停止", "未刷新", "目标", "阻止", "未写入", "授权",
            "官方接口", "ret=", "另一个上传任务", "未确认", "未完成",
        )
        if text and any(marker in text for marker in markers):
            if len(text) <= 240:
                return text
            return text[:237] + "…"
        return "操作未完成，请重新比对后再试"

    def _on_action_progress(self, event):
        if self._closed or not isinstance(event, dict):
            return
        if "__queue_key__" in event:
            payload = dict(event)
            key = payload.pop("__queue_key__", None)
            task = self._cover_active.get(key)
            if task is not None:
                task.progress = payload
                message = str(payload.get("message") or "").strip()
                if message and self._view_candidate is task.candidate:
                    self.note_label.setText(message)
                self._update_progress()
            return
        if self._mode != "running" or self._action_kind != "cover":
            return
        self._action_progress = dict(event)
        message = str(event.get("message") or "").strip()
        if message:
            self.note_label.setText(message)
        self._update_progress()

    def _finish_cloud_action(self, candidate):
        self._mode = "ready" if self._plan is not None else "idle"
        self._action_kind = ""
        self._action_candidate = None
        self._action_progress = None
        self._action_cover_mode = "append"
        self._action_row_kind = "cover"
        self._action_rule = None
        self._action_manual_remark = ""
        self._action_row_kind = "cover"
        self._action_rule = None
        self._action_manual_remark = ""
        self._upload_outcome = None
        if isinstance(self._view_candidate, upload_plan.LocalUploadCandidate):
            self._render_candidate(self._view_candidate)
        self.entry_model.refresh()
        self._sync_controls()
        if candidate is None:
            return

    def _next_actionable_upload_candidate(self, current):
        """按当前筛选/排序顺序找下一条未完成且未在排队中的条目，末尾回到开头。"""
        if not isinstance(self._plan, upload_plan.LocalUploadPlan):
            return None
        entries = list(self._entry_candidates)
        if not entries:
            return None
        current_key = self._upload_key(current) if isinstance(
            current, upload_plan.LocalUploadCandidate) else None
        start = None
        for index, item in enumerate(entries):
            if item is current or (current_key is not None
                                   and isinstance(item, upload_plan.LocalUploadCandidate)
                                   and self._upload_key(item) == current_key):
                start = index
                break
        if start is None:
            ordered = entries
        else:
            ordered = entries[start + 1:] + entries[:start]
        for item in ordered:
            if not isinstance(item, upload_plan.LocalUploadCandidate):
                continue
            key = self._upload_key(item)
            if key in self._upload_results:
                continue
            if self._cover_task_for_key(key) is not None:
                continue
            return item
        return None

    def _select_next_upload_candidate(self) -> bool:
        if self._mode != "ready" or not isinstance(self._plan, upload_plan.LocalUploadPlan):
            return False
        target = self._next_actionable_upload_candidate(self._view_candidate)
        if target is None:
            return False
        self._clear_cover_confirm()
        self._view_candidate = target
        row = self._visible_index.get(id(target))
        if row is not None:
            self.entries_table.selectRow(row)
            self.entries_table.scrollTo(self.entry_model.index(row, 0))
        self._render_candidate(target)
        label = backfill.PLATFORM_LABELS.get(target.platform, target.platform)
        self.note_label.setText(
            f"已切换到下一条：{label} · {target.publish_date or '日期未知'} · "
            f"{_one_line(target.title, 24)}（{self._display_status(target)}）；请确认后写入。")
        self._sync_controls()
        return True

    def _start_upload_action(self):
        if self._mode != "ready" or not isinstance(self._plan, upload_plan.LocalUploadPlan):
            return
        candidate = self._view_candidate
        if not isinstance(candidate, upload_plan.LocalUploadCandidate):
            return
        key = self._upload_key(candidate)
        if key in self._upload_results or self._cover_task_for_key(key) is not None:
            if not self._select_next_upload_candidate() and key in self._upload_results:
                self.note_label.setText("当前筛选下没有待处理的下一条。")
                self._sync_controls()
            return
        mode = self._cover_mode()
        rule = self._effective_rule(candidate) if self._combined_actions else None
        manual = self._manual_remarks.get(key, "") if self._combined_actions else ""
        try:
            if self._combined_actions and candidate.status != upload_plan.STATUS_UPLOAD:
                reason = upload_action.row_update_block_reason(
                    self._plan, candidate, mode=mode,
                    field_rule=rule, manual_remark=manual)
                if reason:
                    raise upload_action.UploadActionError(reason)
                entry = None
            else:
                reason = upload_action.upload_block_reason(
                    self._plan, candidate, mode=mode)
                if reason:
                    raise upload_action.UploadActionError(reason)
                if candidate.status == upload_plan.STATUS_UPLOAD:
                    entry = upload_action.entry_from_candidate(self._plan, candidate)
                elif candidate.status in (upload_plan.STATUS_MISSING_COVER,
                                          upload_plan.STATUS_COVER_MISMATCH):
                    entry = None
                else:
                    raise upload_action.UploadActionError("该条目状态不支持上云写操作")
        except Exception as err:
            self._clear_cover_confirm()
            self.note_label.setText("不能执行：" + self._action_error_text(err))
            self._sync_controls()
            return
        if candidate.status == upload_plan.STATUS_UPLOAD:
            self._clear_cover_confirm()
            self._begin_upload_action(candidate, entry)
            return
        action_kind = self._primary_action_kind(candidate) if self._combined_actions else "cover"
        if self._combined_actions:
            rule_sig = rule.signature(manual)
            if not self._cover_confirm_pending(candidate, mode):
                self._confirm_cover_key = key
                self._confirm_cover_mode = mode
                self._confirm_action_kind = action_kind
                self._confirm_rule_sig = rule_sig
                changes = self._effective_text_changes(candidate, rule)
                field_text = "、".join(change["label"] for change in changes)
                if action_kind == "text":
                    if changes:
                        prompt = (
                            f"请再次点击同一按钮确认：回填云端第 {candidate.cloud_row_no} 行"
                            f"选中的 {len(changes)} 个字段（{field_text}），并追加"
                            "「自动推送程序更改YYYY-MM-DD HH:mm:ss」备注后读回校验；本次尚未写入。")
                    else:
                        prompt = (
                            f"请再次点击同一按钮确认：向云端第 {candidate.cloud_row_no} 行"
                            "写入手工备注并追加「自动推送程序更改YYYY-MM-DD HH:mm:ss」"
                            "备注后读回校验；本次尚未写入。")
                else:
                    parts = []
                    if candidate.status == upload_plan.STATUS_COVER_MISMATCH:
                        parts.append(
                            f"用本地全部 {len(candidate.local_image_files)} 张图片覆盖云端封面")
                    else:
                        parts.append(
                            f"追加缺少的 {max(1, candidate.missing_image_count)} 张图片")
                    if changes:
                        parts.append(f"回填 {len(changes)} 个选中字段（{field_text}）")
                    if manual.strip():
                        parts.append("写入手工备注")
                    parts.append("追加「自动推送程序更改YYYY-MM-DD HH:mm:ss」备注")
                    prompt = (
                        "请再次点击同一按钮确认：向云端第 "
                        f"{candidate.cloud_row_no} 行" + "、".join(parts)
                        + "并读回校验；本次尚未写入。")
                self.note_label.setText(prompt)
                self._render_candidate(candidate)
                self._sync_controls()
                return
            self._clear_cover_confirm()
            if self._queue_mode:
                self._enqueue_cover_action(
                    candidate, mode, rule=rule, manual_remark=manual,
                    action=action_kind)
            else:
                self._begin_cover_action(
                    candidate, mode, rule=rule, manual_remark=manual,
                    action=action_kind)
            return
        if candidate.status in (upload_plan.STATUS_MISSING_COVER,
                                upload_plan.STATUS_COVER_MISMATCH):
            if not self._cover_confirm_pending(candidate, mode):
                self._confirm_cover_key = key
                self._confirm_cover_mode = mode
                replace = mode == "replace"
                local_n = len(candidate.local_image_files)
                cloud_n = max(0, int(candidate.cloud_image_count or 0))
                if replace:
                    prompt = (
                        f"请再次点击同一按钮确认：用本地全部 {local_n} 张图片覆盖云端第 "
                        f"{candidate.cloud_row_no} 行已有 {cloud_n} 张封面图并读回校验；"
                        "会替换云端旧图，其它字段不变，本次尚未写入。")
                else:
                    prompt = (
                        f"请再次点击同一按钮确认：向云端第 {candidate.cloud_row_no} 行追加缺少的 "
                        f"{max(1, candidate.missing_image_count)} 张图片并读回校验；"
                        "保留云端已有图片，本次尚未写入。")
                self.note_label.setText(prompt)
                self._render_candidate(candidate)
                self._sync_controls()
                return
            self._clear_cover_confirm()
            if self._queue_mode:
                self._enqueue_cover_action(candidate, mode)
            else:
                self._begin_cover_action(candidate, mode)
            return
        self._clear_cover_confirm()
        self._begin_upload_action(candidate, entry)

    def _ask_cover_confirm(self, candidate, mode: str = "append") -> bool:
        if self._confirm_cover is not None:
            try:
                accepts_mode = False
                try:
                    parameters = inspect.signature(self._confirm_cover).parameters.values()
                    accepts_mode = any(
                        parameter.name == "mode"
                        or parameter.kind is inspect.Parameter.VAR_KEYWORD
                        for parameter in parameters)
                except (TypeError, ValueError):
                    accepts_mode = False
                if accepts_mode:
                    return bool(self._confirm_cover(candidate, mode=mode))
                return bool(self._confirm_cover(candidate))
            except Exception:
                return False
        replace = mode == "replace"
        local_n = len(candidate.local_image_files)
        cloud_n = max(0, int(candidate.cloud_image_count or 0))
        box = QMessageBox(self)
        if replace:
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("覆盖云端封面图")
            mismatch_n = int(getattr(candidate, "cloud_mismatch_count", 0) or 0)
            mismatch_line = ""
            if mismatch_n:
                examples = "、".join(getattr(candidate, "cloud_mismatch_titles", ())[:2])
                mismatch_line = (f"封面异常：云端 {mismatch_n} 张图片日期/标题与本条不符"
                                 + (f"（{examples}）" if examples else "") + "\n")
            files_text = "\n".join(f"  {path}" for path in candidate.local_image_files[:4])
            if len(candidate.local_image_files) > 4:
                files_text += f"\n  … 其余 {len(candidate.local_image_files) - 4} 张"
            box.setText(
                f"确认用本地全部 {local_n} 张图片覆盖替换云端已有 {cloud_n} 张封面图，并读回校验？")
            box.setInformativeText(
                f"《封茗囧菌数据汇总库》官方动态 · 第 {candidate.cloud_row_no} 行\n"
                f"记录 {candidate.cloud_record_id} · {_one_line(candidate.title, 60)}\n"
                f"本地 {local_n} 张 / 云端 {cloud_n} 张\n{mismatch_line}"
                f"将写入的本地文件：\n{files_text}\n\n"
                "覆盖会整列替换该行「封面图」为本地图片，云端原图片将被替换（其它字段不变）；"
                "此操作不会保留云端旧图。\n"
                "单张超过约 10 MiB 的 JPEG 会在内存中保持分辨率，按不超过上限的最高质量档位"
                "压缩后再上传（紧贴上限，不会过度压缩；不改本地原图）。\n"
                "确认后先实时核验该行并登记覆盖校验凭证；写入后读回核对图片数量、标题顺序及"
                "旧图已移除；不批量、不修改本地已获取数据。")
            cancel_button = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            confirm_button = box.addButton("覆盖封面图", QMessageBox.ButtonRole.AcceptRole)
        else:
            missing_n = max(1, candidate.missing_image_count)
            missing_files = candidate.local_image_files[-missing_n:]
            files_text = "\n".join(f"  {path}" for path in missing_files[:4])
            if len(missing_files) > 4:
                files_text += f"\n  … 其余 {len(missing_files) - 4} 张"
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("补缺少图片到腾讯文档")
            box.setText(f"确认向云端已有行追加缺少的 {missing_n} 张图片，并读回校验？")
            box.setInformativeText(
                f"《封茗囧菌数据汇总库》官方动态 · 第 {candidate.cloud_row_no} 行\n"
                f"记录 {candidate.cloud_record_id} · {_one_line(candidate.title, 60)}\n"
                f"本地 {local_n} 张 / 云端 {cloud_n} 张（缺 {missing_n} 张）\n"
                f"待追加文件：\n{files_text}\n\n"
                "单张超过约 10 MiB 的 JPEG 会在内存中保持分辨率，按不超过上限的最高质量档位"
                "压缩后再上传（紧贴上限，不会过度压缩；不改本地原图）。\n"
                "确认后先实时核验该行并登记补图校验凭证；为避免云端旧图片 ID 失效，"
                "会重新上传云端已有图片，再与缺少图片一起写回「封面图」字段（保留已有图片内容和其它字段），"
                "写入后读回核对；不批量、不修改本地已获取数据。")
            cancel_button = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            confirm_button = box.addButton("补缺少图片", QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(cancel_button)
        box.exec()
        return box.clickedButton() is confirm_button

    def _begin_upload_action(self, candidate, entry):
        self._mode = "running"
        self._action_kind = "upload"
        self._action_candidate = candidate
        self._upload_outcome = None
        self._cancel = Event()
        self._action_progress = {
            "phase": "checking", "done": 0, "total": None,
            "message": "正在实时核验本条官方动态（只读云端最新记录）…",
        }
        self.note_label.setText(
            "正在实时核验本条官方动态（只读云端最新记录）…"
            "确认窗可补改可写字段，提交后单条上传图片并读回。")
        self.entry_model.refresh()
        self._sync_controls()

        def on_result(receipt, error):
            if not self._closed and self._action_candidate is candidate:
                self._upload_outcome = (receipt, error)

        def on_finished():
            self._upload_action_finished(candidate)

        try:
            handler = self._upload_handler
            if handler is None:
                from gui_qt.tcdoc_upload_dialog import start_upload_review
                parent = self.parent()
                app = getattr(parent, "app", None)
                if app is None:
                    raise upload_action.UploadActionError("上传窗口未连接主程序，请从资产页重新打开")
                started = start_upload_review(
                    parent, app, [entry], single=True,
                    on_finished=on_finished, on_result=on_result)
            else:
                started = handler([entry], on_result, on_finished)
        except Exception as err:
            if self._action_candidate is candidate:
                self._finish_cloud_action(candidate)
                self.note_label.setText("上传未启动：" + self._action_error_text(err))
            return
        if not started and self._action_candidate is candidate:
            self._finish_cloud_action(candidate)
            self.note_label.setText("上传未启动（可能已有上传任务正在进行），本条未写入。")

    def _upload_action_finished(self, candidate):
        if self._closed or self._action_candidate is not candidate:
            return
        outcome = self._upload_outcome
        self._finish_cloud_action(candidate)
        key = self._upload_key(candidate)
        if outcome is None:
            self.note_label.setText(
                "未上传：已取消核验/确认，或云端已存在可核验条目；本条未标记完成，可重新选择后再试。")
            return
        receipt, error = outcome
        if error or not receipt:
            self.note_label.setText(
                "上传失败：" + self._action_error_text(error)
                + "。请先核对云端结果，再决定是否重新核验；不会自动重试。")
            return
        added = receipt.get("added") or []
        skipped = receipt.get("skipped") or []
        verified = (isinstance(added, list) and len(added) == 1
                    and isinstance(added[0], dict) and bool(added[0].get("verified")))
        if verified:
            record_id = str(added[0].get("record_id") or "")
            detail = "已新增并读回校验通过" + (f"（记录 {record_id}）" if record_id else "")
            self._upload_results[key] = ("已上传", detail)
            images = receipt.get("uploaded_images")
            extra = f"，上传图片 {images} 张" if isinstance(images, int) and images else ""
            self.note_label.setText(f"已上传本条并读回校验通过：新增 1 条{extra}。未修改本地已获取数据。")
        elif not added and skipped:
            self._upload_results[key] = ("云端已有", "云端已有同身份记录，未重复新增")
            self.note_label.setText("云端已有同身份记录，本次未重复新增；未修改本地已获取数据。")
        else:
            self.note_label.setText(
                "上传未通过读回核验：本条未标记完成，请先核对云端结果，再决定是否重新核验。")
        self._render_candidate(self._view_candidate)
        self.entry_model.refresh()
        self._sync_controls()

    def _begin_cover_action(self, candidate, mode: str = "append", *, rule=None,
                            manual_remark: str = "", action: str = "cover"):
        replace = mode == "replace"
        self._mode = "running"
        self._action_kind = "cover"
        self._action_row_kind = action or "cover"
        self._action_cover_mode = mode
        self._action_candidate = candidate
        self._action_rule = rule
        self._action_manual_remark = manual_remark
        self._cancel = Event()
        local_total = len(getattr(candidate, "local_image_files", ()) or ())
        if self._combined_actions and action == "text":
            self._action_progress = {
                "phase": "checking", "done": 0, "total": None,
                "message": "正在实时核验云端该行并准备回填选中字段…",
            }
        else:
            self._action_progress = {
                "phase": "checking", "done": 0, "total": local_total or None,
                "message": (
                    "步骤 1/5 · 正在实时核验云端该行并准备覆盖为本地全部图片…"
                    if replace else
                    "步骤 1/5 · 正在实时核验云端该行并读取云端已有图片…"),
            }
        if self._combined_actions and action == "text":
            self.note_label.setText(
                "正在实时核验云端该行并准备回填勾选字段，写入备注更改记录…"
                "单条写入，完成后读回校验。")
        else:
            self.note_label.setText(
                "正在实时核验云端该行（匹配唯一记录）并准备用本地全部图片覆盖封面…"
                "单条写入，完成后读回校验。"
                if replace else
                "正在实时核验云端该行（匹配唯一记录）并准备追加缺少图片…"
                "单条写入，完成后读回校验。")
        self.entry_model.refresh()
        self._sync_controls()
        plan = self._plan

        def on_progress(event):
            if self._closed:
                return
            try:
                self.action_progress.emit(dict(event) if isinstance(event, dict)
                                          else {"message": str(event)})
            except RuntimeError:
                pass

        def run_cover():
            try:
                kwargs = {"cancel": self._cancel.is_set}
                try:
                    parameters = inspect.signature(self._cover_applier).parameters.values()
                    if any(parameter.name == "progress"
                           or parameter.kind is inspect.Parameter.VAR_KEYWORD
                           for parameter in parameters):
                        kwargs["progress"] = on_progress
                    if any(parameter.name == "mode"
                           or parameter.kind is inspect.Parameter.VAR_KEYWORD
                           for parameter in parameters):
                        kwargs["mode"] = mode
                    if any(parameter.name == "field_rule"
                           or parameter.kind is inspect.Parameter.VAR_KEYWORD
                           for parameter in parameters):
                        kwargs["field_rule"] = getattr(self, "_action_rule", None)
                    if any(parameter.name == "manual_remark"
                           or parameter.kind is inspect.Parameter.VAR_KEYWORD
                           for parameter in parameters):
                        kwargs["manual_remark"] = getattr(
                            self, "_action_manual_remark", "")
                except (TypeError, ValueError):
                    pass
                outcome = self._cover_applier(plan, candidate, **kwargs)
            except Exception as exc:
                receipt = getattr(exc, "receipt", None)
                return {
                    "__upload_action__": True, "ok": False,
                    "error": str(exc) or "图片补写失败",
                    "unknown": (upload_action.is_unknown_write_error(exc)
                                or bool(isinstance(receipt, dict)
                                        and receipt.get("unknown_record_outcome"))),
                }
            return {"__upload_action__": True, "ok": True, "result": outcome}

        try:
            task = run_bg(run_cover, self._cover_action_done, owner=self)
        except Exception:
            task = None
        if task is None:
            self._cover_action_done(None, "封面任务未启动，请重试")

    def _cover_outcome(self, candidate, mode, result, err, cancelled, unknown_from_worker):
        replace = mode == "replace"
        is_text_action = (getattr(self, "_combined_actions", False)
                          and candidate.status == upload_plan.STATUS_TEXT_BACKFILL)
        action_label = ("字段回填" if is_text_action
                        else ("封面覆盖" if replace else "图片追加"))
        failure_base = "字段回填" if is_text_action else (
            "封面覆盖" if replace else "补缺少图片")
        key = self._upload_key(candidate)
        receipt = getattr(err, "receipt", None)
        unknown = (unknown_from_worker or upload_action.is_unknown_write_error(err)
                   or bool(isinstance(receipt, dict)
                           and receipt.get("unknown_record_outcome")))
        safe_error = self._action_error_text(err) if err else ""
        if err:
            if unknown:
                detail = safe_error or "写入结果未知或回执异常"
                self._upload_results[key] = ("需人工核对", detail + "；不会自动重试")
                return (f"{action_label}结果未知或回执异常：" + detail
                        + "。请立即人工核对腾讯文档；已停止，不会自动重试。")
            if cancelled:
                return f"已停止：{action_label}未完成，未进入下一条。"
            failure_label = f"{failure_base}失败："
            return f"{failure_label}{safe_error}。未进入下一条，可核对后重试。"
        if not isinstance(result, dict):
            failure_label = f"{failure_base}失败："
            return failure_label + "未返回可核对结果，请先核对云端；本条未标记完成。"
        updated = int(result.get("updated") or 0)
        record_ids = [str(value) for value in result.get("record_ids") or []]
        skipped = int(result.get("skipped") or 0)
        action = str(result.get("action") or "")
        if result.get("partial"):
            detail = str(result.get("partial_error") or "后续字段/备注未完成")
            if str(result.get("partial_stage") or "") == "cover_after_text":
                fields = [str(name) for name in result.get("fields_written") or []]
                prefix = "、".join(fields) + "已回填并读回" if fields else "字段已回填并读回"
                if result.get("unknown_record_outcome"):
                    self._upload_results[key] = (
                        "需人工核对", f"{prefix}，但封面/图片未确认：{detail}；不会自动重试")
                    return (f"{prefix}，但封面/图片未确认：{detail}。"
                            "请立即人工核对腾讯文档；已停止，不会自动重试。")
                self._upload_results[key] = (
                    "字段已回填，封面待处理",
                    f"{prefix}，但封面/图片未写入：{detail}；请刷新后重新比对再补图")
                return (f"{prefix}，但封面/图片未写入：{detail}。"
                        "请重新读取云端比对后再处理图片。")
            self._upload_results[key] = (
                "需人工核对",
                f"图片已写入并读回，但后续字段/备注未完成：{detail}；已停止，不会自动重试")
            total = int(result.get("total_images") or 0)
            if total >= 0 and candidate.cloud_row is not None:
                self._upload_cloud_counts[key] = total
            return (
                f"图片已写入并读回，但后续字段/备注未完成：{detail}。"
                "请立即人工核对腾讯文档；已停止，不会自动重试。")
        text_only = (action in ("text", "remark")
                     or (candidate.status == upload_plan.STATUS_TEXT_BACKFILL
                         and "fields_written" in result))
        if text_only:
            if updated == 1 and record_ids == [str(candidate.cloud_record_id)]:
                fields = [str(name) for name in result.get("fields_written") or []]
                summary = str(result.get("summary") or "").strip()
                remark_suffix = ("并追加更改备注" if result.get("remark_updated") else "")
                if fields:
                    detail = (f"已回填 {'、'.join(fields)}{remark_suffix}、读回校验"
                              f"（云端第 {candidate.cloud_row_no} 行）")
                else:
                    detail = (summary or "已写入手工/更改备注并读回校验"
                              f"（云端第 {candidate.cloud_row_no} 行）")
                self._upload_results[key] = ("已回填", detail)
                self._completed_cover_keys.add(key)
                self._cleared_cover_keys.discard(key)
                note = summary or (
                    ("已回填选中字段：" + "、".join(fields) if fields else "已写入备注")
                    + "并追加更改备注，读回校验通过")
                return note + "。未修改本地已获取数据。"
            if not updated and skipped:
                summary = str(result.get("summary") or "云端字段与本地一致，无需回填")
                self._upload_results[key] = ("云端已有", summary)
                return summary + "；未修改其它内容。"
            if updated:
                self._upload_results[key] = (
                    "需人工核对", "回执与目标记录不一致，已停止且不会自动重试")
                return ("字段回填回执与目标记录不一致：请立即人工核对腾讯文档；"
                        "已停止，不会自动重试。")
            summary = str(result.get("summary") or "未返回更新结果")
            return "字段回填未通过校验：" + summary + "。本条未标记完成，请先核对云端。"
        if updated == 1 and record_ids == [str(candidate.cloud_record_id)]:
            total = int(result.get("total_images") or 0)
            fields = [str(name) for name in result.get("fields_written") or []]
            remark_updated = bool(result.get("remark_updated"))
            remark_text = "；已追加更改备注" if remark_updated else ""
            if replace:
                replaced = int(result.get("replaced_count") or 0)
                if fields:
                    status_label = "已覆盖并回填"
                    detail = (f"已覆盖为本地 {total} 张图片并回填 {'、'.join(fields)}、读回校验"
                              f"（云端第 {candidate.cloud_row_no} 行；原 {replaced} 张已替换）")
                else:
                    status_label = "已覆盖"
                    detail = (f"已覆盖为本地 {total} 张图片并读回校验"
                              f"（云端第 {candidate.cloud_row_no} 行；原 {replaced} 张已替换）"
                              + ("；已追加更改备注" if remark_updated else ""))
                self._upload_results[key] = (status_label, detail)
                if total >= 0:
                    self._upload_cloud_counts[key] = total
                    self._completed_cover_keys.add(key)
                    self._cleared_cover_keys.discard(key)
                extra_text = (f"；并回填 {'、'.join(fields)}" if fields else "")
                return (f"已用本地 {total} 张图片覆盖云端封面并读回校验通过；"
                        f"原 {replaced} 张已替换{extra_text}{remark_text}，其它字段未超出勾选范围。")
            appended = int(result.get("appended_count") or 0)
            if fields:
                status_label = "已补图并回填"
                detail = (f"已追加 {appended} 张图片并回填 {'、'.join(fields)}、读回校验"
                          f"（云端第 {candidate.cloud_row_no} 行；云端共 {total} 张）")
            else:
                status_label = "已补图"
                detail = (f"已追加 {appended} 张图片并读回校验"
                          f"（云端第 {candidate.cloud_row_no} 行；云端共 {total} 张）"
                          + ("；已追加更改备注" if remark_updated else ""))
            self._upload_results[key] = (status_label, detail)
            if total >= 0:
                self._upload_cloud_counts[key] = total
                self._completed_cover_keys.add(key)
                self._cleared_cover_keys.discard(key)
            extra_text = (f"；并回填 {'、'.join(fields)}" if fields else "")
            return (f"已追加缺少的 {appended} 张图片并读回校验通过；"
                    f"云端共 {total} 张{extra_text}{remark_text}，已有图片与其它字段保留。")
        if not updated and skipped:
            self._upload_results[key] = ("云端已有", "云端图片数量已不少于本地，未重复追加")
            return "云端图片数量已不少于本地，本次未重复追加；未修改其它内容。"
        if updated:
            self._upload_results[key] = ("需人工核对", "回执与目标记录不一致，已停止且不会自动重试")
            return (f"{action_label}回执与目标记录不一致：请立即人工核对腾讯文档；"
                    "已停止，不会自动重试。")
        summary = str(result.get("summary") or "未返回更新结果")
        failure_label = "封面覆盖" if replace else "补缺少图片"
        return failure_label + "未通过校验：" + summary + "。本条未标记完成，请先核对云端。"

    def _cover_action_done(self, result, err):
        if self._closed:
            return
        candidate = self._action_candidate
        mode = getattr(self, "_action_cover_mode", "append")
        if not isinstance(candidate, upload_plan.LocalUploadCandidate):
            self._finish_cloud_action(None)
            return
        envelope = result if isinstance(result, dict) and result.get("__upload_action__") else None
        unknown_from_worker = False
        if envelope is not None:
            if envelope.get("ok"):
                result = envelope.get("result")
                err = None
            else:
                result = None
                err = str(envelope.get("error") or "图片补写失败")
                unknown_from_worker = bool(envelope.get("unknown"))
        cancelled = bool(err) and self._cancel.is_set()
        self._finish_cloud_action(candidate)
        self.note_label.setText(
            self._cover_outcome(candidate, mode, result, err, cancelled, unknown_from_worker))
        if self._view_candidate is candidate:
            self._render_candidate(candidate)
        self.entry_model.refresh()
        self._sync_controls()

    # -------------------- Queue mode (parallel covers) --------------------

    def _cover_task_for_key(self, key):
        task = self._cover_active.get(key)
        if task is not None:
            return task
        for pending in self._cover_pending:
            if pending.key == key:
                return pending
        return None

    def _cover_has_record_task(self, candidate) -> bool:
        if not candidate.cloud_record_id:
            return False
        target = (str(candidate.platform), str(candidate.cloud_record_id))
        for task in self._cover_active.values():
            if (str(task.candidate.platform),
                    str(task.candidate.cloud_record_id)) == target:
                return True
        return any((str(task.candidate.platform),
                    str(task.candidate.cloud_record_id)) == target
                   for task in self._cover_pending)

    def _enqueue_cover_action(self, candidate, mode: str = "append", *, rule=None,
                              manual_remark: str = "", action: str = "cover"):
        key = self._upload_key(candidate)
        if key in self._upload_results or self._cover_task_for_key(key) is not None:
            return
        if self._cover_has_record_task(candidate):
            self.note_label.setText(
                "该云端记录已有排队或执行中的任务，未重复加入；请等待这一条读回完成。")
            self._sync_controls()
            return
        task = _CoverQueueTask(
            key=key, candidate=candidate, mode=mode, action=action or "cover",
            rule=rule, manual_remark=manual_remark)
        self._cover_pending.append(task)
        self.note_label.setText(
            f"已加入排队：{_one_line(candidate.title, 24)}（当前处理 "
            f"{len(self._cover_active)} 条、等待 {len(self._cover_pending)} 条，"
            f"最多 {_MAX_PARALLEL_COVERS} 条并行）；可继续筛选下一条。")
        self._pump_cover_queue()
        self.entry_model.refresh()
        if self._view_candidate is candidate:
            self._render_candidate(candidate)
        self._sync_controls()

    def _pump_cover_queue(self):
        if self._closed:
            return
        while len(self._cover_active) < _MAX_PARALLEL_COVERS and self._cover_pending:
            task = self._cover_pending.pop(0)
            self._cover_active[task.key] = task
            self._launch_cover_task(task)

    def _launch_cover_task(self, task: _CoverQueueTask):
        plan = self._plan
        candidate = task.candidate
        mode = task.mode
        key = task.key

        def on_progress(event):
            if self._closed:
                return
            payload = dict(event) if isinstance(event, dict) else {"message": str(event)}
            payload["__queue_key__"] = key
            try:
                self.action_progress.emit(payload)
            except RuntimeError:
                pass

        def run_cover():
            try:
                kwargs = {"cancel": task.cancel.is_set}
                try:
                    parameters = inspect.signature(self._cover_applier).parameters.values()
                    if any(parameter.name == "progress"
                           or parameter.kind is inspect.Parameter.VAR_KEYWORD
                           for parameter in parameters):
                        kwargs["progress"] = on_progress
                    if any(parameter.name == "mode"
                           or parameter.kind is inspect.Parameter.VAR_KEYWORD
                           for parameter in parameters):
                        kwargs["mode"] = mode
                    if any(parameter.name == "queue_lock"
                           or parameter.kind is inspect.Parameter.VAR_KEYWORD
                           for parameter in parameters):
                        kwargs["queue_lock"] = self._cover_commit_lock
                    if any(parameter.name == "field_rule"
                           or parameter.kind is inspect.Parameter.VAR_KEYWORD
                           for parameter in parameters):
                        kwargs["field_rule"] = task.rule
                    if any(parameter.name == "manual_remark"
                           or parameter.kind is inspect.Parameter.VAR_KEYWORD
                           for parameter in parameters):
                        kwargs["manual_remark"] = task.manual_remark
                except (TypeError, ValueError):
                    pass
                outcome = self._cover_applier(plan, candidate, **kwargs)
            except Exception as exc:
                receipt = getattr(exc, "receipt", None)
                return {
                    "__upload_action__": True, "ok": False,
                    "error": str(exc) or "图片补写失败",
                    "unknown": (upload_action.is_unknown_write_error(exc)
                                or bool(isinstance(receipt, dict)
                                        and receipt.get("unknown_record_outcome"))),
                }
            return {"__upload_action__": True, "ok": True, "result": outcome}

        try:
            task_handle = run_bg(
                run_cover,
                lambda result, err, t=task: self._cover_queue_task_done(t, result, err),
                owner=self)
        except Exception:
            task_handle = None
        if task_handle is None:
            self._cover_queue_task_done(
                task, None, "封面任务未启动，请重试")

    def _cover_queue_task_done(self, task: _CoverQueueTask, result, err):
        if self._closed:
            return
        if self._cover_active.pop(task.key, None) is None:
            return
        candidate = task.candidate
        mode = task.mode
        envelope = result if isinstance(result, dict) and result.get("__upload_action__") else None
        unknown_from_worker = False
        if envelope is not None:
            if envelope.get("ok"):
                result = envelope.get("result")
                err = None
            else:
                result = None
                err = str(envelope.get("error") or "图片补写失败")
                unknown_from_worker = bool(envelope.get("unknown"))
        cancelled = bool(err) and task.cancel.is_set()
        message = self._cover_outcome(candidate, mode, result, err, cancelled, unknown_from_worker)
        self.note_label.setText("排队任务：" + message)
        self._pump_cover_queue()
        self.entry_model.refresh()
        if self._view_candidate is candidate:
            self._render_candidate(candidate)
        self._sync_controls()

    def _clearable_cover_keys(self) -> set[tuple]:
        return {key for key, (status, _detail) in self._upload_results.items()
                if status in ("已补图", "已补封面", "已覆盖", "已回填",
                              "已补图并回填", "已覆盖并回填")
                and key not in self._cleared_cover_keys}

    def _clear_completed_covers(self):
        if (self._mode not in ("ready", "done")
                or not isinstance(self._plan, upload_plan.LocalUploadPlan)):
            return
        keys = self._clearable_cover_keys()
        if not keys:
            return
        self._cleared_cover_keys.update(keys)
        has_text_result = any(
            self._upload_results.get(key, ("", ""))[0] in (
                "已回填", "已补图并回填", "已覆盖并回填") for key in keys)
        kind_label = "已处理" if has_text_result else "已补图"
        self._refresh_visible_entries()
        if self._entry_candidates:
            self._view_candidate = self._entry_candidates[0]
            self.entries_table.selectRow(0)
            self._render_candidate(self._view_candidate)
            self.note_label.setText(
                f"已清除 {len(keys)} 条{kind_label}条目（仅从当前列表移除，未改动云端或本地数据）；"
                "请继续确认下一条。")
        else:
            self._view_candidate = None
            self.entries_table.clearSelection()
            self._render_candidate(None)
            self._set_diff_text(
                f"已清除所有{kind_label}条目；当前筛选下没有剩余的待处理条目。")
            self.note_label.setText(
                f"已清除 {len(keys)} 条{kind_label}条目（仅从当前列表移除，未改动云端或本地数据）。")
        self.entry_model.refresh()
        self._sync_controls()

    # -------------------- Applying one entry --------------------

    def _start_apply(self):
        if isinstance(self._plan, upload_plan.LocalUploadPlan):
            self._start_upload_action()
            return
        if (self._mode != "ready" or not isinstance(self._plan, backfill.BackfillPlan)
                or self._view_candidate is not self._current_candidate
                or self._current_candidate is None):
            return
        candidate = self._current_candidate
        self._mode = "running"
        self._cancel = Event()
        self.note_label.setText("正在校验并回录本条：复核本地 → 单条写入 → 读回逐字段校验…")
        self.entry_model.refresh()
        self._sync_controls()
        plan = self._plan
        try:
            task = run_bg(
                lambda: self._applier(plan, candidate, cancel=self._cancel.is_set),
                self._apply_done, owner=self)
        except Exception:
            task = None
        if task is None:
            self._apply_done(None, "回录任务未启动，请重试")

    def _skip_current(self):
        if (self._mode != "ready" or self._current_candidate is None
                or self._view_candidate is not self._current_candidate):
            return
        candidate = self._current_candidate
        key = self._candidate_key(candidate)
        self._processed.add(key)
        self._result_status[key] = "已跳过"
        self._manual_skipped += 1
        self._advance("已跳过本条，未写入")

    def _request_stop(self):
        if self._cover_active or self._cover_pending:
            pending_n = len(self._cover_pending)
            self._cover_pending.clear()
            for task in self._cover_active.values():
                task.cancel.set()
            self.stop_button.setEnabled(False)
            self.note_label.setText(
                f"正在停止并行任务：已取消等待 {pending_n} 条，等待正在写入的 "
                f"{len(self._cover_active)} 条收尾；若已开始写入不会自动重试。")
            self.entry_model.refresh()
            self._update_progress()
            return
        if self._mode not in ("scanning", "running"):
            return
        if self._action_kind == "upload":
            self.note_label.setText("正在核验或上传本条，请等待当前操作完成。")
            return
        self._cancel.set()
        self.stop_button.setEnabled(False)
        if self._mode == "scanning":
            self.note_label.setText("正在停止比对…")
        elif self._action_kind == "cover":
            if self._combined_actions and getattr(self, "_action_row_kind", "cover") == "text":
                waiting = "字段回填"
            else:
                cover_mode = getattr(self, "_action_cover_mode", "append") or "append"
                waiting = "封面覆盖" if cover_mode == "replace" else "图片追加"
            self.note_label.setText(f"正在等待当前{waiting}收尾；若已开始写入不会自动重试。")
        else:
            self.note_label.setText("正在等待本条收尾，尚未进入下一条。")

    def _apply_done(self, result, err):
        if self._closed:
            return
        candidate = self._current_candidate
        if err and self._cancel.is_set():
            result = backfill.BackfillResult(1, 0, 0, True, 0)
            err = None
        if err or result is None:
            self._mode = "ready"
            self.note_label.setText(
                "回录失败：" + self._error_text(err) + "。本条未通过校验，未进入下一条；"
                "可重试本条，或关闭后重新打开回录窗口核对。")
            self._show_current()
            self.entry_model.refresh()
            self._sync_controls()
            return
        if result.cancelled:
            self._mode = "ready"
            self.note_label.setText("已停止：本条未回录，未进入下一条。")
            self._show_current()
            self.entry_model.refresh()
            self._sync_controls()
            return
        if candidate is None:
            self._mode = "failed"
            self.note_label.setText("回录失败：当前条目状态异常。")
            self._sync_controls()
            return
        key = self._candidate_key(candidate)
        if result.completed:
            self._processed.add(key)
            self._result_status[key] = "已回录"
            self._completed += 1
            self._files_written += int(result.files_written or 0)
            title = _one_line(candidate.title, 24)
            self._advance(f"已回录并校验通过：{title}")
            return
        if result.skipped_existing:
            self._processed.add(key)
            self._result_status[key] = "本地已有"
            self._skipped_existing += 1
            self._advance("本地已有本条，已复核并跳过")
            return
        self._mode = "ready"
        self.note_label.setText("回录失败：本条未返回校验通过结果，未进入下一条。")
        self._show_current()
        self.entry_model.refresh()
        self._sync_controls()

    def _advance(self, prefix: str):
        self._index += 1
        if self._index < len(self._queue):
            self._current_candidate = self._queue[self._index]
            self._mode = "ready"
            self._show_current()
            self.note_label.setText(prefix + "；请确认下一条。")
            self.entry_model.refresh()
            self._sync_controls()
            return
        self._current_candidate = None
        if self._remaining_candidates(None):
            self._queue = []
            self._index = 0
            self._mode = "ready"
            self._show_current("当前平台已处理完，可切换其他平台继续逐条确认。")
            self.note_label.setText(prefix + "；当前平台已处理完，可切换其他平台继续。")
        else:
            self._mode = "done"
            self._show_current("全部候选已处理完成。")
            parts = [f"回录 {_format_count(self._completed)} 条"]
            if self._skipped_existing:
                parts.append(f"本地已有 {_format_count(self._skipped_existing)} 条")
            if self._manual_skipped:
                parts.append(f"手动跳过 {_format_count(self._manual_skipped)} 条")
            if self._files_written:
                parts.append(f"写入 {_format_count(self._files_written)} 个文件")
            self.note_label.setText("逐条校验完成：" + "，".join(parts) + "。")
        self.entry_model.refresh()
        self._sync_controls()

    # -------------------- Controls / close --------------------

    def _sync_controls(self):
        mode = self._mode
        busy = mode in ("scanning", "running")
        queue_busy = bool(self._cover_active or self._cover_pending)
        upload_mode = isinstance(self._plan, upload_plan.LocalUploadPlan)
        self.rules_frame.setVisible(upload_mode)
        rule_editable = upload_mode and mode in ("ready", "done")
        for check in self.rule_checks.values():
            check.setEnabled(rule_editable)
        self.time_mode_button.setEnabled(rule_editable)
        self.restore_rule_button.setEnabled(
            rule_editable and (
                bool(self._checked_keys)
                or (isinstance(self._view_candidate, upload_plan.LocalUploadCandidate)
                    and self._upload_key(self._view_candidate) in self._row_rules)))
        self.check_all_button.setEnabled(rule_editable)
        self.clear_checked_button.setEnabled(rule_editable and bool(self._checked_keys))
        self.manual_remark_edit.setEnabled(rule_editable)
        self.cover_mode_label.setVisible(upload_mode)
        self.cover_mode_button.setVisible(upload_mode)
        self.cover_mode_button.setEnabled(mode == "ready")
        self.queue_mode_button.setVisible(upload_mode)
        self.queue_mode_button.setEnabled(mode == "ready" and not queue_busy)
        self._update_queue_mode_button()
        self.direction_combo.setEnabled(
            (self._reverse_plan_loader is not None) and not busy and not queue_busy)
        self.platform_combo.setEnabled(mode == "ready")
        self.filter_combo.setEnabled(mode == "ready")
        self.close_button.setEnabled(not busy and not queue_busy)
        stop_visible = (mode == "scanning" or
                        (mode == "running" and upload_mode
                         and self._action_kind == "cover") or
                        (mode == "running" and not upload_mode) or queue_busy)
        self.stop_button.setVisible(stop_visible)
        if queue_busy:
            self.stop_button.setText("停止排队任务")
            all_cancelled = (
                not self._cover_pending
                and bool(self._cover_active)
                and all(task.cancel.is_set() for task in self._cover_active.values()))
            self.stop_button.setEnabled(not all_cancelled)
        else:
            self.stop_button.setText("停止")
            self.stop_button.setEnabled(
                stop_visible and not self._cancel.is_set()
                and not (upload_mode and self._action_kind == "upload"))
        if upload_mode:
            self.skip_button.setVisible(False)
            self.skip_button.setEnabled(False)
            clearable = self._clearable_cover_keys()
            self.clear_cover_button.setVisible(True)
            self.clear_cover_button.setEnabled(mode in ("ready", "done") and bool(clearable))
            has_text_result = any(
                self._upload_results.get(key, ("", ""))[0] in (
                    "已回填", "已补图并回填", "已覆盖并回填") for key in clearable)
            kind_label = "已处理" if has_text_result else "已补图"
            self.clear_cover_button.setText(
                f"清除{kind_label}（{len(clearable)}）" if clearable else f"清除{kind_label}")
            self.clear_cover_button.setToolTip(
                "仅从当前比对列表移除已处理条目，不改动腾讯文档云端数据或本地文件")
            self.primary_button.setToolTip("")
            if mode == "running" and self._action_kind in ("upload", "cover"):
                self.primary_button.setVisible(True)
                self.primary_button.setEnabled(False)
                if self._action_kind == "upload":
                    running_text = "核验/上传本条中…"
                elif self._combined_actions and self._action_row_kind == "text":
                    running_text = "回填字段并读回中…"
                elif self._action_cover_mode == "replace":
                    running_text = "覆盖封面并读回中…"
                else:
                    running_text = "补缺少图片并读回中…"
                self.primary_button.setText(running_text)
            elif mode in ("ready", "done") and self._plan is not None:
                self.primary_button.setVisible(True)
                candidate = self._view_candidate
                if not isinstance(candidate, upload_plan.LocalUploadCandidate):
                    self.primary_button.setEnabled(False)
                    self.primary_button.setText("选择条目后操作")
                    self.primary_button.setToolTip("请先在右侧选择一条待处理条目")
                elif self._upload_key(candidate) in self._upload_results:
                    status, detail = self._upload_results[self._upload_key(candidate)]
                    labels = {
                        "已上传": "已上传并读回",
                        "已补图": "已补图并读回",
                        "已补封面": "已补图并读回",
                        "已覆盖": "已覆盖并读回",
                        "已回填": "已回填并读回",
                        "已补图并回填": "已补图并回填并读回",
                        "已覆盖并回填": "已覆盖并回填并读回",
                        "云端已有": "云端已有",
                        "需人工核对": "需人工核对",
                    }
                    next_candidate = self._next_actionable_upload_candidate(candidate)
                    if next_candidate is not None:
                        self.primary_button.setEnabled(True)
                        self.primary_button.setText("下一条")
                        next_platform = backfill.PLATFORM_LABELS.get(
                            next_candidate.platform, next_candidate.platform)
                        self.primary_button.setToolTip(
                            f"本条结果：{labels.get(status, status or '已完成')}"
                            + (f"（{detail}）" if detail else "")
                            + f"\n点击选择下一条待处理条目：{next_platform} · "
                              f"{next_candidate.publish_date or '日期未知'} · "
                              f"{_one_line(next_candidate.title, 28)}")
                    else:
                        self.primary_button.setEnabled(False)
                        self.primary_button.setText(
                            "等待并行任务完成" if queue_busy else "已完成（无下一条）")
                        self.primary_button.setToolTip(detail)
                elif self._cover_task_for_key(self._upload_key(candidate)) is not None:
                    task = self._cover_task_for_key(self._upload_key(candidate))
                    if task.key in self._cover_active:
                        if self._combined_actions and task.action == "text":
                            task_text = "并行字段回填处理中…"
                        elif self._combined_actions and task.action == "cover":
                            task_text = ("并行覆盖回填处理中…" if task.mode == "replace"
                                         else "并行补图回填处理中…")
                        else:
                            task_text = ("并行覆盖处理中…" if task.mode == "replace"
                                         else "并行补图处理中…")
                        progress_text = str((task.progress or {}).get("message") or "").strip()
                        task_tip = progress_text or "并行任务正在实时核验、写入并读回校验"
                    else:
                        task_text = "排队中（等待并行空位）"
                        task_tip = (f"已加入排队，最多 {_MAX_PARALLEL_COVERS} 条并行；"
                                    "空出位置后自动开始，期间可继续筛选下一条。")
                    next_candidate = self._next_actionable_upload_candidate(candidate)
                    if next_candidate is not None:
                        self.primary_button.setEnabled(True)
                        self.primary_button.setText("下一条")
                        next_platform = backfill.PLATFORM_LABELS.get(
                            next_candidate.platform, next_candidate.platform)
                        self.primary_button.setToolTip(
                            f"当前条目：{task_text.rstrip('…')}（{task_tip}）"
                            f"\n点击选择下一条待处理条目：{next_platform} · "
                            f"{next_candidate.publish_date or '日期未知'} · "
                            f"{_one_line(next_candidate.title, 28)}")
                    else:
                        self.primary_button.setEnabled(False)
                        self.primary_button.setText(task_text)
                        self.primary_button.setToolTip(task_tip)
                elif mode != "ready":
                    self.primary_button.setEnabled(False)
                    self.primary_button.setText("已完成")
                else:
                    cover_mode = self._cover_mode()
                    candidate_key = self._upload_key(candidate)
                    rule = self._effective_rule(candidate) if self._combined_actions else None
                    manual = (self._manual_remarks.get(candidate_key, "")
                              if self._combined_actions else "")
                    if self._combined_actions and candidate.status != upload_plan.STATUS_UPLOAD:
                        reason = upload_action.row_update_block_reason(
                            self._plan, candidate, mode=cover_mode,
                            field_rule=rule, manual_remark=manual)
                    else:
                        reason = upload_action.upload_block_reason(
                            self._plan, candidate, mode=cover_mode)
                    action_kind = (self._primary_action_kind(candidate)
                                   if self._combined_actions else (
                                       "upload" if candidate.status == upload_plan.STATUS_UPLOAD
                                       else "cover"))
                    if reason:
                        self.primary_button.setEnabled(False)
                        if (candidate.status == upload_plan.STATUS_COVER_MISMATCH
                                and cover_mode == "append"):
                            self.primary_button.setText("需切换为覆盖（查看差异）")
                        elif action_kind == "text" or candidate.status == upload_plan.STATUS_TEXT_BACKFILL:
                            self.primary_button.setText("不可回填（查看差异）")
                        else:
                            self.primary_button.setText(
                                "不可上传（查看差异）"
                                if candidate.status == upload_plan.STATUS_UPLOAD
                                else "不可补图（查看差异）")
                        self.primary_button.setToolTip(reason)
                    else:
                        self.primary_button.setEnabled(True)
                        changes = (self._effective_text_changes(candidate, rule)
                                   if self._combined_actions and action_kind != "upload" else [])
                        field_text = "、".join(change["label"] for change in changes)
                        if candidate.status == upload_plan.STATUS_UPLOAD:
                            self.primary_button.setText("上传本条到腾讯文档")
                            tip = "先实时核验当前条目；确认后仅写入这一条并读回校验"
                        elif action_kind == "text":
                            if changes:
                                self.primary_button.setText("回填选中字段到腾讯文档")
                                tip = (f"先实时核验云端当前条目；确认后回填选中的 {len(changes)} 个字段"
                                       f"（{field_text}），并追加「自动推送程序更改YYYY-MM-DD HH:mm:ss」"
                                       "备注后读回校验；不改其它未勾选字段")
                            else:
                                self.primary_button.setText("写入备注到腾讯文档")
                                tip = ("先实时核验云端当前条目；确认后写入手工备注并追加"
                                       "「自动推送程序更改YYYY-MM-DD HH:mm:ss」备注，读回校验；"
                                       "不改任何未勾选字段")
                        elif cover_mode == "replace":
                            if changes:
                                self.primary_button.setText("覆盖封面并回填选中字段")
                                tip = (f"先实时核验云端；确认后用本地全部图片替换该行封面图，"
                                       f"并回填 {len(changes)} 个选中字段（{field_text}），"
                                       "追加更改备注后读回校验")
                            else:
                                self.primary_button.setText("覆盖封面为本地图片")
                                tip = ("先实时核验当前条目；确认后用本地全部图片替换该行「封面图」，"
                                       "不修改其它未勾选字段，并读回校验"
                                       + ("；同时追加更改备注" if self._combined_actions else ""))
                        else:
                            if changes:
                                self.primary_button.setText("补缺少图片并回填选中字段")
                                tip = (f"先实时核验云端；确认后仅追加缺少图片，"
                                       f"并回填 {len(changes)} 个选中字段（{field_text}），"
                                       "追加更改备注后读回校验")
                            else:
                                self.primary_button.setText("补缺少图片到腾讯文档")
                                tip = ("先实时核验当前条目；确认后仅追加缺少图片并读回校验，"
                                       "保留云端已有图片"
                                       + ("；同时追加更改备注" if self._combined_actions else ""))
                        if (self._combined_actions
                                and action_kind == "text"
                                and self._cover_confirm_pending(candidate, cover_mode)):
                            suffix = "（并行）" if self._queue_mode else ""
                            if changes:
                                self.primary_button.setText(
                                    f"再次点击确认回填 {len(changes)} 个字段" + suffix)
                            else:
                                self.primary_button.setText(
                                    "再次点击确认写入备注" + suffix)
                            tip = ("已进入确认状态：请在同一位置再次点击即可开始写入"
                                   "（不再弹出二级确认框）；本次尚未写入。")
                        elif (candidate.status in (upload_plan.STATUS_MISSING_COVER,
                                                   upload_plan.STATUS_COVER_MISMATCH)
                                and self._cover_confirm_pending(candidate, cover_mode)):
                            suffix = "（并行）" if self._queue_mode else ""
                            if cover_mode == "replace":
                                more = "并回填" if changes else ""
                                self.primary_button.setText(
                                    f"再次点击确认覆盖封面{more}" + suffix)
                            else:
                                more = "并回填" if changes else ""
                                self.primary_button.setText(
                                    f"再次点击确认补缺少图片{more}" + suffix)
                            tip = ("已进入确认状态：请在同一位置再次点击即可开始写入"
                                   "（不再弹出二级确认框）；本次尚未写入。")
                        self.primary_button.setToolTip(tip)
            else:
                self.primary_button.setVisible(False)
                self.primary_button.setEnabled(False)
                self.primary_button.setText("腾讯文档写入")
            if not busy and not queue_busy:
                self.close_button.setDefault(True)
                self.close_button.setFocus()
            self._update_progress()
            return
        self.primary_button.setVisible(True)
        self.skip_button.setVisible(True)
        self.clear_cover_button.setVisible(False)
        self.clear_cover_button.setEnabled(False)
        action_ready = (mode == "ready" and self._current_candidate is not None
                        and self._view_candidate is self._current_candidate)
        if mode == "ready":
            self.primary_button.setEnabled(action_ready)
            self.primary_button.setText("确认回录本条")
            self.skip_button.setEnabled(action_ready)
        elif mode == "running":
            self.primary_button.setEnabled(False)
            self.primary_button.setText("校验并回录中")
            self.skip_button.setEnabled(False)
        elif mode == "done":
            self.primary_button.setEnabled(False)
            self.primary_button.setText("已完成")
            self.skip_button.setEnabled(False)
        else:
            self.primary_button.setEnabled(False)
            self.primary_button.setText("确认回录本条")
            self.skip_button.setEnabled(False)
        if not busy:
            self.close_button.setDefault(True)
            self.close_button.setFocus()
        self._update_progress()

    def _error_text(self, err) -> str:
        text = str(err or "").strip()
        markers = ("腾讯文档", "本地", "快照", "回录写入", "回录条目", "校验", "上云",
                   "导出目录", "回录计划", "所选平台", "批次", "未找到", "缺少")
        if text and len(text) <= 160 and any(marker in text for marker in markers):
            return text
        return "回录任务未完成，请重试"

    def _emit_backfilled(self):
        if self._emitted or self._completed <= 0:
            return
        self._emitted = True
        total = self._completed + self._skipped_existing + self._manual_skipped
        result = backfill.BackfillResult(
            requested=total, completed=self._completed,
            skipped_existing=self._skipped_existing, cancelled=False,
            files_written=self._files_written)
        self.backfilled.emit(result)

    def reject(self):
        if self._cover_active or self._cover_pending:
            self._request_stop()
            self.note_label.setText(
                "并行任务仍在执行，请等待当前写入读回收尾后再关闭；不会自动重试。")
            return
        if self._mode in ("scanning", "running"):
            if self._action_kind == "upload":
                self.note_label.setText("正在核验或上传本条，请等待当前操作完成。")
                return
            self._request_stop()
            return
        self._emit_backfilled()
        super().reject()

    def closeEvent(self, event):
        if self._cover_active or self._cover_pending:
            event.ignore()
            self.note_label.setText(
                "并行任务仍在执行，请等待当前写入读回收尾后再关闭；可先点击停止排队任务。")
            return
        if self._mode in ("scanning", "running"):
            event.ignore()
            if self._action_kind == "upload":
                self.note_label.setText("正在核验或上传本条，请等待当前操作完成。")
            else:
                self.note_label.setText("正在处理，先点击停止再关闭。")
            return
        self._emit_backfilled()
        self._closed = True
        super().closeEvent(event)
